"""信封加解密、签名校验和 PSK 密钥派生。"""
import os

import pytest

from termi_smart_chat.model.exception import AuthError, CryptoError
from termi_smart_chat.model.message import Envelope, EnvelopeHeader, EnvelopeType, TextPayload
from termi_smart_chat.service.encryption import AesGcmCryptoService, FileKeyStore, psk_check_code
from termi_smart_chat.util.id_generator import new_message_uuid
from termi_smart_chat.util.time import utc_now
from termi_smart_chat.util.topics import direct_session_uuid


def test_password_verification_does_not_replace_live_keystore(tmp_path):
    store = FileKeyStore(tmp_path)
    store.create("user", "old-password")
    store.set_psk("session", b"x" * 32)
    store.set_psk_confirmed("session", True)
    data = store._data
    with pytest.raises(AuthError):
        store.reveal_psk("session", "wrong-password")
    assert store.reveal_psk("session", "old-password") == b"x" * 32
    assert store._data is data and store.psk_confirmed("session")
    store.change_password("old-password", "new-password")
    with pytest.raises(AuthError):
        store.reveal_psk("session", "old-password")
    assert store.reveal_psk("session", "new-password") == b"x" * 32


def _identity(tmp_path, name):
    ks = FileKeyStore(tmp_path / name)
    return ks.create(f"00000000-0000-4000-8000-00000000000{len(name)}", "secret1")


def _text_envelope(sender, identity, session_uuid: str, key: bytes, content: str, key_version: int = 0) -> Envelope:
    header = EnvelopeHeader(uuid=new_message_uuid(), type=EnvelopeType.TEXT, session_uuid=session_uuid,
                            sender_uuid=identity.user_uuid, sent_at=utc_now(), key_version=key_version)
    return Envelope.model_validate_json(sender.encrypt(header, TextPayload(content=content), key).to_bytes())


def test_crypto_roundtrip_and_tamper(tmp_path):
    a = _identity(tmp_path, "a")
    b = _identity(tmp_path, "bb")
    ca, cb = AesGcmCryptoService(a), AesGcmCryptoService(b)
    sid = direct_session_uuid(a.user_uuid, b.user_uuid)
    ka = ca.direct_key(b.x25519_public, sid, None)
    kb = cb.direct_key(a.x25519_public, sid, None)
    assert ka == kb
    header = EnvelopeHeader(uuid=new_message_uuid(), type=EnvelopeType.TEXT, session_uuid=sid,
                            sender_uuid=a.user_uuid, sent_at=utc_now())
    env = ca.encrypt(header, TextPayload(content="你好"), ka)
    wire = Envelope.model_validate_json(env.to_bytes())
    assert cb.decrypt(wire, kb, a.ed25519_public, TextPayload).content == "你好"
    for field, value in [("sender_uuid", b.user_uuid), ("nonce", b"\x00" * 12),
                         ("ciphertext", wire.ciphertext[:-1] + b"\x00")]:
        bad = wire.model_copy(update={field: value})
        with pytest.raises(CryptoError):
            cb.decrypt(bad, kb, a.ed25519_public, TextPayload)
    kb_psk = cb.direct_key(a.x25519_public, sid, b"\x01" * 32)
    with pytest.raises(CryptoError):
        cb.decrypt(wire, kb_psk, a.ed25519_public, TextPayload)


def test_psk_with_both_identities(tmp_path):
    """同一 PSK 下双方各自用自己的 X25519 私钥和对方公钥派生同一密钥；解密前必须用发送方 Ed25519 验签。"""
    stores = [FileKeyStore(tmp_path / name) for name in ("a", "b", "c")]
    identities = [store.create(f"00000000-0000-4000-8000-00000000000{i}", "secret1")
                  for i, store in enumerate(stores, start=1)]
    alice, bob, carol = identities
    alice_box, bob_box, carol_box = (AesGcmCryptoService(k) for k in identities)
    psk = os.urandom(32)
    session = direct_session_uuid(alice.user_uuid, bob.user_uuid)
    assert session == direct_session_uuid(bob.user_uuid, alice.user_uuid)

    alice_key = alice_box.direct_key(bob.x25519_public, session, psk)
    bob_key = bob_box.direct_key(alice.x25519_public, session, psk)
    assert alice_key == bob_key
    assert alice_key != alice_box.direct_key(bob.x25519_public, session, None)
    assert alice_key != alice_box.direct_key(alice.x25519_public, session, psk)
    assert carol_box.direct_key(bob.x25519_public, session, psk) != alice_key

    sent = _text_envelope(alice_box, alice, session, alice_key, "双方")
    assert bob_box.decrypt(sent, bob_key, alice.ed25519_public, TextPayload).content == "双方"
    for wrong_identity in (bob.ed25519_public, carol.ed25519_public):
        with pytest.raises(CryptoError):
            bob_box.decrypt(sent, bob_key, wrong_identity, TextPayload)
    without_psk = bob_box.direct_key(alice.x25519_public, session, None)
    with pytest.raises(CryptoError):
        bob_box.decrypt(sent, without_psk, alice.ed25519_public, TextPayload)

    reply = _text_envelope(bob_box, bob, session, bob_key, "收到")
    assert alice_box.decrypt(reply, alice_key, bob.ed25519_public, TextPayload).content == "收到"

    stores[0].set_psk(session, psk)
    stores[1].set_psk(session, psk)
    restored = [FileKeyStore(tmp_path / name) for name in ("a", "b")]
    unlocked = [store.unlock(who.user_uuid, "secret1") for store, who in zip(restored, (alice, bob), strict=True)]
    assert restored[0].get_psk(session) == psk == restored[1].get_psk(session)
    assert psk_check_code(restored[0].get_psk(session)) == psk_check_code(restored[1].get_psk(session))
    assert psk_check_code(psk) != psk_check_code(os.urandom(32))
    reloaded = AesGcmCryptoService(unlocked[0]).direct_key(
        unlocked[1].x25519_public, session, restored[0].get_psk(session))
    assert reloaded == alice_key

    group_key = os.urandom(32)
    group = "00000000-0000-4000-8000-000000000099"
    alice_group = alice_box.group_message_key(group_key, group, 2, psk)
    assert alice_group == bob_box.group_message_key(group_key, group, 2, psk)
    assert alice_group != alice_box.group_message_key(group_key, group, 2, None)
    group_message = _text_envelope(alice_box, alice, group, alice_group, "群", key_version=2)
    assert bob_box.decrypt(group_message, alice_group, alice.ed25519_public, TextPayload).content == "群"
    with pytest.raises(CryptoError):
        bob_box.decrypt(group_message, alice_group, bob.ed25519_public, TextPayload)
