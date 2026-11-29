from enum import StrEnum

from pydantic import BaseModel, ConfigDict

from termi_smart_chat.model.common import UtcDatetime
from termi_smart_chat.model.message import IncomingMessage
from termi_smart_chat.model.sessions import BotPermission


class JournalStateType(StrEnum):
    RECEIVED = "received"
    WAITING_KEY = "waiting_key"
    PENDING_APPROVAL = "pending_approval"
    DECISION = "decision"
    COMPLETED = "completed"
    REJECTED = "rejected"
    EXPIRED = "expired"


TERMINAL_STATES = frozenset({JournalStateType.COMPLETED, JournalStateType.REJECTED, JournalStateType.EXPIRED})


class PendingType(StrEnum):
    CONTACT = "contact"
    GROUP_JOIN = "group_join"
    BOT_JOIN = "bot_join"


class JournalState(BaseModel):
    """WAL 状态记录；不包含任何解密密钥或明文正文。"""
    model_config = ConfigDict(extra="forbid")

    type: JournalStateType
    reason: str | None = None
    group_uuid: str | None = None
    key_version: int | None = None
    request_uuid: str | None = None
    request_type: PendingType | None = None
    approved: bool | None = None
    bot_permission: BotPermission | None = None
    bot_alias: str | None = None
    op_uuid: str | None = None
    expires_at: UtcDatetime | None = None


class JournalEntry(BaseModel):
    journal_id: str
    user_uuid: str
    incoming: IncomingMessage
    state: JournalState
    states: list[JournalState]
    first_received_at: UtcDatetime


class PendingRequest(BaseModel):
    """待审批请求的展示视图；原始信封保存在 WAL。"""
    request_uuid: str
    type: PendingType
    journal_id: str
    from_uuid: str
    from_name: str
    fingerprint: str | None = None
    session_id: int | None = None
    group_name: str | None = None
    bot_uuid: str | None = None
    bot_name: str | None = None
    bot_alias: str | None = None
    received_at: UtcDatetime
    expires_at: UtcDatetime
