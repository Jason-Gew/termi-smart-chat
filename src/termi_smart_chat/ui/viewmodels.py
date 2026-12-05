"""框架无关的 ViewModel 与声明式 UI 副作用定义，供 TUI 与未来 PySide6 GUI 共用。"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal

from termi_smart_chat.ai.base import ContextStats
from termi_smart_chat.model.broker import BrokerStatus
from termi_smart_chat.model.file_transfer import FileTransfer
from termi_smart_chat.model.message import Message
from termi_smart_chat.model.sessions import NotifyMode
from termi_smart_chat.model.user_meta import Presence, PresenceState


@dataclass
class SidebarEntry:
    kind: str                    # contact / group / bot
    ref: str                     # user_id / session_id / bot name
    name: str
    presence: PresenceState | None = None
    unread: int = 0
    extra: str = ""
    original_name: str = ""
    pinned: bool = False
    has_mention: bool = False
    notify_mode: NotifyMode = NotifyMode.ALL
    last_activity: datetime | None = None
    session_id: int | None = None

    @property
    def key(self) -> str:
        return f"{self.kind}:{self.ref}"


@dataclass(frozen=True)
class SidebarState:
    contacts: list[SidebarEntry]
    groups: list[SidebarEntry]
    bots: list[SidebarEntry]
    recent: list[SidebarEntry]
    total_unread: int


@dataclass(frozen=True)
class MentionCandidate:
    uuid: str
    handle: str
    label: str
    search: str = ""


@dataclass
class MessageInfo:
    sender_name: str
    is_self: bool
    is_bot: bool
    transfer: FileTransfer | None = None
    reply_sender: str | None = None
    reply_preview: str | None = None
    reply_deleted: bool = False


@dataclass
class MemberRow:
    user_id: int
    name: str
    role: str
    presence: PresenceState | None
    detail: str = ""
    removable: bool = False
    editable_bot: bool = False


@dataclass(frozen=True)
class HeaderSecurityState:
    text: str
    state: str                   # none / unverified / verified / group / ai


@dataclass(frozen=True)
class PskDisplayState:
    state: str                   # none / unset / wait / confirmed
    check_code: str | None = None


@dataclass(frozen=True)
class AIHistoryOption:
    session_id: int
    created_at: datetime
    title: str
    raw_name: str


@dataclass(frozen=True)
class DirectSessionView:
    title: str
    subtitle: str
    readonly: bool
    placeholder: str
    is_active: bool
    file_visible: bool
    file_enabled: bool
    header_security: HeaderSecurityState
    psk: PskDisplayState
    peer_display_name: str
    peer_original_name: str
    broker: str | None
    presence: Presence
    fingerprint: str | None
    psk_code: str | None
    psk_confirmed: bool
    topics: list[tuple[str, str]]
    transfers: list[FileTransfer]
    pinned: bool
    notify_mode: NotifyMode


@dataclass(frozen=True)
class GroupSessionView:
    title: str
    subtitle: str
    announcement: str | None
    readonly: bool
    placeholder: str
    is_active: bool
    is_owner: bool
    is_local_ai_group: bool
    header_security: HeaderSecurityState
    psk: PskDisplayState
    mention_candidates: list[MentionCandidate]
    description: str | None
    owner_name: str
    broker: str | None
    key_version: int
    psk_code: str | None
    psk_confirmed: bool
    topics: list[tuple[str, str]]
    members: list[MemberRow]
    my_fingerprint: str | None
    can_add_bot: bool
    original_name: str
    pinned: bool
    notify_mode: NotifyMode


@dataclass(frozen=True)
class AISessionView:
    bot_name: str
    subtitle: str
    readonly: bool
    header_security: HeaderSecurityState
    has_config: bool
    model: str = ""
    host: str = ""
    context_messages: int = 0
    generating: bool = False
    can_change_reasoning: bool = False
    reasoning_label: str = ""
    context_stats: ContextStats | None = None
    pinned: bool = False
    notify_mode: NotifyMode = NotifyMode.ALL


@dataclass(frozen=True)
class NoticeEffect:
    text: str
    severity: Literal["information", "warning", "error"] = "information"


@dataclass
class UiEffects:
    """事件路由后的声明式 UI 刷新指令，Textual 与 PySide6 分别做轻量适配即可。"""

    refresh_lists: bool = False
    refresh_current: bool = False
    reload_messages: bool = False
    upsert_message: Message | None = None
    remove_message_id: int | None = None
    update_transfer: FileTransfer | None = None
    update_transfer_speed_bps: float | None = None
    broker_statuses: dict[str, BrokerStatus] | None = None
    pending_count: int | None = None
    alert_new_request: bool = False
    ai_phase_changed: bool = False
    notices: list[NoticeEffect] = field(default_factory=list)
    schedule_notice_session_id: int | None = None
