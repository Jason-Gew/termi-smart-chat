import asyncio
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta

from rich.cells import cell_len

from textual import events, on
from textual.app import ComposeResult
from textual.containers import Horizontal, HorizontalGroup, Vertical, VerticalScroll
from textual.message import Message as TMessage
from textual.widgets import Button, Label, Markdown, ProgressBar, Static, TextArea

from termi_smart_chat.i18n import t
from termi_smart_chat.model.file_transfer import FileTransfer, TransferStatus
from termi_smart_chat.model.message import Message, MessageStatus, MessageType
from termi_smart_chat.tui.format import clean_text, format_date, format_size, format_time, system_text
from termi_smart_chat.tui.widgets.file_name import FileName

MENTION_RE = re.compile(r"@([^\s@]*)$")
# 同一发送者、同一天、间隔不超过 1 分钟的普通消息并成一组。
GROUP_GAP = timedelta(minutes=1)


@dataclass
class MessageInfo:
    sender_name: str
    is_self: bool
    is_bot: bool
    transfer: FileTransfer | None = None


Describer = Callable[[Message], MessageInfo]


class AIProgress(Label):
    """A single-line indicator; its timer never touches the message viewport."""

    FRAMES = ("|", "/", "-", "\\")

    def __init__(self, **kwargs) -> None:
        super().__init__("", markup=False, **kwargs)
        self.phase = "idle"
        self._frame = 0
        self._timer = None

    def on_mount(self) -> None:
        self._timer = self.set_interval(0.15, self._advance, pause=self.phase == "idle")

    def set_phase(self, phase: str) -> None:
        if phase == self.phase:
            return
        self.phase = phase
        active = phase != "idle"
        self.set_class(not active, "-hidden")
        if self._timer is not None:
            self._timer.resume() if active else self._timer.pause()
        self._render_phase()

    def _render_phase(self) -> None:
        self.update(f"{self.FRAMES[self._frame]} {t(f'ai.phase_{self.phase}')}" if self.phase != "idle" else "")

    def _advance(self) -> None:
        if self.phase != "idle":
            self._frame = (self._frame + 1) % len(self.FRAMES)
            self._render_phase()

    def on_unmount(self) -> None:
        if self._timer is not None:
            self._timer.stop()


class Composer(TextArea):

    class Submitted(TMessage):
        def __init__(self, text: str) -> None:
            super().__init__()
            self.text = text

    def __init__(self, **kwargs) -> None:
        super().__init__(soft_wrap=True, show_line_numbers=False, highlight_cursor_line=False, **kwargs)
        self.candidates: list[str] = []
        self.suggestions: list[str] = []
        self.candidate_labels: dict[str, str] = {}

    async def _on_key(self, event: events.Key) -> None:
        if event.key == "enter":
            event.stop()
            event.prevent_default()
            if not self.read_only and self.text.strip():
                self.post_message(self.Submitted(self.text))
            return
        if event.key in ("shift+enter", "ctrl+j"):
            event.stop()
            event.prevent_default()
            self.insert("\n")
            return
        if event.key == "tab" and self.suggestions:
            event.stop()
            event.prevent_default()
            self._complete(self.suggestions[0])
            return
        await super()._on_key(event)

    def _before_cursor(self) -> str:
        row, col = self.cursor_location
        return self.document.get_line(row)[:col]

    def update_suggestions(self) -> list[str]:
        match = MENTION_RE.search(self._before_cursor())
        if not match or not self.candidates:
            self.suggestions = []
        else:
            needle = match.group(1).lower()
            self.suggestions = [c for c in self.candidates if c.lower().startswith(needle)
                                or self.candidate_labels.get(c, c).lower().startswith(needle)][:5]
        return self.suggestions

    def _complete(self, name: str) -> None:
        match = MENTION_RE.search(self._before_cursor())
        if not match:
            return
        row, col = self.cursor_location
        start = (row, col - len(match.group(1)))
        self.replace(f"{name} ", start, (row, col))
        self.suggestions = []


class FileCard(Vertical):

    def __init__(self, message: Message, transfer: FileTransfer | None) -> None:
        super().__init__(classes="file-card")
        self._message = message
        self._transfer = transfer

    def compose(self) -> ComposeResult:
        icon = "[IMG]" if self._message.type == MessageType.IMAGE else "[File]"
        with Horizontal(classes="file-summary"):
            yield Label(icon, classes="file-icon")
            yield FileName(self._message.content, classes="file-name")
            yield Label("", classes="file-size")
            yield Button(t("chat.open"), id=f"open-{self._message.id}", classes="file-open")
        yield ProgressBar(show_eta=False, show_percentage=True, classes="file-progress")
        yield Label("", classes="file-state")

    def on_mount(self) -> None:
        self.update_transfer(self._transfer)

    def update_transfer(self, transfer: FileTransfer | None) -> None:
        self._transfer = transfer
        size = self.query_one(".file-size", Label)
        bar = self.query_one(ProgressBar)
        button = self.query_one(".file-open", Button)
        if transfer is None:
            size.update("")
            bar.add_class("-hidden")
            button.add_class("-hidden")
            return
        size.update(format_size(transfer.size_bytes))
        active = transfer.status in (TransferStatus.SENDING, TransferStatus.RECEIVING, TransferStatus.STALLED)
        bar.set_class(not active, "-hidden")
        bar.update(total=max(transfer.chunk_count, 1), progress=transfer.done_chunks)
        button.set_class(transfer.status != TransferStatus.DONE, "-hidden")
        self.set_class(transfer.status == TransferStatus.FAILED, "-failed")
        state = self.query_one(".file-state", Label)
        state.update(t("chat.failed") if transfer.status == TransferStatus.FAILED else "")
        state.set_class(transfer.status != TransferStatus.FAILED, "-hidden")


class MessageBubble(Vertical):
    """Give Markdown containers a finite intrinsic width for short social messages."""

    def __init__(self, view: "MessageView") -> None:
        super().__init__(classes="message-bubble")
        self.view = view

    def get_content_width(self, container, viewport) -> int:
        m = self.view.message
        info = self.view.info
        # 对方：名字、一个 tab（8 列）、时间。自己的消息时间留在气泡右侧。
        gap = 8 if not info.is_self else 1
        meta = (cell_len(info.sender_name) + gap + cell_len(format_time(m.sent_at))
                + cell_len(self.view._status_text()) + 2)
        body = max((cell_len(line) for line in clean_text(m.content).splitlines()), default=0)
        if m.type != MessageType.TEXT:
            body += 24
        return min(88, max(meta, body, 12))

    @property
    def _has_relative_children_width(self) -> bool:
        # Markdown and metadata fill the measured bubble, not the entire row.
        # Textual otherwise expands auto-width containers with relative children.
        return False


class MessageView(HorizontalGroup):

    def __init__(self, message: Message, info: MessageInfo) -> None:
        super().__init__(classes="message")
        self.message = message
        self.info = info
        self._apply_classes()

    def _apply_classes(self) -> None:
        m = self.message
        self.set_class(m.type == MessageType.SYSTEM, "-system")
        self.set_class(self.info.is_self, "-self")
        self.set_class(self.info.is_bot, "-bot")
        self.set_class(m.status == MessageStatus.FAILED, "-failed")
        self.set_class(m.status == MessageStatus.STREAMING, "-streaming")

    def _status_text(self) -> str:
        return {
            MessageStatus.SENDING: t("chat.sending"),
            MessageStatus.FAILED: t("chat.failed"),
            MessageStatus.STREAMING: t("chat.streaming"),
            MessageStatus.INCOMPLETE: t("chat.incomplete"),
        }.get(self.message.status, "")

    def compose(self) -> ComposeResult:
        m = self.message
        if m.type == MessageType.SYSTEM:
            yield Static(system_text(m.content), classes="system-text", markup=False)
            return
        if self.info.is_self:
            yield Static(classes="message-spacer")
        yield from self._bubble()
        if not self.info.is_self:
            yield Static(classes="message-spacer")

    def _bubble(self) -> ComposeResult:
        m = self.message
        with MessageBubble(self):
            with Horizontal(classes="message-meta"):
                yield Label(self.info.sender_name, classes="message-sender", markup=False)
                if self.info.is_self:
                    yield Label(self._status_text(), classes="message-status")
                    yield Label(format_time(m.sent_at), classes="message-time")
                else:
                    yield Label(format_time(m.sent_at), classes="message-time")
                    yield Label(self._status_text(), classes="message-status")
            if m.type == MessageType.TEXT:
                yield Markdown(clean_text(m.content), open_links=False, classes="message-body")
            else:
                yield FileCard(m, self.info.transfer)
            if self.info.is_self:
                yield Button(t("chat.resend"), id=f"resend-{m.id}", classes="resend-button")

    def on_mount(self) -> None:
        self._sync_resend()

    def _sync_resend(self) -> None:
        for button in self.query(".resend-button"):
            button.set_class(self.message.status != MessageStatus.FAILED, "-hidden")

    async def update_message(self, message: Message) -> None:
        old = self.message
        self.message = message
        self._apply_classes()
        if message.type == MessageType.SYSTEM:
            return
        self.query_one(".message-status", Label).update(self._status_text())
        if message.type == MessageType.TEXT and message.content != old.content:
            body = self.query_one(".message-body", Markdown)
            content = clean_text(message.content)
            if message.status == MessageStatus.STREAMING and content.startswith(body.source):
                await body.append(content[len(body.source):])
            else:
                await body.update(content)
        elif message.type == MessageType.TEXT and old.status == MessageStatus.STREAMING and message.status != old.status:
            # Reparse the complete document so trailing reference definitions resolve earlier links.
            await self.query_one(".message-body", Markdown).update(clean_text(message.content))
        self._sync_resend()

    def update_transfer(self, transfer: FileTransfer) -> None:
        for card in self.query(FileCard):
            card.update_transfer(transfer)


class ChatView(Vertical):

    class LoadMore(TMessage):
        pass

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self.describe: Describer | None = None
        self._last_date: str | None = None
        self._can_load_more = False
        self._loading = False
        self.read_ready = False
        self._render_lock = asyncio.Lock()
        self._pending: dict[int, Message] = {}
        self._flush_scheduled = False
        self.session_id: int | None = None

    def compose(self) -> ComposeResult:
        with Horizontal(id="chat-header"):
            yield Label(t("chat.empty"), id="chat-title", markup=False)
            yield Label("", id="chat-subtitle", markup=False)
        with Horizontal(id="ai-actions", classes="-hidden"):
            yield Button(t("ai.new_chat"), id="btn-ai-new", compact=True)
            yield Button(t("ai.history"), id="btn-ai-history", compact=True)
            yield Button(t("ai.reasoning"), id="btn-ai-reasoning", compact=True)
        yield Static("", id="announcement-bar", classes="-hidden", markup=False)
        yield VerticalScroll(id="message-list")
        yield Button(t("upgrade.new_content"), id="jump-latest", classes="-hidden")
        yield Label("", id="mention-bar", classes="-hidden")
        yield AIProgress(id="ai-progress", classes="-hidden")
        with Horizontal(id="composer-row"):
            yield Button(t("chat.file"), id="btn-file")
            yield Composer(id="composer", placeholder=t("chat.placeholder"))
            yield Button(t("chat.send"), id="btn-send", variant="primary")

    def on_mount(self) -> None:
        self.watch(self.query_one("#message-list"), "scroll_y", self._on_scroll, init=False)

    @property
    def at_bottom(self) -> bool:
        scroll = self.query_one("#message-list", VerticalScroll)
        return scroll.scroll_y >= scroll.max_scroll_y - 1

    def set_ai_phase(self, phase: str) -> None:
        self.query_one(AIProgress).set_phase(phase)

    def set_new_count(self, count: int) -> None:
        button = self.query_one("#jump-latest", Button)
        button.label = t("upgrade.new_count", count=count) if count else t("upgrade.new_content")
        button.set_class(self.at_bottom, "-hidden")

    @on(Button.Pressed, "#jump-latest")
    def jump_latest(self, event: Button.Pressed) -> None:
        event.stop()
        self.query_one("#message-list", VerticalScroll).scroll_end(animate=False)
        self.query_one("#jump-latest").add_class("-hidden")

    def _on_scroll(self, value: float) -> None:
        scroll = self.query_one("#message-list", VerticalScroll)
        if self.at_bottom:
            self.query_one("#jump-latest").add_class("-hidden")
        if value <= 0 and scroll.max_scroll_y > 0 and self._can_load_more and not self._loading:
            self._loading = True
            self.post_message(self.LoadMore())

    def set_header(self, title: str, subtitle: str, announcement: str | None) -> None:
        self.query_one("#chat-title", Label).update(clean_text(title))
        detail = self.query_one("#chat-subtitle", Label)
        detail.update(f" | {clean_text(subtitle)}" if subtitle else "")
        detail.set_class(not subtitle, "-hidden")
        bar = self.query_one("#announcement-bar", Static)
        bar.update(f"[{t('chat.notice')}] {clean_text(announcement)}" if announcement else "")
        bar.set_class(not announcement, "-hidden")

    def set_readonly(self, readonly: bool, placeholder: str | None = None) -> None:
        composer = self.query_one(Composer)
        composer.read_only = readonly
        composer.set_class(readonly, "-readonly")
        if placeholder is not None:
            composer.placeholder = placeholder
        send = self.query_one("#btn-send", Button)
        send.disabled = readonly
        send.label = t("chat.send")
        send.variant = "primary"
        send.remove_class("-stop")
        self.query_one("#btn-file", Button).disabled = readonly

    def set_generating(self, generating: bool) -> None:
        """生成中把发送按钮换成停止，结束后恢复发送。"""
        send = self.query_one("#btn-send", Button)
        send.set_class(generating, "-stop")
        if generating:
            send.label = t("ai.stop")
            send.variant = "error"
            send.disabled = False
        else:
            send.label = t("chat.send")
            send.variant = "primary"

    def set_mention_candidates(self, names: list[str], labels: dict[str, str] | None = None) -> None:
        composer = self.query_one(Composer)
        composer.candidates = names
        composer.candidate_labels = labels or {}
        self._update_mention_bar([])

    def _update_mention_bar(self, names: list[str]) -> None:
        bar = self.query_one("#mention-bar", Label)
        labels = self.query_one(Composer).candidate_labels
        bar.update(t("chat.mention_hint", names="  ".join(f"@{labels.get(n, n)}" for n in names)) if names else "")
        bar.set_class(not names, "-hidden")

    @on(TextArea.Changed, "#composer")
    def _on_composer_changed(self, event: TextArea.Changed) -> None:
        composer = self.query_one(Composer)
        lines = min(6, max(3, len(composer.text.splitlines()) + 2))
        row = self.query_one("#composer-row")
        for height in range(3, 7):
            row.set_class(height == lines, f"-height-{height}")
        self._update_mention_bar(composer.update_suggestions())

    def clear_composer(self) -> None:
        composer = self.query_one(Composer)
        composer.clear()
        self._update_mention_bar([])

    def focus_composer(self) -> None:
        self.query_one(Composer).focus()

    def _date_separator(self, message: Message) -> Static | None:
        date = format_date(message.sent_at)
        if date == self._last_date:
            return None
        self._last_date = date
        return Static(date, classes="date-separator")

    def _views(self, messages: list[Message]) -> list:
        assert self.describe is not None
        widgets: list = []
        for message in messages:
            sep = self._date_separator(message)
            if sep is not None:
                widgets.append(sep)
            widgets.append(MessageView(message, self.describe(message)))
        return widgets

    async def load(self, messages: list[Message], can_load_more: bool, keep_position: bool = False,
                   session_id: int | None = None) -> None:
        if session_id != self.session_id:
            self.session_id = session_id
            self._pending.clear()
        async with self._render_lock:
            await self._load(messages, can_load_more, keep_position)

    async def _load(self, messages: list[Message], can_load_more: bool, keep_position: bool) -> None:
        self.read_ready = False
        scroll = self.query_one("#message-list", VerticalScroll)
        scroll.anchor(False)
        anchor = None
        if keep_position:
            first = next(iter(scroll.query(MessageView)), None)
            anchor = first.message.id if first else None
        await scroll.remove_children()
        self._last_date = None
        self._can_load_more = can_load_more
        await scroll.mount_all(self._views(messages))
        self._group_messages()
        if anchor is not None:
            target = next((v for v in scroll.query(MessageView) if v.message.id == anchor), None)
            if target is not None:
                self.call_after_refresh(scroll.scroll_to_widget, target, animate=False, top=True)
        else:
            self.call_after_refresh(scroll.anchor)
        self._loading = False
        self.call_after_refresh(self._ready)

    def _ready(self) -> None:
        self.read_ready = True

    def _group_messages(self) -> None:
        previous = None
        for view in self.query(MessageView):
            m = view.message
            ordinary = m.type == MessageType.TEXT and m.status not in (
                MessageStatus.FAILED, MessageStatus.STREAMING, MessageStatus.INCOMPLETE, MessageStatus.SENDING)
            grouped = False
            if previous is not None and ordinary and not self.has_class("-ai"):
                gap = m.sent_at - previous.sent_at
                grouped = (previous.sender_user_id == m.sender_user_id and
                           format_date(previous.sent_at) == format_date(m.sent_at) and
                           timedelta(0) <= gap <= GROUP_GAP)
            view.set_class(grouped, "-continuation")
            previous = m if ordinary else None

    def _find(self, message_id: int) -> MessageView | None:
        return next((v for v in self.query(MessageView) if v.message.id == message_id), None)

    def queue_message(self, message: Message) -> None:
        """Keep only the latest snapshot; never await Markdown on the app event pump."""
        if self.session_id is not None and message.session_id != self.session_id:
            return
        self._pending[message.id] = message
        self._schedule_flush()

    def _schedule_flush(self) -> None:
        if not self._flush_scheduled:
            self._flush_scheduled = True
            self.set_timer(0.1, lambda: self.run_worker(self._flush_messages(), group="message-render"))

    async def _flush_messages(self) -> None:
        try:
            async with self._render_lock:
                render_session = self.session_id
                while self._pending:
                    if self.session_id != render_session:
                        break
                    message = self._pending.pop(next(iter(self._pending)))
                    if self.session_id is None or message.session_id == self.session_id:
                        await self._upsert_message(message)
                    await asyncio.sleep(0)
        finally:
            self._flush_scheduled = False
            if self._pending:
                self._schedule_flush()

    async def upsert_message(self, message: Message) -> None:
        async with self._render_lock:
            await self._upsert_message(message)

    async def _upsert_message(self, message: Message) -> None:
        scroll = self.query_one("#message-list", VerticalScroll)
        at_bottom = self.at_bottom
        view = self._find(message.id)
        if view is not None:
            await view.update_message(message)
        else:
            await scroll.mount_all(self._views([message]))
        self._group_messages()
        if at_bottom:
            self.call_after_refresh(scroll.anchor)
        else:
            self.query_one("#jump-latest").remove_class("-hidden")

    def update_transfer(self, transfer: FileTransfer) -> None:
        view = self._find(transfer.message_id)
        if view is not None:
            view.update_transfer(transfer)

    async def clear(self) -> None:
        await self.query_one("#message-list", VerticalScroll).remove_children()
        self.set_header(t("chat.empty"), "", None)
        self._last_date = None
