"""侧栏列表聚合排序与消息提醒判定兼容重导出（主实现已迁至 ui.sidebar）。"""

from termi_smart_chat.ui.sidebar import (
    build_bot_entry,
    build_contact_entry,
    build_group_entry,
    build_sidebar_state,
    should_notify_message,
    sort_recent_entries,
)

__all__ = [
    "build_bot_entry",
    "build_contact_entry",
    "build_group_entry",
    "build_sidebar_state",
    "should_notify_message",
    "sort_recent_entries",
]
