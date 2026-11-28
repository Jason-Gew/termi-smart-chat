import asyncio
from collections.abc import Awaitable
from pathlib import Path
from urllib.parse import urlparse

from loguru import logger
from textual import events, on, work
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import Screen
from textual.widgets import Button, Label

from termi_smart_chat import i18n
from termi_smart_chat.ai.base import BotService
from termi_smart_chat.ai.reasoning import reasoning_options
from termi_smart_chat.config.llm_config import MAX_CONTEXT_MESSAGES
from termi_smart_chat.i18n import t
from termi_smart_chat.model.events import (
    AIProgressChanged, BrokerStatusChanged, ContactsChanged, MessageChanged, Notice, PendingRequestsChanged, PresenceChanged,
    SessionChanged, TransferChanged, UiEvent,
)
from termi_smart_chat.model.exception import AuthError, DomainError
from termi_smart_chat.model.file_transfer import TransferDirection
from termi_smart_chat.model.journal import PendingType
from termi_smart_chat.model.message import Message, MessageStatus, MessageType
from termi_smart_chat.model.sessions import BotPermission, MemberRole, Session, SessionStatus, SessionType
from termi_smart_chat.model.user_meta import InviteType, PresenceState, User, UserType
from termi_smart_chat.service.container import Services
from termi_smart_chat.service.encryption import psk_check_code
from termi_smart_chat.tui.screens.dialogs import (
    BotPermissionDialog, BrokerPanel, ConfirmDialog, FormDialog, FormField, InviteDialog, PendingDialog, PskDialog,
    AIHistoryDialog, RevealedPskDialog, SelectDialog,
)
from termi_smart_chat.tui.widgets.chat_view import ChatView, Composer, MessageInfo
from termi_smart_chat.tui.widgets.header import AppHeader
from termi_smart_chat.tui.widgets.log_panel import LogPanel
from termi_smart_chat.tui.widgets.info_panel import InfoPanel, MemberRow
from termi_smart_chat.tui.widgets.session_list import EntryData, SessionList, badge
from termi_smart_chat.util.logging import sanitize
from termi_smart_chat.util.time import utc_now
from termi_smart_chat.util.topics import bot_uuid, direct_session_uuid, inbox_topic

NARROW_WIDTH = 120
PAGE = 50


class MainScreen(Screen):
    BINDINGS = [
        Binding("ctrl+n", "new_chat", show=False, priority=True),
        Binding("ctrl+shift+n", "new_ai_chat", show=False, priority=True),
        Binding("ctrl+k", "search", show=False, priority=True),
        Binding("ctrl+g", "new_group", show=False, priority=True),
        Binding("ctrl+u", "upload", show=False, priority=True),
        Binding("ctrl+e", "my_invite", show=False, priority=True),
        Binding("ctrl+r", "requests", show=False, priority=True),
        Binding("f5", "toggle_sessions", show=False, priority=True),
        Binding("f7", "toggle_logs", show=False, priority=True),
        Binding("f6", "toggle_info", show=False, priority=True),
        Binding("escape", "stop_ai", show=False),
    ]

    def __init__(self, services: Services, bots: BotService | None) -> None:
        super().__init__()
        self.s = services
        self.bots = bots
        self._ai_phases: dict[int, str] = {}
        self.current: Session | None = None
        self._limit = PAGE
        self._offline_ack: set[int] = set()
        self._pending_count = 0
        self._lists_scheduled = False
        self._current_scheduled = False
        self._notice_counts: dict[int, int] = {}

    # ---------------------------------------------------------------- layout

    def compose(self) -> ComposeResult:
        yield AppHeader(self.s.me.name, id="app-header")
        with Horizontal(id="main-body"):
            yield SessionList(id="session-list")
            yield ChatView(id="chat-view")
            with Horizontal(id="info-region"):
                with Vertical(id="info-toggle-rail"):
                    yield Button("▶", id="info-toggle", tooltip=t("info.collapse"))
                yield InfoPanel(id="info-panel")
        if self.app.log_buffer is not None:
            yield LogPanel(self.app.log_buffer, id="log-panel")
        main, quit_text = self._hint_texts()
        with Horizontal(id="key-hints"):
            yield Label(main, id="key-hints-main", markup=False)
            yield Label(quit_text, id="key-hints-quit", markup=False)

    def _hint_items(self) -> list[tuple[str, str]]:
        if self.app.size.width < 100:
            items = [("F5", "upgrade.sessions"), ("Ctrl+K", "menu.search"),
                     ("Ctrl+Q", "menu.quit")]
            if self.app.log_buffer is not None:
                items.insert(2, ("F7", "upgrade.logs"))
            return items
        items = [("Ctrl+N", "menu.new_chat"), ("Ctrl+K", "menu.search"), ("Ctrl+G", "menu.new_group"),
                 ("Ctrl+E", "menu.my_invite"), ("Ctrl+R", "menu.requests"), ("Ctrl+Q", "menu.quit")]
        items.insert(0, ("F5", "upgrade.sessions"))
        if self.app.log_buffer is not None:
            items.insert(-1, ("F7", "upgrade.logs"))
        return items

    def _hint_texts(self) -> tuple[str, str]:
        main: list[str] = []
        quit_text = ""
        for key, label in self._hint_items():
            text = f"{key} {t(label)}"
            if label == "menu.quit":
                quit_text = text
            else:
                main.append(text)
        prefix = "  ".join(main)
        if prefix and quit_text:
            prefix += "  "
        return prefix, quit_text

    def _update_hints(self) -> None:
        if not self.query("#key-hints-main"):
            return
        main, quit_text = self._hint_texts()
        self.query_one("#key-hints-main", Label).update(main)
        self.query_one("#key-hints-quit", Label).update(quit_text)

    async def on_mount(self) -> None:
        await self._init_view()
        self.set_interval(0.2, self._confirm_read)

    async def _init_view(self) -> None:
        self.chat_view.describe = self._describe
        self.chat_view.set_readonly(True)
        self.header.set_broker_status(self.s.broker.status())
        self._pending_count = len(self.s.chat.list_pending())
        self.header.set_requests(self._pending_count)
        self._apply_narrow(self.app.size.width)
        await self.refresh_lists()
        if self.current is not None:
            await self.open_session(self.current)

    @property
    def header(self) -> AppHeader:
        return self.query_one(AppHeader)

    @property
    def chat_view(self) -> ChatView:
        return self.query_one(ChatView)

    @property
    def session_list(self) -> SessionList:
        return self.query_one(SessionList)

    @property
    def info_panel(self) -> InfoPanel:
        return self.query_one(InfoPanel)

    def on_resize(self, event: events.Resize) -> None:
        self._apply_narrow(event.size.width)
        self._update_hints()

    def _apply_narrow(self, width: int) -> None:
        self.set_class(width < 100 or width - self.app.left_width < 60, "-compact")
        self.set_class(self.app.size.height < 30, "-short")
        self._sync_info_toggle()

    def _sync_info_toggle(self) -> None:
        for button in self.query("#info-toggle"):
            hidden = self.has_class("-info-hidden")
            button.label = "◀" if hidden else "▶"
            button.tooltip = t("info.expand" if hidden else "info.collapse")

    def action_toggle_info(self) -> None:
        self.remove_class("-sessions-shown")
        self.toggle_class("-info-hidden")
        self._sync_info_toggle()

    def action_toggle_sessions(self) -> None:
        self.add_class("-info-hidden")
        self.toggle_class("-sessions-shown" if self.has_class("-compact") else "-sessions-hidden")
        self._sync_info_toggle()

    def action_toggle_logs(self) -> None:
        if self.app.log_buffer is not None:
            self.query_one("#log-panel").toggle_class("-hidden")

    def _confirm_read(self) -> None:
        if not self.query(ChatView) or not self.query("#message-list"):
            return
        if not self.current or self.app.screen is not self or not self.app.app_focus:
            return
        if self.has_class("-sessions-shown"):
            return
        if self.has_class("-short") and self.app.log_buffer is not None and not self.query_one("#log-panel").has_class("-hidden"):
            return
        if not self.chat_view.read_ready or not self.chat_view.at_bottom:
            return
        from termi_smart_chat.tui.widgets.chat_view import MessageView
        views = list(self.chat_view.query(MessageView))
        if views and all(v.message.session_id == self.current.id for v in views) and self.s.chat.unread_count(self.current.id):
            self.s.chat.mark_read(self.current.id, max(v.message.id for v in views))
            self.chat_view.set_new_count(0)
            self._schedule_lists()

    def _notify_messages(self, session_id: int) -> None:
        count = self._notice_counts.pop(session_id, 0)
        session = self.s.ctx.sessions.get(session_id)
        if not count or session is None or not self.s.chat.unread_count(session_id):
            return
        peer = self.s.ctx.users.get(session.peer_user_id) if session.peer_user_id else None
        name = peer.display_name if peer else session.name or "?"
        self.app.notify(t("upgrade.new_notice", name=name, count=count))

    def action_search(self) -> None:
        self.remove_class("-sessions-hidden")
        if self.has_class("-compact"):
            self.add_class("-sessions-shown", "-info-hidden")
        self.session_list.focus_search()

    # ---------------------------------------------------------------- helpers

    def _notify_error(self, e: Exception) -> None:
        if isinstance(e, DomainError):
            self.app.notify(e.message, severity="error")
        else:
            logger.exception("ui action failed: {}", sanitize(e))
            self.app.notify(t("error.unexpected", error=sanitize(e, 120)), severity="error")

    async def _guard(self, coro: Awaitable) -> bool:
        try:
            await coro
            return True
        except Exception as e:  # noqa: BLE001 - surface every failure to the user
            self._notify_error(e)
            return False

    async def _ask[T](self, screen) -> T | None:
        return await self.app.push_screen_wait(screen)

    def _compose_lock(self, session: Session) -> tuple[bool, str]:
        """返回 (只读, 输入框提示)。私聊和群聊在密钥未设置或已停用时不能发送。"""
        inactive = session.status != SessionStatus.ACTIVE or self._broker_readonly(session.broker)
        need_key = session.type != SessionType.AI and not session.psk_enabled
        if need_key and not inactive:
            return True, t("chat.need_key")
        return inactive or need_key, t("chat.placeholder")

    def _broker_readonly(self, broker: str | None) -> bool:
        cfg = self.s.ctx.config.broker(broker)
        return cfg is None or not cfg.enabled

    async def _choose_broker(self) -> str | None:
        brokers = self.s.ctx.config.enabled_brokers()
        if len(brokers) == 1:
            return brokers[0].name
        return await self._ask(SelectDialog(t("dialog.choose_broker"), [(f"{b.name} ({b.endpoint})", b.name)
                                                                       for b in brokers]))

    def _key_for(self, session: Session) -> str:
        if session.type == SessionType.DIRECT:
            return f"contact:{session.peer_user_id}"
        if session.type == SessionType.GROUP:
            return f"group:{session.id}"
        bot = self.s.ctx.users.get(session.peer_user_id or 0)
        return f"bot:{bot.name if bot else ''}"

    def _describe(self, message: Message) -> MessageInfo:
        users = self.s.ctx.users
        sender = users.get(message.sender_user_id)
        transfer = self.s.ctx.transfers.get_by_message(message.id) if message.type in ("file", "image") else None
        if sender is None:
            return MessageInfo("?", False, False, transfer)
        is_bot = sender.type == UserType.BOT
        name = sender.display_name
        if is_bot and self.current is not None and self.current.type == SessionType.GROUP:
            host = users.get(sender.host_user_id or 0)
            name = t("chat.bot_via", bot=sender.name, host=host.name if host else "?")
        if sender.id == self.s.me.id:
            name = f"{sender.name} ({t('app.you')})"
        return MessageInfo(name, sender.id == self.s.me.id, is_bot, transfer)

    def _presence_of(self, user: User) -> PresenceState:
        if user.type == UserType.BOT and user.host_user_id:
            user_id = user.host_user_id
        else:
            user_id = user.id
        if user_id == self.s.me.id:
            return PresenceState.ONLINE
        return self.s.presence.get(user_id).state

    # ---------------------------------------------------------------- lists & current session

    def _schedule_lists(self) -> None:
        if not self._lists_scheduled:
            self._lists_scheduled = True
            self.set_timer(0.3, self._run_lists)

    def _run_lists(self) -> None:
        self._lists_scheduled = False
        self.run_worker(self.refresh_lists(), group="lists", exclusive=True)

    def _schedule_current(self) -> None:
        if not self._current_scheduled and self.current is not None:
            self._current_scheduled = True
            self.set_timer(0.2, self._run_current)

    def _run_current(self) -> None:
        self._current_scheduled = False
        self.run_worker(self._refresh_current(), group="current", exclusive=True)

    async def refresh_lists(self) -> None:
        ctx, me = self.s.ctx, self.s.me
        contacts = []
        for user in self.s.contacts.list_contacts():
            session = ctx.sessions.get_by_uuid(direct_session_uuid(me.uuid, user.uuid))
            unread = self.s.chat.unread_count(session.id) if session else 0
            state = self._presence_of(user)
            extra = "" if state == PresenceState.ONLINE else f"({t(f'presence.{state}')})"
            contacts.append(EntryData("contact", str(user.id), user.display_name, state, unread, extra, user.name))
        groups = []
        for session in ctx.sessions.list_by_type(SessionType.GROUP):
            unread = self.s.chat.unread_count(session.id)
            extra = "" if session.status == SessionStatus.ACTIVE else f"({t('chat.readonly')})"
            groups.append(EntryData("group", str(session.id), session.display_name, None, unread, extra, original_name=session.name or ""))
        bots = []
        ai_sessions = ctx.sessions.list_by_type(SessionType.AI)
        for b in (self.bots.local_bots() if self.bots else []):
            sessions = [s for s in ai_sessions if (u := ctx.users.get(s.peer_user_id)) and u.name == b.name]
            bots.append(EntryData("bot", b.name, b.name,
                                 unread=sum(self.s.chat.unread_count(s.id) for s in sessions)))
        await self.session_list.set_data(contacts, groups, bots)
        if not self.query(AppHeader):
            return
        total = sum(d.unread for d in contacts + groups + bots)
        self.header.query_one("#total-unread", Label).update(badge(total))
        if self.current:
            self.chat_view.set_new_count(self.s.chat.unread_count(self.current.id))

    @on(SessionList.Selected)
    async def _on_entry(self, event: SessionList.Selected) -> None:
        data = event.data
        try:
            if data.kind == "contact":
                user = self.s.ctx.users.get(int(data.ref))
                if user is None:
                    return
                session = self.s.chat.get_or_create_direct(user)
            elif data.kind == "group":
                session = self.s.ctx.sessions.get(int(data.ref))
                if session is None:
                    return
            else:
                if self.bots is None:
                    return
                session = self.bots.open_private(data.ref)
        except DomainError as e:
            self._notify_error(e)
            return
        await self.open_session(session)

    async def open_session(self, session: Session) -> None:
        self.current = session
        self.remove_class("-sessions-shown")
        self.chat_view.set_class(session.type == SessionType.AI, "-ai")
        self.query_one("#ai-actions").set_class(session.type != SessionType.AI, "-hidden")
        self._show_ai_progress()
        self.chat_view.clear_composer()
        self._limit = PAGE
        self.session_list.mark_selected(self._key_for(session))
        await self._reload_messages()
        await self._refresh_current()
        self.chat_view.focus_composer()
        self._schedule_lists()

    async def _reload_messages(self, keep_position: bool = False) -> None:
        if self.current is None:
            return
        messages = self.s.chat.list_messages(self.current.id, limit=self._limit + 1)
        more = len(messages) > self._limit
        messages = messages[-self._limit:]
        await self.chat_view.load(messages, more, keep_position, session_id=self.current.id)

    @on(ChatView.LoadMore)
    async def _on_load_more(self) -> None:
        self._limit += PAGE
        await self._reload_messages(keep_position=True)

    async def _refresh_current(self) -> None:
        if self.current is None:
            return
        session = self.s.ctx.sessions.get(self.current.id)
        if session is None:
            return
        self.current = session
        if session.type == SessionType.DIRECT:
            await self._refresh_direct(session)
        elif session.type == SessionType.GROUP:
            await self._refresh_group(session)
        else:
            await self._refresh_ai(session)

    async def _refresh_direct(self, session: Session) -> None:
        peer = self.s.ctx.users.get(session.peer_user_id or 0)
        if peer is None:
            return
        presence = self.s.presence.get(peer.id)
        subtitle = t(f"presence.{presence.state}")
        readonly, placeholder = self._compose_lock(session)
        self.chat_view.set_header(peer.display_name, subtitle, None)
        self.chat_view.set_readonly(readonly, placeholder)
        self.chat_view.set_mention_candidates([])
        self.header.set_e2ee(t("header.e2ee"), "none")
        topics = [(t("info.topic_send"), peer.inbox_topic or "-")]
        cfg = self.s.ctx.config.broker(session.broker)
        if cfg is not None:
            topics.append((t("info.topic_recv"), inbox_topic(cfg.topic_prefix, self.s.me.uuid)))
        await self.info_panel.show_direct(peer.display_name, peer.broker, presence, peer.fingerprint,
                                          self._psk_code(session), self._psk_confirmed(session), topics,
                                          self.s.ctx.transfers.list_by_session(session.id), peer.name)

    def _psk_code(self, session: Session) -> str | None:
        psk = self.s.ctx.keystore.get_psk(session.uuid) if session.psk_enabled else None
        return psk_check_code(psk) if psk else None

    def _psk_confirmed(self, session: Session) -> bool:
        return bool(session.psk_enabled and self.s.ctx.keystore.psk_confirmed(session.uuid))

    async def _refresh_group(self, session: Session) -> None:
        users = self.s.ctx.users
        members = self.s.groups.members(session.id)
        humans = [(u, m) for u, m in members if m.role != MemberRole.BOT]
        readonly, placeholder = self._compose_lock(session)
        subtitle = t("chat.group_counts", humans=len(humans), bots=len(members) - len(humans))
        self.chat_view.set_header(session.display_name, subtitle, session.announcement)
        self.chat_view.set_readonly(readonly, placeholder)
        self.chat_view.set_mention_candidates([u.name for u, _ in members if u.id != self.s.me.id],
                                              {u.name: u.display_name for u, _ in members})
        self.header.set_e2ee(t("header.e2ee_group", version=session.key_version), "group")
        owner = users.get(session.owner_user_id)
        rows = []
        for user, member in members:
            detail = ""
            if member.role == MemberRole.BOT:
                host = users.get(user.host_user_id or 0)
                perm = member.bot_permission or BotPermission()
                detail = t("info.via", host=host.name if host else "?")
                if perm.read_history:
                    detail += f" · {t('info.history_on')}"
            name = f"{user.name} ({t('app.you')})" if user.id == self.s.me.id else user.display_name
            rows.append(MemberRow(
                user_id=user.id, name=name, role=t(f"info.role_{member.role}"),
                presence=self._presence_of(user), detail=detail,
                removable=member.role != MemberRole.OWNER and user.id != self.s.me.id,
                editable_bot=member.role == MemberRole.BOT))
        active = session.status == SessionStatus.ACTIVE and not self._broker_readonly(session.broker)
        topics = [(t("info.topic_msg"), session.msg_topic),
                  (t("info.topic_announcement"), session.announcement_topic)] if session.topic else []
        await self.info_panel.show_group(
            session.display_name, session.description, owner.name if owner else "?", session.broker,
            session.key_version, self._psk_code(session), self._psk_confirmed(session), topics, rows,
            session.owner_user_id == self.s.me.id, active,
            self.s.me.fingerprint, self.s.ctx.transfers.list_by_session(session.id),
            can_add_bot=bool(self.bots and self.bots.local_bots()), original_name=session.name or "?")

    async def _refresh_ai(self, session: Session) -> None:
        bot_user = self.s.ctx.users.get(session.peer_user_id or 0)
        cfg = self.bots.get_bot(bot_user.name) if (self.bots and bot_user) else None
        name = bot_user.name if bot_user else "?"
        effort = self.bots.reasoning_effort(session.id) if cfg and self.bots else None
        self.chat_view.set_header(name, session.uuid[:8], None)
        self.chat_view.set_readonly(cfg is None)
        self.chat_view.set_mention_candidates([])
        self.header.set_e2ee(f"AI · {cfg.model if cfg else name}", "ai")
        if cfg is not None and self.bots is not None:
            generating = self.bots.is_generating(session.id)
            self.chat_view.set_generating(generating)
            self.query_one("#btn-ai-reasoning", Button).disabled = generating or not reasoning_options(cfg.model, cfg.compatibility)
            self._show_ai_progress()
            await self.info_panel.show_ai(name, cfg.model, urlparse(cfg.base_url).hostname or cfg.base_url,
                                          self.bots.context_messages(session.id), generating,
                                          reasoning=effort or t("ai.default"))
        else:
            await self.info_panel.show_empty()

    # ---------------------------------------------------------------- events from services

    async def handle_event(self, event: UiEvent) -> None:
        match event:
            case AIProgressChanged():
                self._ai_phases[event.session_id] = event.phase
                if self.current and self.current.id == event.session_id:
                    self._show_ai_progress()
            case BrokerStatusChanged():
                self.header.set_broker_status(event.statuses)
                self._schedule_current()
            case MessageChanged():
                if self.current is not None and event.message.session_id == self.current.id:
                    self.chat_view.queue_message(event.message)
                if event.is_new:
                    self._schedule_lists()
                    m = event.message
                    if m.sender_user_id != self.s.me.id and m.type != MessageType.SYSTEM and (
                            self.current is None or m.session_id != self.current.id):
                        if m.session_id not in self._notice_counts:
                            self.set_timer(2, lambda sid=m.session_id: self._notify_messages(sid))
                        self._notice_counts[m.session_id] = self._notice_counts.get(m.session_id, 0) + 1
            case SessionChanged():
                self._schedule_lists()
                if self.current is not None and self.current.id == event.session_id:
                    if event.reset_messages:
                        self.run_worker(self._reload_messages(), group="history", exclusive=True)
                    self._schedule_current()
            case ContactsChanged() | PresenceChanged():
                self._schedule_lists()
                self._schedule_current()
            case TransferChanged():
                self.chat_view.update_transfer(event.transfer)
            case PendingRequestsChanged():
                count = len(event.requests)
                if count > self._pending_count:
                    self.app.notify(t("notice.new_request"))
                self._pending_count = count
                self.header.set_requests(count)
            case Notice():
                self.app.notify(t(event.key, **event.params), severity=event.level)

    # ---------------------------------------------------------------- sending

    @on(Composer.Submitted)
    def _on_submit(self, event: Composer.Submitted) -> None:
        self._send(event.text)

    @work(group="send")
    async def _send(self, text: str) -> None:
        session = self.current
        if session is None or not text.strip():
            return
        if session.type == SessionType.AI:
            await self._send_ai(session, text)
            return
        if session.type == SessionType.DIRECT and not await self._confirm_offline(session):
            return
        mentions = []
        if session.type == SessionType.GROUP:
            mentions = [u.uuid for u, _ in self.s.groups.members(session.id)
                        if u.id != self.s.me.id and f"@{u.name}" in text]
        self.chat_view.clear_composer()
        await self._guard(self.s.chat.send_text(session.id, text, mentions))

    async def _confirm_offline(self, session: Session) -> bool:
        peer = self.s.ctx.users.get(session.peer_user_id or 0)
        if peer is None:
            return False
        presence = self.s.presence.get(peer.id)
        if presence.state == PresenceState.ONLINE:
            self._offline_ack.discard(session.id)
            return True
        if session.id in self._offline_ack:
            return True
        if presence.state == PresenceState.INACTIVE and presence.last_seen_at is not None:
            minutes = int((utc_now() - presence.last_seen_at).total_seconds() // 60)
            message = t("dialog.offline_inactive", name=peer.display_name, minutes=minutes)
        else:
            message = t("dialog.offline_offline", name=peer.display_name)
        if await self._ask(ConfirmDialog(message)):
            self._offline_ack.add(session.id)
            return True
        return False

    async def _send_ai(self, session: Session, text: str) -> None:
        if self.bots is None:
            return
        if self.bots.is_generating(session.id):
            self.app.notify(t("error.ai_busy"), severity="warning")
            return
        self.chat_view.clear_composer()
        self.chat_view.set_generating(True)

        async def run() -> None:
            async for _ in self.bots.chat(session.id, text):
                pass

        self._schedule_current()
        try:
            await self._guard(run())
        finally:
            if self.current and self.current.id == session.id and self.bots is not None:
                self.chat_view.set_generating(self.bots.is_generating(session.id))
            self._schedule_current()

    async def action_stop_ai(self) -> None:
        if self.bots and self.current and self.current.type == SessionType.AI:
            session_id = self.current.id
            await self.bots.cancel(session_id)
            if self.current and self.current.id == session_id:
                self.chat_view.set_generating(self.bots.is_generating(session_id))

    def _show_ai_progress(self) -> None:
        phase = self._ai_phases.get(self.current.id, "idle") if self.current else "idle"
        visible = bool(self.current and self.current.type == SessionType.AI and phase != "idle")
        self.chat_view.set_ai_phase(phase if visible else "idle")

    @work(group="ai-actions", exclusive=True)
    async def action_new_ai_chat(self) -> None:
        session = self.current
        if not self.bots or not session or session.type != SessionType.AI:
            return
        user = self.s.ctx.users.get(session.peer_user_id or 0)
        if user is None:
            return
        await self.bots.cancel(session.id)
        try:
            await self.open_session(self.bots.new_private(user.name))
        except DomainError as exc:
            self._notify_error(exc)

    @work(group="ai-actions", exclusive=True)
    async def _ai_history(self) -> None:
        if not self.bots or not self.current or self.current.type != SessionType.AI:
            return
        user = self.s.ctx.users.get(self.current.peer_user_id or 0)
        if user is None:
            return
        from termi_smart_chat.tui.format import clip_text, format_date
        selected_index, scroll_y = 0, 0.0
        while True:
            options = []
            for session in self.bots.private_sessions(user.name):
                message = self.s.ctx.messages.first_text(session.id)
                title = session.name if session.name and session.name != user.name else (
                    message.content if message else t("ai.empty_context"))
                options.append((f"{format_date(session.created_at)} : {clip_text(title, 70)}", str(session.id)))
            dialog = AIHistoryDialog(t("ai.history"), options, wide=True,
                                     selected_index=selected_index, scroll_y=scroll_y)
            choice = await self._ask(dialog)
            selected_index, scroll_y = dialog.selected_index, dialog.saved_scroll_y
            if not choice:
                return
            action, separator, value = choice.partition(":")
            selected = self.s.ctx.sessions.get(int(value if separator else choice))
            if selected is None:
                continue
            try:
                if action == "history-rename":
                    result = await self._ask(FormDialog(t("ai.rename"),
                        [FormField("title", t("ai.title"), value=selected.name or "")], t("dialog.confirm")))
                    if result is not None:
                        self.bots.rename_private(selected.id, result["title"])
                elif action == "history-delete":
                    if await self._ask(ConfirmDialog(t("ai.delete_confirm", name=selected.name or ""))):
                        await self.bots.delete_private(selected.id)
                        if self.current and self.current.id == selected.id:
                            await self.open_session(self.bots.open_private(user.name))
                else:
                    await self.open_session(selected)
                    return
            except DomainError as exc:
                self._notify_error(exc)

    @work(group="ai-actions", exclusive=True)
    async def _ai_context(self) -> None:
        session = self.current
        if not self.bots or not session or session.type != SessionType.AI:
            return
        try:
            current_count = self.bots.context_messages(session.id)
            result = await self._ask(FormDialog(
                t("ai.context"), [FormField("count", t("ai.context_count"), value=str(current_count))],
                t("dialog.confirm"), hint=t("ai.context_settings_hint", max_count=MAX_CONTEXT_MESSAGES,
                                           default=self.s.ctx.config.ai.context_messages),
            ))
            if result is None:
                return
            raw_count = result["count"].strip()
            try:
                count = int(raw_count) if raw_count else None
            except ValueError:
                raise DomainError("ai.invalid_context", max_count=MAX_CONTEXT_MESSAGES) from None
            self.bots.set_context_messages(session.id, count)
            if self.current and self.current.id == session.id:
                await self._refresh_current()
        except DomainError as exc:
            self._notify_error(exc)

    @work(group="ai-actions", exclusive=True)
    async def _ai_reasoning(self) -> None:
        session = self.current
        if not self.bots or not session or session.type != SessionType.AI:
            return
        user = self.s.ctx.users.get(session.peer_user_id or 0)
        cfg = self.bots.get_bot(user.name) if user else None
        if cfg is None:
            return
        options = [(t("ai.default"), "default")] + [(value, value) for value in reasoning_options(cfg.model, cfg.compatibility)]
        choice = await self._ask(SelectDialog(t("ai.reasoning_title"), options))
        if choice:
            try:
                self.bots.set_reasoning_effort(session.id, None if choice == "default" else choice)
                if self.current and self.current.id == session.id:
                    await self._refresh_current()
            except DomainError as exc:
                self._notify_error(exc)

    # ---------------------------------------------------------------- buttons

    def on_button_pressed(self, event: Button.Pressed) -> None:
        button_id = event.button.id or ""
        event.stop()
        simple = {
            "info-toggle": self.action_toggle_info,
            "mqtt-status": self._broker_panel, "requests": self.action_requests, "lang-toggle": self._toggle_lang,
            "user-menu": self._user_menu, "btn-file": self.action_upload, "btn-send": self._send_button,
            "btn-remark": self._remark_current, "btn-psk": self._psk, "btn-invite-member": self._invite_member,
            "btn-group-invite": self._group_invite, "btn-announcement": self._announcement,
            "btn-leave": self._leave, "btn-add-bot": self._add_bot,
            "btn-ai-new": self.action_new_ai_chat, "btn-ai-history": self._ai_history,
            "btn-ai-reasoning": self._ai_reasoning, "btn-ai-context": self._ai_context,
        }
        if button_id in simple:
            simple[button_id]()
            return
        prefix, _, ref = button_id.partition("-")
        if not ref.isdigit():
            return
        match prefix:
            case "remove":
                self._remove_member(int(ref))
            case "botperm":
                self._bot_permission(int(ref))
            case "open":
                try:
                    self.s.files.launch_file(int(ref))
                except DomainError as e:
                    self._notify_error(e)
            case "resend":
                self.run_worker(self._guard(self._resend(int(ref))))

    async def _resend(self, message_id: int) -> None:
        message = self.s.ctx.messages.get(message_id)
        if message is not None and message.type in (MessageType.FILE, MessageType.IMAGE):
            transfer = self.s.ctx.transfers.get_by_message(message_id)
            if (message.status != MessageStatus.FAILED or transfer is None
                    or transfer.direction != TransferDirection.SEND):
                raise DomainError("error.cannot_resend")
            await self.s.files.send_file(message.session_id, Path(transfer.local_path))
            return
        await self.s.chat.resend(message_id)

    def _send_button(self) -> None:
        session = self.current
        if session is not None and session.type == SessionType.AI and self.bots and self.bots.is_generating(session.id):
            self.run_worker(self.action_stop_ai())
            return
        text = self.query_one(Composer).text
        if text.strip():
            self._send(text)

    def _broker_panel(self) -> None:
        self.app.push_screen(BrokerPanel(self.s.broker.status()))

    @work(exclusive=True, group="lang")
    async def _toggle_lang(self) -> None:
        new = "zh_CN" if i18n.current() == "en_US" else "en_US"
        i18n.load(new)
        self.s.me.language = new
        self.s.ctx.users.save(self.s.me)
        await self.recompose()
        await self._init_view()

    @work
    async def _user_menu(self) -> None:
        choice = await self._ask(SelectDialog(t("menu.user_menu"), [
            (t("upgrade.layout"), "layout"), (t("upgrade.remark"), "remark"), (t("menu.change_password"), "password"),
            (t("menu.my_invite"), "invite"), (t("menu.quit"), "quit")]))
        if choice == "layout":
            self._layout_settings()
        elif choice == "remark":
            self._remark_current() if self.current and self.current.type == SessionType.GROUP else self._remark_contact()
        elif choice == "password":
            values = await self._ask(FormDialog(t("dialog.password_title"), [
                FormField("old", t("dialog.old_password"), password=True),
                FormField("new", t("dialog.new_password"), password=True)], t("dialog.ok")))
            if values:
                try:
                    await asyncio.to_thread(self.s.ctx.auth.change_password, values["old"], values["new"])
                    self.app.notify(t("dialog.password_changed"))
                except AuthError as e:
                    self._notify_error(e)
        elif choice == "invite":
            self.action_my_invite()
        elif choice == "quit":
            await self.app.action_quit()

    @work
    async def _layout_settings(self) -> None:
        choice = await self._ask(SelectDialog(t("upgrade.layout"), [
            (t("upgrade.adjust"), "adjust"), (t("upgrade.restore"), "restore")]))
        if choice == "restore":
            self.app.left_width, self.app.right_width = self.app.startup_widths
        elif choice == "adjust":
            values = await self._ask(FormDialog(t("upgrade.layout"), [
                FormField("left", t("upgrade.left_width"), value=str(self.app.left_width)),
                FormField("right", t("upgrade.right_width"), value=str(self.app.right_width))], t("dialog.ok")))
            if not values:
                return
            try:
                left, right = int(values["left"]), int(values["right"])
                if not 20 <= left <= 60 or not 24 <= right <= 80:
                    raise ValueError
            except ValueError:
                self.app.notify(t("upgrade.width_invalid"), severity="error")
                return
            self.app.left_width, self.app.right_width = left, right
        else:
            return
        self.app.refresh_css(animate=False)
        self._apply_narrow(self.app.size.width)

    @work
    async def _remark_group(self, session_id: int) -> None:
        session = self.s.ctx.sessions.get(session_id)
        if session is None:
            return
        values = await self._ask(FormDialog(t("upgrade.remark"), [
            FormField("remark", t("upgrade.remark"), value=session.remark or "")], t("dialog.ok"),
            t("upgrade.original", name=session.name or "?")))
        if values is not None:
            try:
                self.s.groups.set_remark(session_id, values["remark"])
                await self.refresh_lists()
                await self._refresh_current()
            except DomainError as exc:
                self._notify_error(exc)

    def _remark_current(self) -> None:
        if self.current and self.current.type == SessionType.GROUP:
            self._remark_group(self.current.id)
        if self.current and self.current.type == SessionType.DIRECT:
            self._remark_contact(self.current.peer_user_id)

    @work
    async def _remark_contact(self, user_id: int | None = None) -> None:
        if user_id is None:
            selected = await self._ask(SelectDialog(t("upgrade.remark"), [
                (u.display_name, str(u.id)) for u in self.s.contacts.list_contacts()]))
            if not selected:
                return
            user_id = int(selected)
        user = self.s.ctx.users.get(user_id)
        if user is None:
            return
        values = await self._ask(FormDialog(t("upgrade.remark"), [
            FormField("remark", t("upgrade.remark"), value=user.remark or "")], t("dialog.ok"),
            t("upgrade.original", name=user.name)))
        if values is not None:
            try:
                self.s.contacts.set_remark(user_id, values["remark"])
                from termi_smart_chat.tui.widgets.chat_view import MessageView
                for view in self.chat_view.query(MessageView):
                    view.info = self._describe(view.message)
                    for label in view.query(".message-sender"):
                        label.update(view.info.sender_name)
                await self.refresh_lists()
                await self._refresh_current()
            except DomainError as e:
                self._notify_error(e)

    # ---------------------------------------------------------------- actions

    @work
    async def action_new_chat(self) -> None:
        if self.current and self.current.type == SessionType.AI:
            self.action_new_ai_chat()
            return
        options = [(f"+ {t('dialog.import')}", "__import__")]
        options.append((t("upgrade.remark"), "__remark__"))
        options += [(u.display_name, str(u.id)) for u in self.s.contacts.list_contacts()]
        choice = await self._ask(SelectDialog(t("dialog.contacts_title"), options))
        if choice is None:
            return
        if choice == "__remark__":
            self._remark_contact()
            return
        if choice != "__import__":
            user = self.s.ctx.users.get(int(choice))
            if user is not None:
                await self.open_session(self.s.chat.get_or_create_direct(user))
            return
        values = await self._ask(FormDialog(t("dialog.import_title"), [FormField("source", t("dialog.import"))],
                                            t("dialog.import"), t("dialog.import_hint")))
        if not values or not values["source"].strip():
            return
        raw = values["source"].strip().strip('"')
        source: str | Path = raw
        if not raw.startswith("tsc://") and Path(raw).expanduser().is_file():
            source = Path(raw).expanduser()
        try:
            invite = self.s.contacts.parse_invite(source)
        except DomainError as e:
            self._notify_error(e)
            return
        fingerprint = self.s.crypto.fingerprint(invite.ed25519_public, invite.x25519_public)
        if invite.type == InviteType.CONTACT:
            if not await self._ask(ConfirmDialog(t("dialog.confirm_contact", name=invite.name,
                                                   fingerprint=fingerprint))):
                return
            try:
                user = await self.s.contacts.request_contact(invite)
            except DomainError as e:
                self._notify_error(e)
                return
            self.app.notify(t("notice.contact_requested", name=user.name))
            await self.refresh_lists()
            await self.open_session(self.s.chat.get_or_create_direct(user))
        else:
            if await self._ask(ConfirmDialog(t("dialog.confirm_group", group=invite.group_name or "-",
                                               name=invite.name))):
                await self._guard(self.s.groups.request_join(invite))

    @work
    async def action_new_group(self) -> None:
        broker = await self._choose_broker()
        if broker is None:
            return
        values = await self._ask(FormDialog(t("dialog.new_group_title"), [
            FormField("name", t("dialog.group_name")), FormField("description", t("dialog.group_description"))],
            t("dialog.create")))
        if not values:
            return
        try:
            session = await self.s.groups.create(broker, values["name"], values["description"])
        except DomainError as e:
            self._notify_error(e)
            return
        await self.refresh_lists()
        await self.open_session(session)

    @work
    async def action_upload(self) -> None:
        session = self.current
        if session is None or session.type == SessionType.AI or session.status != SessionStatus.ACTIVE:
            return
        if session.type == SessionType.GROUP:
            self.app.notify(t("error.group_file_unsupported"), severity="warning")
            return
        if not session.psk_enabled:
            self.app.notify(t("error.psk_required"), severity="warning")
            return
        values = await self._ask(FormDialog(t("dialog.upload_title"), [FormField("path", t("dialog.upload_hint"))],
                                            t("dialog.send")))
        if values and values["path"].strip():
            await self._guard(self.s.files.send_file(session.id, Path(values["path"].strip().strip('"'))))

    @work
    async def action_my_invite(self) -> None:
        broker = await self._choose_broker()
        if broker is None:
            return
        try:
            text = self.s.contacts.export_invite(broker)
        except DomainError as e:
            self._notify_error(e)
            return
        await self._ask(InviteDialog(t("dialog.my_invite_title", broker=broker), text, self.s.ctx.paths.file_dir))

    @work
    async def action_requests(self) -> None:
        result = await self._ask(PendingDialog(self.s.chat.list_pending()))
        if result is None:
            return
        request, action = result
        approve = action == "approve"
        if request.type == PendingType.CONTACT:
            if approve:
                await self._guard(self.s.contacts.accept_contact(request.request_uuid))
            else:
                await self._guard(self.s.contacts.reject_contact(request.request_uuid))
        elif request.type == PendingType.GROUP_JOIN:
            await self._guard(self.s.groups.approve_join(request.request_uuid, approve))
        else:
            permission = None
            if approve and request.session_id is not None:
                session = self.s.ctx.sessions.get(request.session_id)
                host = self.s.ctx.users.get_by_uuid(request.from_uuid)
                default = BotPermission(allowed_members=[self.s.me.uuid] + ([host.uuid] if host else []))
                permission = await self._ask(BotPermissionDialog(request.bot_name or "?",
                                                                 self._member_choices(session), default))
                if permission is None:
                    return
            await self._guard(self.s.groups.approve_bot(request.request_uuid, permission))
        await self.refresh_lists()

    def _member_choices(self, session: Session | None) -> list[tuple[str, str]]:
        if session is None:
            return []
        return [(u.name, u.uuid) for u, m in self.s.groups.members(session.id) if m.role != MemberRole.BOT]

    @work
    async def _psk(self) -> None:
        session = self.current
        if session is None:
            return
        while True:
            current = self.s.ctx.sessions.get(session.id)
            if current is None:
                return
            result = await self._ask(PskDialog(current.psk_enabled))
            if result is None:
                return
            action, psk = result
            if action == "view":
                values = await self._ask(FormDialog(t("dialog.psk_verify"), [
                    FormField("password", t("dialog.login_password"), password=True)], t("dialog.confirm")))
                if values is None:
                    continue
                try:
                    psk = await asyncio.to_thread(self.s.ctx.keystore.reveal_psk, session.uuid, values["password"])
                    values.clear()
                    if psk is None:
                        self.app.notify(t("error.psk_required"), severity="warning")
                    else:
                        await self._ask(RevealedPskDialog(psk))
                        psk = None
                except DomainError as exc:
                    self._notify_error(exc)
                finally:
                    values.clear()
                continue
            if action == "disable" and not await self._ask(ConfirmDialog(t("dialog.psk_disable_confirm"))):
                continue
            await self._guard(self.s.chat.set_psk(session.id, psk if action == "set" else None))
            return

    @work
    async def _invite_member(self) -> None:
        session = self.current
        if session is None or session.type != SessionType.GROUP:
            return
        member_ids = {u.id for u, _ in self.s.groups.members(session.id)}
        options = [(u.display_name, str(u.id)) for u in self.s.contacts.list_contacts()
                   if u.id not in member_ids and u.broker == session.broker]
        choice = await self._ask(SelectDialog(t("dialog.choose_contact"), options))
        if choice:
            await self._guard(self.s.groups.invite(session.id, int(choice)))

    @work
    async def _group_invite(self) -> None:
        session = self.current
        if session is None:
            return
        try:
            text = self.s.groups.export_invite(session.id)
        except DomainError as e:
            self._notify_error(e)
            return
        await self._ask(InviteDialog(t("dialog.group_invite_title", name=session.name or "?"), text,
                                     self.s.ctx.paths.file_dir))

    @work
    async def _announcement(self) -> None:
        session = self.current
        if session is None:
            return
        values = await self._ask(FormDialog(t("dialog.announcement_title"), [
            FormField("content", t("chat.notice"), value=session.announcement or "")], t("dialog.publish"),
            t("dialog.announcement_hint")))
        if values is not None:
            await self._guard(self.s.groups.publish_announcement(session.id, values["content"]))

    @work
    async def _leave(self) -> None:
        session = self.current
        if session is None:
            return
        is_owner = session.owner_user_id == self.s.me.id
        message = t("dialog.dissolve_confirm" if is_owner else "dialog.leave_confirm", name=session.name or "?")
        if await self._ask(ConfirmDialog(message)):
            await self._guard(self.s.groups.leave(session.id))

    @work
    async def _add_bot(self) -> None:
        session = self.current
        if session is None or self.bots is None:
            return
        choice = await self._ask(SelectDialog(t("dialog.choose_bot"), [(b.name, b.name)
                                                                       for b in self.bots.local_bots()]))
        if not choice:
            return
        try:
            await self.bots.request_join(session.id, choice)
        except DomainError as e:
            self._notify_error(e)
            return
        bot = self.s.ctx.users.get_by_uuid(bot_uuid(self.s.me.uuid, choice))
        if bot is not None and session.owner_user_id == self.s.me.id:
            default = BotPermission(allowed_members=[self.s.me.uuid])
            permission = await self._ask(BotPermissionDialog(bot.name, self._member_choices(session), default))
            if permission is not None:
                await self._guard(self.s.groups.set_bot(session.id, bot.id, permission))

    @work
    async def _remove_member(self, user_id: int) -> None:
        session = self.current
        user = self.s.ctx.users.get(user_id)
        if session is None or user is None:
            return
        if await self._ask(ConfirmDialog(t("dialog.remove_confirm", name=user.name))):
            await self._guard(self.s.groups.remove(session.id, user_id))

    @work
    async def _bot_permission(self, user_id: int) -> None:
        session = self.current
        if session is None:
            return
        member = next((m for u, m in self.s.groups.members(session.id) if u.id == user_id), None)
        bot = self.s.ctx.users.get(user_id)
        if member is None or bot is None:
            return
        permission = await self._ask(BotPermissionDialog(bot.name, self._member_choices(session),
                                                         member.bot_permission or BotPermission()))
        if permission is not None:
            await self._guard(self.s.groups.set_bot(session.id, user_id, permission))
