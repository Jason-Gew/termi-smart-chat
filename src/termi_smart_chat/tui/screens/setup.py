"""首次启动 TUI 引导向导与登录后应用内配置管理弹窗。"""

from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, TypedDict
# noinspection PyPackageRequirements
from rich.text import Text
from textual import on, work
from textual.app import ComposeResult
from textual.containers import Center, Horizontal, Vertical, VerticalGroup, VerticalScroll
from textual.screen import Screen
from textual.widgets import Button, Checkbox, Input, Label, OptionList, Select, Static
from textual.widgets.option_list import Option

from termi_smart_chat import i18n
from termi_smart_chat.config.app_config import AppPaths
from termi_smart_chat.config.bootstrap import (
    REQUIRED_INPUT, create_default_config, generate_client_id, load_raw_config, save_raw_config,
)
from termi_smart_chat.i18n import t
from termi_smart_chat.model import constant
from termi_smart_chat.tui.cjk_compositor import CjkSafeCompositor
from termi_smart_chat.tui.screens.dialogs import Dialog, FilePickerDialog

_STANDARD_MQTT_PORTS = frozenset({"1883", "8883", "8083", "8084"})


@dataclass(frozen=True)
class SetupResult:
    """首次启动配置向导的结束结果。"""

    config_path: Path | None
    manual_edit: bool = False
    language: str = constant.EN_US
    template_created: bool = False


class ConfigSettingsResult(TypedDict):
    saved: bool
    restart_required: bool
    notification_mode: constant.NotificationMode
    max_file_mb: int


def _clean_placeholder(value: Any) -> str:
    text = "" if value is None else str(value)
    return "" if REQUIRED_INPUT in text else text


def _clean_path_input(raw: str) -> str | None:
    cleaned = raw.strip().strip('"').strip("'").strip()
    return cleaned or None


def _format_picked_path(picked: Path, root: Path | None) -> str:
    if root is not None:
        try:
            return str(picked.resolve().relative_to(root.resolve()))
        except ValueError:
            pass
    return str(picked)


def _default_port(transport: str, tls: bool) -> int:
    if transport == "websockets":
        return 8084 if tls else 8083
    return 8883 if tls else 1883


def _coerce_qos(value: Any) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return 1
    return parsed if parsed in (1, 2) else 1


def _qos_options() -> list[tuple[str, int]]:
    return [
        (t("setup.broker_qos_1"), 1),
        (t("setup.broker_qos_2"), 2),
    ]


def _build_broker_payload(
    *,
    base: dict[str, Any] | None,
    raw_name: str,
    raw_host: str,
    raw_port: str,
    transport: str,
    raw_ws_path: str,
    tls: bool,
    raw_ca_certs: str,
    raw_username: str,
    raw_password: str,
    raw_client_id: str,
    raw_qos: Any,
    fallback_name: str | None = None,
) -> dict[str, Any]:
    """统一校验并构建 Broker 配置字典，供首次向导与设置弹窗复用。"""
    name = raw_name.strip() or (fallback_name or "")
    if not name:
        raise ValueError(t("setup.broker_name_required"))
    host = raw_host.strip()
    if not host:
        raise ValueError(t("setup.broker_host_required"))
    port_text = raw_port.strip()
    try:
        port = int(port_text)
    except ValueError:
        raise ValueError(t("setup.broker_port_invalid", port=port_text)) from None
    if not 1 <= port <= 65535:
        raise ValueError(t("setup.broker_port_invalid", port=port_text))

    username = raw_username.strip() or None
    password = raw_password or None
    if (username is None) != (password is None):
        raise ValueError(t("setup.broker_auth_pair"))

    source = base or {}
    result = deepcopy(source)
    result.update({
        "name": name,
        "enabled": bool(source.get("enabled", True)),
        "host": host,
        "port": port,
        "transport": transport if transport in ("tcp", "websockets") else "tcp",
        "ws_path": raw_ws_path.strip() or str(source.get("ws_path") or "/mqtt"),
        "tls": bool(tls),
        "ca_certs": _clean_path_input(raw_ca_certs) if tls else None,
        "username": username,
        "password": password,
        "client_id": raw_client_id.strip() or None,
        "topic_prefix": str(source.get("topic_prefix") or "tsc"),
        "qos": _coerce_qos(raw_qos),
        "keepalive_seconds": int(source.get("keepalive_seconds") or 30),
        "session_expiry_hours": int(source.get("session_expiry_hours") or 168),
    })
    return result


class SetupScreen(Screen[SetupResult | None]):
    """首次启动三步配置向导：选择语言 -> 选择模式 -> 配置 MQTT Broker / AI Bot。"""

    def __init__(self, root: Path, initial_mode: str = "full") -> None:
        super().__init__()
        self._compositor = CjkSafeCompositor()
        self.root = root.resolve()
        self.paths = AppPaths(self.root)
        self.raw_template = load_raw_config(self.paths.config_file)
        self._has_existing_file = self.paths.config_file.is_file() and self.paths.config_file.stat().st_size > 0
        self.step: Literal["lang", "mode", "form"] = "lang"
        app_section = self.raw_template.get("app") if isinstance(self.raw_template.get("app"), dict) else {}
        existing_lang = str(app_section.get("language") or "")
        self.language: str = existing_lang if existing_lang in i18n.LANGUAGES else constant.EN_US
        self.mode: Literal["pure_ai", "full"] = "pure_ai" if initial_mode == "pure_ai" else "full"

        brokers = self.raw_template.get("brokers") or []
        broker = brokers[0] if brokers and isinstance(brokers[0], dict) else {}
        self._broker_is_template = (not self._has_existing_file) or (
            not broker or REQUIRED_INPUT in str(broker.get("host") or "")
        )
        self._initial_broker: dict[str, Any] = {} if self._broker_is_template else deepcopy(broker)
        self._initial_client_id = (
            generate_client_id()
            if self._broker_is_template
            else str(broker.get("client_id") or "")
        )
        self._last_transport = "tcp" if self._broker_is_template else str(broker.get("transport") or "tcp")
        self._last_tls = True if self._broker_is_template else bool(broker.get("tls", True))

        bots = self.raw_template.get("ai", {}).get("bots") or []
        bot = bots[0] if bots and isinstance(bots[0], dict) else {}
        self._has_real_bot = self._has_existing_file and bool(_clean_placeholder(bot.get("api_key")))

    def compose(self) -> ComposeResult:
        with Center(id="setup-center"):
            with VerticalScroll(id="setup-box"):
                if self.step == "lang":
                    yield from self._compose_lang_step()
                elif self.step == "mode":
                    yield from self._compose_mode_step()
                else:
                    yield from self._compose_form_step()

    def _compose_lang_step(self) -> ComposeResult:
        with VerticalGroup(id="setup-step-lang", classes="setup-step"):
            yield Label(constant.APP_TITLE, id="setup-app-title")
            yield Label("Select Language / 选择语言", classes="dialog-title")
            yield Static(
                "Choose your display language to begin setup.\n请选择界面显示语言以开始配置。",
                classes="dialog-hint",
            )
            with Horizontal(id="setup-lang-row"):
                yield Button("English (en_US)", id="lang-en", classes="setup-lang-btn")
                yield Button("简体中文 (zh_CN)", id="lang-zh", classes="setup-lang-btn")
            with Horizontal(classes="dialog-buttons"):
                yield Button("Quit / 退出", id="setup-quit")

    def _compose_mode_step(self) -> ComposeResult:
        with VerticalGroup(id="setup-step-mode", classes="setup-step"):
            yield Label(t("app.title"), id="setup-app-title")
            yield Label(t("setup.step_mode_title"), classes="dialog-title")
            yield Static(t("setup.step_mode_subtitle"), classes="dialog-hint")
            with VerticalGroup(id="setup-mode-choices", classes="setup-section"):
                yield Button(t("setup.mode_full"), id="mode-full", variant="primary", classes="setup-mode-btn")
                yield Static(t("setup.mode_full_desc"), classes="setup-mode-desc")
                yield Button(t("setup.mode_pure_ai"), id="mode-pure-ai", classes="setup-mode-btn")
                yield Static(t("setup.mode_pure_ai_desc"), classes="setup-mode-desc")
            with VerticalGroup(id="setup-manual-box", classes="setup-section"):
                yield Static(
                    t("setup.manual_edit_hint", path=self.paths.config_file),
                    classes="dialog-hint",
                    markup=False,
                )
                yield Button(t("setup.manual_edit_btn"), id="setup-manual-yaml")
            with Horizontal(classes="dialog-buttons"):
                yield Button(t("setup.back"), id="setup-back-lang")
                yield Button(t("setup.quit"), id="setup-quit")

    def _compose_form_step(self) -> ComposeResult:
        bots = self.raw_template.get("ai", {}).get("bots") or []
        bot = bots[0] if bots and isinstance(bots[0], dict) else {}
        broker = self._initial_broker

        broker_name = _clean_placeholder(broker.get("name")) or "my-broker"
        broker_host = _clean_placeholder(broker.get("host"))
        broker_transport = str(broker.get("transport") or "tcp")
        if broker_transport not in ("tcp", "websockets"):
            broker_transport = "tcp"
        broker_tls = bool(broker.get("tls", True))
        broker_port = int(broker.get("port") or _default_port(broker_transport, broker_tls))
        broker_ws_path = str(broker.get("ws_path") or "/mqtt")
        broker_ca_certs = _clean_placeholder(broker.get("ca_certs"))
        broker_username = _clean_placeholder(broker.get("username"))
        broker_password = _clean_placeholder(broker.get("password"))
        broker_qos = _coerce_qos(broker.get("qos", 1))
        self._last_transport = broker_transport
        self._last_tls = broker_tls

        full_mode = self.mode == "full"
        include_ai = True if not full_mode else self._has_real_bot
        subtitle = t("setup.form_full_subtitle" if full_mode else "setup.form_pure_ai_subtitle")

        with VerticalGroup(id="setup-step-form", classes="setup-step"):
            yield Label(t("app.title"), id="setup-app-title")
            yield Label(t("setup.title"), classes="dialog-title")
            yield Static(subtitle, classes="dialog-hint")

            if full_mode:
                with VerticalGroup(id="setup-broker-section", classes="setup-section"):
                    yield Label(t("setup.broker_section"), classes="section-title")
                    yield Label(t("setup.broker_name"), classes="field-label")
                    yield Input(value=broker_name, id="setup-broker-name")

                    with Horizontal(classes="setup-pair-row"):
                        with VerticalGroup(classes="setup-col-wide"):
                            yield Label(t("setup.broker_host"), classes="field-label")
                            yield Input(value=broker_host, placeholder="mqtt.example.com", id="setup-broker-host")
                        with VerticalGroup(classes="setup-col-narrow"):
                            yield Label(t("setup.broker_port"), classes="field-label")
                            yield Input(value=str(broker_port), id="setup-broker-port")

                    with Horizontal(classes="setup-pair-row"):
                        with VerticalGroup(classes="setup-col"):
                            yield Label(t("setup.broker_transport"), classes="field-label")
                            yield Select(
                                constant.TRANSPORT_OPTIONS,
                                value=broker_transport,
                                allow_blank=False,
                                id="setup-broker-transport",
                            )
                        with VerticalGroup(classes="setup-col-last"):
                            yield Label(t("setup.broker_qos"), classes="field-label")
                            yield Select(_qos_options(), value=broker_qos, allow_blank=False, id="setup-broker-qos")

                    ws_classes = "setup-section" if broker_transport == "websockets" else "setup-section -hidden"
                    with VerticalGroup(id="setup-broker-ws-group", classes=ws_classes):
                        yield Label(t("setup.broker_ws_path"), classes="field-label")
                        yield Input(value=broker_ws_path, placeholder="/mqtt", id="setup-broker-ws-path")

                    yield Checkbox(t("setup.broker_tls"), broker_tls, id="setup-broker-tls")
                    ca_classes = "setup-section" if broker_tls else "setup-section -hidden"
                    with VerticalGroup(id="setup-broker-ca-group", classes=ca_classes):
                        yield Label(t("setup.broker_ca_certs"), classes="field-label")
                        with Horizontal(classes="setup-inline-row"):
                            yield Input(
                                value=broker_ca_certs,
                                placeholder="config/ca.pem",
                                id="setup-broker-ca-certs",
                                classes="setup-inline-input",
                            )
                            yield Button(
                                t("setup.broker_ca_browse"),
                                id="setup-broker-ca-browse",
                                classes="setup-inline-btn",
                            )
                        yield Static(t("setup.broker_ca_certs_hint"), classes="dialog-hint")

                    with Horizontal(classes="setup-pair-row"):
                        with VerticalGroup(classes="setup-col"):
                            yield Label(t("setup.broker_username"), classes="field-label")
                            yield Input(value=broker_username, id="setup-broker-username")
                        with VerticalGroup(classes="setup-col-last"):
                            yield Label(t("setup.broker_password"), classes="field-label")
                            yield Input(value=broker_password, password=True, id="setup-broker-password")

                    yield Label(t("setup.broker_client_id"), classes="field-label")
                    with Horizontal(classes="setup-inline-row"):
                        yield Input(
                            value=self._initial_client_id,
                            id="setup-broker-client-id",
                            classes="setup-inline-input",
                        )
                        yield Button(
                            t("setup.broker_client_id_gen"),
                            id="setup-broker-client-id-gen",
                            classes="setup-inline-btn",
                        )
                    yield Static(t("setup.broker_client_id_hint"), classes="dialog-hint")

                with VerticalGroup(id="setup-ai-toggle-box", classes="setup-section"):
                    yield Checkbox(t("setup.include_ai_now"), include_ai, id="setup-include-ai")
                    yield Static(t("setup.ai_later_hint"), classes="dialog-hint")

            ai_classes = "setup-section" if include_ai else "setup-section -hidden"
            with VerticalGroup(id="setup-ai-section", classes=ai_classes):
                yield Label(t("setup.ai_section"), classes="section-title")
                yield Static(t("setup.ai_optional_hint"), classes="dialog-hint")
                with Horizontal(classes="setup-pair-row"):
                    with VerticalGroup(classes="setup-col"):
                        yield Label(t("setup.bot_name"), classes="field-label")
                        yield Input(value=_clean_placeholder(bot.get("name") or "My AI Bot"), id="setup-bot-name")
                    with VerticalGroup(classes="setup-col-last"):
                        yield Label(t("setup.bot_model"), classes="field-label")
                        yield Input(value=_clean_placeholder(bot.get("model") or "gpt-4o-mini"), id="setup-bot-model")
                with Horizontal(classes="setup-pair-row"):
                    with VerticalGroup(classes="setup-col"):
                        yield Label(t("setup.bot_type"), classes="field-label")
                        yield Select(
                            constant.BOT_TYPE_OPTIONS,
                            value=str(bot.get("type") or "openai_chat"),
                            allow_blank=False,
                            id="setup-bot-type",
                        )
                    with VerticalGroup(classes="setup-col-last"):
                        yield Label(t("setup.bot_compat"), classes="field-label")
                        yield Select(
                            constant.COMPAT_OPTIONS,
                            value=str(bot.get("compatibility") or "generic"),
                            allow_blank=False,
                            id="setup-bot-compat",
                        )
                yield Label(t("setup.bot_base_url"), classes="field-label")
                yield Input(
                    value=_clean_placeholder(bot.get("base_url") or "https://api.openai.com/v1"),
                    id="setup-bot-url",
                )
                yield Label(t("setup.bot_api_key"), classes="field-label")
                yield Input(value=_clean_placeholder(bot.get("api_key")), password=True, id="setup-bot-key")

            yield Label("", id="setup-error", classes="dialog-error", markup=False)
            with Horizontal(classes="dialog-buttons"):
                yield Button(t("setup.back"), id="setup-back-mode")
                yield Button(t("setup.save_and_continue"), id="setup-save", variant="primary")
                yield Button(t("setup.quit"), id="setup-quit")

    def on_mount(self) -> None:
        self._focus_current_step()

    def _focus_current_step(self) -> None:
        if self.step == "lang" and self.query("#lang-en"):
            self.query_one("#lang-en", Button).focus()
        elif self.step == "mode" and self.query("#mode-full"):
            self.query_one("#mode-full", Button).focus()
        elif self.step == "form":
            if self.mode == "full" and self.query("#setup-broker-host"):
                self.query_one("#setup-broker-host", Input).focus()
            elif self.query("#setup-bot-name"):
                self.query_one("#setup-bot-name", Input).focus()

    @work(exclusive=True, group="setup-step")
    async def _transition(
        self,
        step: Literal["lang", "mode", "form"],
        *,
        language: str | None = None,
        mode: Literal["pure_ai", "full"] | None = None,
    ) -> None:
        if language is not None:
            self.language = language
            i18n.load(language)
        if mode is not None:
            self.mode = mode
        self.step = step
        await self.recompose()
        self.query_one("#setup-box", VerticalScroll).scroll_home(animate=False)
        self._focus_current_step()

    def _sync_default_port(self, transport: str, tls: bool) -> None:
        if not self.query("#setup-broker-port"):
            return
        port_input = self.query_one("#setup-broker-port", Input)
        if port_input.value.strip() in _STANDARD_MQTT_PORTS:
            port_input.value = str(_default_port(transport, tls))

    @on(Checkbox.Changed, "#setup-broker-tls")
    def handle_tls_changed(self, event: Checkbox.Changed) -> None:
        event.stop()
        tls = bool(event.value)
        if self.query("#setup-broker-ca-group"):
            self.query_one("#setup-broker-ca-group").set_class(not tls, "-hidden")
        if tls != self._last_tls:
            self._last_tls = tls
            self._sync_default_port(self._last_transport, tls)

    @on(Select.Changed, "#setup-broker-transport")
    def handle_transport_changed(self, event: Select.Changed) -> None:
        event.stop()
        if not isinstance(event.value, str):
            return
        transport = event.value
        if self.query("#setup-broker-ws-group"):
            self.query_one("#setup-broker-ws-group").set_class(transport != "websockets", "-hidden")
        if transport != self._last_transport:
            self._last_transport = transport
            self._sync_default_port(transport, self._last_tls)

    @on(Checkbox.Changed, "#setup-include-ai")
    def handle_include_ai_changed(self, event: Checkbox.Changed) -> None:
        event.stop()
        if self.query("#setup-ai-section"):
            self.query_one("#setup-ai-section").set_class(not bool(event.value), "-hidden")

    @work
    async def _browse_ca_certs(self) -> None:
        start_dir = self.paths.config_dir if self.paths.config_dir.is_dir() else self.root
        picked = await self.app.push_screen_wait(
            FilePickerDialog(
                start_dir,
                self.paths.tmp_dir,
                title=t("setup.ca_picker_title"),
                hint=t("setup.broker_ca_certs_hint"),
                submit_label=t("dialog.ok"),
                allow_clipboard=False,
            )
        )
        if picked is not None and self.query("#setup-broker-ca-certs"):
            self.query_one("#setup-broker-ca-certs", Input).value = _format_picked_path(picked, self.root)
            if self.query("#setup-error"):
                self.query_one("#setup-error", Label).update("")

    def build_config_dict(self) -> dict[str, Any]:
        data = deepcopy(self.raw_template)
        data.setdefault("app", {})
        data["app"]["language"] = self.language
        data.setdefault("presence", {})
        data.setdefault("ai", {})
        data.setdefault("web_search", {"enabled": False, "provider": "tavily", "tavily": {"api_key": ""}})

        brokers: list[dict[str, Any]] = []
        if self.mode == "full":
            broker_dict = _build_broker_payload(
                base=self._initial_broker,
                raw_name=self.query_one("#setup-broker-name", Input).value,
                raw_host=self.query_one("#setup-broker-host", Input).value,
                raw_port=self.query_one("#setup-broker-port", Input).value,
                transport=str(self.query_one("#setup-broker-transport", Select).value),
                raw_ws_path=self.query_one("#setup-broker-ws-path", Input).value,
                tls=self.query_one("#setup-broker-tls", Checkbox).value,
                raw_ca_certs=self.query_one("#setup-broker-ca-certs", Input).value,
                raw_username=self.query_one("#setup-broker-username", Input).value,
                raw_password=self.query_one("#setup-broker-password", Input).value,
                raw_client_id=self.query_one("#setup-broker-client-id", Input).value,
                raw_qos=self.query_one("#setup-broker-qos", Select).value,
                fallback_name="my-broker",
            )
            brokers.append(broker_dict)
        data["brokers"] = brokers

        include_ai = self.mode == "pure_ai" or (
            bool(self.query("#setup-include-ai"))
            and self.query_one("#setup-include-ai", Checkbox).value
        )
        bots: list[dict[str, Any]] = []
        if include_ai:
            bots.append({
                "name": self.query_one("#setup-bot-name", Input).value.strip(),
                "type": str(self.query_one("#setup-bot-type", Select).value),
                "compatibility": str(self.query_one("#setup-bot-compat", Select).value),
                "web_search": False,
                "base_url": self.query_one("#setup-bot-url", Input).value.strip(),
                "model": self.query_one("#setup-bot-model", Input).value.strip(),
                "api_key": self.query_one("#setup-bot-key", Input).value.strip(),
                "system_prompt": None,
            })
        data["ai"]["bots"] = bots
        if not brokers and not bots:
            raise ValueError(t("setup.need_ai_or_broker"))
        return data

    @on(Button.Pressed)
    def handle_button(self, event: Button.Pressed) -> None:
        event.stop()
        button_id = event.button.id or ""
        if button_id == "lang-en":
            self._transition("mode", language=constant.EN_US)
        elif button_id == "lang-zh":
            self._transition("mode", language=constant.ZH_CN)
        elif button_id == "mode-pure-ai":
            self._transition("form", mode="pure_ai")
        elif button_id == "mode-full":
            self._transition("form", mode="full")
        elif button_id == "setup-back-lang":
            self._transition("lang")
        elif button_id == "setup-back-mode":
            self._transition("mode")
        elif button_id == "setup-manual-yaml":
            self.export_manual_template()
        elif button_id == "setup-broker-client-id-gen":
            new_id = generate_client_id()
            self._initial_client_id = new_id
            self.query_one("#setup-broker-client-id", Input).value = new_id
            self.query_one("#setup-error", Label).update("")
        elif button_id == "setup-broker-ca-browse":
            self._browse_ca_certs()
        elif button_id == "setup-quit":
            self.dismiss(None)
        elif button_id == "setup-save":
            self.save_and_continue()

    def export_manual_template(self) -> None:
        created = create_default_config(self.paths.config_file, language=self.language)
        self.dismiss(
            SetupResult(
                config_path=self.paths.config_file,
                manual_edit=True,
                language=self.language,
                template_created=created,
            )
        )

    def save_and_continue(self) -> None:
        error = self.query_one("#setup-error", Label)
        try:
            payload = self.build_config_dict()
            save_raw_config(self.paths.config_file, payload)
        except Exception as exc:  # noqa: BLE001 - show validation detail in wizard
            error.update(str(exc).splitlines()[0][:140])
            return
        self.dismiss(
            SetupResult(
                config_path=self.paths.config_file,
                manual_edit=False,
                language=self.language,
            )
        )


class BrokerEditDialog(Dialog[dict[str, Any]]):
    """新增或编辑单个 MQTT Broker 配置项。"""

    def __init__(
        self,
        title: str,
        initial: dict[str, Any] | None = None,
        *,
        root: Path | None = None,
    ) -> None:
        super().__init__()
        self.dialog_title = title
        self._is_new = initial is None
        self.initial = deepcopy(initial or {})
        self.root = root.resolve() if root is not None else None
        self._default_client_id = (
            generate_client_id() if self._is_new else str(self.initial.get("client_id") or "")
        )
        transport = str(self.initial.get("transport") or "tcp")
        self._last_transport = transport if transport in ("tcp", "websockets") else "tcp"
        self._last_tls = bool(self.initial.get("tls", True))

    def compose(self) -> ComposeResult:
        item = self.initial
        transport = self._last_transport
        tls = self._last_tls
        port = int(item.get("port") or _default_port(transport, tls))
        ws_path = str(item.get("ws_path") or "/mqtt")
        ca_certs = "" if item.get("ca_certs") is None else str(item.get("ca_certs"))
        qos = _coerce_qos(item.get("qos", 1))

        with VerticalScroll(classes="dialog -wide"):
            yield Label(self.dialog_title, classes="dialog-title", markup=False)
            yield Label(t("setup.broker_name"), classes="field-label")
            yield Input(value=str(item.get("name") or ""), id="broker-name")

            with Horizontal(classes="setup-pair-row"):
                with VerticalGroup(classes="setup-col-wide"):
                    yield Label(t("setup.broker_host"), classes="field-label")
                    yield Input(value=str(item.get("host") or ""), placeholder="mqtt.example.com", id="broker-host")
                with VerticalGroup(classes="setup-col-narrow"):
                    yield Label(t("setup.broker_port"), classes="field-label")
                    yield Input(value=str(port), id="broker-port")

            with Horizontal(classes="setup-pair-row"):
                with VerticalGroup(classes="setup-col"):
                    yield Label(t("setup.broker_transport"), classes="field-label")
                    yield Select(
                        constant.TRANSPORT_OPTIONS,
                        value=transport,
                        allow_blank=False,
                        id="broker-transport",
                    )
                with VerticalGroup(classes="setup-col-last"):
                    yield Label(t("setup.broker_qos"), classes="field-label")
                    yield Select(_qos_options(), value=qos, allow_blank=False, id="broker-qos")

            ws_classes = "setup-section" if transport == "websockets" else "setup-section -hidden"
            with VerticalGroup(id="broker-ws-group", classes=ws_classes):
                yield Label(t("setup.broker_ws_path"), classes="field-label")
                yield Input(value=ws_path, placeholder="/mqtt", id="broker-ws-path")

            yield Checkbox(t("setup.broker_tls"), tls, id="broker-tls")
            ca_classes = "setup-section" if tls else "setup-section -hidden"
            with VerticalGroup(id="broker-ca-group", classes=ca_classes):
                yield Label(t("setup.broker_ca_certs"), classes="field-label")
                with Horizontal(classes="setup-inline-row"):
                    yield Input(
                        value=ca_certs,
                        placeholder="config/ca.pem",
                        id="broker-ca-certs",
                        classes="setup-inline-input",
                    )
                    yield Button(
                        t("setup.broker_ca_browse"),
                        id="broker-ca-browse",
                        classes="setup-inline-btn",
                    )
                yield Static(t("setup.broker_ca_certs_hint"), classes="dialog-hint")

            with Horizontal(classes="setup-pair-row"):
                with VerticalGroup(classes="setup-col"):
                    yield Label(t("setup.broker_username"), classes="field-label")
                    yield Input(value="" if item.get("username") is None else str(item.get("username")), id="broker-username")
                with VerticalGroup(classes="setup-col-last"):
                    yield Label(t("setup.broker_password"), classes="field-label")
                    yield Input(
                        value="" if item.get("password") is None else str(item.get("password")),
                        password=True,
                        id="broker-password",
                    )

            yield Label(t("setup.broker_client_id"), classes="field-label")
            with Horizontal(classes="setup-inline-row"):
                yield Input(
                    value=self._default_client_id,
                    id="broker-client-id",
                    classes="setup-inline-input",
                )
                yield Button(
                    t("setup.broker_client_id_gen"),
                    id="broker-client-id-gen",
                    classes="setup-inline-btn",
                )
            yield Static(t("setup.broker_client_id_hint"), classes="dialog-hint")

            yield Label("", id="broker-error", classes="dialog-error", markup=False)
            with Horizontal(classes="dialog-buttons"):
                yield Button(t("dialog.ok"), id="ok", variant="primary")
                yield Button(t("dialog.cancel"), id="cancel")

    def _sync_default_port(self, transport: str, tls: bool) -> None:
        if not self.query("#broker-port"):
            return
        port_input = self.query_one("#broker-port", Input)
        if port_input.value.strip() in _STANDARD_MQTT_PORTS:
            port_input.value = str(_default_port(transport, tls))

    @on(Checkbox.Changed, "#broker-tls")
    def handle_tls_changed(self, event: Checkbox.Changed) -> None:
        event.stop()
        tls = bool(event.value)
        if self.query("#broker-ca-group"):
            self.query_one("#broker-ca-group").set_class(not tls, "-hidden")
        if tls != self._last_tls:
            self._last_tls = tls
            self._sync_default_port(self._last_transport, tls)

    @on(Select.Changed, "#broker-transport")
    def handle_transport_changed(self, event: Select.Changed) -> None:
        event.stop()
        if not isinstance(event.value, str):
            return
        transport = event.value
        if self.query("#broker-ws-group"):
            self.query_one("#broker-ws-group").set_class(transport != "websockets", "-hidden")
        if transport != self._last_transport:
            self._last_transport = transport
            self._sync_default_port(transport, self._last_tls)

    @work
    async def _browse_ca_certs(self) -> None:
        paths = AppPaths(self.root) if self.root is not None else None
        start_dir = (
            paths.config_dir
            if paths is not None and paths.config_dir.is_dir()
            else (self.root or Path.home())
        )
        tmp_dir = paths.tmp_dir if paths is not None else Path.home()
        picked = await self.app.push_screen_wait(
            FilePickerDialog(
                start_dir,
                tmp_dir,
                title=t("setup.ca_picker_title"),
                hint=t("setup.broker_ca_certs_hint"),
                submit_label=t("dialog.ok"),
                allow_clipboard=False,
            )
        )
        if picked is not None and self.query("#broker-ca-certs"):
            self.query_one("#broker-ca-certs", Input).value = _format_picked_path(picked, self.root)
            self.query_one("#broker-error", Label).update("")

    @on(Button.Pressed)
    def handle_button(self, event: Button.Pressed) -> None:
        event.stop()
        button_id = event.button.id or ""
        if button_id == "broker-client-id-gen":
            self.query_one("#broker-client-id", Input).value = generate_client_id()
            self.query_one("#broker-error", Label).update("")
            return
        if button_id == "broker-ca-browse":
            self._browse_ca_certs()
            return
        if button_id != "ok":
            self.dismiss(None)
            return
        try:
            result = _build_broker_payload(
                base=self.initial,
                raw_name=self.query_one("#broker-name", Input).value,
                raw_host=self.query_one("#broker-host", Input).value,
                raw_port=self.query_one("#broker-port", Input).value,
                transport=str(self.query_one("#broker-transport", Select).value),
                raw_ws_path=self.query_one("#broker-ws-path", Input).value,
                tls=self.query_one("#broker-tls", Checkbox).value,
                raw_ca_certs=self.query_one("#broker-ca-certs", Input).value,
                raw_username=self.query_one("#broker-username", Input).value,
                raw_password=self.query_one("#broker-password", Input).value,
                raw_client_id=self.query_one("#broker-client-id", Input).value,
                raw_qos=self.query_one("#broker-qos", Select).value,
            )
        except ValueError as exc:
            self.query_one("#broker-error", Label).update(str(exc))
            return
        self.dismiss(result)


class BotEditDialog(Dialog[dict[str, Any]]):
    """新增或编辑单个 AI Bot 配置项。"""

    def __init__(self, title: str, initial: dict[str, Any] | None = None) -> None:
        super().__init__()
        self.dialog_title = title
        self.initial = deepcopy(initial or {})

    def compose(self) -> ComposeResult:
        item = self.initial
        with VerticalScroll(classes="dialog -wide"):
            yield Label(self.dialog_title, classes="dialog-title", markup=False)
            yield Label(t("setup.bot_name"), classes="field-label")
            yield Input(value=str(item.get("name") or ""), id="bot-name")
            yield Label(t("setup.bot_type"), classes="field-label")
            yield Select(constant.BOT_TYPE_OPTIONS, value=str(item.get("type") or "openai_chat"), allow_blank=False, id="bot-type")
            yield Label(t("setup.bot_compat"), classes="field-label")
            yield Select(constant.COMPAT_OPTIONS, value=str(item.get("compatibility") or "generic"),
                         allow_blank=False, id="bot-compat")
            yield Label(t("setup.bot_base_url"), classes="field-label")
            yield Input(value=str(item.get("base_url") or "https://api.openai.com/v1"), id="bot-url")
            yield Label(t("setup.bot_model"), classes="field-label")
            yield Input(value=str(item.get("model") or ""), id="bot-model")
            yield Label(t("setup.bot_api_key"), classes="field-label")
            yield Input(value=str(item.get("api_key") or ""), password=True, id="bot-key")
            with Horizontal(classes="dialog-buttons"):
                yield Button(t("dialog.ok"), id="ok", variant="primary")
                yield Button(t("dialog.cancel"), id="cancel")

    @on(Button.Pressed)
    def handle_button(self, event: Button.Pressed) -> None:
        event.stop()
        if event.button.id != "ok":
            self.dismiss(None)
            return
        result = deepcopy(self.initial)
        result.update({
            "name": self.query_one("#bot-name", Input).value.strip(),
            "type": str(self.query_one("#bot-type", Select).value),
            "compatibility": str(self.query_one("#bot-compat", Select).value),
            "web_search": bool(self.initial.get("web_search", False)),
            "base_url": self.query_one("#bot-url", Input).value.strip(),
            "model": self.query_one("#bot-model", Input).value.strip(),
            "api_key": self.query_one("#bot-key", Input).value.strip(),
            "system_prompt": self.initial.get("system_prompt"),
        })
        self.dismiss(result)


class ConfigSettingsDialog(Dialog[ConfigSettingsResult]):
    """登录后应用内配置管理：修改通知偏好（即时生效）以及 Broker / AI Bots（写入 config.yaml，重启生效）。"""

    def __init__(self, config_file: Path, initial_tab: str = "general") -> None:
        super().__init__()
        self.config_file = config_file
        self.active_tab = initial_tab if initial_tab in ("general", "brokers", "bots") else "general"
        self.raw_data = load_raw_config(config_file)
        self.original_brokers = deepcopy(self.raw_data.get("brokers") or [])
        self.original_bots = deepcopy(self.raw_data.get("ai", {}).get("bots") or [])
        self.brokers: list[dict[str, Any]] = deepcopy(self.original_brokers)
        self.bots: list[dict[str, Any]] = deepcopy(self.original_bots)

    def compose(self) -> ComposeResult:
        app_section = self.raw_data.get("app") or {}
        notify_options = [
            (t("setup.notify_mode_none"), constant.NOTIFY_MODE_NONE),
            (t("setup.notify_mode_bell"), constant.NOTIFY_MODE_BELL),
            (t("setup.notify_mode_osc"), constant.NOTIFY_MODE_OSC),
            (t("setup.notify_mode_both"), constant.NOTIFY_MODE_BOTH),
        ]
        with Vertical(classes="dialog -wide -config"):
            yield Label(t("setup.config_title"), classes="dialog-title")
            with Horizontal(id="config-tabs"):
                yield Button(t("setup.tab_general"), id="cfg-tab-general")
                yield Button(t("setup.tab_brokers"), id="cfg-tab-brokers")
                yield Button(t("setup.tab_bots"), id="cfg-tab-bots")

            with Vertical(id="cfg-pane-general"):
                yield Label(t("setup.notify_mode_label"), classes="field-label")
                yield Select(notify_options, value=str(app_section.get("notification_mode") or constant.NOTIFY_MODE_BELL),
                             allow_blank=False, id="cfg-notify-mode")
                yield Label(t("setup.max_file_mb"), classes="field-label")
                yield Input(value=str(app_section.get("max_file_mb") or 20), id="cfg-max-file-mb")

            with Vertical(id="cfg-pane-brokers", classes="-hidden"):
                yield OptionList(id="cfg-broker-list")
                with Horizontal(classes="dialog-buttons"):
                    yield Button(t("setup.add_broker"), id="cfg-broker-add")
                    yield Button(t("setup.edit_broker"), id="cfg-broker-edit")
                    yield Button(t("setup.toggle_broker"), id="cfg-broker-toggle")
                    yield Button(t("setup.delete_broker"), id="cfg-broker-del", classes="-danger")

            with Vertical(id="cfg-pane-bots", classes="-hidden"):
                yield OptionList(id="cfg-bot-list")
                with Horizontal(classes="dialog-buttons"):
                    yield Button(t("setup.add_bot"), id="cfg-bot-add")
                    yield Button(t("setup.edit_bot"), id="cfg-bot-edit")
                    yield Button(t("setup.delete_bot"), id="cfg-bot-del", classes="-danger")

            yield Label("", id="cfg-error", classes="dialog-error", markup=False)
            with Horizontal(classes="dialog-buttons"):
                yield Button(t("setup.save_config"), id="cfg-save", variant="primary")
                yield Button(t("dialog.cancel"), id="cancel")

    def on_mount(self) -> None:
        self.refresh_lists()
        self.switch_tab(self.active_tab)

    def switch_tab(self, tab: str) -> None:
        self.active_tab = tab
        for name in ("general", "brokers", "bots"):
            self.query_one(f"#cfg-pane-{name}").set_class(name != tab, "-hidden")
            self.query_one(f"#cfg-tab-{name}", Button).variant = "primary" if name == tab else "default"

    def refresh_lists(self) -> None:
        broker_list = self.query_one("#cfg-broker-list", OptionList)
        broker_list.clear_options()
        for index, item in enumerate(self.brokers):
            state = t("dialog.broker_connected") if item.get("enabled", True) else t("dialog.broker_disabled")
            label = f"{item.get('name', '?')}  ({item.get('host', '?')}:{item.get('port', '?')})  [{state}]"
            broker_list.add_option(Option(Text(label), id=str(index)))

        bot_list = self.query_one("#cfg-bot-list", OptionList)
        bot_list.clear_options()
        for index, item in enumerate(self.bots):
            label = f"{item.get('name', '?')}  ({item.get('model', '?')})"
            bot_list.add_option(Option(Text(label), id=str(index)))

    @on(Button.Pressed)
    def handle_button(self, event: Button.Pressed) -> None:
        event.stop()
        button_id = event.button.id or ""
        if button_id == "cancel":
            self.dismiss(None)
        elif button_id == "cfg-tab-general":
            self.switch_tab("general")
        elif button_id == "cfg-tab-brokers":
            self.switch_tab("brokers")
        elif button_id == "cfg-tab-bots":
            self.switch_tab("bots")
        elif button_id == "cfg-broker-add":
            self.edit_broker(None)
        elif button_id == "cfg-broker-edit":
            index = self.query_one("#cfg-broker-list", OptionList).highlighted
            if isinstance(index, int) and 0 <= index < len(self.brokers):
                self.edit_broker(index)
        elif button_id == "cfg-broker-toggle":
            index = self.query_one("#cfg-broker-list", OptionList).highlighted
            if isinstance(index, int) and 0 <= index < len(self.brokers):
                self.brokers[index]["enabled"] = not bool(self.brokers[index].get("enabled", True))
                self.refresh_lists()
        elif button_id == "cfg-broker-del":
            index = self.query_one("#cfg-broker-list", OptionList).highlighted
            if isinstance(index, int) and 0 <= index < len(self.brokers):
                self.brokers.pop(index)
                self.refresh_lists()
        elif button_id == "cfg-bot-add":
            self.edit_bot(None)
        elif button_id == "cfg-bot-edit":
            index = self.query_one("#cfg-bot-list", OptionList).highlighted
            if isinstance(index, int) and 0 <= index < len(self.bots):
                self.edit_bot(index)
        elif button_id == "cfg-bot-del":
            index = self.query_one("#cfg-bot-list", OptionList).highlighted
            if isinstance(index, int) and 0 <= index < len(self.bots):
                self.bots.pop(index)
                self.refresh_lists()
        elif button_id == "cfg-save":
            self.save_settings()

    @work
    async def edit_broker(self, index: int | None) -> None:
        title = t("setup.add_broker") if index is None else t("setup.edit_broker")
        initial = None if index is None else self.brokers[index]
        root = self.config_file.resolve().parents[1]
        result = await self.app.push_screen_wait(BrokerEditDialog(title, initial, root=root))
        if result is None:
            return
        if index is None:
            self.brokers.append(result)
        else:
            self.brokers[index] = result
        self.refresh_lists()

    @work
    async def edit_bot(self, index: int | None) -> None:
        title = t("setup.add_bot") if index is None else t("setup.edit_bot")
        initial = None if index is None else self.bots[index]
        result = await self.app.push_screen_wait(BotEditDialog(title, initial))
        if result is None:
            return
        if index is None:
            self.bots.append(result)
        else:
            self.bots[index] = result
        self.refresh_lists()

    def save_settings(self) -> None:
        error = self.query_one("#cfg-error", Label)
        try:
            max_file = int(self.query_one("#cfg-max-file-mb", Input).value.strip())
        except ValueError:
            error.update("max_file_mb must be an integer")
            return
        raw_notify_mode = str(self.query_one("#cfg-notify-mode", Select).value)
        notify_mode = constant.NOTIFICATION_MODES.get(raw_notify_mode, constant.NOTIFY_MODE_BELL)
        payload = deepcopy(self.raw_data)
        payload.setdefault("app", {})
        payload["app"]["notification_mode"] = notify_mode
        payload["app"]["max_file_mb"] = max_file
        payload["brokers"] = self.brokers
        payload.setdefault("ai", {})
        payload["ai"]["bots"] = self.bots
        try:
            save_raw_config(self.config_file, payload)
        except Exception as exc:  # noqa: BLE001 - show validation detail in dialog
            error.update(str(exc).splitlines()[0][:140])
            return
        restart_required = (self.brokers != self.original_brokers) or (self.bots != self.original_bots)
        self.dismiss({
            "saved": True,
            "restart_required": restart_required,
            "notification_mode": notify_mode,
            "max_file_mb": max_file,
        })
