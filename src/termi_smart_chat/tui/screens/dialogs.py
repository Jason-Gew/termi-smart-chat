import hashlib
import os
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
# noinspection PyPackageRequirements
from rich.text import Text

from textual import events, on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import (
    Button, Checkbox, DirectoryTree, Input, Label, OptionList, Select, SelectionList, Static, TextArea
)
from textual.widgets.option_list import Option

from termi_smart_chat.i18n import t
from termi_smart_chat.model import constant
from termi_smart_chat.model.broker import BrokerStatus
from termi_smart_chat.model.exception import DomainError
from termi_smart_chat.model.journal import PendingRequest, PendingType
from termi_smart_chat.model.sessions import BotPermission
from termi_smart_chat.service.encryption import decode_psk, psk_check_code
from termi_smart_chat.tui.cjk_compositor import CjkSafeCompositor
from termi_smart_chat.tui.format import format_local, format_size
from termi_smart_chat.util.clipboard_image import grab_clipboard_upload, parse_dropped_paths
from termi_smart_chat.util.filesystem import is_windows_platform, list_windows_drives, safe_file_size
from termi_smart_chat.util.mentions import normalize_bot_alias
from termi_smart_chat.util.open_path import open_path
from termi_smart_chat.util.qr import save_qr_png


class Dialog[T](ModalScreen[T | None]):

    BINDINGS = [Binding(constant.KEY_ESCAPE, "cancel", show=False)]

    def __init__(self) -> None:
        super().__init__()
        self._compositor = CjkSafeCompositor()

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


class NewGroupDialog(FormDialog):
    """新建群弹窗；存在单个 Broker 时允许一键勾选创建本地纯 AI 群。"""

    def __init__(self, *, offer_local_ai: bool = False, hint: str = "") -> None:
        super().__init__(
            t("dialog.new_group_title"),
            [FormField("name", t("dialog.group_name")), FormField("description", t("dialog.group_description"))],
            t("dialog.create"),
            hint=hint,
        )
        self.offer_local_ai = offer_local_ai

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Label(self._title, classes="dialog-title", markup=False)
            if self._hint:
                yield Static(self._hint, classes="dialog-hint", markup=False)
            for field in self._fields:
                yield Label(field.label, classes="field-label", markup=False)
                yield Input(value=field.value, placeholder=field.placeholder, password=field.password,
                            id=f"field-{field.id}", classes="dialog-input")
            if self.offer_local_ai:
                yield Checkbox(t("setup.local_ai_group_option"), False, id="field-local-ai")
            yield _buttons(Button(self._submit, id="ok", variant="primary"), Button(t("dialog.cancel"), id="cancel"))

    def _values(self) -> dict[str, str]:
        values = super()._values()
        if self.offer_local_ai:
            values["local_ai"] = "1" if self.query_one("#field-local-ai", Checkbox).value else ""
        return values


class SelectDialog(Dialog[str]):

    def __init__(self, title: str, options: Sequence[tuple[str, str]], *, wide: bool = False) -> None:
        super().__init__()
        self._title = title
        self._options = list(options)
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

    BINDINGS = [Binding(constant.KEY_DELETE, "delete_selected", show=False)]

    def __init__(
        self,
        title: str,
        options: Sequence[tuple[str, str]],
        *,
        wide: bool = False,
        selected_index: int = 0,
        scroll_y: float = 0.0,
    ) -> None:
        super().__init__(title, options, wide=wide)
        self.selected_index: int = selected_index
        self.saved_scroll_y: float = float(scroll_y)

    def on_mount(self) -> None:
        options = self.query_one(AIHistoryList)
        options.highlighted = min(self.selected_index, len(self._options) - 1) if self._options else None
        options.focus()
        self.call_after_refresh(options.scroll_to, y=self.saved_scroll_y, animate=False, force=True)

    def action_delete_selected(self) -> None:
        self._manage_selected("history-delete")

    def _manage_selected(self, action: str) -> None:
        options = self.query_one(AIHistoryList)
        highlighted = options.highlighted
        if isinstance(highlighted, int):
            self.selected_index = highlighted
            scroll_y = options.scroll_y
            self.saved_scroll_y = float(scroll_y) if isinstance(scroll_y, (int, float)) else 0.0
            selected = options.get_option_at_index(highlighted).id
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

    def _qr_path(self) -> Path:
        digest = hashlib.sha256(self._text.encode("utf-8")).hexdigest()[:12]
        return self._save_dir / f"invite-{digest}.png"

    def _save_png(self) -> None:
        path = self._qr_path()
        try:
            reused = path.is_file() and path.stat().st_size > 0
            if not reused:
                path = save_qr_png(self._text, path)
            self._set_status(t("dialog.qr_opened" if reused else "dialog.saved", path=path))
            open_path(path)
        except OSError:
            self._set_status(t("upgrade.open_failed", path=path))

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
        if r.bot_alias:
            return t("dialog.pending_bot_alias", name=r.from_name, bot=r.bot_name or "-",
                     group=r.group_name or "-", alias=r.bot_alias)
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


@dataclass
class BotConfigResult:
    permission: BotPermission
    alias: str | None = None


class BotPermissionDialog(Dialog[BotConfigResult]):

    def __init__(self, bot_name: str, members: list[tuple[str, str]], current: BotPermission, *,
                 alias: str = "") -> None:
        super().__init__()
        self._bot_name = bot_name
        self._members = members
        self._current = current
        self._alias = alias

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Label(t("dialog.bot_permission_title", bot=self._bot_name), classes="dialog-title", markup=False)
            yield Label(t("dialog.bot_alias_label"), classes="field-label")
            yield Input(value=self._alias, id="bot-alias", classes="dialog-input")
            yield Static(t("dialog.bot_alias_hint"), classes="dialog-hint", markup=False)
            yield Label("", id="bot-alias-error", classes="dialog-error", markup=False)
            yield Checkbox(t("dialog.read_history"), self._current.read_history, id="read-history")
            yield Label(t("dialog.allowed_members"), classes="field-label")
            yield SelectionList[str](*((name, uuid, uuid in self._current.allowed_members)
                                       for name, uuid in self._members), id="allowed-members")
            yield _buttons(Button(t("dialog.approve"), id="ok", variant="primary"),
                           Button(t("dialog.cancel"), id="cancel"))

    @on(Input.Changed, "#bot-alias")
    def _alias_changed(self) -> None:
        self.query_one("#bot-alias-error", Label).update("")

    @on(Input.Submitted, "#bot-alias")
    def _alias_submitted(self) -> None:
        self._confirm()

    def _confirm(self) -> None:
        raw_alias = self.query_one("#bot-alias", Input).value
        try:
            clean_alias = normalize_bot_alias(raw_alias)
        except DomainError as exc:
            self.query_one("#bot-alias-error", Label).update(exc.message)
            return
        self.dismiss(BotConfigResult(
            permission=BotPermission(
                read_history=self.query_one("#read-history", Checkbox).value,
                allowed_members=list(self.query_one("#allowed-members", SelectionList).selected),
            ),
            alias=clean_alias,
        ))

    @on(Button.Pressed)
    def _pressed(self, event: Button.Pressed) -> None:
        if event.button.id != "ok":
            self.dismiss(None)
            return
        self._confirm()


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


class PskVerifyCardDialog(Dialog[None]):
    """放大展示 8 位 PSK 校验码与带外口头核对说明（严格不含二维码与原始 PSK）。"""

    def __init__(self, check_code: str) -> None:
        super().__init__()
        self.check_code = check_code

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Label(t("chat.psk_verify_title"), classes="dialog-title")
            yield Static(t("chat.psk_verify_body", code=self.check_code), classes="dialog-body", markup=False)
            yield _buttons(Button(t("dialog.close"), id="cancel", variant="primary"))

    @on(Button.Pressed)
    def handle_pressed(self) -> None:
        self.dismiss(None)


class SizedDirectoryTree(DirectoryTree):
    """在目录树中为非目录文件展示易读文件大小。"""

    def render_label(self, node, base_style, style):
        text = super().render_label(node, base_style, style)
        if node.data is not None and not node._allow_expand:
            size = safe_file_size(node.data.path)
            if size is not None:
                size_style = (
                    style + self.get_component_rich_style("directory-tree--hidden", partial=True)
                    if self.is_mounted else style
                )
                text.append(f"  ({format_size(size)})", style=size_style)
        return text


class FilePickerDialog(Dialog[Path]):
    """集成目录树浏览、跨平台磁盘切换、路径输入/拖放粘贴与剪贴板贴图的 TUI 文件选择器。"""

    def __init__(
        self,
        start_dir: Path,
        tmp_dir: Path,
        *,
        platform_name: str | None = None,
        drives: list[Path] | None = None,
        title: str | None = None,
        hint: str | None = None,
        submit_label: str | None = None,
        allow_clipboard: bool = True,
    ) -> None:
        super().__init__()
        self.current_dir = start_dir if start_dir.is_dir() else Path.home()
        self.tmp_dir = tmp_dir
        self.is_windows = is_windows_platform(platform_name)
        self.drives = self._resolve_drives(drives) if self.is_windows else []
        self._last_drive = self._current_drive_value() if self.drives else ""
        self._syncing_drive = False
        self.dialog_title = title
        self.dialog_hint = hint
        self.submit_label = submit_label
        self.allow_clipboard = allow_clipboard

    def _resolve_drives(self, drives: list[Path] | None) -> list[Path]:
        items = list(drives) if drives is not None else list_windows_drives()
        anchor = self.current_dir.anchor
        if anchor and not any(str(d).upper() == anchor.upper() for d in items):
            items.insert(0, Path(anchor))
        return items

    def _current_drive_value(self) -> str:
        anchor = self.current_dir.anchor
        for drive in self.drives:
            if anchor and str(drive).upper() == anchor.upper():
                return str(drive)
        return str(self.drives[0])

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog -wide -file-picker"):
            yield Label(self.dialog_title or t("dialog.upload_title"), classes="dialog-title", markup=False)
            yield Static(self.dialog_hint or t("chat.choose_file_hint"), classes="dialog-hint", markup=False)
            with Horizontal(id="picker-path-row"):
                if self.is_windows and self.drives:
                    options = [(str(drive), str(drive)) for drive in self.drives]
                    yield Select(options, value=self._current_drive_value(), allow_blank=False, id="picker-drive")
                yield Button(t("chat.parent_dir"), id="picker-up")
                yield Input(placeholder=t("dialog.upload_hint"), id="picker-path", classes="dialog-input")
            yield Label(str(self.current_dir), id="picker-dir-label", markup=False)
            yield SizedDirectoryTree(str(self.current_dir), id="picker-tree")
            yield Label("", id="picker-error", classes="dialog-error", markup=False)
            buttons: list[Button] = []
            if self.allow_clipboard:
                buttons.append(Button(t("chat.paste_clipboard_image"), id="picker-paste-img"))
            buttons.append(Button(self.submit_label or t("dialog.send"), id="ok", variant="primary"))
            buttons.append(Button(t("dialog.cancel"), id="cancel"))
            yield _buttons(*buttons)

    def on_mount(self) -> None:
        self.query_one("#picker-path", Input).focus()

    def navigate_to(self, target: Path) -> None:
        """切换当前浏览目录并同步 Windows 磁盘选择器与目录提示。"""
        if not target.is_dir():
            self.query_one("#picker-error", Label).update(t("error.file_not_found", path=target))
            return
        self.current_dir = target
        self.query_one("#picker-tree", SizedDirectoryTree).path = str(target)
        self.query_one("#picker-dir-label", Label).update(str(target))
        self.query_one("#picker-error", Label).update("")
        if self.is_windows and self.query("#picker-drive"):
            drive_select = self.query_one("#picker-drive", Select)
            anchor = target.anchor
            matched = next((str(d) for d in self.drives if anchor and str(d).upper() == anchor.upper()), None)
            if matched and drive_select.value != matched:
                self._syncing_drive = True
                try:
                    self._last_drive = matched
                    drive_select.value = matched
                finally:
                    self._syncing_drive = False

    def on_paste(self, event: events.Paste) -> None:
        dropped = parse_dropped_paths(event.text)
        if dropped:
            event.stop()
            event.prevent_default()
            self.query_one("#picker-path", Input).value = str(dropped[0])
            self.query_one("#picker-error", Label).update("")

    @on(Select.Changed, "#picker-drive")
    def handle_drive_changed(self, event: Select.Changed) -> None:
        if self._syncing_drive or not isinstance(event.value, str):
            return
        if event.value == self._last_drive:
            return
        self._last_drive = event.value
        target = Path(event.value)
        if target != self.current_dir:
            self.navigate_to(target)

    @on(DirectoryTree.FileSelected)
    def handle_file_selected(self, event: DirectoryTree.FileSelected) -> None:
        event.stop()
        self.query_one("#picker-path", Input).value = str(event.path)
        self.query_one("#picker-error", Label).update("")

    @on(Input.Submitted, "#picker-path")
    def handle_submit(self) -> None:
        self.confirm_selection()

    @on(Button.Pressed)
    def handle_button(self, event: Button.Pressed) -> None:
        event.stop()
        button_id = event.button.id or ""
        if button_id == "cancel":
            self.dismiss(None)
        elif button_id == "picker-up":
            parent = self.current_dir.parent
            if parent != self.current_dir and parent.is_dir():
                self.navigate_to(parent)
        elif button_id == "picker-paste-img":
            pasted = grab_clipboard_upload(self.tmp_dir)
            if pasted is None:
                self.query_one("#picker-error", Label).update(t("error.clipboard_no_image"))
                return
            self.dismiss(pasted)
        elif button_id == "ok":
            self.confirm_selection()

    def confirm_selection(self) -> None:
        raw = self.query_one("#picker-path", Input).value.strip().strip('"').strip("'")
        if not raw:
            self.query_one("#picker-error", Label).update(t("error.file_not_found", path="-"))
            return
        dropped = parse_dropped_paths(raw)
        candidate = dropped[0] if dropped else Path(raw).expanduser()
        if candidate.is_dir():
            self.navigate_to(candidate)
            self.query_one("#picker-path", Input).value = ""
            return
        if not candidate.is_file():
            self.query_one("#picker-error", Label).update(t("error.file_not_found", path=candidate))
            return
        self.dismiss(candidate)


