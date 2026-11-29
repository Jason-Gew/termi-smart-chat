from typing import override

from loguru import logger

from termi_smart_chat.model.exception import AuthError
from termi_smart_chat.model.user_meta import IdentityKeys, User, UserType
from termi_smart_chat.repository.base import UserRepository
from termi_smart_chat.service.base import AuthService, KeyStore
from termi_smart_chat.service.encryption import fingerprint_of
from termi_smart_chat.util.id_generator import Snowflake, new_uuid4
from termi_smart_chat.util.time import utc_now

MIN_PASSWORD_LENGTH = 6
MAX_PASSWORD_HINT = 64


def check_password(password: str) -> None:
    if len(password) < MIN_PASSWORD_LENGTH:
        raise AuthError("error.password_too_short", min=MIN_PASSWORD_LENGTH)


def normalize_password_hint(password: str, hint: str | None) -> str | None:
    text = (hint or "").strip()
    if not text:
        return None
    if len(text) > MAX_PASSWORD_HINT or any(not char.isprintable() for char in text):
        raise AuthError("error.password_hint_invalid", max=MAX_PASSWORD_HINT)
    if password.casefold() in text.casefold():
        raise AuthError("error.password_hint_leaks")
    return text


class LocalAuthService(AuthService):

    def __init__(self, users: UserRepository, keystore: KeyStore, ids: Snowflake) -> None:
        self._users = users
        self._keystore = keystore
        self._ids = ids
        self._identity: IdentityKeys | None = None

    @override
    def is_registered(self) -> bool:
        return self._users.get_local() is not None

    @override
    def register(self, name: str, password: str, password_hint: str | None = None) -> User:
        name = name.strip()
        if not name:
            raise AuthError("error.name_required")
        check_password(password)
        hint = normalize_password_hint(password, password_hint)
        if self.is_registered():
            raise AuthError("error.already_registered")
        user_uuid = new_uuid4()
        identity = self._keystore.create(user_uuid, password)
        now = utc_now()
        user = User(
            id=self._ids.next_id(), uuid=user_uuid, type=UserType.LOCAL, name=name,
            x25519_public=identity.x25519_public, ed25519_public=identity.ed25519_public,
            fingerprint=fingerprint_of(identity.ed25519_public, identity.x25519_public),
            verified=True, password_hint=hint, created_at=now, updated_at=now,
        )
        self._users.save(user)
        self._identity = identity
        logger.info("local user registered")
        return user

    @override
    def login(self, password: str) -> User:
        user = self._users.get_local()
        if user is None:
            raise AuthError("error.not_registered")
        identity = self._keystore.unlock(user.uuid, password)
        if identity.ed25519_public != user.ed25519_public or identity.x25519_public != user.x25519_public:
            raise AuthError("error.keystore_mismatch")
        self._identity = identity
        logger.info("local user logged in")
        return user

    @override
    def identity(self) -> IdentityKeys:
        if self._identity is None:
            raise AuthError("error.not_logged_in")
        return self._identity

    @override
    def change_password(self, old_password: str, new_password: str) -> None:
        check_password(new_password)
        self._keystore.change_password(old_password, new_password)
        logger.info("password changed")
