"""框架无关的主工作台控制器：状态机、ViewModel 组装、事件转 UiEffects 与核心业务编排。"""

from __future__ import annotations

from pathlib import Path
from urllib.parse import urlparse

from termi_smart_chat import i18n
from termi_smart_chat.ai.base import BotService, CompactionResult
from termi_smart_chat.ai.reasoning import reasoning_options
from termi_smart_chat.i18n import t
from termi_smart_chat.model import constant
from termi_smart_chat.model.events import (
    AIProgressChanged, BrokerStatusChanged, ContactsChanged, MessageChanged, MessageDeleted, Notice,
    PendingRequestsChanged, PresenceChanged, SessionChanged, TransferChanged, UiEvent,
)
from termi_smart_chat.model.exception import DomainError
from termi_smart_chat.model.file_transfer import TransferDirection
from termi_smart_chat.model.journal import PendingRequest, PendingType
from termi_smart_chat.model.message import Message, MessageStatus, MessageType
from termi_smart_chat.model.sessions import BotPermission, MemberRole, NotifyMode, Session, SessionStatus, SessionType
from termi_smart_chat.model.user_meta import Invite, PresenceState, User, UserType
from termi_smart_chat.service.container import Services
from termi_smart_chat.service.encryption import psk_check_code
from termi_smart_chat.ui.sidebar import build_sidebar_state, should_notify_message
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
from termi_smart_chat.util.mentions import effective_bot_alias, extract_mentions, handle_includes_host, member_handle
from termi_smart_chat.util.time import utc_now
from termi_smart_chat.util.topics import inbox_topic


_AI_PHASE_PRIORITY: dict[str, int] = {
    "searching": 4,
    "compacting": 3,
    "thinking": 2,
    "answering": 1,
}


class WorkspaceController:
    """TUI MainScreen 与未来 PySide6 MainWindow 共享的状态与交互控制器。"""

    def __init__(self, services: Services, bots: BotService | None) -> None:
        self.s = services
        self.bots = bots
        self.current: Session | None = None
        self.limit: int = constant.MESSAGE_PAGE_SIZE
        self.ai_phases: dict[int, str] = {}
        self._ai_bot_phases: dict[int, dict[str, str]] = {}
        self.offline_ack: set[int] = set()
        self.pending_count: int = len(services.chat.list_pending())
        self.notice_counts: dict[int, int] = {}
        self.notice_mentions: set[int] = set()

    # ---------------------------- pure helpers ---------------------------- #

    def presence_of(self, user: User) -> PresenceState:
        user_id = user.host_user_id if (user.type == UserType.BOT and user.host_user_id) else user.id
        if user_id == self.s.me.id:
            return PresenceState.ONLINE
        return self.s.presence.get(user_id).state

    def broker_readonly(self, broker: str | None) -> bool:
        if broker is None:
            return False
        cfg = self.s.ctx.config.broker(broker)
        return cfg is None or not cfg.enabled

    def compose_lock(self, session: Session) -> tuple[bool, str]:
        """返回 (只读, 输入框提示)。私聊和加密群聊在密钥未设置或已停用时不能发送；本地纯 AI 群免 PSK。"""
        if session.is_local_ai_group:
            return session.status != SessionStatus.ACTIVE, t("chat.placeholder")
        if session.type == SessionType.DIRECT and session.status != SessionStatus.ACTIVE:
            return True, t("chat.contact_deleted_readonly")
        inactive = session.status != SessionStatus.ACTIVE or self.broker_readonly(session.broker)
        need_key = session.type != SessionType.AI and not session.psk_enabled
        if need_key and not inactive:
            return True, t("chat.need_key")
        return inactive or need_key, t("chat.placeholder")

    def session_key(self, session: Session) -> str:
        if session.type == SessionType.DIRECT:
            return f"contact:{session.peer_user_id}"
        if session.type == SessionType.GROUP:
            return f"group:{session.id}"
        bot = self.s.ctx.users.get(session.peer_user_id or 0)
        return f"bot:{bot.name if bot else ''}"

    def psk_code(self, session: Session) -> str | None:
        psk = self.s.ctx.keystore.get_psk(session.uuid) if session.psk_enabled else None
        return psk_check_code(psk) if psk else None

    def psk_confirmed(self, session: Session) -> bool:
        return bool(session.psk_enabled and self.s.ctx.keystore.psk_confirmed(session.uuid))

    def psk_display_state(self, session: Session) -> tuple[PskDisplayState, str | None, bool]:
        code = self.psk_code(session)
        confirmed = self.psk_confirmed(session)
        active = session.status == SessionStatus.ACTIVE and not self.broker_readonly(session.broker)
        if session.type == SessionType.AI or session.is_local_ai_group:
            return PskDisplayState("none"), None, False
        if not active:
            return PskDisplayState("none"), code, confirmed
        if not session.psk_enabled or not code:
            return PskDisplayState("unset"), code, confirmed
        if not confirmed:
            return PskDisplayState("wait", code), code, confirmed
        return PskDisplayState("confirmed", code), code, confirmed

    def group_bot_display(self, session: Session, bot: User) -> str:
        members = self.s.groups.members(session.id)
        users_by_id = {u.id: u for u, _ in members}
        member = next((m for u, m in members if u.id == bot.id), None)
        handle = effective_bot_alias(bot, member, members, users_by_id) if member is not None else bot.name
        host = self.s.ctx.users.get(bot.host_user_id or 0)
        host_name = host.name if host else "?"
        if handle_includes_host(handle, host_name):
            return handle
        return t("chat.bot_via", bot=handle, host=host_name)

    def sender_label_for(self, sender_user_id: int, *, session: Session | None = None) -> str:
        active_session = session if session is not None else self.current
        sender = self.s.ctx.users.get(sender_user_id)
        if sender is None:
            return "?"
        if sender.type == UserType.BOT and active_session is not None and active_session.type == SessionType.GROUP:
            return self.group_bot_display(active_session, sender)
        if sender.id == self.s.me.id:
            return f"{sender.name} ({t('app.you')})"
        return sender.display_name

    def describe_message(self, message: Message, *, session: Session | None = None) -> MessageInfo:
        active_session = session if session is not None else self.current
        users = self.s.ctx.users
        sender = users.get(message.sender_user_id)
        transfer = (
            self.s.ctx.transfers.get_by_message(message.id)
            if message.type in (MessageType.FILE, MessageType.IMAGE) else None
        )
        reply_sender: str | None = None
        reply_preview: str | None = None
        reply_deleted = False
        if message.reply_to_uuid:
            parent = self.s.ctx.messages.get_by_uuid(message.reply_to_uuid)
            if parent is None:
                reply_deleted = True
            else:
                reply_sender = self.sender_label_for(parent.sender_user_id, session=active_session)
                reply_preview = parent.content
        if sender is None:
            return MessageInfo("?", False, False, transfer, reply_sender, reply_preview, reply_deleted)
        is_bot = sender.type == UserType.BOT
        name = sender.display_name
        if is_bot and active_session is not None and active_session.type == SessionType.GROUP:
            name = self.group_bot_display(active_session, sender)
        if sender.id == self.s.me.id:
            name = f"{sender.name} ({t('app.you')})"
        return MessageInfo(name, sender.id == self.s.me.id, is_bot, transfer,
                           reply_sender, reply_preview, reply_deleted)

    def _resolve_ai_progress(self, session_id: int) -> tuple[str, list[str]]:
        active = self._ai_bot_phases.get(session_id)
        if not active:
            return "idle", []
        phase = max(active.values(), key=lambda p: _AI_PHASE_PRIORITY.get(p, 0))
        names = [name for name, bot_phase in active.items() if name and bot_phase == phase]
        return phase, names

    def ai_phase(self, session: Session | None = None) -> str:
        target = session if session is not None else self.current
        if target is None or target.type not in (SessionType.AI, SessionType.GROUP):
            return "idle"
        return self.ai_phases.get(target.id, "idle")

    def ai_progress_detail(self, session: Session | None = None) -> tuple[str, str | None]:
        target = session if session is not None else self.current
        if target is None or target.type not in (SessionType.AI, SessionType.GROUP):
            return "idle", None
        if target.type == SessionType.AI:
            return self.ai_phase(target), None
        phase, names = self._resolve_ai_progress(target.id)
        if phase == "idle":
            phase = self.ai_phases.get(target.id, "idle")
        label = ", ".join(names) if names else None
        return phase, label

    # ---------------------------- ViewModels ---------------------------- #

    def build_sidebar_state(self) -> SidebarState:
        return build_sidebar_state(self.s, self.bots, self.presence_of)

    def resolve_entry_session(self, entry: SidebarEntry) -> Session | None:
        if entry.kind == "contact":
            if entry.session_id is not None:
                existing = self.s.ctx.sessions.get(entry.session_id)
                if existing is not None:
                    return existing
            user = self.s.ctx.users.get(int(entry.ref))
            return self.s.chat.get_or_create_direct(user) if user is not None else None
        if entry.kind == "group":
            return self.s.ctx.sessions.get(int(entry.ref))
        return self.bots.open_private(entry.ref) if self.bots is not None else None

    def select_session(self, session: Session | None) -> None:
        self.current = session
        self.limit = constant.MESSAGE_PAGE_SIZE

    def load_messages(self, session_id: int) -> tuple[list[Message], bool]:
        messages = self.s.chat.list_messages(session_id, limit=self.limit + 1)
        more = len(messages) > self.limit
        return messages[-self.limit:], more

    def load_more_messages(self, session_id: int) -> tuple[list[Message], bool]:
        self.limit += constant.MESSAGE_PAGE_SIZE
        return self.load_messages(session_id)

    def load_messages_until(self, session_id: int, target_message_id: int) -> tuple[list[Message], bool]:
        messages = self.s.chat.list_messages_until(session_id, target_message_id, self.limit)
        self.limit = max(self.limit, len(messages))
        more = len(self.s.chat.list_messages(session_id, limit=self.limit + 1)) > self.limit
        return messages, more

    def build_session_view(
        self,
        session: Session,
    ) -> DirectSessionView | GroupSessionView | AISessionView | None:
        if session.type == SessionType.DIRECT:
            return self._build_direct_view(session)
        if session.type == SessionType.GROUP:
            return self._build_group_view(session)
        return self._build_ai_view(session)

    def _build_direct_view(self, session: Session) -> DirectSessionView | None:
        peer = self.s.ctx.users.get(session.peer_user_id or 0)
        if peer is None:
            return None
        is_active = session.status == SessionStatus.ACTIVE
        presence = self.s.presence.get(peer.id)
        subtitle = t(f"presence.{presence.state}") if is_active else t("chat.readonly")
        readonly, placeholder = self.compose_lock(session)
        psk_state, code, confirmed = self.psk_display_state(session)
        if not is_active:
            header = HeaderSecurityState(t("chat.readonly"), "none")
        elif not code:
            header = HeaderSecurityState(t("header.e2ee_psk_unset"), "unverified")
        elif not confirmed:
            header = HeaderSecurityState(t("header.e2ee_psk_wait", code=code), "unverified")
        else:
            header = HeaderSecurityState(t("header.e2ee_psk_ok", code=code), "verified")
        topics = [(t("info.topic_send"), peer.inbox_topic or "-")]
        cfg = self.s.ctx.config.broker(session.broker)
        if cfg is not None:
            topics.append((t("info.topic_recv"), inbox_topic(cfg.topic_prefix, self.s.me.uuid)))
        return DirectSessionView(
            title=peer.display_name,
            subtitle=subtitle,
            readonly=readonly,
            placeholder=placeholder,
            is_active=is_active,
            file_visible=is_active,
            file_enabled=is_active and not readonly,
            header_security=header,
            psk=psk_state,
            peer_display_name=peer.display_name,
            peer_original_name=peer.name,
            broker=peer.broker,
            presence=presence,
            fingerprint=peer.fingerprint,
            psk_code=code,
            psk_confirmed=confirmed,
            topics=topics,
            transfers=self.s.ctx.transfers.list_by_session(session.id),
            pinned=session.pinned,
            notify_mode=session.notify_mode,
        )

    def _build_group_view(self, session: Session) -> GroupSessionView:
        users = self.s.ctx.users
        members = self.s.groups.members(session.id)
        humans = [(u, m) for u, m in members if m.role != MemberRole.BOT]
        readonly, placeholder = self.compose_lock(session)
        subtitle = t("chat.group_counts", humans=len(humans), bots=len(members) - len(humans))
        users_by_id = {u.id: u for u, _ in members}
        candidates: list[MentionCandidate] = []
        for u, m in members:
            if u.id == self.s.me.id:
                continue
            handle = member_handle(u, m, members, users_by_id)
            if m.role == MemberRole.BOT:
                host = users.get(u.host_user_id or 0)
                host_name = host.name if host else "?"
                label = handle if handle_includes_host(handle, host_name) else f"{handle} ({host_name})"
                search = f"{handle} {u.name} {host_name}".casefold()
            else:
                label = u.display_name
                search = f"{u.name} {u.display_name}".casefold()
            candidates.append(MentionCandidate(uuid=u.uuid, handle=handle, label=label, search=search))
        psk_state, code, confirmed = self.psk_display_state(session)
        if session.is_local_ai_group:
            header = HeaderSecurityState(t("header.local_ai_group"), "ai")
        elif not code:
            header = HeaderSecurityState(t("header.e2ee_psk_unset"), "unverified")
        elif not confirmed:
            header = HeaderSecurityState(t("header.e2ee_psk_wait", code=code), "unverified")
        else:
            header = HeaderSecurityState(
                t("header.e2ee_group_ok", version=session.key_version, code=code), "group"
            )
        owner = users.get(session.owner_user_id)
        rows: list[MemberRow] = []
        for user, member in members:
            detail = ""
            if member.role == MemberRole.BOT:
                host = users.get(user.host_user_id or 0)
                perm = member.bot_permission or BotPermission()
                handle = effective_bot_alias(user, member, members, users_by_id)
                parts = []
                if handle != user.name:
                    parts.append(t("info.bot_original", name=user.name))
                parts.append(t("info.via", host=host.name if host else "?"))
                if perm.read_history:
                    parts.append(t("info.history_on"))
                detail = f" {constant.SYMBOL_MIDDLE_DOT} ".join(parts)
                name = handle
            else:
                name = f"{user.name} ({t('app.you')})" if user.id == self.s.me.id else user.display_name
            rows.append(MemberRow(
                user_id=user.id,
                name=name,
                role=t(f"info.role_{member.role}"),
                presence=self.presence_of(user),
                detail=detail,
                removable=member.role != MemberRole.OWNER and user.id != self.s.me.id,
                editable_bot=member.role == MemberRole.BOT,
            ))
        active = session.status == SessionStatus.ACTIVE and (
            session.is_local_ai_group or not self.broker_readonly(session.broker)
        )
        topics = (
            [(t("info.topic_msg"), session.msg_topic),
             (t("info.topic_announcement"), session.announcement_topic)]
            if session.topic else []
        )
        return GroupSessionView(
            title=session.display_name,
            subtitle=subtitle,
            announcement=session.announcement,
            readonly=readonly,
            placeholder=placeholder,
            is_active=active,
            is_owner=session.owner_user_id == self.s.me.id,
            is_local_ai_group=session.is_local_ai_group,
            header_security=header,
            psk=psk_state,
            mention_candidates=candidates,
            description=session.description,
            owner_name=owner.name if owner else "?",
            broker=session.broker,
            key_version=session.key_version,
            psk_code=code,
            psk_confirmed=confirmed,
            topics=topics,
            members=rows,
            my_fingerprint=self.s.me.fingerprint,
            can_add_bot=bool(self.bots and self.bots.local_bots()),
            original_name=session.name or "?",
            pinned=session.pinned,
            notify_mode=session.notify_mode,
        )

    def _build_ai_view(self, session: Session) -> AISessionView:
        bot_user = self.s.ctx.users.get(session.peer_user_id or 0)
        cfg = self.bots.get_bot(bot_user.name) if (self.bots and bot_user) else None
        name = bot_user.name if bot_user else "?"
        effort = self.bots.reasoning_effort(session.id) if (cfg and self.bots) else None
        header = HeaderSecurityState(
            f"{constant.TAG_AI} {constant.SYMBOL_MIDDLE_DOT} {cfg.model if cfg else name}", "ai"
        )
        if cfg is None or self.bots is None:
            return AISessionView(
                bot_name=name,
                subtitle=session.uuid[:8],
                readonly=True,
                header_security=header,
                has_config=False,
            )
        generating = self.bots.is_generating(session.id)
        return AISessionView(
            bot_name=name,
            subtitle=session.uuid[:8],
            readonly=False,
            header_security=header,
            has_config=True,
            model=cfg.model,
            host=urlparse(cfg.base_url).hostname or cfg.base_url,
            context_messages=self.bots.context_messages(session.id),
            generating=generating,
            can_change_reasoning=not generating and bool(reasoning_options(cfg.model, cfg.compatibility)),
            reasoning_label=effort or t("ai.default"),
            context_stats=self.bots.context_stats(session.id),
            pinned=session.pinned,
            notify_mode=session.notify_mode,
        )

    def build_ai_history_items(self, bot_name: str) -> list[AIHistoryOption]:
        if self.bots is None:
            return []
        items: list[AIHistoryOption] = []
        for session in self.bots.private_sessions(bot_name):
            first = self.s.ctx.messages.first_text(session.id)
            title = (
                session.name
                if session.name and session.name != bot_name
                else (first.content if first else t("ai.empty_context"))
            )
            items.append(AIHistoryOption(
                session_id=session.id,
                created_at=session.created_at,
                title=title,
                raw_name=session.name or "",
            ))
        return items

    # ---------------------------- event state machine ---------------------------- #

    def process_event(self, event: UiEvent, *, viewing_current_bottom: bool) -> UiEffects:
        effects = UiEffects()
        match event:
            case AIProgressChanged():
                bot_key = (event.bot_name or "").strip()
                bucket = self._ai_bot_phases.setdefault(event.session_id, {})
                if event.phase == "idle":
                    if bot_key:
                        bucket.pop(bot_key, None)
                    else:
                        bucket.clear()
                else:
                    bucket[bot_key] = event.phase
                if not bucket:
                    self._ai_bot_phases.pop(event.session_id, None)
                agg_phase, _ = self._resolve_ai_progress(event.session_id)
                self.ai_phases[event.session_id] = agg_phase
                if self.current and self.current.id == event.session_id:
                    effects.ai_phase_changed = True
            case BrokerStatusChanged():
                effects.broker_statuses = event.statuses
                effects.refresh_current = True
            case MessageDeleted():
                if self.current is not None and event.session_id == self.current.id:
                    effects.remove_message_id = event.message_id
                effects.refresh_lists = True
            case MessageChanged():
                if self.current is not None and event.message.session_id == self.current.id:
                    effects.upsert_message = event.message
                if event.is_new:
                    effects.refresh_lists = True
                    m = event.message
                    target_session = self.s.ctx.sessions.get(m.session_id)
                    should_alert, is_mention = should_notify_message(
                        target_session, m, self.s.me.id, self.s.me.uuid
                    )
                    viewing_same = self.current is not None and m.session_id == self.current.id and viewing_current_bottom
                    if should_alert and not viewing_same:
                        if is_mention:
                            self.notice_mentions.add(m.session_id)
                        if m.session_id not in self.notice_counts:
                            effects.schedule_notice_session_id = m.session_id
                        self.notice_counts[m.session_id] = self.notice_counts.get(m.session_id, 0) + 1
            case SessionChanged():
                effects.refresh_lists = True
                if self.current is not None and self.current.id == event.session_id:
                    effects.reload_messages = event.reset_messages
                    effects.refresh_current = True
            case ContactsChanged() | PresenceChanged():
                effects.refresh_lists = True
                effects.refresh_current = True
            case TransferChanged():
                effects.update_transfer = event.transfer
                effects.update_transfer_speed_bps = event.speed_bps
            case PendingRequestsChanged():
                count = len(event.requests)
                if count > self.pending_count:
                    effects.alert_new_request = True
                    effects.notices.append(NoticeEffect(t("notice.new_request")))
                self.pending_count = count
                effects.pending_count = count
            case Notice():
                effects.notices.append(NoticeEffect(t(event.key, **event.params), severity=event.level))
        return effects

    def drain_message_notice(self, session_id: int) -> tuple[str, str] | None:
        count = self.notice_counts.pop(session_id, 0)
        mentioned = session_id in self.notice_mentions
        self.notice_mentions.discard(session_id)
        session = self.s.ctx.sessions.get(session_id)
        if not count or session is None or not self.s.chat.unread_count(session_id):
            return None
        if session.notify_mode == NotifyMode.MUTE:
            return None
        if session.notify_mode == NotifyMode.MENTIONS and not mentioned:
            return None
        peer = self.s.ctx.users.get(session.peer_user_id) if session.peer_user_id else None
        name = peer.display_name if peer else session.display_name
        body = (
            t("setup.mention_notify_body", name=name)
            if mentioned
            else t("setup.new_msg_notify_body", name=name, count=count)
        )
        toast = t("upgrade.new_notice", name=name, count=count)
        return toast, body

    # ---------------------------- business actions ---------------------------- #

    def check_offline_prompt(self, session: Session) -> str | None:
        peer = self.s.ctx.users.get(session.peer_user_id or 0)
        if peer is None:
            return None
        presence = self.s.presence.get(peer.id)
        if presence.state == PresenceState.ONLINE:
            self.offline_ack.discard(session.id)
            return None
        if session.id in self.offline_ack:
            return None
        if presence.state == PresenceState.INACTIVE and presence.last_seen_at is not None:
            minutes = int((utc_now() - presence.last_seen_at).total_seconds() // 60)
            return t("dialog.offline_inactive", name=peer.display_name, minutes=minutes)
        return t("dialog.offline_offline", name=peer.display_name)

    def acknowledge_offline(self, session_id: int) -> None:
        self.offline_ack.add(session_id)

    async def send_chat_text(
        self,
        session: Session,
        text: str,
        *,
        explicit_mentions: dict[str, str] | None = None,
        reply_to: str | None = None,
    ) -> None:
        mentions: list[str] = []
        if session.type == SessionType.GROUP:
            members = self.s.groups.members(session.id)
            users_by_id = {u.id: u for u, _ in members}
            mentions = extract_mentions(
                text, members, users_by_id, exclude_user_id=self.s.me.id, explicit=explicit_mentions or {}
            )
        await self.s.chat.send_text(session.id, text, mentions, reply_to=reply_to)

    async def compact_ai_session(self, session_id: int, instruction: str | None = None) -> CompactionResult:
        if self.bots is None:
            raise DomainError("error.bot_not_found")
        return await self.bots.compact(session_id, instruction=instruction)

    async def resend_message(self, message_id: int) -> None:
        message = self.s.ctx.messages.get(message_id)
        if message is not None and message.type in (MessageType.FILE, MessageType.IMAGE):
            transfer = self.s.ctx.transfers.get_by_message(message_id)
            if (
                message.status != MessageStatus.FAILED
                or transfer is None
                or transfer.direction != TransferDirection.SEND
            ):
                raise DomainError("error.cannot_resend")
            await self.s.files.send_file(message.session_id, Path(transfer.local_path))
            return
        await self.s.chat.resend(message_id)

    def toggle_pin(self, session_id: int) -> None:
        session = self.s.ctx.sessions.get(session_id)
        if session is not None:
            self.s.chat.set_pinned(session_id, not session.pinned)

    def set_notify_mode(self, session_id: int, mode: NotifyMode) -> None:
        self.s.chat.set_notify_mode(session_id, mode)

    def toggle_language(self) -> str:
        new_lang = constant.ZH_CN if i18n.current() == constant.EN_US else constant.EN_US
        i18n.load(new_lang)
        self.s.me.language = new_lang
        self.s.ctx.users.save(self.s.me)
        return new_lang

    def parse_invite_source(self, raw: str) -> tuple[Invite, str]:
        cleaned = raw.strip().strip('"')
        source: str | Path = cleaned
        if not cleaned.startswith(constant.INVITE_URI_SCHEME) and Path(cleaned).expanduser().is_file():
            source = Path(cleaned).expanduser()
        invite = self.s.contacts.parse_invite(source)
        fingerprint = self.s.crypto.fingerprint(invite.ed25519_public, invite.x25519_public)
        return invite, fingerprint

    def member_choices(self, session: Session | None) -> list[tuple[str, str]]:
        if session is None:
            return []
        return [(u.name, u.uuid) for u, m in self.s.groups.members(session.id) if m.role != MemberRole.BOT]

    def default_bot_permission_for_request(self, request: PendingRequest) -> tuple[BotPermission, str]:
        session = self.s.ctx.sessions.get(request.session_id) if request.session_id is not None else None
        host = self.s.ctx.users.get_by_uuid(request.from_uuid)
        default = BotPermission(allowed_members=[self.s.me.uuid] + ([host.uuid] if host else []))
        suggested = request.bot_alias or (
            self.s.groups.suggest_bot_alias(session.id, request.bot_name or "bot", host.id)
            if session is not None and host is not None else ""
        )
        return default, suggested

    async def resolve_pending_request(
        self,
        request: PendingRequest,
        approve: bool,
        *,
        permission: BotPermission | None = None,
        alias: str | None = None,
    ) -> None:
        if request.type == PendingType.CONTACT:
            if approve:
                await self.s.contacts.accept_contact(request.request_uuid)
            else:
                await self.s.contacts.reject_contact(request.request_uuid)
        elif request.type == PendingType.GROUP_JOIN:
            await self.s.groups.approve_join(request.request_uuid, approve)
        else:
            await self.s.groups.approve_bot(request.request_uuid, permission, alias=alias)
