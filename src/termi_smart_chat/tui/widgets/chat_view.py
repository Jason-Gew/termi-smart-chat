import asyncio
from contextlib import suppress
from pathlib import Path
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta

from rich.cells import cell_len

from textual import events, on
from textual.app import ComposeResult
from textual.containers import Horizontal, HorizontalGroup, Vertical, VerticalScroll
from textual.css.query import NoMatches
from textual.message import Message as TMessage
from textual.widgets import Button, Label, Markdown, ProgressBar, Static, TextArea
from textual.widgets._markdown import MarkdownFence

from termi_smart_chat.i18n import t
from termi_smart_chat.model import constant
from termi_smart_chat.model.file_transfer import FileTransfer, TransferDirection, TransferStatus, TransferTransport
from termi_smart_chat.model.message import Message, MessageStatus, MessageType
from termi_smart_chat.tui.format import clean_text, clip_text, format_date, format_size, format_time, system_text
from termi_smart_chat.tui.widgets.file_name import FileName
from termi_smart_chat.ui.viewmodels import MentionCandidate, MessageInfo
from termi_smart_chat.util.clipboard_image import parse_dropped_paths

MENTION_RE = re.compile(r"(?:^|(?<=\s))@([^\s@]*)$")

GROUP_GAP = timedelta(minutes=1)


class CopyableMarkdownFence(MarkdownFence):
    """在代码块右上角提供一键 Copy 按钮的 Markdown 代码块。"""

    def compose(self) -> ComposeResult:
        with Horizontal(classes="code-header"):
            yield Label(self.lexer or "code", classes="code-lang", markup=False)
            yield Static("", classes="code-spacer")
            yield Button(t("dialog.copy"), classes="code-copy")
        yield Label(self._highlighted_code, id="code-content", expand=True)

    def _copy_context(self, block) -> None:
        super()._copy_context(block)
        with suppress(NoMatches):
            self.query_one(".code-lang", Label).update(self.lexer or "code")

    @on(Button.Pressed, ".code-copy")
    def copy_code(self, event: Button.Pressed) -> None:
        event.stop()
        self.app.copy_to_clipboard(self.code)
        self.app.notify(t("notice.copied"))


class ChatMarkdown(Markdown):
    """带代码块一键复制能力的聊天 Markdown 组件；外链交由上层校验确认。"""

    BLOCKS = {**Markdown.BLOCKS, "fence": CopyableMarkdownFence, "code_block": CopyableMarkdownFence}


Describer = Callable[[Message], MessageInfo]


class AIProgress(Label):
    """A single-line indicator; its timer never touches the message viewport."""

    FRAMES = constant.AI_SPINNER_FRAMES

    def __init__(self, **kwargs) -> None:
        super().__init__("", markup=False, **kwargs)
        self.phase = "idle"
        self.label: str | None = None
        self._frame = 0
        self._timer = None

    def on_mount(self) -> None:
        self._timer = self.set_interval(0.15, self._advance, pause=self.phase == "idle")

    def set_phase(self, phase: str, label: str | None = None) -> None:
        if phase == self.phase and label == self.label:
            return
        self.phase = phase
        self.label = label if phase != "idle" else None
        active = phase != "idle"
        self.set_class(not active, "-hidden")
        if self._timer is not None:
            self._timer.resume() if active else self._timer.pause()
        self._render_phase()

    def _render_phase(self) -> None:
        if self.phase == "idle":
            self.update("")
            return
        prefix = f"{self.label} {constant.SYMBOL_MIDDLE_DOT} " if self.label else ""
        self.update(f"{self.FRAMES[self._frame]} {prefix}{t(f'ai.phase_{self.phase}')}")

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

    class FilesDropped(TMessage):
        def __init__(self, paths: list[Path]) -> None:
            super().__init__()
            self.paths = paths

    class MentionStateChanged(TMessage):
        pass

    def __init__(self, **kwargs) -> None:
        super().__init__(soft_wrap=True, show_line_numbers=False, highlight_cursor_line=False, **kwargs)
        self.candidates: list[MentionCandidate] = []
        self.suggestions: list[MentionCandidate] = []
        self.selected_index: int = 0
        self.explicit_mentions: dict[str, str] = {}
        self._cycle_state: tuple[int, int, int, list[MentionCandidate], int] | None = None
        self._applying_completion: bool = False
        self.allow_file_drop: bool = False

    def on_paste(self, event: events.Paste) -> None:
        if self.read_only or not self.allow_file_drop:
            return
        dropped = parse_dropped_paths(event.text)
        if dropped:
            event.stop()
            event.prevent_default()
            self.post_message(self.FilesDropped(dropped))

    def clear_mentions_state(self) -> None:
        self.suggestions = []
        self.selected_index = 0
        self._cycle_state = None
        self.explicit_mentions.clear()

    def _cycle_active(self) -> bool:
        if self._cycle_state is None:
            return False
        row, _start_col, end_col, items, _idx = self._cycle_state
        return bool(items) and self.cursor_location == (row, end_col)

    async def _on_key(self, event: events.Key) -> None:
        if event.key == constant.KEY_ESCAPE and (self.suggestions or self._cycle_state is not None):
            event.stop()
            event.prevent_default()
            self.suggestions = []
            self.selected_index = 0
            self._cycle_state = None
            self.post_message(self.MentionStateChanged())
            return
        if event.key in (constant.KEY_UP, constant.KEY_DOWN) and self.suggestions:
            event.stop()
            event.prevent_default()
            delta = -1 if event.key == constant.KEY_UP else 1
            if self._cycle_active():
                self._cycle_step(delta)
            else:
                self.selected_index = (self.selected_index + delta) % len(self.suggestions)
                self._cycle_state = None
                self.post_message(self.MentionStateChanged())
            return
        if event.key in (constant.KEY_TAB, constant.KEY_SHIFT_TAB):
            delta = -1 if event.key == constant.KEY_SHIFT_TAB else 1
            if self._cycle_active():
                event.stop()
                event.prevent_default()
                self._cycle_step(delta)
                return
            if self.suggestions:
                event.stop()
                event.prevent_default()
                self._complete_selected(enable_cycle=len(self.suggestions) > 1)
                return
        if event.key == constant.KEY_ENTER:
            event.stop()
            event.prevent_default()
            if self.suggestions and not self._cycle_active():
                self._complete_selected(enable_cycle=False)
                return
            self._cycle_state = None
            self.suggestions = []
            self.selected_index = 0
            if not self.read_only and self.text.strip():
                self.post_message(self.Submitted(self.text))
            return
        if event.key == constant.KEY_SHIFT_ENTER:
            event.stop()
            event.prevent_default()
            self._cycle_state = None
            if not self.read_only:
                self.insert("\n")
            return
        if self._cycle_state is not None:
            self._cycle_state = None
            self.suggestions = []
            self.selected_index = 0
            self.post_message(self.MentionStateChanged())
        await super()._on_key(event)

    def _before_cursor(self) -> str:
        row, col = self.cursor_location
        return self.document.get_line(row)[:col]

    def update_suggestions(self) -> list[MentionCandidate]:
        if self._applying_completion:
            return self.suggestions
        self._cycle_state = None
        match = MENTION_RE.search(self._before_cursor())
        if not match or not self.candidates:
            self.suggestions = []
            self.selected_index = 0
        else:
            needle = match.group(1).casefold()
            if not needle:
                matched = list(self.candidates)
            else:
                starts = [
                    c for c in self.candidates
                    if c.handle.casefold().startswith(needle) or c.label.casefold().startswith(needle)
                ]
                seen = {c.uuid for c in starts}
                contains = [
                    c for c in self.candidates
                    if c.uuid not in seen
                    and (needle in c.handle.casefold() or needle in c.label.casefold()
                         or (c.search and needle in c.search))
                ]
                matched = starts + contains
            self.suggestions = matched[:6]
            if self.selected_index >= len(self.suggestions):
                self.selected_index = 0
        return self.suggestions

    def _complete_selected(self, *, enable_cycle: bool) -> None:
        match = MENTION_RE.search(self._before_cursor())
        if not match or not self.suggestions:
            return
        items = list(self.suggestions)
        idx = min(self.selected_index, len(items) - 1)
        chosen = items[idx]
        row, col = self.cursor_location
        start_col = col - len(match.group(1))
        inserted = f"{chosen.handle} "
        self._applying_completion = True
        try:
            self.replace(inserted, (row, start_col), (row, col))
        finally:
            self._applying_completion = False
        self.explicit_mentions[chosen.handle] = chosen.uuid
        if enable_cycle and len(items) > 1:
            self._cycle_state = (row, start_col, start_col + len(inserted), items, idx)
            self.suggestions = items
            self.selected_index = idx
        else:
            self._cycle_state = None
            self.suggestions = []
            self.selected_index = 0
        self.post_message(self.MentionStateChanged())

    def _cycle_step(self, delta: int) -> None:
        if self._cycle_state is None:
            return
        row, start_col, end_col, items, idx = self._cycle_state
        prev = items[idx]
        next_idx = (idx + delta) % len(items)
        chosen = items[next_idx]
        inserted = f"{chosen.handle} "
        self._applying_completion = True
        try:
            self.replace(inserted, (row, start_col), (row, end_col))
        finally:
            self._applying_completion = False
        if f"@{prev.handle}" not in self.text:
            self.explicit_mentions.pop(prev.handle, None)
        self.explicit_mentions[chosen.handle] = chosen.uuid
        self._cycle_state = (row, start_col, start_col + len(inserted), items, next_idx)
        self.suggestions = items
        self.selected_index = next_idx
        self.post_message(self.MentionStateChanged())


def _transport_badge(transport: TransferTransport) -> str:
    return {
        TransferTransport.P2P_QUIC: "[P2P]",
        TransferTransport.P2P_TURN: "[TURN]",
        TransferTransport.MQTT_INLINE: "[MQTT]",
        TransferTransport.MQTT: "[MQTT]",
    }.get(transport, "")


def _format_speed(speed_bps: float | None) -> str:
    if speed_bps is None or speed_bps <= 0:
        return ""
    if speed_bps >= 1024 * 1024:
        return f"{speed_bps / (1024 * 1024):.1f} MB/s"
    if speed_bps >= 1024:
        return f"{speed_bps / 1024:.0f} KB/s"
    return f"{speed_bps:.0f} B/s"


class FileCard(Vertical):

    def __init__(self, message: Message, transfer: FileTransfer | None) -> None:
        super().__init__(classes="file-card")
        self._message = message
        self._transfer = transfer

    def compose(self) -> ComposeResult:
        icon = constant.BADGE_IMAGE if self._message.type == MessageType.IMAGE else constant.BADGE_FILE
        with Horizontal(classes="file-summary"):
            yield Label(icon, classes="file-icon")
            yield FileName(self._message.content, classes="file-name")
            yield Label("", classes="file-size")
            yield Button(t("chat.accept_transfer"), id=f"accept-{self._message.id}", classes="file-accept")
            yield Button(t("chat.reject_transfer"), id=f"reject-{self._message.id}", classes="file-reject -danger")
            yield Button(t("chat.cancel_transfer"), id=f"cancel-{self._message.id}", classes="file-cancel -danger")
            yield Button(t("chat.open"), id=f"open-{self._message.id}", classes="file-open")
        yield ProgressBar(show_eta=False, show_percentage=True, classes="file-progress")
        yield Label("", classes="file-state")

    def on_mount(self) -> None:
        self.update_transfer(self._transfer)

    def update_transfer(self, transfer: FileTransfer | None, *, speed_bps: float | None = None) -> None:
        self._transfer = transfer
        size = self.query_one(".file-size", Label)
        bar = self.query_one(ProgressBar)
        accept_btn = self.query_one(".file-accept", Button)
        reject_btn = self.query_one(".file-reject", Button)
        cancel_btn = self.query_one(".file-cancel", Button)
        button = self.query_one(".file-open", Button)
        if transfer is None:
            size.update("")
            bar.add_class("-hidden")
            accept_btn.add_class("-hidden")
            reject_btn.add_class("-hidden")
            cancel_btn.add_class("-hidden")
            button.add_class("-hidden")
            return
        badge = _transport_badge(transfer.transport)
        size_text = format_size(transfer.size_bytes)
        speed_text = _format_speed(speed_bps)
        meta_parts = [size_text]
        if badge:
            meta_parts.append(badge)
        if speed_text and transfer.status in (TransferStatus.SENDING, TransferStatus.RECEIVING):
            meta_parts.append(speed_text)
        size.update(" ".join(meta_parts))

        pending_accept = (
            transfer.status == TransferStatus.PENDING_ACCEPT
            and transfer.direction == TransferDirection.RECEIVE
        )
        active = transfer.status in (TransferStatus.SENDING, TransferStatus.RECEIVING, TransferStatus.STALLED)
        bar.set_class(not active, "-hidden")
        accept_btn.set_class(not pending_accept, "-hidden")
        reject_btn.set_class(not pending_accept, "-hidden")
        cancel_btn.set_class(not active, "-hidden")
        bar.update(total=max(transfer.chunk_count, 1), progress=transfer.done_chunks)
        button.set_class(transfer.status != TransferStatus.DONE, "-hidden")
        failed_or_cancelled = transfer.status in (TransferStatus.FAILED, TransferStatus.CANCELLED)
        self.set_class(failed_or_cancelled, "-failed")
        state = self.query_one(".file-state", Label)
        if pending_accept:
            state.update(t("chat.awaiting_accept"))
            state.remove_class("-hidden")
        elif transfer.status == TransferStatus.CANCELLED:
            state.update(t("chat.cancelled"))
            state.remove_class("-hidden")
        elif transfer.status == TransferStatus.FAILED:
            state.update(t("chat.failed"))
            state.remove_class("-hidden")
        else:
            state.update("")
            state.add_class("-hidden")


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
        quote = 0
        if m.reply_to_uuid:
            quote = cell_len(self.view.quote_label()) + 2
        return min(88, max(meta, body, quote, 12))

    @property
    def _has_relative_children_width(self) -> bool:
        # Markdown and metadata fill the measured bubble, not the entire row.
        # Textual otherwise expands auto-width containers with relative children.
        return False


class MessageView(HorizontalGroup):

    class ActionRequested(TMessage):
        def __init__(self, message_id: int, action: str) -> None:
            super().__init__()
            self.message_id = message_id
            self.action = action

    class QuoteClicked(TMessage):
        def __init__(self, target_uuid: str) -> None:
            super().__init__()
            self.target_uuid = target_uuid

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

    def quote_label(self) -> str:
        if self.info.reply_deleted or not self.info.reply_preview:
            return f"{constant.SYMBOL_REPLY} {t('chat.reply_deleted')}"
        return t("chat.reply_quote", name=self.info.reply_sender or "?",
                 preview=clip_text(self.info.reply_preview, 44))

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
                with Horizontal(classes="message-actions"):
                    yield Button(t("chat.action_copy"), classes="msg-action msg-act-copy")
                    yield Button(t("chat.action_reply"), classes="msg-action msg-act-reply")
                    yield Button(t("chat.action_delete"), classes="msg-action msg-act-delete -danger")
            if m.reply_to_uuid:
                yield Button(self.quote_label(), classes="reply-quote")
            if m.type == MessageType.TEXT:
                yield ChatMarkdown(clean_text(m.content), open_links=False, classes="message-body")
            else:
                yield FileCard(m, self.info.transfer)
            if self.info.is_self:
                yield Button(t("chat.resend"), id=f"resend-{m.id}", classes="resend-button")

    def on_mount(self) -> None:
        self._sync_resend()

    def on_mouse_down(self, event: events.MouseDown) -> None:
        if event.button == 3 and self.message.type != MessageType.SYSTEM:
            event.stop()
            self.post_message(self.ActionRequested(self.message.id, "menu"))

    @on(Button.Pressed, ".msg-act-copy")
    def handle_copy_action(self, event: Button.Pressed) -> None:
        event.stop()
        self.post_message(self.ActionRequested(self.message.id, "copy"))

    @on(Button.Pressed, ".msg-act-reply")
    def handle_reply_action(self, event: Button.Pressed) -> None:
        event.stop()
        self.post_message(self.ActionRequested(self.message.id, "reply"))

    @on(Button.Pressed, ".msg-act-delete")
    def handle_delete_action(self, event: Button.Pressed) -> None:
        event.stop()
        self.post_message(self.ActionRequested(self.message.id, "delete"))

    @on(Button.Pressed, ".reply-quote")
    def handle_quote_clicked(self, event: Button.Pressed) -> None:
        event.stop()
        if self.message.reply_to_uuid:
            self.post_message(self.QuoteClicked(self.message.reply_to_uuid))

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

    def update_transfer(self, transfer: FileTransfer, *, speed_bps: float | None = None) -> None:
        for card in self.query(FileCard):
            card.update_transfer(transfer, speed_bps=speed_bps)


class ChatView(Vertical):

    class LoadMore(TMessage):
        pass

    class LinkRequested(TMessage):
        def __init__(self, url: str) -> None:
            super().__init__()
            self.url = url

    class JumpToMessage(TMessage):
        def __init__(self, target_uuid: str) -> None:
            super().__init__()
            self.target_uuid = target_uuid

    class MessageAction(TMessage):
        def __init__(self, message_id: int, action: str) -> None:
            super().__init__()
            self.message_id = message_id
            self.action = action

    class ReplyCleared(TMessage):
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
        self.reply_target: Message | None = None

    def compose(self) -> ComposeResult:
        with Horizontal(id="chat-header"):
            yield Label(t("chat.empty"), id="chat-title", markup=False)
            yield Label("", id="chat-subtitle", markup=False)
        with Horizontal(id="ai-actions", classes="-hidden"):
            yield Button(t("ai.new_chat"), id="btn-ai-new", compact=True)
            yield Button(t("ai.history"), id="btn-ai-history", compact=True)
            yield Button(t("ai.reasoning"), id="btn-ai-reasoning", compact=True)
        yield Static("", id="announcement-bar", classes="-hidden", markup=False)
        with Horizontal(id="psk-status-bar", classes="-hidden"):
            yield Label("", id="psk-status-text", markup=False)
            yield Button(t("chat.psk_verify_card"), id="btn-psk-verify", classes="-hidden")
        yield VerticalScroll(id="message-list")
        with Vertical(id="psk-guide-card", classes="-hidden"):
            yield Label(t("chat.psk_guide_title"), id="psk-guide-title", markup=False)
            yield Static(t("chat.psk_guide_desc"), id="psk-guide-desc", markup=False)
            with Horizontal(id="psk-guide-actions"):
                yield Button(t("chat.psk_quick_gen"), id="btn-psk-quick-gen", variant="primary")
                yield Button(t("chat.psk_quick_set"), id="btn-psk-quick-set")
        yield Button(t("upgrade.new_content"), id="jump-latest", classes="-hidden")
        yield Label("", id="mention-bar", classes="-hidden", markup=False)
        yield AIProgress(id="ai-progress", classes="-hidden")
        with Horizontal(id="reply-bar", classes="-hidden"):
            yield Label("", id="reply-bar-text", markup=False)
            yield Button(constant.SYMBOL_CLOSE, id="reply-cancel")
        with Horizontal(id="composer-row"):
            yield Button(t("chat.file"), id="btn-file")
            yield Composer(id="composer", placeholder=t("chat.placeholder"))
            yield Button(t("chat.send"), id="btn-send", variant="primary")

    @on(Markdown.LinkClicked)
    def handle_markdown_link(self, event: Markdown.LinkClicked) -> None:
        event.stop()
        self.post_message(self.LinkRequested(event.href))

    @on(MessageView.QuoteClicked)
    def handle_quote_clicked(self, event: MessageView.QuoteClicked) -> None:
        event.stop()
        self.post_message(self.JumpToMessage(event.target_uuid))

    @on(MessageView.ActionRequested)
    def handle_message_action(self, event: MessageView.ActionRequested) -> None:
        event.stop()
        self.post_message(self.MessageAction(event.message_id, event.action))

    @on(Button.Pressed, "#reply-cancel")
    def handle_reply_cancel(self, event: Button.Pressed) -> None:
        event.stop()
        self.clear_reply_target()
        self.post_message(self.ReplyCleared())

    def set_psk_state(self, state: str, check_code: str | None = None) -> None:
        """更新强制 PSK 三态提示条与空态直达引导卡（none / unset / wait / confirmed）。"""
        bar = self.query_one("#psk-status-bar")
        bar_text = self.query_one("#psk-status-text", Label)
        verify_btn = self.query_one("#btn-psk-verify", Button)
        guide = self.query_one("#psk-guide-card")
        bar.remove_class("-unset", "-wait")
        if state == "unset":
            bar.remove_class("-hidden")
            bar.add_class("-unset")
            bar_text.update(t("chat.psk_status_unset"))
            verify_btn.add_class("-hidden")
            guide.remove_class("-hidden")
        elif state == "wait":
            bar.remove_class("-hidden")
            bar.add_class("-wait")
            bar_text.update(t("chat.psk_status_wait", code=check_code or "-"))
            verify_btn.set_class(not check_code, "-hidden")
            guide.add_class("-hidden")
        else:
            bar.add_class("-hidden")
            verify_btn.add_class("-hidden")
            guide.add_class("-hidden")

    def set_file_controls(self, visible: bool, enabled: bool) -> None:
        btn = self.query_one("#btn-file", Button)
        btn.set_class(not visible, "-hidden")
        btn.disabled = not (visible and enabled)
        self.query_one(Composer).allow_file_drop = bool(visible and enabled)

    def set_reply_target(self, message: Message | None, sender_name: str = "") -> None:
        self.reply_target = message
        bar = self.query_one("#reply-bar")
        if message is None:
            bar.add_class("-hidden")
            self.query_one("#reply-bar-text", Label).update("")
            return
        preview = clip_text(message.content, 60)
        self.query_one("#reply-bar-text", Label).update(t("chat.replying_to", name=sender_name, preview=preview))
        bar.remove_class("-hidden")
        self.focus_composer()

    def clear_reply_target(self) -> None:
        self.set_reply_target(None)

    async def remove_message(self, message_id: int) -> None:
        async with self._render_lock:
            view = self._find(message_id)
            if view is not None:
                await view.remove()
                self._group_messages()
                if not self.query(MessageView):
                    for spacer in self.query("#message-tail-spacer"):
                        await spacer.remove()

    def highlight_message(self, target_uuid: str) -> bool:
        target = next((v for v in self.query(MessageView) if v.message.uuid == target_uuid), None)
        if target is None:
            return False
        scroll = self.query_one("#message-list", VerticalScroll)
        scroll.scroll_to_widget(target, animate=False, top=True)
        target.add_class("-highlight-jump")
        self.set_timer(1.5, lambda v=target: v.remove_class("-highlight-jump") if v.is_attached else None)
        return True

    def on_mount(self) -> None:
        self.watch(self.query_one("#message-list"), "scroll_y", self._on_scroll, init=False)

    @property
    def at_bottom(self) -> bool:
        scroll = self.query_one("#message-list", VerticalScroll)
        scroll_y = scroll.scroll_y
        return isinstance(scroll_y, (int, float)) and scroll_y >= scroll.max_scroll_y - 1

    def set_ai_phase(self, phase: str, label: str | None = None) -> None:
        self.query_one(AIProgress).set_phase(phase, label)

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
        if value <= 0 < scroll.max_scroll_y and self._can_load_more and not self._loading:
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

    def set_mention_candidates(self, candidates: list[MentionCandidate]) -> None:
        composer = self.query_one(Composer)
        composer.candidates = candidates
        composer.suggestions = []
        composer.selected_index = 0
        composer._cycle_state = None
        self._update_mention_bar()

    def _update_mention_bar(self) -> None:
        composer = self.query_one(Composer)
        bar = self.query_one("#mention-bar", Label)
        items = composer.suggestions
        if not items:
            bar.update("")
            bar.add_class("-hidden")
            return
        idx = min(composer.selected_index, len(items) - 1)
        rendered = [
            f"[{constant.POINT_RIGHT_SMALL} @{c.label}]" if i == idx else f"@{c.label}"
            for i, c in enumerate(items)
        ]
        bar.update(t("chat.mention_hint", names="  ".join(rendered)))
        bar.remove_class("-hidden")

    @on(Composer.MentionStateChanged)
    def _on_mention_state_changed(self, event: Composer.MentionStateChanged) -> None:
        event.stop()
        self._update_mention_bar()

    @on(TextArea.Changed, "#composer")
    def _on_composer_changed(self, event: TextArea.Changed) -> None:
        composer = self.query_one(Composer)
        lines = min(6, max(3, len(composer.text.splitlines()) + 2))
        row = self.query_one("#composer-row")
        for height in range(3, 7):
            row.set_class(height == lines, f"-height-{height}")
        composer.update_suggestions()
        self._update_mention_bar()

    def clear_composer(self) -> None:
        composer = self.query_one(Composer)
        composer.clear()
        composer.clear_mentions_state()
        self._update_mention_bar()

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
        views = self._views(messages)
        if views:
            views.append(Static("", id="message-tail-spacer"))
        await scroll.mount_all(views)
        self._group_messages()
        if anchor is not None:
            target = next((v for v in scroll.query(MessageView) if v.message.id == anchor), None)
            if target is not None:
                self.call_after_refresh(lambda: scroll.scroll_to(y=target.virtual_region.y, animate=False, immediate=True))
        else:
            self.call_after_refresh(scroll.anchor)
        self.call_after_refresh(self._ready)

    def _ready(self) -> None:
        self._loading = False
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
            new_views = self._views([message])
            spacer = next(iter(scroll.query("#message-tail-spacer")), None)
            if spacer is not None:
                await scroll.mount(*new_views, before=spacer)
            else:
                await scroll.mount_all([*new_views, Static("", id="message-tail-spacer")])
        self._group_messages()
        if at_bottom:
            self.call_after_refresh(scroll.anchor)
        else:
            self.query_one("#jump-latest").remove_class("-hidden")

    def update_transfer(self, transfer: FileTransfer, *, speed_bps: float | None = None) -> None:
        view = self._find(transfer.message_id)
        if view is not None:
            view.update_transfer(transfer, speed_bps=speed_bps)

    async def clear(self) -> None:
        await self.query_one("#message-list", VerticalScroll).remove_children()
        self.set_header(t("chat.empty"), "", None)
        self._last_date = None
