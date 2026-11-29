import os
import asyncio

from collections.abc import Awaitable, Callable
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any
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
from termi_smart_chat.config.bootstrap import load_raw_config, save_raw_config
from termi_smart_chat.config.llm_config import MAX_CONTEXT_MESSAGES
from termi_smart_chat.i18n import t
from termi_smart_chat.model import constant
from termi_smart_chat.model.events import (
    AIProgressChanged, BrokerStatusChanged, ContactsChanged, MessageChanged, MessageDeleted, Notice,
    PendingRequestsChanged, PresenceChanged, SessionChanged, TransferChanged, UiEvent,
)
from termi_smart_chat.model.exception import AuthError, DomainError
from termi_smart_chat.model.file_transfer import TransferDirection
from termi_smart_chat.model.journal import PendingType
from termi_smart_chat.model.message import Message, MessageStatus, MessageType
from termi_smart_chat.model.sessions import BotPermission, MemberRole, NotifyMode, Session, SessionStatus, SessionType
from termi_smart_chat.model.user_meta import InviteType, PresenceState, User, UserType
from termi_smart_chat.service.container import Services
from termi_smart_chat.service.encryption import psk_check_code
from termi_smart_chat.tui.cjk_compositor import CjkSafeCompositor
from termi_smart_chat.tui.format import clip_text, format_date, format_size
from termi_smart_chat.tui.screens.dialogs import (
    AIHistoryDialog, BotPermissionDialog, BrokerPanel, ConfirmDialog, Dialog, FilePickerDialog, FormDialog, FormField,
    InviteDialog, NewGroupDialog, PendingDialog, PskDialog, PskVerifyCardDialog, RevealedPskDialog, SelectDialog,
)
from termi_smart_chat.tui.screens.setup import ConfigSettingsDialog
from termi_smart_chat.tui.sidebar_builder import (
    build_bot_entry, build_contact_entry, build_group_entry, should_notify_message, sort_recent_entries,
)
from termi_smart_chat.tui.widgets.chat_view import ChatView, Composer, MentionCandidate, MessageInfo, MessageView
from termi_smart_chat.tui.widgets.header import AppHeader
from termi_smart_chat.tui.widgets.log_panel import LogPanel
from termi_smart_chat.tui.widgets.info_panel import InfoPanel, MemberRow
from termi_smart_chat.tui.widgets.session_list import EntryData, SessionList, badge
from termi_smart_chat.util.clipboard_image import grab_clipboard_upload
from termi_smart_chat.util.logging import sanitize
from termi_smart_chat.util.mentions import (
    effective_bot_alias, extract_mentions, handle_includes_host, member_handle, normalize_bot_alias,
)
from termi_smart_chat.util.open_path import open_url, validate_external_url
from termi_smart_chat.util.terminal_notify import notify_terminal
from termi_smart_chat.util.time import utc_now
from termi_smart_chat.util.topics import bot_uuid, direct_session_uuid, inbox_topic

if TYPE_CHECKING:
    from termi_smart_chat.tui.app import TermiChatApp


class MainScreen(Screen[None]):

    if TYPE_CHECKING:
        @property
        def app(self) -> "TermiChatApp": ...

    BINDINGS = [
        Binding(constant.KEY_NEW_CHAT, "new_chat", show=False, priority=True),
        Binding(constant.KEY_NEW_AI_CHAT, "new_ai_chat", show=False, priority=True),
        Binding(constant.KEY_SEARCH, "search", show=False, priority=True),
        Binding(constant.KEY_NEW_GROUP, "new_group", show=False, priority=True),
        Binding(constant.KEY_UPLOAD, "upload", show=False, priority=True),
        Binding(constant.KEY_PASTE_IMAGE_ALT, "paste_image", show=False, priority=True),
        Binding(constant.KEY_PASTE_IMAGE, "paste_image", show=False, priority=True),
        Binding(constant.KEY_MY_INVITE, "my_invite", show=False, priority=True),
        Binding(constant.KEY_REQUESTS, "requests", show=False, priority=True),
        Binding(constant.KEY_TOGGLE_SESSIONS, "toggle_sessions", show=False, priority=True),
        Binding(constant.KEY_TOGGLE_LOGS, "toggle_logs", show=False, priority=True),
        Binding(constant.KEY_TOGGLE_INFO, "toggle_info", show=False, priority=True),
        Binding(constant.KEY_ESCAPE, "stop_ai", show=False),
    ]

    def __init__(self, services: Services, bots: BotService | None) -> None:
        super().__init__()
        self._compositor = CjkSafeCompositor()
        self.s = services
        self.bots = bots
        self._ai_phases: dict[int, str] = {}
        self.current: Session | None = None
        self._limit = constant.MESSAGE_PAGE_SIZE
        self._offline_ack: set[int] = set()
        self._pending_count = 0
        self._lists_scheduled = False
        self._current_scheduled = False
        self._notice_counts: dict[int, int] = {}
        self._notice_mentions: set[int] = set()
        self._last_upload_dir: Path = Path.home()

    # ---------------------------------------------------------------- layout

    def compose(self) -> ComposeResult:
        yield AppHeader(self.s.me.name, id="app-header")
        with Horizontal(id="main-body"):
            yield SessionList(id="session-list")
            yield ChatView(id="chat-view")
            with Horizontal(id="info-region"):
                with Vertical(id="info-toggle-rail"):
                    yield Button(constant.POINT_RIGHT, id="info-toggle", tooltip=t("info.collapse"))
                yield InfoPanel(id="info-panel")
        if self.app.log_buffer is not None:
            yield LogPanel(self.app.log_buffer, id="log-panel")
        main, quit_text = self._hint_texts()
        with Horizontal(id="key-hints"):
            yield Label(main, id="key-hints-main", markup=False)
            yield Label(quit_text, id="key-hints-quit", markup=False)

    def _hint_items(self) -> list[tuple[str, str]]:
        if self.app.size.width < constant.COMPACT_WIDTH:
            items = [
                (constant.KEY_LABEL_TOGGLE_SESSIONS, "upgrade.sessions"),
                (constant.KEY_LABEL_SEARCH, "menu.search"),
                (constant.KEY_LABEL_QUIT, "menu.quit"),
            ]
            if self.app.log_buffer is not None:
                items.insert(2, (constant.KEY_LABEL_TOGGLE_LOGS, "upgrade.logs"))
            return items
        items = [
            (constant.KEY_LABEL_NEW_CHAT, "menu.new_chat"),
            (constant.KEY_LABEL_SEARCH, "menu.search"),
            (constant.KEY_LABEL_NEW_GROUP, "menu.new_group"),
            (constant.KEY_LABEL_MY_INVITE, "menu.my_invite"),
            (constant.KEY_LABEL_REQUESTS, "menu.requests"),
            (constant.KEY_LABEL_QUIT, "menu.quit"),
        ]
        items.insert(0, (constant.KEY_LABEL_TOGGLE_SESSIONS, "upgrade.sessions"))
        if self.app.log_buffer is not None:
            items.insert(-1, (constant.KEY_LABEL_TOGGLE_LOGS, "upgrade.logs"))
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
        compact = width < constant.COMPACT_WIDTH or width - self.app.left_width < constant.MIN_MAIN_WIDTH
        self.set_class(compact, "-compact")
        self.set_class(self.app.size.height < constant.SHORT_HEIGHT, "-short")
        if self.query(AppHeader):
            self.header.set_compact(compact)
        self._sync_info_toggle()

    def _sync_info_toggle(self) -> None:
        for button in self.query("#info-toggle").results(Button):
            hidden = self.has_class("-info-hidden")
            button.label = constant.POINT_LEFT if hidden else constant.POINT_RIGHT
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
        current = self.current
        if current is None or self.app.screen is not self or not self.app.app_focus:
            return
        if self.has_class("-sessions-shown"):
            return
        if self.has_class("-short") and self.app.log_buffer is not None and not self.query_one("#log-panel").has_class("-hidden"):
            return
        if not self.chat_view.read_ready or not self.chat_view.at_bottom:
            return
        views = list(self.chat_view.query(MessageView))
        if views and all(v.message.session_id == current.id for v in views) and self.s.chat.unread_count(current.id):
            self.s.chat.mark_read(current.id, max(v.message.id for v in views))
            self.chat_view.set_new_count(0)
            self._schedule_lists()

    def _notify_messages(self, session_id: int) -> None:
        count = self._notice_counts.pop(session_id, 0)
        mentioned = session_id in self._notice_mentions
        self._notice_mentions.discard(session_id)
        session = self.s.ctx.sessions.get(session_id)
        if not count or session is None or not self.s.chat.unread_count(session_id):
            return
        if session.notify_mode == NotifyMode.MUTE:
            return
        if session.notify_mode == NotifyMode.MENTIONS and not mentioned:
            return
        peer = self.s.ctx.users.get(session.peer_user_id) if session.peer_user_id else None
        name = peer.display_name if peer else session.display_name
        body = (t("setup.mention_notify_body", name=name) if mentioned
                else t("setup.new_msg_notify_body", name=name, count=count))
        self.app.notify(t("upgrade.new_notice", name=name, count=count))
        notify_terminal(self.app, self.s.ctx.config.app.notification_mode, t("app.title"), body)

    def action_search(self) -> None:
        self.remove_class("-sessions-hidden")
        if self.has_class("-compact"):
            self.add_class("-sessions-shown", "-info-hidden")
        self.session_list.focus_search()

    # -------------------------------- helpers -------------------------------- #

    def _notify_error(self, e: Exception) -> None:
        if isinstance(e, DomainError):
            self.app.notify(e.message, severity="error")
        else:
            logger.exception("ui action failed: {}", sanitize(e))
            self.app.notify(t("error.unexpected", error=sanitize(e, 120)), severity="error")

    async def _guard(self, coro: Awaitable[Any]) -> bool:
        try:
            await coro
            return True
        except Exception as e:  # noqa: BLE001 - surface every failure to the user
            self._notify_error(e)
            return False

    async def _ask[T](self, screen: Dialog[T]) -> T | None:
        return await self.app.push_screen_wait(screen)

    def _compose_lock(self, session: Session) -> tuple[bool, str]:
        """返回 (只读, 输入框提示)。私聊和加密群聊在密钥未设置或已停用时不能发送；本地纯 AI 群免 PSK。"""
        if session.is_local_ai_group:
            return session.status != SessionStatus.ACTIVE, t("chat.placeholder")
        if session.type == SessionType.DIRECT and session.status != SessionStatus.ACTIVE:
            return True, t("chat.contact_deleted_readonly")
        inactive = session.status != SessionStatus.ACTIVE or self._broker_readonly(session.broker)
        need_key = session.type != SessionType.AI and not session.psk_enabled
        if need_key and not inactive:
            return True, t("chat.need_key")
        return inactive or need_key, t("chat.placeholder")

    def _broker_readonly(self, broker: str | None) -> bool:
        if broker is None:
            return False
        cfg = self.s.ctx.config.broker(broker)
        return cfg is None or not cfg.enabled

    async def _choose_broker(self, *, allow_local_ai: bool = False) -> str | None:
        brokers = self.s.ctx.config.enabled_brokers()
        if not allow_local_ai:
            if not brokers:
                return None
            if len(brokers) == 1:
                return brokers[0].name
            return await self._ask(SelectDialog(t("dialog.choose_broker"), [(f"{b.name} ({b.endpoint})", b.name)
                                                                           for b in brokers]))
        options = [(t("setup.local_ai_group_option"), constant.OPTION_LOCAL_AI)]
        options += [(f"{b.name} ({b.endpoint})", b.name) for b in brokers]
        return await self._ask(SelectDialog(t("dialog.choose_broker"), options))

    def _key_for(self, session: Session) -> str:
        if session.type == SessionType.DIRECT:
            return f"contact:{session.peer_user_id}"
        if session.type == SessionType.GROUP:
            return f"group:{session.id}"
        bot = self.s.ctx.users.get(session.peer_user_id or 0)
        return f"bot:{bot.name if bot else ''}"

    def _group_bot_display(self, session: Session, bot: User) -> str:
        members = self.s.groups.members(session.id)
        users_by_id = {u.id: u for u, _ in members}
        member = next((m for u, m in members if u.id == bot.id), None)
        handle = effective_bot_alias(bot, member, members, users_by_id) if member is not None else bot.name
        host = self.s.ctx.users.get(bot.host_user_id or 0)
        host_name = host.name if host else "?"
        if handle_includes_host(handle, host_name):
            return handle
        return t("chat.bot_via", bot=handle, host=host_name)

    def _sender_label_for(self, sender_user_id: int) -> str:
        sender = self.s.ctx.users.get(sender_user_id)
        if sender is None:
            return "?"
        if sender.type == UserType.BOT and self.current is not None and self.current.type == SessionType.GROUP:
            return self._group_bot_display(self.current, sender)
        if sender.id == self.s.me.id:
            return f"{sender.name} ({t('app.you')})"
        return sender.display_name

    def _describe(self, message: Message) -> MessageInfo:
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
                reply_sender = self._sender_label_for(parent.sender_user_id)
                reply_preview = parent.content
        if sender is None:
            return MessageInfo("?", False, False, transfer, reply_sender, reply_preview, reply_deleted)
        is_bot = sender.type == UserType.BOT
        name = sender.display_name
        if is_bot and self.current is not None and self.current.type == SessionType.GROUP:
            name = self._group_bot_display(self.current, sender)
        if sender.id == self.s.me.id:
            name = f"{sender.name} ({t('app.you')})"
        return MessageInfo(name, sender.id == self.s.me.id, is_bot, transfer,
                           reply_sender, reply_preview, reply_deleted)

    def _presence_of(self, user: User) -> PresenceState:
        if user.type == UserType.BOT and user.host_user_id:
            user_id = user.host_user_id
        else:
            user_id = user.id
        if user_id == self.s.me.id:
            return PresenceState.ONLINE
        return self.s.presence.get(user_id).state

    # -------------------------------- lists & current session -------------------------------- #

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
        if not self.is_attached or not self.query(SessionList):
            return
        ctx, me = self.s.ctx, self.s.me
        activities = self.s.chat.session_activity()
        contacts: list[EntryData] = []
        recent: list[EntryData] = []
        seen_direct_ids: set[int] = set()
        for user in self.s.contacts.list_contacts():
            session = ctx.sessions.get_by_uuid(direct_session_uuid(me.uuid, user.uuid))
            act = activities.get(session.id) if session else None
            entry = build_contact_entry(user, session, self._presence_of(user), act)
            contacts.append(entry)
            if session is not None:
                seen_direct_ids.add(session.id)
                recent.append(entry)
        for session in ctx.sessions.list_by_type(SessionType.DIRECT):
            if session.id in seen_direct_ids or session.status == SessionStatus.ACTIVE or not session.peer_user_id:
                continue
            peer = ctx.users.get(session.peer_user_id)
            if peer is not None:
                recent.append(build_contact_entry(peer, session, PresenceState.OFFLINE, activities.get(session.id)))
        groups: list[EntryData] = []
        for session in ctx.sessions.list_by_type(SessionType.GROUP):
            entry = build_group_entry(session, activities.get(session.id))
            groups.append(entry)
            recent.append(entry)
        bots: list[EntryData] = []
        ai_sessions = ctx.sessions.list_by_type(SessionType.AI)
        for b in (self.bots.local_bots() if self.bots else []):
            sessions = [
                s for s in ai_sessions
                if s.peer_user_id is not None and (u := ctx.users.get(s.peer_user_id)) and u.name == b.name
            ]
            entry = build_bot_entry(b.name, sessions, activities)
            bots.append(entry)
            recent.append(entry)
        await self.session_list.set_data(contacts, groups, bots, sort_recent_entries(recent))
        if not self.is_attached or not self.query("#total-unread"):
            return
        total = sum(d.unread for d in contacts + groups + bots)
        self.header.query_one("#total-unread", Label).update(badge(total))
        if self.current and self.query("#jump-latest"):
            self.chat_view.set_new_count(self.s.chat.unread_count(self.current.id))

    @on(SessionList.Selected)
    async def _on_entry(self, event: SessionList.Selected) -> None:
        session = self._resolve_entry_session(event.data)
        if session is not None:
            await self.open_session(session)

    def _resolve_entry_session(self, data: EntryData) -> Session | None:
        try:
            if data.kind == "contact":
                if data.session_id is not None:
                    existing = self.s.ctx.sessions.get(data.session_id)
                    if existing is not None:
                        return existing
                user = self.s.ctx.users.get(int(data.ref))
                return self.s.chat.get_or_create_direct(user) if user is not None else None
            if data.kind == "group":
                return self.s.ctx.sessions.get(int(data.ref))
            return self.bots.open_private(data.ref) if self.bots is not None else None
        except DomainError as e:
            self._notify_error(e)
            return None

    @on(SessionList.ContextRequested)
    def handle_sidebar_context(self, event: SessionList.ContextRequested) -> None:
        self.open_entry_context_menu(event.data)

    @work
    async def open_entry_context_menu(self, data: EntryData) -> None:
        session = self._resolve_entry_session(data)
        if session is None:
            return
        if data.kind == "contact" and session.status != SessionStatus.ACTIVE:
            choice = await self._ask(SelectDialog(data.name, [
                (t("info.readd_contact"), "readd_contact"),
                (t("info.delete_direct_session"), "delete_direct_session"),
            ]))
            if choice == "readd_contact":
                self.readd_contact_by_id(int(data.ref))
            elif choice == "delete_direct_session":
                self.delete_local_direct_session_by_id(session.id)
            return
        pin_label = t("list.unpin_session") if session.pinned else t("list.pin_session")
        options = [(pin_label, "pin"), (t("list.notify_settings"), "notify")]
        if data.kind in ("contact", "group"):
            options.append((t("upgrade.remark"), "remark"))
        if data.kind == "contact":
            options.append((t("info.delete_contact"), "delete_contact"))
        choice = await self._ask(SelectDialog(data.name, options))
        if choice == "pin":
            self.toggle_pin_session(session.id)
        elif choice == "notify":
            self.choose_notify_mode(session.id)
        elif choice == "remark":
            if data.kind == "group":
                self._remark_group(session.id)
            else:
                self._remark_contact(int(data.ref))
        elif choice == "delete_contact":
            self.delete_contact_by_id(int(data.ref))

    async def open_session(self, session: Session) -> None:
        self.current = session
        self.remove_class("-sessions-shown")
        self.chat_view.set_class(session.type == SessionType.AI, "-ai")
        self.query_one("#ai-actions").set_class(session.type != SessionType.AI, "-hidden")
        self._show_ai_progress()
        self.chat_view.clear_composer()
        self.chat_view.clear_reply_target()
        self._limit = constant.MESSAGE_PAGE_SIZE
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
        self._limit += constant.MESSAGE_PAGE_SIZE
        await self._reload_messages(keep_position=True)

    async def _clear_current_session(self) -> None:
        self.current = None
        self.session_list.mark_selected(None)
        self.chat_view.set_class(False, "-ai")
        self.query_one("#ai-actions").add_class("-hidden")
        self.chat_view.set_ai_phase("idle")
        self.chat_view.clear_composer()
        self.chat_view.clear_reply_target()
        self.chat_view.set_psk_state("none")
        self.chat_view.set_file_controls(False, False)
        self.chat_view.set_readonly(True, t("chat.placeholder"))
        await self.chat_view.clear()
        self.header.set_e2ee(t("header.no_session"), "none")
        await self.info_panel.show_empty()

    async def _refresh_current(self) -> None:
        if self.current is None:
            return
        session = self.s.ctx.sessions.get(self.current.id)
        if session is None:
            await self._clear_current_session()
            return
        self.current = session
        if session.type == SessionType.DIRECT:
            await self._refresh_direct(session)
        elif session.type == SessionType.GROUP:
            await self._refresh_group(session)
        else:
            await self._refresh_ai(session)

    def _sync_psk_indicators(self, session: Session) -> tuple[str | None, bool]:
        code = self._psk_code(session)
        confirmed = self._psk_confirmed(session)
        active = session.status == SessionStatus.ACTIVE and not self._broker_readonly(session.broker)
        if session.type == SessionType.AI or session.is_local_ai_group:
            self.chat_view.set_psk_state("none")
            return None, False
        if not active:
            self.chat_view.set_psk_state("none")
        elif not session.psk_enabled or not code:
            self.chat_view.set_psk_state("unset")
        elif not confirmed:
            self.chat_view.set_psk_state("wait", code)
        else:
            self.chat_view.set_psk_state("confirmed", code)
        return code, confirmed

    async def _refresh_direct(self, session: Session) -> None:
        peer = self.s.ctx.users.get(session.peer_user_id or 0)
        if peer is None:
            return
        is_active = session.status == SessionStatus.ACTIVE
        presence = self.s.presence.get(peer.id)
        subtitle = t(f"presence.{presence.state}") if is_active else t("chat.readonly")
        readonly, placeholder = self._compose_lock(session)
        self.chat_view.set_header(peer.display_name, subtitle, None)
        self.chat_view.set_readonly(readonly, placeholder)
        self.chat_view.set_file_controls(is_active, is_active and not readonly)
        self.chat_view.set_mention_candidates([])
        code, confirmed = self._sync_psk_indicators(session)
        if not is_active:
            self.header.set_e2ee(t("chat.readonly"), "none")
        elif not code:
            self.header.set_e2ee(t("header.e2ee_psk_unset"), "unverified")
        elif not confirmed:
            self.header.set_e2ee(t("header.e2ee_psk_wait", code=code), "unverified")
        else:
            self.header.set_e2ee(t("header.e2ee_psk_ok", code=code), "verified")
        topics = [(t("info.topic_send"), peer.inbox_topic or "-")]
        cfg = self.s.ctx.config.broker(session.broker)
        if cfg is not None:
            topics.append((t("info.topic_recv"), inbox_topic(cfg.topic_prefix, self.s.me.uuid)))
        await self.info_panel.show_direct(
            peer.display_name, peer.broker, presence, peer.fingerprint,
            code, confirmed, topics, self.s.ctx.transfers.list_by_session(session.id), peer.name,
            active=is_active, pinned=session.pinned, notify_mode=session.notify_mode,
        )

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
        self.chat_view.set_file_controls(False, False)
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
        self.chat_view.set_mention_candidates(candidates)
        code, confirmed = self._sync_psk_indicators(session)
        if session.is_local_ai_group:
            self.header.set_e2ee(t("header.local_ai_group"), "ai")
        elif not code:
            self.header.set_e2ee(t("header.e2ee_psk_unset"), "unverified")
        elif not confirmed:
            self.header.set_e2ee(t("header.e2ee_psk_wait", code=code), "unverified")
        else:
            self.header.set_e2ee(t("header.e2ee_group_ok", version=session.key_version, code=code), "group")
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
                user_id=user.id, name=name, role=t(f"info.role_{member.role}"),
                presence=self._presence_of(user), detail=detail,
                removable=member.role != MemberRole.OWNER and user.id != self.s.me.id,
                editable_bot=member.role == MemberRole.BOT))
        active = session.status == SessionStatus.ACTIVE and (
            session.is_local_ai_group or not self._broker_readonly(session.broker)
        )
        topics = [(t("info.topic_msg"), session.msg_topic),
                  (t("info.topic_announcement"), session.announcement_topic)] if session.topic else []
        await self.info_panel.show_group(
            session.display_name, session.description, owner.name if owner else "?", session.broker,
            session.key_version, code, confirmed, topics, rows,
            session.owner_user_id == self.s.me.id, active,
            self.s.me.fingerprint, [],
            can_add_bot=bool(self.bots and self.bots.local_bots()), original_name=session.name or "?",
            local_ai_group=session.is_local_ai_group, pinned=session.pinned, notify_mode=session.notify_mode,
        )

    async def _refresh_ai(self, session: Session) -> None:
        bot_user = self.s.ctx.users.get(session.peer_user_id or 0)
        cfg = self.bots.get_bot(bot_user.name) if (self.bots and bot_user) else None
        name = bot_user.name if bot_user else "?"
        effort = self.bots.reasoning_effort(session.id) if cfg and self.bots else None
        self.chat_view.set_header(name, session.uuid[:8], None)
        self.chat_view.set_readonly(cfg is None)
        self.chat_view.set_file_controls(False, False)
        self.chat_view.set_psk_state("none")
        self.chat_view.set_mention_candidates([])
        self.header.set_e2ee(f"{constant.TAG_AI} {constant.SYMBOL_MIDDLE_DOT} {cfg.model if cfg else name}", "ai")
        if cfg is not None and self.bots is not None:
            generating = self.bots.is_generating(session.id)
            self.chat_view.set_generating(generating)
            self.query_one("#btn-ai-reasoning", Button).disabled = generating or not reasoning_options(cfg.model, cfg.compatibility)
            self._show_ai_progress()
            await self.info_panel.show_ai(
                name, cfg.model, urlparse(cfg.base_url).hostname or cfg.base_url,
                self.bots.context_messages(session.id), generating,
                reasoning=effort or t("ai.default"), pinned=session.pinned, notify_mode=session.notify_mode,
            )
        else:
            await self.info_panel.show_empty()

    # -------------------------------- events from services -------------------------------- #

    async def handle_event(self, event: UiEvent) -> None:
        match event:
            case AIProgressChanged():
                self._ai_phases[event.session_id] = event.phase
                if self.current and self.current.id == event.session_id:
                    self._show_ai_progress()
            case BrokerStatusChanged():
                self.header.set_broker_status(event.statuses)
                self._schedule_current()
            case MessageDeleted():
                if self.current is not None and event.session_id == self.current.id:
                    await self.chat_view.remove_message(event.message_id)
                self._schedule_lists()
            case MessageChanged():
                if self.current is not None and event.message.session_id == self.current.id:
                    self.chat_view.queue_message(event.message)
                if event.is_new:
                    self._schedule_lists()
                    m = event.message
                    target_session = self.s.ctx.sessions.get(m.session_id)
                    should_alert, is_mention = should_notify_message(
                        target_session, m, self.s.me.id, self.s.me.uuid)
                    viewing_bottom = (
                        self.current is not None and m.session_id == self.current.id
                        and self.app.screen is self and self.app.app_focus and self.chat_view.at_bottom
                    )
                    if should_alert and not viewing_bottom:
                        if is_mention:
                            self._notice_mentions.add(m.session_id)
                        if m.session_id not in self._notice_counts:
                            self.set_timer(2, partial(self._notify_messages, m.session_id))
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
                    notify_terminal(self.app, self.s.ctx.config.app.notification_mode,
                                    t("app.title"), t("notice.new_request"))
                self._pending_count = count
                self.header.set_requests(count)
            case Notice():
                self.app.notify(t(event.key, **event.params), severity=event.level)

    # ---------------------------------------------------------------- sending & message actions

    @on(ChatView.LinkRequested)
    def handle_link_requested(self, event: ChatView.LinkRequested) -> None:
        self.open_external_link(event.url)

    @work
    async def open_external_link(self, url: str) -> None:
        safe = validate_external_url(url)
        if safe is None:
            self.app.notify(t("error.link_unsupported"), severity="warning")
            return
        if await self._ask(ConfirmDialog(t("chat.open_link_confirm", url=safe))):
            try:
                open_url(safe)
            except (OSError, ValueError) as exc:
                self._notify_error(exc)

    @on(ChatView.JumpToMessage)
    def handle_jump_to_message(self, event: ChatView.JumpToMessage) -> None:
        self.jump_to_replied_message(event.target_uuid)

    @work(group="history", exclusive=True)
    async def jump_to_replied_message(self, target_uuid: str) -> None:
        if self.chat_view.highlight_message(target_uuid):
            return
        current = self.current
        if current is None:
            return
        target = self.s.ctx.messages.get_by_uuid(target_uuid)
        if target is None or target.session_id != current.id:
            self.app.notify(t("chat.reply_deleted"), severity="warning")
            return
        messages = self.s.chat.list_messages_until(current.id, target.id, self._limit)
        self._limit = max(self._limit, len(messages))
        more = len(self.s.chat.list_messages(current.id, limit=self._limit + 1)) > self._limit
        await self.chat_view.load(messages, more, keep_position=False, session_id=current.id)
        self.call_after_refresh(lambda: self.chat_view.highlight_message(target_uuid))

    @on(ChatView.MessageAction)
    def handle_message_action(self, event: ChatView.MessageAction) -> None:
        self.run_message_action(event.message_id, event.action)

    @work
    async def run_message_action(self, message_id: int, action: str) -> None:
        message = self.s.ctx.messages.get(message_id)
        if message is None or message.type == MessageType.SYSTEM:
            return
        if action == "menu":
            choice = await self._ask(SelectDialog(t("chat.message_menu_title"), [
                (t("chat.action_copy"), "copy"),
                (t("chat.action_reply"), "reply"),
                (t("chat.action_delete"), "delete"),
            ]))
            if not choice:
                return
            action = choice
        if action == "copy":
            self.app.copy_to_clipboard(message.content)
            self.app.notify(t("notice.copied"))
        elif action == "reply":
            self.chat_view.set_reply_target(message, self._sender_label_for(message.sender_user_id))
        elif action == "delete":
            if await self._ask(ConfirmDialog(t("chat.delete_local_confirm"))):
                try:
                    self.s.chat.delete_local_message(message_id)
                except DomainError as exc:
                    self._notify_error(exc)

    @on(Composer.FilesDropped)
    def handle_files_dropped(self, event: Composer.FilesDropped) -> None:
        self.send_dropped_files(event.paths)

    @work
    async def send_dropped_files(self, paths: list[Path]) -> None:
        session = self.current
        if session is None or session.type != SessionType.DIRECT or session.status != SessionStatus.ACTIVE:
            return
        if not session.psk_enabled:
            self.app.notify(t("error.psk_required"), severity="warning")
            return
        summary = "\n".join(
            f"{constant.SYMBOL_BULLET} {p.name} ({format_size(p.stat().st_size)})" for p in paths if p.is_file()
        )
        if not summary:
            return
        if not await self._ask(ConfirmDialog(t("chat.confirm_send_dropped", files=summary))):
            return
        for path in paths:
            self._last_upload_dir = path.parent
            await self._guard(self.s.files.send_file(session.id, path))

    @on(Composer.Submitted)
    def _on_submit(self, event: Composer.Submitted) -> None:
        self._send(event.text)

    @work(group="send")
    async def _send(self, text: str) -> None:
        session = self.current
        if session is None or not text.strip():
            return
        reply_to = self.chat_view.reply_target.uuid if self.chat_view.reply_target else None
        if session.type == SessionType.AI:
            await self._send_ai(session, text, reply_to=reply_to)
            return
        if session.type == SessionType.DIRECT and not await self._confirm_offline(session):
            return
        mentions: list[str] = []
        if session.type == SessionType.GROUP:
            members = self.s.groups.members(session.id)
            users_by_id = {u.id: u for u, _ in members}
            explicit = self.query_one(Composer).explicit_mentions
            mentions = extract_mentions(text, members, users_by_id, exclude_user_id=self.s.me.id, explicit=explicit)
        self.chat_view.clear_composer()
        self.chat_view.clear_reply_target()
        await self._guard(self.s.chat.send_text(session.id, text, mentions, reply_to=reply_to))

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

    async def _send_ai(self, session: Session, text: str, *, reply_to: str | None = None) -> None:
        bots = self.bots
        if bots is None:
            return
        if bots.is_generating(session.id):
            self.app.notify(t("error.ai_busy"), severity="warning")
            return
        self.chat_view.clear_composer()
        self.chat_view.clear_reply_target()
        self.chat_view.set_generating(True)

        async def run() -> None:
            async for _ in bots.chat(session.id, text, reply_to=reply_to):
                pass

        self._schedule_current()
        try:
            await self._guard(run())
        finally:
            if self.current and self.current.id == session.id:
                self.chat_view.set_generating(bots.is_generating(session.id))
            self._schedule_current()

    async def action_stop_ai(self) -> None:
        if self.chat_view.reply_target is not None:
            self.chat_view.clear_reply_target()
            return
        bots = self.bots
        if bots and self.current and self.current.type == SessionType.AI:
            session_id = self.current.id
            await bots.cancel(session_id)
            if self.current and self.current.id == session_id:
                self.chat_view.set_generating(bots.is_generating(session_id))

    def _show_ai_progress(self) -> None:
        phase = self._ai_phases.get(self.current.id, "idle") if self.current else "idle"
        visible = bool(self.current and self.current.type == SessionType.AI and phase != "idle")
        self.chat_view.set_ai_phase(phase if visible else "idle")

    @work(group="ai-actions", exclusive=True)
    async def action_new_ai_chat(self) -> None:
        bots = self.bots
        session = self.current
        if bots is None or session is None or session.type != SessionType.AI:
            return
        user = self.s.ctx.users.get(session.peer_user_id or 0)
        if user is None:
            return
        await bots.cancel(session.id)
        try:
            await self.open_session(bots.new_private(user.name))
        except DomainError as exc:
            self._notify_error(exc)

    @work(group="ai-actions", exclusive=True)
    async def _ai_history(self) -> None:
        bots = self.bots
        current = self.current
        if bots is None or current is None or current.type != SessionType.AI:
            return
        user = self.s.ctx.users.get(current.peer_user_id or 0)
        if user is None:
            return
        selected_index: int = 0
        scroll_y: float = 0.0
        while True:
            options = []
            for session in bots.private_sessions(user.name):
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
                        bots.rename_private(selected.id, result["title"])
                elif action == "history-delete":
                    if await self._ask(ConfirmDialog(t("ai.delete_confirm", name=selected.name or ""))):
                        await bots.delete_private(selected.id)
                        if self.current and self.current.id == selected.id:
                            await self.open_session(bots.open_private(user.name))
                else:
                    await self.open_session(selected)
                    return
            except DomainError as exc:
                self._notify_error(exc)

    @work(group="ai-actions", exclusive=True)
    async def _ai_context(self) -> None:
        bots = self.bots
        session = self.current
        if bots is None or session is None or session.type != SessionType.AI:
            return
        try:
            current_count = bots.context_messages(session.id)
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
            bots.set_context_messages(session.id, count)
            if self.current and self.current.id == session.id:
                await self._refresh_current()
        except DomainError as exc:
            self._notify_error(exc)

    @work(group="ai-actions", exclusive=True)
    async def _ai_reasoning(self) -> None:
        bots = self.bots
        session = self.current
        if bots is None or session is None or session.type != SessionType.AI:
            return
        user = self.s.ctx.users.get(session.peer_user_id or 0)
        cfg = bots.get_bot(user.name) if user else None
        if cfg is None:
            return
        options = [(t("ai.default"), "default")] + [(value, value) for value in reasoning_options(cfg.model, cfg.compatibility)]
        choice = await self._ask(SelectDialog(t("ai.reasoning_title"), options))
        if choice:
            try:
                bots.set_reasoning_effort(session.id, None if choice == "default" else choice)
                if self.current and self.current.id == session.id:
                    await self._refresh_current()
            except DomainError as exc:
                self._notify_error(exc)

    # -------------------------------- buttons -------------------------------- #

    def on_button_pressed(self, event: Button.Pressed) -> None:
        button_id = event.button.id or ""
        event.stop()
        simple: dict[str, Callable[[], object]] = {
            "info-toggle": self.action_toggle_info,
            "mqtt-status": self._broker_panel, "requests": self.action_requests, "lang-toggle": self._toggle_lang,
            "user-menu": self._user_menu, "btn-file": self.action_upload, "btn-send": self._send_button,
            "btn-remark": self._remark_current, "btn-psk": self._psk, "btn-invite-member": self._invite_member,
            "btn-group-invite": self._group_invite, "btn-announcement": self._announcement,
            "btn-leave": self._leave, "btn-add-bot": self._add_bot,
            "btn-ai-new": self.action_new_ai_chat, "btn-ai-history": self._ai_history,
            "btn-ai-reasoning": self._ai_reasoning, "btn-ai-context": self._ai_context,
            "btn-psk-quick-gen": self.quick_generate_psk, "btn-psk-quick-set": self._psk,
            "btn-psk-verify": self.show_psk_verify_card, "btn-upgrade-broker": self.upgrade_local_group_broker,
            "btn-toggle-pin": self.toggle_pin_current, "btn-notify-mode": self.choose_notify_current,
            "btn-delete-contact": self.delete_current_contact, "btn-readd-contact": self.readd_current_contact,
            "btn-delete-direct-session": self.delete_current_direct_session,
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
            case "cancel":
                self.run_worker(self._guard(self.s.files.cancel_transfer(int(ref))))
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
        new = constant.ZH_CN if i18n.current() == constant.EN_US else constant.EN_US
        i18n.load(new)
        self.s.me.language = new
        self.s.ctx.users.save(self.s.me)
        await self.recompose()
        await self._init_view()

    @work
    async def _user_menu(self) -> None:
        choice = await self._ask(SelectDialog(t("menu.settings_menu", user=self.s.me.name), [
            (t("menu.config_settings"), "config"),
            (t("menu.notification_settings"), "notify"),
            (t("upgrade.layout"), "layout"),
            (t("upgrade.remark"), "remark"),
            (t("menu.change_password"), "password"),
            (t("menu.my_invite"), "invite"),
            (t("menu.quit"), "quit"),
        ]))
        if choice == "config":
            self.open_config_settings("general")
        elif choice == "notify":
            self.open_notification_settings()
        elif choice == "layout":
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
    async def open_config_settings(self, initial_tab: str = "general") -> None:
        result = await self._ask(ConfigSettingsDialog(self.s.ctx.paths.config_file, initial_tab=initial_tab))
        if not result or not result.get("saved"):
            return
        self.s.ctx.config.app.notification_mode = result["notification_mode"]
        self.s.ctx.config.app.max_file_mb = result["max_file_mb"]
        if result.get("restart_required"):
            self.app.notify(t("setup.saved_restart"), severity="warning")
        else:
            self.app.notify(t("setup.saved_applied"))

    @work
    async def open_notification_settings(self) -> None:
        choice = await self._ask(SelectDialog(t("setup.notify_mode_label"), [
            (t("setup.notify_mode_none"), constant.NOTIFY_MODE_NONE),
            (t("setup.notify_mode_bell"), constant.NOTIFY_MODE_BELL),
            (t("setup.notify_mode_osc"), constant.NOTIFY_MODE_OSC),
            (t("setup.notify_mode_both"), constant.NOTIFY_MODE_BOTH),
        ]))
        mode = constant.NOTIFICATION_MODES.get(choice) if choice else None
        if mode is None:
            return
        self.s.ctx.config.app.notification_mode = mode
        try:
            raw = load_raw_config(self.s.ctx.paths.config_file)
            raw.setdefault("app", {})
            raw["app"]["notification_mode"] = mode
            save_raw_config(self.s.ctx.paths.config_file, raw)
            self.app.notify(t("setup.saved_applied"))
        except Exception as exc:  # noqa: BLE001 - config write errors surfaced gracefully
            self._notify_error(exc)

    def toggle_pin_current(self) -> None:
        if self.current is not None:
            self.toggle_pin_session(self.current.id)

    def toggle_pin_session(self, session_id: int) -> None:
        session = self.s.ctx.sessions.get(session_id)
        if session is None:
            return
        try:
            self.s.chat.set_pinned(session_id, not session.pinned)
        except DomainError as exc:
            self._notify_error(exc)

    def choose_notify_current(self) -> None:
        if self.current is not None:
            self.choose_notify_mode(self.current.id)

    @work
    async def choose_notify_mode(self, session_id: int) -> None:
        session = self.s.ctx.sessions.get(session_id)
        if session is None:
            return
        if session.type == SessionType.GROUP:
            options: list[tuple[str, str]] = [
                (t("list.notify_all"), NotifyMode.ALL),
                (t("list.notify_mentions"), NotifyMode.MENTIONS),
                (t("list.notify_mute"), NotifyMode.MUTE),
            ]
        else:
            options = [
                (t("list.notify_all"), NotifyMode.ALL),
                (t("list.notify_mute"), NotifyMode.MUTE),
            ]
        choice = await self._ask(SelectDialog(t("list.notify_settings"), options))
        if choice:
            try:
                self.s.chat.set_notify_mode(session_id, NotifyMode(choice))
            except DomainError as exc:
                self._notify_error(exc)

    @work
    async def quick_generate_psk(self) -> None:
        session = self.current
        if session is None or session.type == SessionType.AI or session.is_local_ai_group:
            return
        raw = os.urandom(32)
        self.app.copy_to_clipboard(raw.hex())
        self.app.notify(t("dialog.psk_copied"))
        if await self._guard(self.s.chat.set_psk(session.id, raw)):
            await self._refresh_current()

    def show_psk_verify_card(self) -> None:
        if self.current is None:
            return
        code = self._psk_code(self.current)
        if code:
            self.app.push_screen(PskVerifyCardDialog(code))

    async def _prompt_configure_broker(self) -> None:
        if await self._ask(ConfirmDialog(t("setup.need_broker_prompt"))):
            self.open_config_settings("brokers")

    @work
    async def upgrade_local_group_broker(self) -> None:
        session = self.current
        if session is None or not session.is_local_ai_group:
            return
        await self._ensure_group_bound_broker(session)

    async def _ensure_group_bound_broker(self, session: Session) -> Session | None:
        if not session.is_local_ai_group:
            return session
        brokers = self.s.ctx.config.enabled_brokers()
        if not brokers:
            await self._prompt_configure_broker()
            return None
        if not await self._ask(ConfirmDialog(t("setup.upgrade_group_prompt"))):
            return None
        broker = await self._choose_broker()
        if broker is None:
            return None
        try:
            upgraded = await self.s.groups.bind_broker(session.id, broker)
        except DomainError as exc:
            self._notify_error(exc)
            return None
        await self._refresh_current()
        return upgraded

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
                if (
                    not constant.MIN_SIDEBAR_LEFT_WIDTH <= left <= constant.MAX_SIDEBAR_LEFT_WIDTH
                    or not constant.MIN_SIDEBAR_RIGHT_WIDTH <= right <= constant.MAX_SIDEBAR_RIGHT_WIDTH
                ):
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
                for view in self.chat_view.query(MessageView):
                    view.info = self._describe(view.message)
                    for label in view.query(".message-sender").results(Label):
                        label.update(view.info.sender_name)
                await self.refresh_lists()
                await self._refresh_current()
            except DomainError as e:
                self._notify_error(e)

    # -------------------------------- actions -------------------------------- #

    @work
    async def action_new_chat(self) -> None:
        if self.current and self.current.type == SessionType.AI:
            self.action_new_ai_chat()
            return
        options = [
            (f"+ {t('dialog.import')}", constant.OPTION_IMPORT),
            (t("upgrade.remark"), constant.OPTION_REMARK),
        ]
        options += [(u.display_name, str(u.id)) for u in self.s.contacts.list_contacts()]
        choice = await self._ask(SelectDialog(t("dialog.contacts_title"), options))
        if choice is None:
            return
        if choice == constant.OPTION_REMARK:
            self._remark_contact()
            return
        if choice != constant.OPTION_IMPORT:
            user = self.s.ctx.users.get(int(choice))
            if user is not None:
                await self.open_session(self.s.chat.get_or_create_direct(user))
            return
        if not self.s.ctx.config.enabled_brokers():
            await self._prompt_configure_broker()
            return
        values = await self._ask(FormDialog(t("dialog.import_title"), [FormField("source", t("dialog.import"))],
                                            t("dialog.import"), t("dialog.import_hint")))
        if not values or not values["source"].strip():
            return
        raw = values["source"].strip().strip('"')
        source: str | Path = raw
        if not raw.startswith(constant.INVITE_URI_SCHEME) and Path(raw).expanduser().is_file():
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
        brokers = self.s.ctx.config.enabled_brokers()
        broker: str | None = None
        if not brokers:
            values = await self._ask(NewGroupDialog(offer_local_ai=False, hint=t("setup.local_ai_group_hint")))
            if not values:
                return
        elif len(brokers) == 1:
            values = await self._ask(NewGroupDialog(offer_local_ai=True))
            if not values:
                return
            broker = None if values.get("local_ai") else brokers[0].name
        else:
            picked = await self._choose_broker(allow_local_ai=True)
            if picked is None:
                return
            broker = None if picked == constant.OPTION_LOCAL_AI else picked
            values = await self._ask(NewGroupDialog(offer_local_ai=False))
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
        picked = await self._ask(FilePickerDialog(self._last_upload_dir, self.s.ctx.paths.tmp_dir))
        if picked is not None:
            self._last_upload_dir = picked.parent
            await self._guard(self.s.files.send_file(session.id, picked))

    @work
    async def action_paste_image(self) -> None:
        session = self.current
        if session is None or session.type != SessionType.DIRECT or session.status != SessionStatus.ACTIVE:
            return
        if not session.psk_enabled:
            self.app.notify(t("error.psk_required"), severity="warning")
            return
        pasted = await asyncio.to_thread(grab_clipboard_upload, self.s.ctx.paths.tmp_dir)
        if pasted is None:
            self.app.notify(t("error.clipboard_no_image"), severity="warning")
            return
        size = format_size(pasted.stat().st_size)
        if await self._ask(ConfirmDialog(t("chat.confirm_send_clipboard", name=pasted.name, size=size))):
            await self._guard(self.s.files.send_file(session.id, pasted))

    @work
    async def action_my_invite(self) -> None:
        if not self.s.ctx.config.enabled_brokers():
            await self._prompt_configure_broker()
            return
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
            permission: BotPermission | None = None
            chosen_alias: str | None = None
            if approve and request.session_id is not None:
                session = self.s.ctx.sessions.get(request.session_id)
                host = self.s.ctx.users.get_by_uuid(request.from_uuid)
                default = BotPermission(allowed_members=[self.s.me.uuid] + ([host.uuid] if host else []))
                suggested = request.bot_alias or (
                    self.s.groups.suggest_bot_alias(session.id, request.bot_name or "bot", host.id)
                    if session is not None and host is not None else ""
                )
                config_res = await self._ask(BotPermissionDialog(
                    request.bot_name or "?", self._member_choices(session), default, alias=suggested))
                if config_res is None:
                    return
                permission, chosen_alias = config_res.permission, config_res.alias
            await self._guard(self.s.groups.approve_bot(request.request_uuid, permission, alias=chosen_alias))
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
                    revealed = await asyncio.to_thread(self.s.ctx.keystore.reveal_psk, session.uuid, values["password"])
                    values.clear()
                    if revealed is None:
                        self.app.notify(t("error.psk_required"), severity="warning")
                    else:
                        await self._ask(RevealedPskDialog(revealed))
                        del revealed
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
        if session.is_local_ai_group:
            session = await self._ensure_group_bound_broker(session)
            if session is None:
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
        if session.is_local_ai_group:
            session = await self._ensure_group_bound_broker(session)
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

    def delete_current_contact(self) -> None:
        if self.current and self.current.type == SessionType.DIRECT and self.current.peer_user_id:
            self.delete_contact_by_id(self.current.peer_user_id)

    @work
    async def delete_contact_by_id(self, user_id: int) -> None:
        user = self.s.ctx.users.get(user_id)
        if user is None or user.type != UserType.CONTACT:
            return
        if not await self._ask(ConfirmDialog(t("dialog.delete_contact_confirm", name=user.display_name))):
            return
        if await self._guard(self.s.contacts.delete_contact(user_id)):
            if self.current and self.current.type == SessionType.DIRECT and self.current.peer_user_id == user_id:
                await self._clear_current_session()
            await self.refresh_lists()

    def readd_current_contact(self) -> None:
        if self.current and self.current.type == SessionType.DIRECT and self.current.peer_user_id:
            self.readd_contact_by_id(self.current.peer_user_id)

    @work
    async def readd_contact_by_id(self, user_id: int) -> None:
        user = self.s.ctx.users.get(user_id)
        if user is None:
            return
        if not await self._ask(ConfirmDialog(t("dialog.readd_contact_confirm", name=user.display_name))):
            return
        try:
            readded = await self.s.contacts.readd_contact(user_id)
        except DomainError as exc:
            self._notify_error(exc)
            return
        self.app.notify(t("notice.contact_requested", name=readded.display_name))
        await self.refresh_lists()
        await self.open_session(self.s.chat.get_or_create_direct(readded))

    def delete_current_direct_session(self) -> None:
        if self.current and self.current.type == SessionType.DIRECT and self.current.status != SessionStatus.ACTIVE:
            self.delete_local_direct_session_by_id(self.current.id)

    @work
    async def delete_local_direct_session_by_id(self, session_id: int) -> None:
        session = self.s.ctx.sessions.get(session_id)
        if session is None or session.type != SessionType.DIRECT or session.status == SessionStatus.ACTIVE:
            return
        peer = self.s.ctx.users.get(session.peer_user_id or 0)
        name = peer.display_name if peer else "?"
        if not await self._ask(ConfirmDialog(t("dialog.delete_direct_session_confirm", name=name))):
            return
        try:
            self.s.contacts.delete_local_direct_session(session_id)
        except DomainError as exc:
            self._notify_error(exc)
            return
        if self.current and self.current.id == session_id:
            await self._clear_current_session()
        await self.refresh_lists()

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
        bots = self.bots
        session = self.current
        if session is None or bots is None:
            return
        choice = await self._ask(SelectDialog(t("dialog.choose_bot"), [(b.name, b.name)
                                                                       for b in bots.local_bots()]))
        if not choice:
            return
        try:
            suggested = self.s.groups.suggest_bot_alias(session.id, choice, self.s.me.id)
        except DomainError as e:
            self._notify_error(e)
            return
        if session.owner_user_id != self.s.me.id:
            values = await self._ask(FormDialog(
                t("dialog.bot_alias_title", bot=choice),
                [FormField("alias", t("dialog.bot_alias_label"), value=suggested)],
                t("dialog.confirm"),
                t("dialog.bot_alias_hint"),
            ))
            if values is None:
                return
            try:
                preferred = normalize_bot_alias(values["alias"]) or suggested
                await bots.request_join(session.id, choice, preferred_alias=preferred)
            except DomainError as e:
                self._notify_error(e)
            return
        try:
            await bots.request_join(session.id, choice)
        except DomainError as e:
            self._notify_error(e)
            return
        bot = self.s.ctx.users.get_by_uuid(bot_uuid(self.s.me.uuid, choice))
        if bot is not None:
            default = BotPermission(allowed_members=[self.s.me.uuid])
            config_res = await self._ask(BotPermissionDialog(
                bot.name, self._member_choices(session), default, alias=suggested))
            if config_res is not None:
                await self._guard(self.s.groups.set_bot(
                    session.id, bot.id, config_res.permission, alias=config_res.alias))

    @work
    async def _remove_member(self, user_id: int) -> None:
        session = self.current
        user = self.s.ctx.users.get(user_id)
        if session is None or user is None:
            return
        label = self._group_bot_display(session, user) if user.type == UserType.BOT else user.name
        if await self._ask(ConfirmDialog(t("dialog.remove_confirm", name=label))):
            await self._guard(self.s.groups.remove(session.id, user_id))

    @work
    async def _bot_permission(self, user_id: int) -> None:
        session = self.current
        if session is None:
            return
        members = self.s.groups.members(session.id)
        users_by_id = {u.id: u for u, _ in members}
        member = next((m for u, m in members if u.id == user_id), None)
        bot = self.s.ctx.users.get(user_id)
        if member is None or bot is None:
            return
        current_alias = effective_bot_alias(bot, member, members, users_by_id)
        config_res = await self._ask(BotPermissionDialog(
            bot.name, self._member_choices(session), member.bot_permission or BotPermission(), alias=current_alias))
        if config_res is not None:
            await self._guard(self.s.groups.set_bot(
                session.id, user_id, config_res.permission, alias=config_res.alias))

