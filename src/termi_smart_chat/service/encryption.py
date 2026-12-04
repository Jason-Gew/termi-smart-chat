import base64
import binascii
import hashlib
import os
import threading
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import override

from cryptography.exceptions import InvalidSignature, InvalidTag
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.argon2 import Argon2id
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from pydantic import BaseModel, ConfigDict, ValidationError

from termi_smart_chat.model.common import B64Bytes
from termi_smart_chat.model.exception import AuthError, CryptoError
from termi_smart_chat.model.message import Envelope, EnvelopeHeader
from termi_smart_chat.model.user_meta import IdentityKeys
from termi_smart_chat.service.base import CryptoService, KeyStore

_RAW = serialization.Encoding.Raw
_RAW_PUB = serialization.PublicFormat.Raw
_RAW_PRIV = serialization.PrivateFormat.Raw
_NO_ENC = serialization.NoEncryption()


class KdfParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: str = "argon2id"
    salt: B64Bytes
    memory_kib: int = 65536
    iterations: int = 3
    lanes: int = 4


class KeyStoreFile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: int = 1
    kdf: KdfParams
    nonce: B64Bytes
    ciphertext: B64Bytes


class KeyStoreData(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ed25519_private: B64Bytes
    x25519_private: B64Bytes
    group_keys: dict[str, dict[str, B64Bytes]] = {}
    psk: dict[str, B64Bytes] = {}
    psk_confirmed: dict[str, bool] = {}
    secrets: dict[str, str] = {}


def _derive(password: str, kdf: KdfParams) -> bytes:
    if kdf.type != "argon2id":
        raise AuthError("error.keystore_unsupported")
    return Argon2id(salt=kdf.salt, length=32, iterations=kdf.iterations, lanes=kdf.lanes,
                    memory_cost=kdf.memory_kib).derive(password.encode("utf-8"))


def _identity(user_uuid: str, data: KeyStoreData) -> IdentityKeys:
    ed = Ed25519PrivateKey.from_private_bytes(data.ed25519_private)
    x = X25519PrivateKey.from_private_bytes(data.x25519_private)
    return IdentityKeys(
        user_uuid=user_uuid,
        ed25519_private=data.ed25519_private,
        x25519_private=data.x25519_private,
        ed25519_public=ed.public_key().public_bytes(_RAW, _RAW_PUB),
        x25519_public=x.public_key().public_bytes(_RAW, _RAW_PUB),
    )


class FileKeyStore(KeyStore):
    """key/<uuid>/keystore.enc：登录密码经 Argon2id 派生密钥，AES-256-GCM 加密，AAD 为用户 UUID。"""

    def __init__(self, key_dir: Path) -> None:
        self._key_dir = key_dir
        self._lock = threading.Lock()
        self._user_uuid: str | None = None
        self._key: bytes | None = None
        self._kdf: KdfParams | None = None
        self._data: KeyStoreData | None = None

    def _path(self, user_uuid: str) -> Path:
        return self._key_dir / user_uuid / "keystore.enc"

    @override
    def exists(self, user_uuid: str) -> bool:
        return self._path(user_uuid).is_file()

    @override
    def create(self, user_uuid: str, password: str) -> IdentityKeys:
        if self.exists(user_uuid):
            raise AuthError("error.keystore_exists")
        ed = Ed25519PrivateKey.generate()
        x = X25519PrivateKey.generate()
        data = KeyStoreData(
            ed25519_private=ed.private_bytes(_RAW, _RAW_PRIV, _NO_ENC),
            x25519_private=x.private_bytes(_RAW, _RAW_PRIV, _NO_ENC),
        )
        kdf = KdfParams(salt=os.urandom(16))
        with self._lock:
            self._user_uuid, self._kdf, self._key, self._data = user_uuid, kdf, _derive(password, kdf), data
            self._write()
        return _identity(user_uuid, data)

    @override
    def unlock(self, user_uuid: str, password: str) -> IdentityKeys:
        path = self._path(user_uuid)
        if not path.is_file():
            raise AuthError("error.keystore_missing", path=path)
        stored = KeyStoreFile.model_validate_json(path.read_bytes())
        key = _derive(password, stored.kdf)
        try:
            plain = AESGCM(key).decrypt(stored.nonce, stored.ciphertext, user_uuid.encode())
        except InvalidTag:
            raise AuthError("error.wrong_password") from None
        data = KeyStoreData.model_validate_json(plain)
        with self._lock:
            self._user_uuid, self._kdf, self._key, self._data = user_uuid, stored.kdf, key, data
        return _identity(user_uuid, data)

    @override
    def change_password(self, old_password: str, new_password: str) -> None:
        if self._user_uuid is None:
            raise AuthError("error.not_logged_in")
        self.unlock(self._user_uuid, old_password)
        kdf = KdfParams(salt=os.urandom(16))
        key = _derive(new_password, kdf)
        with self._lock:
            self._kdf, self._key = kdf, key
            self._write()

    @override
    def get_group_key(self, group_uuid: str, version: int) -> bytes | None:
        data = self._require()
        return data.group_keys.get(group_uuid, {}).get(str(version))

    @override
    def put_group_key(self, group_uuid: str, version: int, key: bytes) -> None:
        if len(key) != 32:
            raise ValueError("group key must be 32 bytes")
        with self._lock:
            data = self._require()
            if data.group_keys.get(group_uuid, {}).get(str(version)) == key:
                return
            data.group_keys.setdefault(group_uuid, {})[str(version)] = key
            self._write()

    @override
    def get_psk(self, session_uuid: str) -> bytes | None:
        return self._require().psk.get(session_uuid)

    @override
    def reveal_psk(self, session_uuid: str, password: str) -> bytes | None:
        with self._lock:
            data = self._require()
            stored = KeyStoreFile.model_validate_json(self._path(self._user_uuid).read_bytes())
            key = _derive(password, stored.kdf)
            try:
                AESGCM(key).decrypt(stored.nonce, stored.ciphertext, self._user_uuid.encode())
            except InvalidTag:
                raise AuthError("error.wrong_password") from None
            return data.psk.get(session_uuid)

    @override
    def set_psk(self, session_uuid: str, psk: bytes | None) -> None:
        if psk is not None and len(psk) != 32:
            raise ValueError("psk must be 32 bytes")
        with self._lock:
            data = self._require()
            if psk is None:
                data.psk.pop(session_uuid, None)
                data.psk_confirmed.pop(session_uuid, None)
            else:
                data.psk[session_uuid] = psk
                data.psk_confirmed[session_uuid] = False
            self._write()

    @override
    def psk_confirmed(self, session_uuid: str) -> bool:
        return bool(self._require().psk_confirmed.get(session_uuid))

    @override
    def set_psk_confirmed(self, session_uuid: str, confirmed: bool) -> None:
        with self._lock:
            data = self._require()
            if data.psk_confirmed.get(session_uuid) == confirmed:
                return
            data.psk_confirmed[session_uuid] = confirmed
            self._write()

    @override
    def is_unlocked(self) -> bool:
        return self._data is not None

    @override
    def get_secret(self, key: str) -> str | None:
        return self._require().secrets.get(key)

    @override
    def set_secret(self, key: str, value: str | None) -> None:
        self.update_secrets({key: value})

    @override
    def update_secrets(self, updates: Mapping[str, str | None]) -> None:
        if not updates:
            return
        with self._lock:
            data = self._require()
            changed = False
            for key, value in updates.items():
                slot = key.strip()
                if not slot:
                    continue
                if value is None or value == "":
                    if slot in data.secrets:
                        del data.secrets[slot]
                        changed = True
                elif data.secrets.get(slot) != value:
                    data.secrets[slot] = value
                    changed = True
            if changed:
                self._write()

    @override
    def list_secret_keys(self) -> tuple[str, ...]:
        return tuple(sorted(self._require().secrets))

    @override
    def reveal_secret(self, key: str, password: str) -> str | None:
        with self._lock:
            data = self._require()
            assert self._user_uuid is not None
            stored = KeyStoreFile.model_validate_json(self._path(self._user_uuid).read_bytes())
            derived = _derive(password, stored.kdf)
            try:
                AESGCM(derived).decrypt(stored.nonce, stored.ciphertext, self._user_uuid.encode())
            except InvalidTag:
                raise AuthError("error.wrong_password") from None
            return data.secrets.get(key)

    def _require(self) -> KeyStoreData:
        if self._data is None:
            raise AuthError("error.not_logged_in")
        return self._data

    def _write(self) -> None:
        assert self._user_uuid and self._key and self._kdf and self._data
        nonce = os.urandom(12)
        ct = AESGCM(self._key).encrypt(nonce, self._data.model_dump_json().encode(), self._user_uuid.encode())
        content = KeyStoreFile(kdf=self._kdf, nonce=nonce, ciphertext=ct).model_dump_json(indent=2)
        path = self._path(self._user_uuid)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        if os.name == "posix":
            os.chmod(tmp, 0o600)
        os.replace(tmp, path)


def fingerprint_of(ed25519_public: bytes, x25519_public: bytes) -> str:
    digest = hashlib.sha256(ed25519_public + x25519_public).digest()[:16].hex().upper()
    return " ".join(digest[i:i + 4] for i in range(0, len(digest), 4))


def decode_psk(text: str) -> bytes | None:
    """将 64 位 hex 或 44 位标准 Base64 严格解码为 32 字节 PSK，无效返回 None。"""
    cleaned = text.strip()
    if len(cleaned) == 64:
        try:
            return bytes.fromhex(cleaned)
        except ValueError:
            return None
    if len(cleaned) == 44:
        try:
            raw = base64.b64decode(cleaned, validate=True)
        except (binascii.Error, ValueError):
            return None
        return raw if len(raw) == 32 else None
    return None


def psk_check_code(psk: bytes) -> str:
    """双方用来口头核对 PSK 是否一致的短码，不足以反推 PSK。"""
    digest = hashlib.sha256(b"tsc/psk-check/v1" + psk).digest()[:4].hex().upper()
    return f"{digest[:4]} {digest[4:]}"


def _hkdf(ikm: bytes, salt: bytes, info: bytes) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=salt, info=info).derive(ikm)


class AesGcmCryptoService(CryptoService):

    def __init__(self, identity: IdentityKeys) -> None:
        self._ed = Ed25519PrivateKey.from_private_bytes(identity.ed25519_private)
        self._x = X25519PrivateKey.from_private_bytes(identity.x25519_private)

    @override
    def fingerprint(self, ed25519_public: bytes, x25519_public: bytes) -> str:
        return fingerprint_of(ed25519_public, x25519_public)

    @override
    def direct_key(self, peer_x25519_public: bytes, session_uuid: str, psk: bytes | None) -> bytes:
        try:
            shared = self._x.exchange(X25519PublicKey.from_public_bytes(peer_x25519_public))
        except ValueError as e:
            raise CryptoError("error.crypto_invalid_peer_key") from e
        return _hkdf(shared + (psk or b""), uuid.UUID(session_uuid).bytes, b"tsc/direct/v1")

    @override
    def group_message_key(self, group_key: bytes, group_uuid: str, key_version: int, psk: bytes | None) -> bytes:
        return _hkdf(group_key + (psk or b""), uuid.UUID(group_uuid).bytes, f"tsc/group/v1/{key_version}".encode())

    @override
    def encrypt(self, header: EnvelopeHeader, payload: BaseModel, key: bytes) -> Envelope:
        aad = header.canonical()
        nonce = os.urandom(12)
        ciphertext = AESGCM(key).encrypt(nonce, payload.model_dump_json().encode(), aad)
        signature = self._ed.sign(aad + nonce + ciphertext)
        return Envelope(**header.model_dump(), nonce=nonce, ciphertext=ciphertext, signature=signature)

    @override
    def decrypt[T: BaseModel](self, envelope: Envelope, key: bytes, sender_ed25519_public: bytes, payload_type: type[T]) -> T:
        aad = envelope.header().canonical()
        try:
            Ed25519PublicKey.from_public_bytes(sender_ed25519_public).verify(
                envelope.signature, aad + envelope.nonce + envelope.ciphertext)
            plain = AESGCM(key).decrypt(envelope.nonce, envelope.ciphertext, aad)
            return payload_type.model_validate_json(plain)
        except (InvalidSignature, InvalidTag, ValueError, ValidationError) as e:
            raise CryptoError("error.crypto_failed") from e

    @override
    def sign(self, data: bytes) -> bytes:
        return self._ed.sign(data)

    @override
    def verify(self, ed25519_public: bytes, data: bytes, signature: bytes) -> bool:
        try:
            Ed25519PublicKey.from_public_bytes(ed25519_public).verify(signature, data)
            return True
        except (InvalidSignature, ValueError):
            return False

