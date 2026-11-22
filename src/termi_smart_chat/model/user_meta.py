from enum import StrEnum

from pydantic import BaseModel, ConfigDict

from termi_smart_chat.model.common import B64Bytes, UtcDatetime


class UserType(StrEnum):
    LOCAL = "local"
    CONTACT = "contact"
    PEER = "peer"
    BOT = "bot"


class PresenceState(StrEnum):
    ONLINE = "online"
    INACTIVE = "inactive"
    OFFLINE = "offline"


class InviteType(StrEnum):
    CONTACT = "contact"
    GROUP = "group"


class User(BaseModel):
    id: int
    uuid: str
    type: UserType
    name: str
    remark: str | None = None
    broker: str | None = None
    inbox_topic: str | None = None
    x25519_public: bytes | None = None
    ed25519_public: bytes | None = None
    fingerprint: str | None = None
    verified: bool = False
    host_user_id: int | None = None
    last_seen_at: UtcDatetime | None = None
    language: str | None = None
    theme: str | None = None
    password_hint: str | None = None
    created_at: UtcDatetime
    updated_at: UtcDatetime

    @property
    def display_name(self) -> str:
        return self.remark or self.name


class Presence(BaseModel):
    user_id: int
    state: PresenceState
    last_seen_at: UtcDatetime | None = None
    exited: bool = False                     # 最后收到的是退出或断线通知


class IdentityKeys(BaseModel):
    """本机已解锁的身份密钥，只存在于内存。"""
    model_config = ConfigDict(frozen=True)

    user_uuid: str
    ed25519_private: bytes
    x25519_private: bytes
    ed25519_public: bytes
    x25519_public: bytes


class SenderKeys(BaseModel):
    model_config = ConfigDict(extra="forbid")

    x25519_public: B64Bytes
    ed25519_public: B64Bytes


class Invite(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: int = 1
    type: InviteType
    uuid: str                         # 签发者 UUID
    name: str
    broker_host: str
    broker_port: int
    inbox_topic: str
    x25519_public: B64Bytes
    ed25519_public: B64Bytes
    group_uuid: str | None = None
    group_name: str | None = None
    expires_at: UtcDatetime | None = None
    signature: B64Bytes = b""         # 签发者自签名，仅用于完整性校验
