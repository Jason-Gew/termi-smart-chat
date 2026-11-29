# noinspection PyPackageRequirements
from rich.text import Text
from textual import on, work
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.widgets import Button, Input, Label, RichLog, Select, TextArea

from termi_smart_chat.i18n import t
from termi_smart_chat.model import constant
from termi_smart_chat.tui.screens.dialogs import Dialog, SelectDialog
from termi_smart_chat.tui.ui_logging import UiLogBuffer


class LogDetailDialog(Dialog[None]):

    def __init__(self, text: str) -> None:
        super().__init__()
        self.text = text

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog -wide"):
            yield Label(t("upgrade.log_detail"))
            yield TextArea(self.text, read_only=True, soft_wrap=True, id="log-detail-text")
            yield Button(t("dialog.close"), id="close-detail")

    @on(Button.Pressed)
    def close_detail(self) -> None:
        self.dismiss(None)


class LogPanel(Vertical):
    def __init__(self, buffer: UiLogBuffer, **kwargs) -> None:
        super().__init__(**kwargs)
        self.buffer = buffer
        self.cursor = 0
        self.clear_cursor = 0
        self.paused = False
        self.follow = True

    def compose(self) -> ComposeResult:
        with Horizontal(id="log-controls"):
            yield Select(constant.LOG_LEVEL_OPTIONS, value=20, allow_blank=False, id="log-level")
            yield Input(placeholder=t("upgrade.log_filter"), id="log-filter")
            yield Button(t("upgrade.pause"), id="log-pause")
            yield Button(t("upgrade.follow"), id="log-follow")
            yield Button(t("upgrade.clear"), id="log-clear")
            yield Button(t("upgrade.log_detail"), id="log-detail")
            yield Button(constant.SYMBOL_CLOSE, id="log-close")
        yield Label("", id="log-status", markup=False)
        yield RichLog(max_lines=4000, markup=False, highlight=False, auto_scroll=False, wrap=False, id="log-lines")

    def on_mount(self) -> None:
        self.set_interval(0.1, self.flush)

    def flush(self) -> None:
        if self.has_class("-hidden") or self.paused:
            return
        output = self.query_one(RichLog)
        scroll_y = output.scroll_y
        at_end = isinstance(scroll_y, (int, float)) and scroll_y >= output.max_scroll_y - 1
        needle = self.query_one("#log-filter", Input).value.casefold()
        raw_level = self.query_one(Select).value
        level = raw_level if isinstance(raw_level, int) else 20
        for entry in self.buffer.read(self.cursor):
            self.cursor = entry.sequence
            if entry.level < level or needle not in (entry.module + " " + entry.text).casefold():
                continue
            output.write(Text(f"{entry.time} {entry.level_name:<7} {entry.module.rsplit('.', 1)[-1]} | {entry.text}"),
                         scroll_end=self.follow and at_end)
        self.query_one("#log-status", Label).update(t("upgrade.log_status", dropped=self.buffer.dropped))

    @on(Input.Changed, "#log-filter")
    @on(Select.Changed, "#log-level")
    def refilter(self) -> None:
        self.cursor = self.clear_cursor
        self.query_one(RichLog).clear()

    @on(Button.Pressed)
    def controls(self, event: Button.Pressed) -> None:
        event.stop()
        match event.button.id:
            case "log-pause":
                self.paused = not self.paused
                event.button.label = t("upgrade.resume" if self.paused else "upgrade.pause")
            case "log-follow":
                self.paused = False
                self.follow = True
                self.query_one("#log-pause", Button).label = t("upgrade.pause")
                self.query_one(RichLog).scroll_end(animate=False)
            case "log-clear":
                self.clear_cursor = self.cursor = self.buffer.sequence
                self.query_one(RichLog).clear()
            case "log-close":
                self.add_class("-hidden")
            case "log-detail":
                self.show_detail()

    @work
    async def show_detail(self) -> None:
        needle = self.query_one("#log-filter", Input).value.casefold()
        raw_level = self.query_one(Select).value
        level = raw_level if isinstance(raw_level, int) else 20
        entries = [e for e in self.buffer.read(self.clear_cursor, 2000)
                   if e.level >= level and needle in (e.module + " " + e.text).casefold()]
        if not entries:
            return
        selected = await self.app.push_screen_wait(SelectDialog(t("upgrade.log_detail"), [
            (f"{e.time} {e.level_name} {e.module.rsplit('.', 1)[-1]} {e.text[:60]}", str(e.sequence))
            for e in reversed(entries)]))
        if selected:
            entry = next(e for e in entries if str(e.sequence) == selected)
            await self.app.push_screen_wait(LogDetailDialog(
                f"{entry.time} {entry.level_name}\n{entry.module}\n\n{entry.text}"))
