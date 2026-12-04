"""UI 框架无关层：ViewModel、格式化、命令解析、侧栏聚合、会话与配置控制器。

禁止本包内任何模块导入 textual、rich、PySide6 或 PyQt，确保 TUI 与未来 PySide6 GUI 完整复用。
"""

from termi_smart_chat.ui.commands import CompactCommand, parse_ai_command
from termi_smart_chat.ui.config_controller import ConfigEditorController, build_bot_payload, build_broker_payload
from termi_smart_chat.ui.controller import WorkspaceController
from termi_smart_chat.ui.lifecycle import AppSessionLifecycle
from termi_smart_chat.ui.viewmodels import (
    AIHistoryOption,
    AISessionView,
    DirectSessionView,
    GroupSessionView,
    HeaderSecurityState,
    MemberRow,
    MentionCandidate,
    MessageInfo,
    NoticeEffect,
    PskDisplayState,
    SidebarEntry,
    SidebarState,
    UiEffects,
)

__all__ = [
    "AIHistoryOption",
    "AISessionView",
    "AppSessionLifecycle",
    "CompactCommand",
    "ConfigEditorController",
    "DirectSessionView",
    "GroupSessionView",
    "HeaderSecurityState",
    "MemberRow",
    "MentionCandidate",
    "MessageInfo",
    "NoticeEffect",
    "PskDisplayState",
    "SidebarEntry",
    "SidebarState",
    "UiEffects",
    "WorkspaceController",
    "build_bot_payload",
    "build_broker_payload",
    "parse_ai_command",
]
