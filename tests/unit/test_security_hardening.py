"""Tests for envelope version rejection, explicit TLS 1.2+/1.3 + mTLS, and signed presence."""

from __future__ import annotations

import json
import ssl
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives import serialization

from termi_smart_chat.config.app_config import AppConfig, PresenceConfig
from termi_smart_chat.config.mqtt_config import BrokerConfig
from termi_smart_chat.config.secrets import (
    collect_config_secrets,
    extract_secrets_for_keystore,
    resolve_config_secrets,
)
from termi_smart_chat.model.events import Notice
from termi_smart_chat.model.journal import JournalStateType
from termi_smart_chat.model.message import (
    ENVELOPE_VERSION,
    Envelope,
    EnvelopeType,
    IncomingMessage,
)
from termi_smart_chat.model.user_meta import PresenceState, User, UserType
from termi_smart_chat.repository.sqlite_repository import (
    SqliteMessageRepository,
    SqliteSessionRepository,
    SqliteUserRepository,
    create_sqlite_engine,
)
from termi_smart_chat.service.chat_service import MqttChatService
from termi_smart_chat.service.encryption import AesGcmCryptoService, FileKeyStore
from termi_smart_chat.service.file_transfer.crypto_auth import generate_ephemeral_cert
from termi_smart_chat.service.mqtt_service import _build_tls_context
from termi_smart_chat.service.presence_service import MqttPresenceService, build_presence_payload
from termi_smart_chat.util.id_generator import Snowflake, new_message_uuid, new_uuid4
from termi_smart_chat.util.time import utc_now
from termi_smart_chat.util.topics import presence_topic


class _Sink:
    def __init__(self) -> None:
        self.events: list = []

    def emit(self, event) -> None:
        self.events.append(event)


class _DummyBroker:
    def __init__(self, gen: int = 1000) -> None:
        self.gen = gen
        self.published: list[tuple[str, str, bytes, int, bool]] = []
        self.listeners = []

    def add_connect_listener(self, listener) -> None:
        self.listeners.append(listener)

    def is_connected(self, _broker: str | None) -> bool:
        return True

    def presence_generation(self, _broker: str) -> int:
        return self.gen

    async def publish(self, broker: str, topic: str, payload: bytes, *, qos: int = 1, retain: bool = False) -> None:
        self.published.append((broker, topic, payload, qos, retain))

    async def subscribe(self, _broker: str, _topics: list[str]) -> None:
        return None


# ---------------------------------------------------------------------------
# 1. Envelope version explicit rejection + upgrade notice
# ---------------------------------------------------------------------------


async def test_unknown_envelope_version_is_rejected_and_newer_emits_upgrade_notice(tmp_path: Path):
    engine = create_sqlite_engine(None)
    ids = Snowflake(1)
    now = utc_now()
    users = SqliteUserRepository(engine)
    ks = FileKeyStore(tmp_path / "keys")
    me_uuid = new_uuid4()
    identity = ks.create(me_uuid, "pw")
    crypto = AesGcmCryptoService(identity)
    me = users.save(
        User(id=ids.next_id(), uuid=me_uuid, type=UserType.LOCAL, name="me", created_at=now, updated_at=now)
    )
    sink = _Sink()
    cfg = SimpleNamespace(
        broker=lambda _name: None,
        enabled_brokers=lambda: [],
    )
    chat = MqttChatService(
        me,
        cfg,
        users,
        SqliteSessionRepository(engine),
        SqliteMessageRepository(engine),
        crypto,
        ks,
        _DummyBroker(),
        None,
        None,
        None,
        sink,
        ids,
    )
    incoming = IncomingMessage(
        broker="b",
        endpoint="127.0.0.1:8883",
        generation=1,
        mid=1,
        qos=1,
        topic=f"tsc/u/{me_uuid}/inbox",
        payload=b"{}",
        retain=False,
        received_at=now,
    )

    newer_env = Envelope(
        version=ENVELOPE_VERSION + 1,
        uuid=new_message_uuid(),
        type=EnvelopeType.TEXT,
        session_uuid=new_uuid4(),
        sender_uuid=new_uuid4(),
        sent_at=now,
        nonce=b"\x01" * 12,
        ciphertext=b"\x02",
        signature=b"\x03" * 64,
    )
    state = await chat._dispatch(incoming, newer_env, None, now, None)
    assert state.type == JournalStateType.REJECTED
    assert state.reason == "unsupported_version"
    notices = [e for e in sink.events if isinstance(e, Notice)]
    assert len(notices) == 1
    assert notices[0].key == "error.envelope_version_newer"
    assert notices[0].params["version"] == str(ENVELOPE_VERSION + 1)

    # Repeated envelopes with the same unsupported version do not spam notices.
    state2 = await chat._dispatch(incoming, newer_env, None, now, None)
    assert state2.reason == "unsupported_version"
    assert len([e for e in sink.events if isinstance(e, Notice)]) == 1

    older_env = newer_env.model_copy(update={"version": 0, "uuid": new_message_uuid()})
    state3 = await chat._dispatch(incoming, older_env, None, now, None)
    assert state3.type == JournalStateType.REJECTED
    assert state3.reason == "unsupported_version"
    notices = [e for e in sink.events if isinstance(e, Notice)]
    assert len(notices) == 2
    assert notices[1].key == "error.envelope_version_unsupported"
    engine.dispose()


# ---------------------------------------------------------------------------
# 2. Explicit TLS >= 1.2 (preferring TLS 1.3) & mTLS client certificate
# ---------------------------------------------------------------------------


def test_tls_context_enforces_min_version_and_supports_mtls_and_keystore(tmp_path: Path):
    default_cfg = BrokerConfig(name="b", host="broker.example.com", port=8883, tls=True)
    ctx_12 = _build_tls_context(default_cfg)
    assert ctx_12.minimum_version == ssl.TLSVersion.TLSv1_2
    assert ctx_12.maximum_version == ssl.TLSVersion.MAXIMUM_SUPPORTED
    assert ctx_12.verify_mode == ssl.CERT_REQUIRED
    assert ctx_12.check_hostname is True

    strict_cfg = BrokerConfig(name="b", host="broker.example.com", port=8883, tls=True, tls_min_version="1.3")
    ctx_13 = _build_tls_context(strict_cfg)
    assert ctx_13.minimum_version == ssl.TLSVersion.TLSv1_3

    # Unpaired client_cert / client_key rejected.
    with pytest.raises(ValueError, match="client_cert and client_key"):
        BrokerConfig(name="b", host="broker.example.com", port=8883, client_cert="c.pem")

    # Real encrypted client key + certificate loads into mTLS SSLContext.
    ephemeral = generate_ephemeral_cert()
    cert_path = tmp_path / "client.crt"
    key_path = tmp_path / "client.key"
    key_pass = "mtls-key-secret"
    cert_path.write_bytes(ephemeral.certificate.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        ephemeral.private_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.BestAvailableEncryption(key_pass.encode("utf-8")),
        )
    )
    mtls_cfg = BrokerConfig(
        name="priv",
        host="broker.example.com",
        port=8883,
        tls=True,
        client_cert=str(cert_path),
        client_key=str(key_path),
        client_key_password=key_pass,
    )
    ctx_mtls = _build_tls_context(mtls_cfg)
    assert ctx_mtls.minimum_version == ssl.TLSVersion.TLSv1_2

    # client_key_password integrates with KeyStore extraction, resolution, and log redaction.
    ks = FileKeyStore(tmp_path / "keys")
    ks.create(new_uuid4(), "pw")
    raw = {
        "brokers": [{
            "name": "priv",
            "host": "broker.example.com",
            "port": 8883,
            "tls": True,
            "client_cert": str(cert_path),
            "client_key": str(key_path),
            "client_key_password": key_pass,
        }]
    }
    sanitized, to_store, _removed = extract_secrets_for_keystore(raw)
    assert sanitized["brokers"][0]["client_key_password"].startswith("keystore:")
    ks.update_secrets(to_store)
    cfg_obj = AppConfig.model_validate(sanitized)
    assert key_pass not in collect_config_secrets(cfg_obj)
    resolved, missing = resolve_config_secrets(cfg_obj, ks)
    assert missing == []
    assert resolved.brokers[0].client_key_password.get_secret_value() == key_pass
    assert key_pass in collect_config_secrets(resolved)


# ---------------------------------------------------------------------------
# 3. Signed Presence with expiration, generation monotonicity, and LWT
# ---------------------------------------------------------------------------


def test_signed_presence_verification_ttl_generation_and_lwt(tmp_path: Path):
    engine = create_sqlite_engine(None)
    ids = Snowflake(1)
    now = utc_now()
    users = SqliteUserRepository(engine)
    sessions = SqliteSessionRepository(engine)

    ks_me = FileKeyStore(tmp_path / "k-me")
    ks_peer = FileKeyStore(tmp_path / "k-peer")
    me_uuid, peer_uuid = new_uuid4(), new_uuid4()
    id_me = ks_me.create(me_uuid, "pw")
    id_peer = ks_peer.create(peer_uuid, "pw")
    crypto_me = AesGcmCryptoService(id_me)
    crypto_peer = AesGcmCryptoService(id_peer)

    me = users.save(User(id=ids.next_id(), uuid=me_uuid, type=UserType.LOCAL, name="me", created_at=now, updated_at=now))
    peer = users.save(
        User(
            id=ids.next_id(),
            uuid=peer_uuid,
            type=UserType.CONTACT,
            name="peer",
            broker="b",
            inbox_topic=f"corp/u/{peer_uuid}/inbox",
            x25519_public=id_peer.x25519_public,
            ed25519_public=id_peer.ed25519_public,
            created_at=now,
            updated_at=now,
        )
    )
    broker_cfg = BrokerConfig(name="b", host="127.0.0.1", port=1883, tls=False, topic_prefix="corp")
    app_cfg = SimpleNamespace(
        presence=PresenceConfig(),
        broker=lambda n: broker_cfg if n == "b" else None,
        enabled_brokers=lambda: [broker_cfg],
    )
    sink = _Sink()
    presence = MqttPresenceService(me, app_cfg, _DummyBroker(), users, sessions, sink, crypto=crypto_me)
    topic = presence_topic("corp", peer_uuid)

    def deliver(payload: bytes, *, retain: bool = False) -> None:
        presence.on_presence(
            IncomingMessage(
                broker="b",
                endpoint="127.0.0.1:1883",
                generation=1,
                mid=1,
                qos=0,
                topic=topic,
                payload=payload,
                retain=retain,
                received_at=utc_now(),
            )
        )

    # 1) Unsigned, forged, or wrong-topic-prefix payload is rejected.
    deliver(json.dumps({"type": "heartbeat", "at": now.isoformat()}).encode())
    assert presence.get(peer.id).state == PresenceState.OFFLINE

    forged = build_presence_payload(
        peer_uuid, "heartbeat", topic_prefix="corp", gen=100, seq=1, at=now,
        exp=now + timedelta(minutes=3), interval=60, crypto=crypto_me,
    )
    deliver(forged)
    assert presence.get(peer.id).state == PresenceState.OFFLINE

    wrong_prefix = build_presence_payload(
        peer_uuid, "heartbeat", topic_prefix="tsc", gen=100, seq=1, at=now,
        exp=now + timedelta(minutes=3), interval=60, crypto=crypto_peer,
    )
    deliver(wrong_prefix)
    assert presence.get(peer.id).state == PresenceState.OFFLINE

    # 2) Expired live heartbeat is rejected.
    expired_hb = build_presence_payload(
        peer_uuid,
        "heartbeat",
        topic_prefix="corp",
        gen=100,
        seq=1,
        at=now - timedelta(minutes=10),
        exp=now - timedelta(minutes=1),
        interval=60,
        crypto=crypto_peer,
    )
    deliver(expired_hb)
    assert presence.get(peer.id).state == PresenceState.OFFLINE

    # 3) Valid signed heartbeat marks peer ONLINE.
    valid_hb = build_presence_payload(
        peer_uuid, "heartbeat", topic_prefix="corp", gen=200, seq=2, at=now,
        exp=now + timedelta(minutes=3), interval=60, crypto=crypto_peer,
    )
    deliver(valid_hb)
    assert presence.get(peer.id).state == PresenceState.ONLINE

    # 4) Stale generation / older seq exit cannot knock peer offline.
    stale_exit = build_presence_payload(
        peer_uuid, "exit", topic_prefix="corp", gen=199, seq=99, at=now,
        exp=now + timedelta(minutes=3), crypto=crypto_peer,
    )
    deliver(stale_exit)
    assert presence.get(peer.id).state == PresenceState.ONLINE

    stale_seq_exit = build_presence_payload(
        peer_uuid, "exit", topic_prefix="corp", gen=200, seq=1, at=now,
        exp=now + timedelta(minutes=3), crypto=crypto_peer,
    )
    deliver(stale_seq_exit)
    assert presence.get(peer.id).state == PresenceState.ONLINE

    # 5) Pre-signed LWT for current generation marks peer INACTIVE.
    lwt = build_presence_payload(
        peer_uuid, "exit", topic_prefix="corp", gen=200, seq=0, at=now,
        exp=now + timedelta(hours=24), lwt=True, crypto=crypto_peer,
    )
    deliver(lwt)
    assert presence.get(peer.id).state == PresenceState.INACTIVE

    # 6) Reconnected peer with higher generation restores ONLINE, and replaying old LWT is ignored.
    newer_hb = build_presence_payload(
        peer_uuid, "heartbeat", topic_prefix="corp", gen=201, seq=1, at=now,
        exp=now + timedelta(minutes=3), interval=60, crypto=crypto_peer,
    )
    deliver(newer_hb)
    assert presence.get(peer.id).state == PresenceState.ONLINE

    deliver(lwt)
    assert presence.get(peer.id).state == PresenceState.ONLINE
    engine.dispose()
