import base64
import binascii
import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from rich.text import Text

from textual import events, on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Checkbox, Input, Label, OptionList, SelectionList, Static, TextArea
from textual.widgets.option_list import Option

from termi_smart_chat.i18n import t
from termi_smart_chat.model.broker import BrokerStatus
from termi_smart_chat.model.journal import PendingRequest, PendingType
from termi_smart_chat.model.sessions import BotPermission
from termi_smart_chat.service.encryption import psk_check_code
from termi_smart_chat.tui.format import format_local
from termi_smart_chat.util.qr import save_qr_png
from termi_smart_chat.util.time import utc_now


class Dialog[T](ModalScreen[T]):
    BINDINGS = [Binding("escape", "cancel", show=False)]

    def action_cancel(self) -> None:
        self.dismiss(None)


def _buttons(*buttons: Button) -> Horizontal:
    return Horizontal(*buttons, classes="dialog-buttons")


class ConfirmDialog(Dialog[bool]):

    def __init__(self, message: str, title: str = "") -> None:
        super().__init__()
        self._message = message
        self._title = title

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            if self._title:
                yield Label(self._title, classes="dialog-title", markup=False)
            yield Static(self._message, classes="dialog-body", markup=False)
            yield _buttons(Button(t("dialog.confirm"), id="ok", variant="primary"),
                           Button(t("dialog.cancel"), id="cancel"))

    @on(Button.Pressed)
    def _pressed(self, event: Button.Pressed) -> None:
        self.dismiss(event.button.id == "ok")


@dataclass
class FormField:
    id: str
    label: str
    password: bool = False
    value: str = ""
    placeholder: str = ""


class FormDialog(Dialog[dict[str, str]]):

    def __init__(self, title: str, fields: list[FormField], submit: str, hint: str = "") -> None:
        super().__init__()
        self._title = title
        self._fields = fields
        self._submit = submit
        self._hint = hint

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Label(self._title, classes="dialog-title", markup=False)
            if self._hint:
                yield Static(self._hint, classes="dialog-hint", markup=False)
            for field in self._fields:
                yield Label(field.label, classes="field-label", markup=False)
                yield Input(value=field.value, placeholder=field.placeholder, password=field.password,
                            id=f"field-{field.id}", classes="dialog-input")
            yield _buttons(Button(self._submit, id="ok", variant="primary"), Button(t("dialog.cancel"), id="cancel"))

    def _values(self) -> dict[str, str]:
        return {f.id: self.query_one(f"#field-{f.id}", Input).value for f in self._fields}

    @on(Input.Submitted)
    def _submitted(self) -> None:
        self.dismiss(self._values())

    @on(Button.Pressed)
    def _pressed(self, event: Button.Pressed) -> None:
        self.dismiss(self._values() if event.button.id == "ok" else None)


class SelectDialog(Dialog[str]):

    def __init__(self, title: str, options: list[tuple[str, str]], *, wide: bool = False) -> None:
        super().__init__()
        self._title = title
        self._options = options
        self._wide = wide

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog -wide" if self._wide else "dialog"):
            yield Label(self._title, classes="dialog-title", markup=False)
            yield OptionList(*(Option(Text(label), id=value) for label, value in self._options), id="select-options")
            yield _buttons(Button(t("dialog.cancel"), id="cancel"))

    @on(OptionList.OptionSelected)
    def _selected(self, event: OptionList.OptionSelected) -> None:
        self.dismiss(event.option.id)

    @on(Button.Pressed, "#cancel")
    def _cancel(self) -> None:
        self.dismiss(None)


class AIHistoryList(OptionList):
    """Keep selection separate from activation, only for conversation history."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._clicked_option: int | None = None

    async def _on_click(self, event: events.Click) -> None:
        event.stop()
        event.prevent_default()
        if event.button != 1:
            return
        index = event.style.meta.get("option")
        if index is None or self.get_option_at_index(index).disabled:
            self._clicked_option = None
            return
        previous = self._clicked_option
        self._clicked_option = index
        self.highlighted = index
        self.focus()
        if event.chain == 2 and previous == index:
            self.action_select()


class AIHistoryDialog(SelectDialog):
    """Enter opens the selected conversation; buttons manage the highlighted row."""

    BINDINGS = [Binding("delete", "delete_selected", show=False)]

    def __init__(self, *args, selected_index: int = 0, scroll_y: float = 0, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.selected_index = selected_index
        self.saved_scroll_y = scroll_y

    def on_mount(self) -> None:
        options = self.query_one(AIHistoryList)
        options.highlighted = min(self.selected_index, len(self._options) - 1) if self._options else None
        options.focus()
        self.call_after_refresh(options.scroll_to, y=self.saved_scroll_y, animate=False, force=True)

    def action_delete_selected(self) -> None:
        self._manage_selected("history-delete")

    def _manage_selected(self, action: str) -> None:
        options = self.query_one(AIHistoryList)
        if options.highlighted is not None:
            self.selected_index = options.highlighted
            self.saved_scroll_y = options.scroll_y
            selected = options.get_option_at_index(options.highlighted).id
            self.dismiss(f"{action}:{selected}")

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog -wide"):
            yield Label(self._title, classes="dialog-title", markup=False)
            yield AIHistoryList(*(Option(Text(label), id=value) for label, value in self._options), id="select-options")
            yield Label(t("ai.history_hint"), classes="dialog-hint", markup=False)
            yield _buttons(Button(t("ai.rename"), id="history-rename", disabled=not self._options),
                           Button(t("ai.delete"), id="history-delete", variant="error", disabled=not self._options),
                           Button(t("dialog.close"), id="cancel"))

    @on(Button.Pressed, "#history-rename")
    @on(Button.Pressed, "#history-delete")
    def _manage(self, event: Button.Pressed) -> None:
        event.stop()
        self._manage_selected(event.button.id or "")


def _open_path(path: Path) -> None:
    if sys.platform == "win32":
        os.startfile(path)
    else:
        subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", str(path)])


class InviteDialog(Dialog[None]):
    """先展示完整邀请文本和复制。二维码图片只在按下生成按钮后写入并打开。"""

    def __init__(self, title: str, text: str, save_dir: Path) -> None:
        super().__init__()
        self._title = title
        self._text = text
        self._save_dir = save_dir

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog -wide -invite"):
            yield Label(self._title, classes="dialog-title", markup=False)
            yield Static(t("dialog.invite_hint"), classes="dialog-hint", markup=False)
            yield TextArea(self._text, read_only=True, soft_wrap=True, show_line_numbers=False, id="invite-text")
            yield Label("", id="invite-status", classes="-hidden", markup=False)
            yield _buttons(Button(t("dialog.copy"), id="copy", variant="primary"),
                           Button(t("dialog.gen_qr"), id="gen-qr"),
                           Button(t("dialog.close"), id="cancel"))

    def on_mount(self) -> None:
        self.query_one("#invite-text", TextArea).focus()

    def _set_status(self, text: str) -> None:
        status = self.query_one("#invite-status", Label)
        status.update(text)
        status.remove_class("-hidden")

    def _save_png(self) -> None:
        path = None
        try:
            path = save_qr_png(self._text, self._save_dir / f"invite-{utc_now().strftime('%Y%m%d%H%M%S%f')}.png")
            self._set_status(t("dialog.saved", path=path))
            _open_path(path)
        except OSError:
            self._set_status(t("upgrade.open_failed", path=path or "-"))

    @on(Button.Pressed)
    def _pressed(self, event: Button.Pressed) -> None:
        event.stop()
        if event.button.id == "copy":
            self.app.copy_to_clipboard(self._text)
            self.app.notify(t("dialog.invite_copied"))
        elif event.button.id == "gen-qr":
            self._save_png()
        else:
            self.dismiss(None)


class PendingDialog(Dialog[tuple[PendingRequest, str]]):
    """返回 (请求, approve/reject)。"""

    def __init__(self, requests: list[PendingRequest]) -> None:
        super().__init__()
        self._requests = requests

    def _describe(self, r: PendingRequest) -> str:
        if r.type == PendingType.CONTACT:
            return t("dialog.pending_contact", name=r.from_name, fingerprint=r.fingerprint or "-")
        if r.type == PendingType.GROUP_JOIN:
            return t("dialog.pending_group", name=r.from_name, group=r.group_name or "-",
                     fingerprint=r.fingerprint or "-")
        return t("dialog.pending_bot", name=r.from_name, bot=r.bot_name or "-", group=r.group_name or "-")

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog -wide"):
            yield Label(t("dialog.pending_title"), classes="dialog-title")
            with VerticalScroll(id="pending-list"):
                if not self._requests:
                    yield Static(t("dialog.no_pending"), classes="dialog-body")
                for i, r in enumerate(self._requests):
                    with Vertical(classes="pending-item"):
                        yield Static(self._describe(r), classes="dialog-body", markup=False)
                        yield Label(format_local(r.received_at), classes="dialog-hint")
                        yield _buttons(Button(t("dialog.approve"), id=f"approve-{i}", variant="primary"),
                                       Button(t("dialog.reject"), id=f"reject-{i}", classes="-danger"))
            yield _buttons(Button(t("dialog.close"), id="cancel"))

    @on(Button.Pressed)
    def _pressed(self, event: Button.Pressed) -> None:
        button_id = event.button.id or ""
        if button_id == "cancel":
            self.dismiss(None)
            return
        action, _, index = button_id.partition("-")
        self.dismiss((self._requests[int(index)], action))


class BotPermissionDialog(Dialog[BotPermission]):

    def __init__(self, bot_name: str, members: list[tuple[str, str]], current: BotPermission) -> None:
        super().__init__()
        self._bot_name = bot_name
        self._members = members
        self._current = current

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Label(t("dialog.bot_permission_title", bot=self._bot_name), classes="dialog-title", markup=False)
            yield Checkbox(t("dialog.read_history"), self._current.read_history, id="read-history")
            yield Label(t("dialog.allowed_members"), classes="field-label")
            yield SelectionList[str](*((name, uuid, uuid in self._current.allowed_members)
                                       for name, uuid in self._members), id="allowed-members")
            yield _buttons(Button(t("dialog.approve"), id="ok", variant="primary"),
                           Button(t("dialog.cancel"), id="cancel"))

    @on(Button.Pressed)
    def _pressed(self, event: Button.Pressed) -> None:
        if event.button.id != "ok":
            self.dismiss(None)
            return
        self.dismiss(BotPermission(
            read_history=self.query_one("#read-history", Checkbox).value,
            allowed_members=list(self.query_one("#allowed-members", SelectionList).selected),
        ))


def decode_psk(text: str) -> bytes | None:
    text = text.strip()
    if len(text) == 64:
        try:
            return bytes.fromhex(text)
        except ValueError:
            return None
    if len(text) == 44:
        try:
            raw = base64.b64decode(text, validate=True)
        except (binascii.Error, ValueError):
            return None
        return raw if len(raw) == 32 else None
    return None


class PskDialog(Dialog[tuple[str, bytes | None]]):
    """返回 ("set", psk) 或 ("disable", None)。"""

    def __init__(self, enabled: bool) -> None:
        super().__init__()
        self._enabled = enabled

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog -wide"):
            yield Label(t("dialog.psk_title"), classes="dialog-title")
            yield Static(t("dialog.psk_hint"), classes="dialog-hint", markup=False)
            yield Label(t("dialog.psk_value"), classes="field-label")
            yield Input(password=True, id="psk-input", classes="dialog-input")
            yield Label("", id="psk-check", markup=False)
            yield Label("", id="psk-error", classes="dialog-error")
            buttons = [Button(t("dialog.psk_generate"), id="generate"),
                       Button(t("dialog.psk_copy"), id="copy"),
                       Button(t("dialog.ok"), id="ok", variant="primary")]
            if self._enabled:
                buttons.append(Button(t("dialog.psk_view"), id="view-psk"))
                buttons.append(Button(t("dialog.psk_disable"), id="disable", classes="-danger"))
            buttons.append(Button(t("dialog.cancel"), id="cancel"))
            yield _buttons(*buttons)

    @on(Input.Changed, "#psk-input")
    def _changed(self, event: Input.Changed) -> None:
        psk = decode_psk(event.value)
        self.query_one("#psk-check", Label).update(
            t("dialog.psk_check", code=psk_check_code(psk)) if psk is not None else "")
        self.query_one("#psk-error", Label).update("")

    @on(Input.Submitted, "#psk-input")
    def _submitted(self) -> None:
        self._confirm()

    def _confirm(self) -> None:
        psk = decode_psk(self.query_one("#psk-input", Input).value)
        if psk is None:
            self.query_one("#psk-error", Label).update(t("dialog.psk_invalid"))
            return
        self.dismiss(("set", psk))

    @on(Button.Pressed)
    def _pressed(self, event: Button.Pressed) -> None:
        match event.button.id:
            case "generate":
                field = self.query_one("#psk-input", Input)
                field.value = os.urandom(32).hex()
                field.password = False
            case "copy":
                field = self.query_one("#psk-input", Input)
                if decode_psk(field.value) is None:
                    self.query_one("#psk-error", Label).update(t("dialog.psk_invalid"))
                    return
                self.app.copy_to_clipboard(field.value.strip())
                field.password = False
                self.app.notify(t("dialog.psk_copied"))
            case "ok":
                self._confirm()
            case "view-psk":
                self.dismiss(("view", None))
            case "disable":
                self.dismiss(("disable", None))
            case _:
                self.dismiss(None)


class RevealedPskDialog(Dialog[None]):
    def __init__(self, psk: bytes) -> None:
        super().__init__()
        self._value = psk.hex()
        self._area = TextArea(self._value, read_only=True, show_line_numbers=False, id="revealed-psk")

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog -wide"):
            yield Label(t("dialog.psk_view"), classes="dialog-title", markup=False)
            yield self._area
            yield _buttons(Button(t("dialog.psk_copy"), id="copy-psk"),
                           Button(t("dialog.close"), id="close-psk"))

    @on(Button.Pressed)
    def _pressed(self, event: Button.Pressed) -> None:
        event.stop()
        if event.button.id == "copy-psk":
            self.app.copy_to_clipboard(self._value)
            self.app.notify(t("dialog.psk_copied"))
        else:
            self.dismiss(None)

    def on_unmount(self) -> None:
        self._value = ""
        self._area.load_text("")


class BrokerPanel(Dialog[None]):

    def __init__(self, statuses: dict[str, BrokerStatus]) -> None:
        super().__init__()
        self._statuses = statuses

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog -wide"):
            yield Label(t("dialog.broker_panel"), classes="dialog-title")
            for s in self._statuses.values():
                state = t("dialog.broker_disabled") if not s.enabled else (
                    t("dialog.broker_connected") if s.connected else t("dialog.broker_disconnected"))
                css = "-ok" if s.connected else ("-muted" if not s.enabled else "-down")
                yield Label(t("dialog.broker_line", name=s.name, endpoint=s.endpoint, state=state),
                            classes=f"broker-line {css}", markup=False)
                if s.last_error and s.enabled and not s.connected:
                    yield Label(t("dialog.broker_error", error=s.last_error), classes="dialog-hint", markup=False)
                if s.next_retry_at and s.enabled and not s.connected:
                    yield Label(t("dialog.broker_retry", time=format_local(s.next_retry_at)), classes="dialog-hint")
            yield _buttons(Button(t("dialog.close"), id="cancel"))

    @on(Button.Pressed)
    def _pressed(self) -> None:
        self.dismiss(None)
