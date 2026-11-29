from enum import StrEnum

from pydantic import BaseModel, ConfigDict

from termi_smart_chat.model.common import B64Bytes, UtcDatetime


class SessionType(StrEnum):
    DIRECT = "direct"
    GROUP = "group"
    AI = "ai"


class SessionStatus(StrEnum):
    ACTIVE = "active"
    LEFT = "left"
    DISSOLVED = "dissolved"


class MemberRole(StrEnum):
    OWNER = "owner"
    MEMBER = "member"
    BOT = "bot"


class MemberStatus(StrEnum):
    ACTIVE = "active"
    PENDING = "pending"


class NotifyMode(StrEnum):
    ALL = "all"
    MENTIONS = "mentions"
    MUTE = "mute"


MAX_GROUP_MEMBERS = 30


class SessionActivity(BaseModel):
    session_id: int
    unread_count: int = 0
    unread_mentions: int = 0
    last_message_at: UtcDatetime | None = None


class BotPermission(BaseModel):
    model_config = ConfigDict(extra="forbid")

    read_history: bool = False
    allowed_members: list[str] = []         # 允许 @ 该 Bot 的成员 UUID


class Session(BaseModel):
    id: int
    uuid: str
    type: SessionType
    status: SessionStatus
    name: str | None = None
    remark: str | None = None               # Local alias; never included in shared group state.
    description: str | None = None
    broker: str | None = None
    topic: str | None = None
    owner_user_id: int
    peer_user_id: int | None = None
    key_version: int = 0
    state_version: int = 0
    psk_enabled: bool = False
    announcement: str | None = None
    announcement_at: UtcDatetime | None = None
    last_read_message_id: int | None = None
    pinned: bool = False
    notify_mode: NotifyMode = NotifyMode.ALL
    created_at: UtcDatetime
    updated_at: UtcDatetime

    @property
    def is_local_ai_group(self) -> bool:
        return self.type == SessionType.GROUP and self.broker is None

    @property
    def display_name(self) -> str:
        return self.remark or self.name or "?"

    @property
    def msg_topic(self) -> str:
        return f"{self.topic}/msg"

    @property
    def announcement_topic(self) -> str:
        return f"{self.topic}/announcement"


class SessionMember(BaseModel):
    id: int
    session_id: int
    user_id: int
    role: MemberRole
    status: MemberStatus = MemberStatus.ACTIVE
    alias: str | None = None
    bot_permission: BotPermission | None = None
    created_at: UtcDatetime
    updated_at: UtcDatetime


class GroupMemberInfo(BaseModel):
    model_config = ConfigDict(extra="forbid")

    uuid: str
    name: str
    role: MemberRole
    status: MemberStatus = MemberStatus.ACTIVE
    inbox_topic: str | None = None
    x25519_public: B64Bytes | None = None
    ed25519_public: B64Bytes | None = None
    host_uuid: str | None = None                  # 仅 Bot
    bot_permission: BotPermission | None = None   # 仅 Bot


class GroupState(BaseModel):
    model_config = ConfigDict(extra="forbid")

    group_uuid: str
    name: str
    description: str | None = None
    topic: str
    owner_uuid: str
    state_version: int
    key_version: int
    dissolved: bool = False
    members: list[GroupMemberInfo]
