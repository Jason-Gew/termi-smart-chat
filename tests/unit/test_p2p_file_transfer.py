"""P2P (aioice + aioquic) file transfer, inline small files, manual accept/reject, fallback, config & v6 migration."""

from __future__ import annotations

import asyncio
import hashlib
import os
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from termi_smart_chat.config.app_config import AppConfig, AppSection
from termi_smart_chat.config.file_transfer_config import FileTransferConfig, TurnConfig
from termi_smart_chat.config.mqtt_config import BrokerConfig
from termi_smart_chat.config.secrets import (
    TURN_SECRET_SLOT,
    collect_config_secrets,
    count_plaintext_secrets,
    extract_secrets_for_keystore,
    resolve_config_secrets,
)
from termi_smart_chat.model.events import TransferChanged
from termi_smart_chat.model.exception import DomainError
from termi_smart_chat.model.file_transfer import (
    FileTransfer,
    TransferDirection,
    TransferStatus,
    TransferTransport,
)
from termi_smart_chat.model.message import (
    GROUP_TYPES,
    Envelope,
    EnvelopeType,
    IncomingMessage,
    MessageStatus,
)
from termi_smart_chat.model.sessions import Session, SessionStatus, SessionType
from termi_smart_chat.model.user_meta import User, UserType
from termi_smart_chat.repository.sqlite_repository import (
    SqliteFileTransferRepository,
    SqliteMessageRepository,
    SqliteSessionRepository,
    SqliteUserRepository,
    create_sqlite_engine,
)
from termi_smart_chat.service.base import InboundContext
from termi_smart_chat.service.encryption import AesGcmCryptoService, FileKeyStore
from termi_smart_chat.service.file_operation import MqttFileService, part_path_for
from termi_smart_chat.service.file_transfer import (
    P2PTransferError,
    derive_p2p_auth_key,
    gather_ice_endpoint,
    generate_ephemeral_cert,
    receive_file_p2p,
    send_file_p2p,
)
from termi_smart_chat.util.id_generator import Snowflake, new_message_uuid, new_uuid4
from termi_smart_chat.util.time import utc_now
from termi_smart_chat.util.topics import direct_session_uuid


# ---------------------------------------------------------------------------
# Helpers for dual-peer in-memory MQTT signaling harness
# ---------------------------------------------------------------------------


class _FakeBroker:
    def __init__(self) -> None:
        self.listeners = []

    def is_connected(self, _broker: str | None) -> bool:
        return True

    def max_packet_size(self, _broker: str) -> int:
        return 1024 * 1024

    def add_connect_listener(self, listener) -> None:
        self.listeners.append(listener)


class _Sink:
    def __init__(self) -> None:
        self.events = []

    def emit(self, event) -> None:
        self.events.append(event)


class _BusMessenger:
    """Delivers direct envelopes asynchronously between two MqttFileService instances."""

    def __init__(self, sender_name: str, *, intercept=None) -> None:
        self.sender_name = sender_name
        self.sent: list[tuple[EnvelopeType, object]] = []
        self.peer_node: _PeerNode | None = None
        self.intercept = intercept

    async def send_direct(
        self,
        _peer: User,
        envelope_type: EnvelopeType,
        payload,
        *,
        envelope_uuid: str | None = None,
        sent_at=None,
        **_kwargs,
    ) -> None:
        if self.intercept is not None:
            payload = self.intercept(envelope_type, payload)
        self.sent.append((envelope_type, payload))
        target = self.peer_node
        if target is None:
            return
        env = Envelope(
            uuid=envelope_uuid or new_message_uuid(),
            type=envelope_type,
            session_uuid=target.session.uuid,
            sender_uuid=target.peer.uuid,
            sent_at=sent_at or utc_now(),
            nonce=b"\x01" * 12,
            ciphertext=b"\x02",
            signature=b"\x03" * 64,
        )
        incoming = IncomingMessage(
            broker="b",
            endpoint="127.0.0.1:1883",
            generation=1,
            mid=1,
            qos=1,
            topic="inbox",
            payload=b"{}",
            retain=False,
            received_at=utc_now(),
        )
        ctx = InboundContext(
            journal_id=None,
            incoming=incoming,
            envelope=env,
            payload=payload,
            sender=target.peer,
            session=target.session,
            first_received_at=utc_now(),
        )
        asyncio.create_task(target.files.handle(ctx))

    async def send_group(self, *_args, **_kwargs) -> None:
        raise AssertionError("group send unexpected")


class _PeerNode:
    def __init__(
        self,
        name: str,
        root: Path,
        *,
        ft_config: FileTransferConfig,
        max_file_mb: int = 1024,
        intercept=None,
    ) -> None:
        self.name = name
        self.engine = create_sqlite_engine(None)
        self.ids = Snowflake(1 if name == "alice" else 2)
        self.users = SqliteUserRepository(self.engine)
        self.sessions = SqliteSessionRepository(self.engine)
        self.messages = SqliteMessageRepository(self.engine)
        self.transfers = SqliteFileTransferRepository(self.engine)
        self.keystore = FileKeyStore(root / f"keys-{name}")
        self.me_uuid = new_uuid4()
        self.identity = self.keystore.create(self.me_uuid, "pw")
        self.crypto = AesGcmCryptoService(self.identity)
        now = utc_now()
        self.me = self.users.save(
            User(
                id=self.ids.next_id(),
                uuid=self.me_uuid,
                type=UserType.LOCAL,
                name=name,
                broker="b",
                inbox_topic=f"tsc/u/{name}/inbox",
                x25519_public=self.identity.x25519_public,
                ed25519_public=self.identity.ed25519_public,
                created_at=now,
                updated_at=now,
            )
        )
        self.peer: User | None = None
        self.session: Session | None = None
        self.sink = _Sink()
        self.messenger = _BusMessenger(name, intercept=intercept)
        broker_cfg = BrokerConfig(name="b", host="127.0.0.1", port=1883, tls=False, receive_maximum=20)
        self.config = SimpleNamespace(
            app=SimpleNamespace(max_file_mb=max_file_mb),
            file_transfer=ft_config,
            broker=lambda bname: broker_cfg if bname == "b" else None,
        )
        self.files = MqttFileService(
            self.me,
            self.config,
            root / f"files-{name}",
            self.users,
            self.sessions,
            self.messages,
            self.transfers,
            _FakeBroker(),
            self.messenger,
            None,
            self.sink,
            self.ids,
            crypto=self.crypto,
            keystore=self.keystore,
        )

    def pair_with(self, other: "_PeerNode", psk: bytes) -> None:
        now = utc_now()
        self.peer = self.users.save(
            User(
                id=self.ids.next_id(),
                uuid=other.me.uuid,
                type=UserType.CONTACT,
                name=other.name,
                broker="b",
                inbox_topic=other.me.inbox_topic,
                x25519_public=other.identity.x25519_public,
                ed25519_public=other.identity.ed25519_public,
                created_at=now,
                updated_at=now,
            )
        )
        session_uuid = direct_session_uuid(self.me.uuid, other.me.uuid)
        self.keystore.set_psk(session_uuid, psk)
        self.keystore.set_psk_confirmed(session_uuid, True)
        self.session = self.sessions.save(
            Session(
                id=self.ids.next_id(),
                uuid=session_uuid,
                type=SessionType.DIRECT,
                status=SessionStatus.ACTIVE,
                broker="b",
                owner_user_id=self.me.id,
                peer_user_id=self.peer.id,
                psk_enabled=True,
                created_at=now,
                updated_at=now,
            )
        )
        self.messenger.peer_node = other

    async def close(self) -> None:
        await self.files.close()
        self.engine.dispose()


def _make_pair(
    tmp_path: Path,
    *,
    alice_ft: FileTransferConfig | None = None,
    bob_ft: FileTransferConfig | None = None,
    alice_max_mb: int = 1024,
    bob_max_mb: int = 1024,
    bob_intercept=None,
) -> tuple[_PeerNode, _PeerNode]:
    default_ft = FileTransferConfig(stun=[], p2p_timeout_seconds=8)
    alice = _PeerNode("alice", tmp_path, ft_config=alice_ft or default_ft, max_file_mb=alice_max_mb)
    bob = _PeerNode(
        "bob", tmp_path, ft_config=bob_ft or default_ft, max_file_mb=bob_max_mb, intercept=bob_intercept
    )
    psk = b"\x42" * 32
    alice.pair_with(bob, psk)
    bob.pair_with(alice, psk)
    return alice, bob


# ---------------------------------------------------------------------------
# 1. Config, Secrets & Schema v6 Migration tests
# ---------------------------------------------------------------------------


def test_file_transfer_config_defaults_and_validation():
    cfg = FileTransferConfig()
    assert cfg.enabled is True
    assert cfg.turn is None
    assert len(cfg.stun_endpoints()) == 2
    assert cfg.inline_max_kb == 24
    assert cfg.mqtt_fallback_max_mb == 10
    assert cfg.confirm_above_mb == 50

    lan_only = FileTransferConfig(stun=[])
    assert lan_only.stun_endpoints() == []
    assert FileTransferConfig(stun=None).stun_endpoints() == []

    turn = TurnConfig(server="turn:turn.example.com:3478", username="u", password="p")
    assert turn.host_port() == ("turn.example.com", 3478)

    with pytest.raises(ValueError, match="username and password"):
        TurnConfig(server="turn.example.com:3478", username="u")

    assert AppSection(max_file_mb=1024).max_file_mb == 1024
    with pytest.raises(ValueError):
        AppSection(max_file_mb=1025)


def test_turn_password_keystore_roundtrip_and_redaction(tmp_path: Path):
    ks = FileKeyStore(tmp_path / "keys")
    ks.create(new_uuid4(), "pw")
    raw = {
        "app": {"max_file_mb": 1024, "enable_keystore": True},
        "brokers": [{"name": "b", "host": "127.0.0.1", "port": 1883, "tls": False}],
        "file_transfer": {
            "turn": {
                "server": "turn.example.com:3478",
                "username": "alice",
                "password": "super-secret-turn-password",
            }
        },
    }
    assert count_plaintext_secrets(raw) == 1
    sanitized, to_store, removed = extract_secrets_for_keystore(raw)
    assert sanitized["file_transfer"]["turn"]["password"] == f"keystore:{TURN_SECRET_SLOT}"
    assert to_store == {TURN_SECRET_SLOT: "super-secret-turn-password"}
    assert removed == []

    ks.update_secrets(to_store)
    cfg = AppConfig.model_validate(sanitized)
    assert "super-secret-turn-password" not in collect_config_secrets(cfg)
    resolved, missing = resolve_config_secrets(cfg, ks)
    assert missing == []
    assert resolved.file_transfer.turn is not None
    assert resolved.file_transfer.turn.password.get_secret_value() == "super-secret-turn-password"
    assert "super-secret-turn-password" in collect_config_secrets(resolved)


def test_sqlite_v5_to_v6_migration_widens_file_limit_and_adds_transport(tmp_path: Path):
    db_file = tmp_path / "chat.db"
    engine_init = create_sqlite_engine(db_file)
    engine_init.dispose()

    # Downgrade file_transfer table to exact v5 DDL (100 MiB CHECK, no transport column) and insert a legacy row.
    with sqlite3.connect(db_file) as raw:
        raw.execute("PRAGMA foreign_keys=OFF")
        raw.execute("DROP TABLE file_transfer")
        raw.execute(
            """
            CREATE TABLE file_transfer (
                id INTEGER NOT NULL PRIMARY KEY,
                uuid TEXT NOT NULL UNIQUE,
                message_id INTEGER NOT NULL UNIQUE REFERENCES session_message (id) ON DELETE CASCADE,
                direction TEXT NOT NULL,
                file_name TEXT NOT NULL,
                mime_type TEXT,
                size_bytes INTEGER NOT NULL CHECK (size_bytes BETWEEN 0 AND 104857600),
                sha256 TEXT NOT NULL,
                chunk_size INTEGER NOT NULL CHECK (chunk_size > 0),
                chunk_count INTEGER NOT NULL CHECK (chunk_count >= 0),
                done_chunks INTEGER DEFAULT 0 NOT NULL,
                received_bits BLOB DEFAULT X'' NOT NULL,
                local_path TEXT NOT NULL,
                status TEXT NOT NULL,
                created_at TEXT DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')) NOT NULL,
                updated_at TEXT DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')) NOT NULL,
                CHECK (done_chunks BETWEEN 0 AND chunk_count)
            )
            """
        )
        raw.execute(
            "INSERT INTO app_user (id, uuid, type, name) VALUES (1, 'u-local', 'local', 'me')"
        )
        raw.execute(
            "INSERT INTO session (id, uuid, type, status, owner_user_id) VALUES (1, 's-1', 'direct', 'active', 1)"
        )
        raw.execute(
            "INSERT INTO session_message (id, uuid, session_id, sender_user_id, type, content, status, sent_at) "
            "VALUES (1, 'm-1', 1, 1, 'file', 'old.bin', 'sent', '2026-01-01T00:00:00Z')"
        )
        raw.execute(
            "INSERT INTO session_message (id, uuid, session_id, sender_user_id, type, content, status, sent_at) "
            "VALUES (2, 'm-2', 1, 1, 'file', 'big.bin', 'sending', '2026-01-01T00:00:01Z')"
        )
        raw.execute(
            "INSERT INTO file_transfer (id, uuid, message_id, direction, file_name, size_bytes, sha256, "
            "chunk_size, chunk_count, local_path, status) "
            "VALUES (1, 'f-old', 1, 'send', 'old.bin', 1024, 'aa', 1024, 1, 'old.bin', 'done')"
        )
        raw.execute("PRAGMA user_version=5")
        raw.commit()

    # Re-open with current engine -> runs v6 migration automatically.
    engine = create_sqlite_engine(db_file)
    try:
        repo = SqliteFileTransferRepository(engine)
        legacy = repo.get_by_uuid("f-old")
        assert legacy is not None
        assert legacy.transport == TransferTransport.MQTT
        assert legacy.size_bytes == 1024

        # Verify 600 MiB (> 100 MiB old limit, <= 1024 MiB new limit) can now be saved.
        now = utc_now()
        big_size = 600 * 1024 * 1024
        repo.save(
            FileTransfer(
                id=2,
                uuid="f-big",
                message_id=2,
                direction=TransferDirection.SEND,
                file_name="big.bin",
                size_bytes=big_size,
                sha256="bb",
                chunk_size=1024 * 1024,
                chunk_count=600,
                local_path="big.bin",
                status=TransferStatus.SENDING,
                transport=TransferTransport.P2P_QUIC,
                created_at=now,
                updated_at=now,
            )
        )
        loaded = repo.get_by_uuid("f-big")
        assert loaded is not None
        assert loaded.size_bytes == big_size
        assert loaded.transport == TransferTransport.P2P_QUIC
    finally:
        engine.dispose()


def test_new_p2p_and_inline_envelopes_are_forbidden_in_groups():
    assert EnvelopeType.FILE_INLINE not in GROUP_TYPES
    assert EnvelopeType.FILE_P2P_OFFER not in GROUP_TYPES
    assert EnvelopeType.FILE_P2P_ANSWER not in GROUP_TYPES


# ---------------------------------------------------------------------------
# 2. Tiny file single-packet inline test
# ---------------------------------------------------------------------------


async def test_tiny_file_uses_single_packet_mqtt_inline(tmp_path: Path):
    alice, bob = _make_pair(tmp_path)
    try:
        src = tmp_path / "snippet.txt"
        data = b"hello decentralized world!\n" * 200  # ~5.4 KiB <= 24 KiB
        src.write_bytes(data)

        msg = await alice.files.send_file(alice.session.id, src)
        assert msg.status == MessageStatus.SENT

        sent_types = [kind for kind, _ in alice.messenger.sent]
        assert EnvelopeType.FILE_INLINE in sent_types
        assert EnvelopeType.FILE_CHUNK not in sent_types
        assert EnvelopeType.FILE_P2P_OFFER not in sent_types

        alice_tr = alice.transfers.get_by_message(msg.id)
        assert alice_tr is not None
        assert alice_tr.transport == TransferTransport.MQTT_INLINE
        assert alice_tr.status == TransferStatus.DONE

        bob_trs = bob.transfers.list_by_session(bob.session.id)
        assert len(bob_trs) == 1
        assert bob_trs[0].transport == TransferTransport.MQTT_INLINE
        assert bob_trs[0].status == TransferStatus.DONE
        assert Path(bob_trs[0].local_path).read_bytes() == data
    finally:
        await alice.close()
        await bob.close()


# ---------------------------------------------------------------------------
# 3. End-to-end real loopback aioice + aioquic P2P transfer
# ---------------------------------------------------------------------------


async def test_p2p_quic_end_to_end_transfer(tmp_path: Path):
    alice, bob = _make_pair(tmp_path)
    try:
        src = tmp_path / "sample.bin"
        data = os.urandom(512 * 1024)  # 512 KiB (> 24 KiB inline, <= 50 MiB auto-accept)
        src.write_bytes(data)

        msg = await alice.files.send_file(alice.session.id, src)
        assert msg.status == MessageStatus.SENT

        sent_types = [kind for kind, _ in alice.messenger.sent]
        assert EnvelopeType.FILE_P2P_OFFER in sent_types
        assert EnvelopeType.FILE_CHUNK not in sent_types

        alice_tr = alice.transfers.get_by_message(msg.id)
        assert alice_tr is not None
        assert alice_tr.status == TransferStatus.DONE
        assert alice_tr.transport == TransferTransport.P2P_QUIC

        # Wait briefly for Bob's final rename & DB commit.
        for _ in range(50):
            bob_trs = bob.transfers.list_by_session(bob.session.id)
            if bob_trs and bob_trs[0].status == TransferStatus.DONE:
                break
            await asyncio.sleep(0.05)

        bob_trs = bob.transfers.list_by_session(bob.session.id)
        assert len(bob_trs) == 1
        assert bob_trs[0].status == TransferStatus.DONE
        assert bob_trs[0].transport == TransferTransport.P2P_QUIC
        assert Path(bob_trs[0].local_path).read_bytes() == data
        assert any(isinstance(ev, TransferChanged) and ev.speed_bps is not None for ev in alice.sink.events)
    finally:
        await alice.close()
        await bob.close()


# ---------------------------------------------------------------------------
# 4. Security negative tests (MITM cert pin & unauthorized client MAC)
# ---------------------------------------------------------------------------


async def test_p2p_mitm_tampered_cert_fingerprint_is_rejected_without_mqtt_fallback(tmp_path: Path):
    def tamper_fp(kind: EnvelopeType, payload):
        if kind == EnvelopeType.FILE_P2P_ANSWER and payload.accepted and payload.cert_fp:
            return payload.model_copy(update={"cert_fp": "0" * 64})
        return payload

    alice, bob = _make_pair(tmp_path, bob_intercept=tamper_fp)
    try:
        src = tmp_path / "secret.bin"
        src.write_bytes(os.urandom(64 * 1024))  # <= 10 MiB, must STILL NOT fall back on crypto failure!

        with pytest.raises(DomainError) as exc:
            await alice.files.send_file(alice.session.id, src)
        assert exc.value.error_code == "error.crypto_failed"
        assert all(kind != EnvelopeType.FILE_CHUNK for kind, _ in alice.messenger.sent)
    finally:
        await alice.close()
        await bob.close()


async def test_p2p_wrong_client_hmac_is_rejected_by_receiver(tmp_path: Path):
    cfg = FileTransferConfig(stun=[])
    src = tmp_path / "src.bin"
    data = os.urandom(64 * 1024)
    src.write_bytes(data)
    sha = hashlib.sha256(data).hexdigest()
    cert = generate_ephemeral_cert()
    ep_s, ep_r = await asyncio.gather(
        gather_ice_endpoint(controlling=True, config=cfg),
        gather_ice_endpoint(controlling=False, config=cfg),
    )
    try:
        send_key = derive_p2p_auth_key(b"A" * 32, b"1" * 32, b"2" * 32)
        recv_key = derive_p2p_auth_key(b"B" * 32, b"1" * 32, b"2" * 32)
        results = await asyncio.gather(
            send_file_p2p(
                endpoint=ep_s,
                remote_ufrag=ep_r.ufrag,
                remote_pwd=ep_r.pwd,
                remote_candidates=ep_r.candidates,
                expected_cert_fp=cert.fingerprint,
                auth_key=send_key,
                file_uuid="u-auth",
                file_path=src,
                file_size=len(data),
                expected_sha256=sha,
                timeout=6.0,
            ),
            receive_file_p2p(
                endpoint=ep_r,
                cert=cert,
                remote_ufrag=ep_s.ufrag,
                remote_pwd=ep_s.pwd,
                remote_candidates=ep_s.candidates,
                auth_key=recv_key,
                file_uuid="u-auth",
                part_path=tmp_path / "out.part",
                final_path=tmp_path / "out.bin",
                expected_size=len(data),
                expected_sha256=sha,
                resume_offset=0,
                timeout=6.0,
            ),
            return_exceptions=True,
        )
        assert isinstance(results[1], P2PTransferError)
        assert results[1].fatal is True
        assert results[1].reason == "client_auth_mismatch"
        assert not (tmp_path / "out.bin").exists()
    finally:
        await ep_s.close()
        await ep_r.close()


# ---------------------------------------------------------------------------
# 5. Large file manual Accept / Reject confirmation (> confirm_above_mb)
# ---------------------------------------------------------------------------


async def test_large_file_manual_accept_and_reject(tmp_path: Path):
    ft = FileTransferConfig(stun=[], confirm_above_mb=1, p2p_timeout_seconds=8)
    alice, bob = _make_pair(tmp_path, alice_ft=ft, bob_ft=ft)
    try:
        # Case A: Accept
        big_data = os.urandom(1200 * 1024)  # ~1.17 MiB > 1 MiB confirm threshold
        src1 = tmp_path / "big1.bin"
        src1.write_bytes(big_data)

        send_task = asyncio.create_task(alice.files.send_file(alice.session.id, src1))
        for _ in range(60):
            bob_trs = bob.transfers.list_by_session(bob.session.id)
            if bob_trs and bob_trs[0].status == TransferStatus.PENDING_ACCEPT:
                break
            await asyncio.sleep(0.05)

        bob_trs = bob.transfers.list_by_session(bob.session.id)
        assert len(bob_trs) == 1
        pending = bob_trs[0]
        assert pending.status == TransferStatus.PENDING_ACCEPT
        assert not part_path_for(Path(pending.local_path)).exists()

        await bob.files.accept_transfer(pending.message_id)
        msg = await send_task
        assert msg.status == MessageStatus.SENT

        for _ in range(60):
            refreshed = bob.transfers.get_by_uuid(pending.uuid)
            if refreshed is not None and refreshed.status == TransferStatus.DONE:
                break
            await asyncio.sleep(0.05)
        refreshed = bob.transfers.get_by_uuid(pending.uuid)
        assert refreshed is not None and refreshed.status == TransferStatus.DONE
        assert Path(refreshed.local_path).read_bytes() == big_data

        # Case B: Reject (must NOT fall back to MQTT)
        src2 = tmp_path / "big2.bin"
        src2.write_bytes(os.urandom(1200 * 1024))
        send_task_2 = asyncio.create_task(alice.files.send_file(alice.session.id, src2))
        pending_2 = None
        for _ in range(60):
            bob_trs = bob.transfers.list_by_session(bob.session.id)
            match = [tr for tr in bob_trs if tr.file_name == "big2.bin" and tr.status == TransferStatus.PENDING_ACCEPT]
            if match:
                pending_2 = match[0]
                break
            await asyncio.sleep(0.05)
        assert pending_2 is not None

        await bob.files.reject_transfer(pending_2.message_id)
        with pytest.raises(DomainError) as exc:
            await send_task_2
        assert exc.value.error_code == "error.p2p_peer_rejected"
        assert bob.transfers.get_by_uuid(pending_2.uuid).status == TransferStatus.CANCELLED
        assert all(kind != EnvelopeType.FILE_CHUNK for kind, _ in alice.messenger.sent)
    finally:
        await alice.close()
        await bob.close()


# ---------------------------------------------------------------------------
# 6. Smart fallback boundary (<= 10 MiB falls back to MQTT; > 10 MiB errors)
# ---------------------------------------------------------------------------


async def test_p2p_failure_fallback_below_and_above_threshold(tmp_path: Path, monkeypatch):
    async def broken_gather(**_kwargs):
        raise P2PTransferError("ice_connect_timeout")

    monkeypatch.setattr("termi_smart_chat.service.file_operation.gather_ice_endpoint", broken_gather)

    ft = FileTransferConfig(stun=[], mqtt_fallback_max_mb=1, confirm_above_mb=50)
    alice, bob = _make_pair(tmp_path, alice_ft=ft, bob_ft=ft)
    try:
        # Case A: 80 KiB (<= 1 MiB threshold) -> falls back to MQTT chunks and succeeds.
        small_src = tmp_path / "fallback_ok.bin"
        small_data = os.urandom(80 * 1024)
        small_src.write_bytes(small_data)

        msg = await alice.files.send_file(alice.session.id, small_src)
        assert msg.status == MessageStatus.SENT
        tr = alice.transfers.get_by_message(msg.id)
        assert tr is not None and tr.transport == TransferTransport.MQTT
        bob_tr = bob.transfers.get_by_uuid(tr.uuid)
        assert bob_tr is not None and bob_tr.status == TransferStatus.DONE
        assert Path(bob_tr.local_path).read_bytes() == small_data

        # Case B: 1.2 MiB (> 1 MiB threshold) -> fails with suggest-TURN error, NO MQTT chunks.
        alice.messenger.sent.clear()
        large_src = tmp_path / "fallback_blocked.bin"
        large_src.write_bytes(os.urandom(1200 * 1024))
        with pytest.raises(DomainError) as exc:
            await alice.files.send_file(alice.session.id, large_src)
        assert exc.value.error_code == "error.p2p_failed_suggest_turn"
        assert all(kind != EnvelopeType.FILE_CHUNK for kind, _ in alice.messenger.sent)
    finally:
        await alice.close()
        await bob.close()


# ---------------------------------------------------------------------------
# 7. Receiver local max_file_mb enforcement
# ---------------------------------------------------------------------------


async def test_receiver_rejects_file_exceeding_local_max_file_mb(tmp_path: Path):
    alice, bob = _make_pair(tmp_path, alice_max_mb=1024, bob_max_mb=1)
    try:
        src = tmp_path / "too_big_for_bob.bin"
        src.write_bytes(os.urandom(1200 * 1024))
        with pytest.raises(DomainError) as exc:
            await alice.files.send_file(alice.session.id, src)
        assert exc.value.error_code == "error.p2p_peer_file_too_large"
        assert bob.transfers.list_by_session(bob.session.id) == []
    finally:
        await alice.close()
        await bob.close()


def test_speed_meter_reports_speed_on_fast_final_sample():
    from termi_smart_chat.service.file_transfer.ice_quic import _SpeedMeter

    meter = _SpeedMeter(initial_bytes=0)
    # Within < 50ms, intermediate sample returns None, while final sample computes overall throughput.
    assert meter.sample(128 * 1024) is None
    final_speed = meter.sample(512 * 1024, final=True)
    assert final_speed is not None and final_speed > 0
