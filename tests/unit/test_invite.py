"""邀请文本的紧凑编码，以及旧 JSON 邀请仍能导入。"""
import base64
from datetime import timedelta

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

from termi_smart_chat.model.exception import InviteError
from termi_smart_chat.model.message import canonical_json
from termi_smart_chat.model.user_meta import IdentityKeys, Invite, InviteType
from termi_smart_chat.service.contact_service import INVITE_PREFIX, decode_invite, encode_invite, invite_signing_bytes
from termi_smart_chat.service.encryption import AesGcmCryptoService
from termi_smart_chat.util.id_generator import new_uuid4
from termi_smart_chat.util.qr import read_qr_image, render_qr_text, save_qr_png
from termi_smart_chat.util.time import utc_now
from termi_smart_chat.util.topics import inbox_topic

_RAW = serialization.Encoding.Raw
_RAW_PUB = serialization.PublicFormat.Raw
_RAW_PRIV = serialization.PrivateFormat.Raw
_NO_ENC = serialization.NoEncryption()


def _identity() -> IdentityKeys:
    ed = Ed25519PrivateKey.generate()
    x = X25519PrivateKey.generate()
    return IdentityKeys(
        user_uuid=new_uuid4(),
        ed25519_private=ed.private_bytes(_RAW, _RAW_PRIV, _NO_ENC),
        x25519_private=x.private_bytes(_RAW, _RAW_PRIV, _NO_ENC),
        ed25519_public=ed.public_key().public_bytes(_RAW, _RAW_PUB),
        x25519_public=x.public_key().public_bytes(_RAW, _RAW_PUB),
    )


def _sign(invite: Invite, crypto: AesGcmCryptoService) -> Invite:
    return invite.model_copy(update={"signature": crypto.sign(invite_signing_bytes(invite))})


def _legacy(invite: Invite) -> str:
    raw = canonical_json(invite.model_dump(mode="json"))
    return INVITE_PREFIX + base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _contact(identity: IdentityKeys) -> Invite:
    return Invite(type=InviteType.CONTACT, uuid=identity.user_uuid, name="爱丽丝", broker_host="broker.emqx.io",
                  broker_port=1883, inbox_topic=inbox_topic("tsc", identity.user_uuid),
                  x25519_public=identity.x25519_public, ed25519_public=identity.ed25519_public)


def test_compact_invite_roundtrip_and_legacy():
    identity = _identity()
    crypto = AesGcmCryptoService(identity)
    contact = _sign(_contact(identity), crypto)
    group = _sign(contact.model_copy(update={
        "type": InviteType.GROUP, "group_uuid": new_uuid4(), "group_name": "开发组",
        "expires_at": utc_now() + timedelta(days=7),
    }), crypto)
    custom = _sign(contact.model_copy(update={"inbox_topic": "other/in"}), crypto)

    for invite in (contact, group, custom):
        text = encode_invite(invite)
        wrapped = "\n".join(text[i:i + 32] for i in range(0, len(text), 32))
        decoded = decode_invite(wrapped)
        assert decoded.model_dump(mode="json") == invite.model_dump(mode="json")
        assert crypto.verify(identity.ed25519_public, invite_signing_bytes(decoded), decoded.signature)
        legacy = _legacy(invite)
        assert len(text) < len(legacy) * 0.55
        assert decode_invite(legacy).model_dump(mode="json") == invite.model_dump(mode="json")
        raw = base64.urlsafe_b64decode(text[len(INVITE_PREFIX):] + "==")
        assert not raw.startswith(b"{")

    assert len(encode_invite(contact)) < 320
    dashed = contact.model_copy(update={"uuid": "00000000-0000-4000-8000-000000000001"})
    assert decode_invite(encode_invite(dashed)) == dashed
    with pytest.raises(InviteError):
        decode_invite("not-an-invite")
    with pytest.raises(InviteError):
        decode_invite(encode_invite(contact)[:-4])


def test_qr_roundtrip(tmp_path):
    payload = "tsc://invite/" + "abcdef12345" * 40
    path = save_qr_png(payload, tmp_path / "invite.png")
    assert read_qr_image(path) == payload
    assert render_qr_text(payload).splitlines()[0].strip() == ""
