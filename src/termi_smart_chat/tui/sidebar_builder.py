"""侧栏列表聚合排序与消息提醒判定纯函数模块。"""

from datetime import datetime, timezone

from termi_smart_chat.i18n import t
from termi_smart_chat.model.message import Message, MessageType
from termi_smart_chat.model.sessions import NotifyMode, Session, SessionActivity, SessionStatus, SessionType
from termi_smart_chat.model.user_meta import PresenceState, User
from termi_smart_chat.tui.widgets.session_list import EntryData

_MIN_DT = datetime.min.replace(tzinfo=timezone.utc)


def should_notify_message(session: Session | None, message: Message, my_user_id: int,
                          my_user_uuid: str) -> tuple[bool, bool]:
    """返回 (是否应触发提醒, 是否属于群聊 @我)。"""
    if session is None or message.sender_user_id == my_user_id or message.type == MessageType.SYSTEM:
        return False, False
    is_mention = session.type == SessionType.GROUP and my_user_uuid in message.mentions
    mode = session.notify_mode
    if mode == NotifyMode.MUTE:
        return False, is_mention
    if mode == NotifyMode.MENTIONS:
        return is_mention, is_mention
    return True, is_mention


def sort_recent_entries(entries: list[EntryData]) -> list[EntryData]:
    """按置顶优先、最近活跃时间降序、名称升序排列紧凑消息列表。"""
    return sorted(
        entries,
        key=lambda d: (0 if d.pinned else 1, -(d.last_activity or _MIN_DT).timestamp(), d.name.casefold()),
    )


def build_contact_entry(user: User, session: Session | None, state: PresenceState,
                        activity: SessionActivity | None) -> EntryData:
    readonly = session is not None and session.status != SessionStatus.ACTIVE
    effective_presence = None if readonly else state
    extra = (f"({t('chat.readonly')})" if readonly
             else ("" if state == PresenceState.ONLINE else f"({t(f'presence.{state}')})"))
    unread = activity.unread_count if activity else 0
    last_at = (activity.last_message_at if activity and activity.last_message_at else
               (session.created_at if session else user.created_at))
    return EntryData(
        kind="contact",
        ref=str(user.id),
        name=user.display_name,
        presence=effective_presence,
        unread=unread,
        extra=extra,
        original_name=user.name,
        pinned=bool(session.pinned) if session else False,
        notify_mode=session.notify_mode if session else NotifyMode.ALL,
        last_activity=last_at,
        session_id=session.id if session else None,
    )


def build_group_entry(session: Session, activity: SessionActivity | None) -> EntryData:
    extra = "" if session.status == SessionStatus.ACTIVE else f"({t('chat.readonly')})"
    unread = activity.unread_count if activity else 0
    has_mention = bool(activity and activity.unread_mentions > 0)
    last_at = (activity.last_message_at if activity and activity.last_message_at else session.created_at)
    return EntryData(
        kind="group",
        ref=str(session.id),
        name=session.display_name,
        presence=None,
        unread=unread,
        extra=extra,
        original_name=session.name or "",
        pinned=session.pinned,
        has_mention=has_mention,
        notify_mode=session.notify_mode,
        last_activity=last_at,
        session_id=session.id,
    )


def build_bot_entry(bot_name: str, sessions: list[Session],
                    activities: dict[int, SessionActivity]) -> EntryData:
    unread = 0
    pinned = False
    notify_mode = NotifyMode.ALL
    last_at: datetime | None = None
    latest_session: Session | None = None
    for s in sessions:
        act = activities.get(s.id)
        if act:
            unread += act.unread_count
        if s.pinned:
            pinned = True
        ts = act.last_message_at if (act and act.last_message_at) else s.created_at
        if last_at is None or ts > last_at:
            last_at = ts
            latest_session = s
    if latest_session is not None:
        notify_mode = latest_session.notify_mode
    return EntryData(
        kind="bot",
        ref=bot_name,
        name=bot_name,
        unread=unread,
        pinned=pinned,
        notify_mode=notify_mode,
        last_activity=last_at,
        session_id=latest_session.id if latest_session else None,
    )
