from typing import Literal

from pydantic import BaseModel

from termi_smart_chat.model.broker import BrokerStatus
from termi_smart_chat.model.file_transfer import FileTransfer
from termi_smart_chat.model.journal import PendingRequest
from termi_smart_chat.model.message import Message
from termi_smart_chat.model.user_meta import Presence


class UiEvent(BaseModel):
    pass


class BrokerStatusChanged(UiEvent):
    statuses: dict[str, BrokerStatus]


class MessageChanged(UiEvent):
    message: Message
    is_new: bool


class MessageDeleted(UiEvent):
    session_id: int
    message_id: int


class SessionChanged(UiEvent):
    session_id: int
    reset_messages: bool = False


class AIProgressChanged(UiEvent):
    session_id: int
    phase: Literal["thinking", "searching", "compacting", "answering", "idle"]
    bot_name: str | None = None


class ContactsChanged(UiEvent):
    pass


class PresenceChanged(UiEvent):
    user_id: int
    presence: Presence


class TransferChanged(UiEvent):
    transfer: FileTransfer
    speed_bps: float | None = None


class PendingRequestsChanged(UiEvent):
    requests: list[PendingRequest]


class Notice(UiEvent):
    level: Literal["information", "warning", "error"] = "information"
    key: str
    params: dict[str, str] = {}
