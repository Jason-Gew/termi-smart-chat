"""首次启动 TUI 引导向导与登录后应用内配置管理弹窗。"""

from copy import deepcopy
from pathlib import Path
from typing import Any

from rich.text import Text
from textual import on, work
from textual.app import ComposeResult
from textual.containers import Center, Horizontal, Vertical, VerticalScroll
from textual.screen import Screen
from textual.widgets import Button, Checkbox, Input, Label, OptionList, Select, Static
from textual.widgets.option_list import Option

from termi_smart_chat.config.app_config import AppPaths
from termi_smart_chat.config.bootstrap import REQUIRED_INPUT, load_raw_config, save_raw_config
from termi_smart_chat.i18n import t
from termi_smart_chat.tui.screens.dialogs import Dialog

BOT_TYPES = [("OpenAI Chat Completions", "openai_chat"), ("OpenAI Responses API", "openai_responses")]
COMPAT_OPTIONS = [
    ("generic", "generic"),
    ("openai", "openai"),
    ("deepseek", "deepseek"),
    ("glm", "glm"),
    ("qwen", "qwen"),
]
TRANSPORT_OPTIONS = [("TCP", "tcp"), ("WebSockets", "websockets")]


def _clean_placeholder(value: Any) -> str:
    text = "" if value is None else str(value)
    return "" if REQUIRED_INPUT in text else text


class SetupScreen(Screen[Path | None]):
    """首次启动配置向导：支持纯 AI 模式（免 Broker）或 AI + MQTT 加密聊天模式。"""

    def __init__(self, root: Path, initial_mode: str = "pure_ai") -> None:
        super().__init__()
        self.root = root.resolve()
        self.paths = AppPaths(self.root)
        self.mode = initial_mode if initial_mode in ("pure_ai", "full") else "pure_ai"
        self.raw_template = load_raw_config(self.paths.config_file)

    def compose(self) -> ComposeResult:
        bots = self.raw_template.get("ai", {}).get("bots") or []
        bot = bots[0] if bots and isinstance(bots[0], dict) else {}
        brokers = self.raw_template.get("brokers") or []
        broker = brokers[0] if brokers and isinstance(brokers[0], dict) else {}

        with Center(id="setup-center"):
            with VerticalScroll(id="setup-box"):
                yield Label(t("app.title"), id="setup-app-title")
                yield Label(t("setup.title"), classes="dialog-title")
                yield Static(t("setup.subtitle"), classes="dialog-hint")
                with Horizontal(id="setup-mode-row"):
                    yield Button(t("setup.mode_pure_ai"), id="mode-pure-ai",
                                 variant="primary" if self.mode == "pure_ai" else "default")
                    yield Button(t("setup.mode_full"), id="mode-full",
                                 variant="primary" if self.mode == "full" else "default")

                with Vertical(id="setup-broker-section", classes="-hidden" if self.mode == "pure_ai" else ""):
                    yield Label(t("setup.broker_section"), classes="section-title")
                    yield Label(t("setup.broker_name"), classes="field-label")
                    yield Input(value=_clean_placeholder(broker.get("name") or "my-broker"), id="setup-broker-name")
                    yield Label(t("setup.broker_host"), classes="field-label")
                    yield Input(value=_clean_placeholder(broker.get("host")), placeholder="mqtt.example.com",
                                id="setup-broker-host")
                    yield Label(t("setup.broker_port"), classes="field-label")
                    yield Input(value=str(broker.get("port") or 8883), id="setup-broker-port")
                    yield Label(t("setup.broker_transport"), classes="field-label")
                    yield Select(TRANSPORT_OPTIONS, value=str(broker.get("transport") or "tcp"),
                                 allow_blank=False, id="setup-broker-transport")
                    yield Checkbox(t("setup.broker_tls"), bool(broker.get("tls", True)), id="setup-broker-tls")
                    yield Label(t("setup.broker_username"), classes="field-label")
                    yield Input(value=_clean_placeholder(broker.get("username")), id="setup-broker-username")
                    yield Label(t("setup.broker_password"), classes="field-label")
                    yield Input(value=_clean_placeholder(broker.get("password")), password=True,
                                id="setup-broker-password")

                with Vertical(id="setup-ai-section"):
                    yield Label(t("setup.ai_section"), classes="section-title")
                    yield Static(t("setup.ai_optional_hint"), classes="dialog-hint")
                    yield Label(t("setup.bot_name"), classes="field-label")
                    yield Input(value=_clean_placeholder(bot.get("name") or "My AI Bot"), id="setup-bot-name")
                    yield Label(t("setup.bot_type"), classes="field-label")
                    yield Select(BOT_TYPES, value=str(bot.get("type") or "openai_chat"),
                                 allow_blank=False, id="setup-bot-type")
                    yield Label(t("setup.bot_compat"), classes="field-label")
                    yield Select(COMPAT_OPTIONS, value=str(bot.get("compatibility") or "generic"),
                                 allow_blank=False, id="setup-bot-compat")
                    yield Label(t("setup.bot_base_url"), classes="field-label")
                    yield Input(value=_clean_placeholder(bot.get("base_url") or "https://api.openai.com/v1"),
                                id="setup-bot-url")
                    yield Label(t("setup.bot_model"), classes="field-label")
                    yield Input(value=_clean_placeholder(bot.get("model") or "gpt-4o-mini"), id="setup-bot-model")
                    yield Label(t("setup.bot_api_key"), classes="field-label")
                    yield Input(value=_clean_placeholder(bot.get("api_key")), password=True, id="setup-bot-key")

                yield Label("", id="setup-error", classes="dialog-error", markup=False)
                with Horizontal(classes="dialog-buttons"):
                    yield Button(t("setup.save_and_continue"), id="setup-save", variant="primary")
                    yield Button(t("setup.quit"), id="setup-quit")

    def on_mount(self) -> None:
        self.apply_mode(self.mode)

    def apply_mode(self, mode: str) -> None:
        self.mode = mode
        pure = mode == "pure_ai"
        self.query_one("#setup-broker-section").set_class(pure, "-hidden")
        self.query_one("#mode-pure-ai", Button).variant = "primary" if pure else "default"
        self.query_one("#mode-full", Button).variant = "default" if pure else "primary"
        self.query_one("#setup-error", Label).update("")

    def build_config_dict(self) -> dict[str, Any]:
        data = deepcopy(self.raw_template)
        data.setdefault("app", {})
        data.setdefault("presence", {})
        data.setdefault("ai", {})
        data.setdefault("web_search", {"enabled": False, "provider": "tavily", "tavily": {"api_key": ""}})

        brokers: list[dict[str, Any]] = []
        if self.mode == "full":
            host = self.query_one("#setup-broker-host", Input).value.strip()
            name = self.query_one("#setup-broker-name", Input).value.strip() or "my-broker"
            raw_port = self.query_one("#setup-broker-port", Input).value.strip()
            try:
                port = int(raw_port)
            except ValueError:
                raise ValueError(f"invalid broker port: {raw_port}") from None
            username = self.query_one("#setup-broker-username", Input).value.strip() or None
            password = self.query_one("#setup-broker-password", Input).value or None
            if username is None:
                password = None
            brokers.append({
                "name": name,
                "enabled": True,
                "host": host,
                "port": port,
                "transport": str(self.query_one("#setup-broker-transport", Select).value),
                "ws_path": "/mqtt",
                "tls": self.query_one("#setup-broker-tls", Checkbox).value,
                "ca_certs": None,
                "username": username,
                "password": password,
                "client_id": None,
                "topic_prefix": "tsc",
                "qos": 1,
                "keepalive_seconds": 30,
                "session_expiry_hours": 168,
            })
        data["brokers"] = brokers

        bot_key = self.query_one("#setup-bot-key", Input).value.strip()
        bot_name = self.query_one("#setup-bot-name", Input).value.strip()
        bot_url = self.query_one("#setup-bot-url", Input).value.strip()
        bot_model = self.query_one("#setup-bot-model", Input).value.strip()
        bots: list[dict[str, Any]] = []
        if self.mode == "pure_ai" or bot_key:
            bots.append({
                "name": bot_name,
                "type": str(self.query_one("#setup-bot-type", Select).value),
                "compatibility": str(self.query_one("#setup-bot-compat", Select).value),
                "web_search": False,
                "base_url": bot_url,
                "model": bot_model,
                "api_key": bot_key,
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
        if button_id == "mode-pure-ai":
            self.apply_mode("pure_ai")
        elif button_id == "mode-full":
            self.apply_mode("full")
        elif button_id == "setup-quit":
            self.dismiss(None)
        elif button_id == "setup-save":
            self.save_and_continue()

    def save_and_continue(self) -> None:
        error = self.query_one("#setup-error", Label)
        try:
            payload = self.build_config_dict()
            save_raw_config(self.paths.config_file, payload)
        except Exception as exc:  # noqa: BLE001 - show validation detail in wizard
            error.update(str(exc).splitlines()[0][:140])
            return
        self.dismiss(self.paths.config_file)


class BrokerEditDialog(Dialog[dict[str, Any]]):
    """新增或编辑单个 MQTT Broker 配置项。"""

    def __init__(self, title: str, initial: dict[str, Any] | None = None) -> None:
        super().__init__()
        self.dialog_title = title
        self.initial = deepcopy(initial or {})

    def compose(self) -> ComposeResult:
        item = self.initial
        with VerticalScroll(classes="dialog -wide"):
            yield Label(self.dialog_title, classes="dialog-title", markup=False)
            yield Label(t("setup.broker_name"), classes="field-label")
            yield Input(value=str(item.get("name") or ""), id="broker-name")
            yield Label(t("setup.broker_host"), classes="field-label")
            yield Input(value=str(item.get("host") or ""), id="broker-host")
            yield Label(t("setup.broker_port"), classes="field-label")
            yield Input(value=str(item.get("port") or 8883), id="broker-port")
            yield Label(t("setup.broker_transport"), classes="field-label")
            yield Select(TRANSPORT_OPTIONS, value=str(item.get("transport") or "tcp"),
                         allow_blank=False, id="broker-transport")
            yield Checkbox(t("setup.broker_tls"), bool(item.get("tls", True)), id="broker-tls")
            yield Label(t("setup.broker_username"), classes="field-label")
            yield Input(value="" if item.get("username") is None else str(item.get("username")), id="broker-username")
            yield Label(t("setup.broker_password"), classes="field-label")
            yield Input(value="" if item.get("password") is None else str(item.get("password")),
                        password=True, id="broker-password")
            yield Label("", id="broker-error", classes="dialog-error", markup=False)
            with Horizontal(classes="dialog-buttons"):
                yield Button(t("dialog.ok"), id="ok", variant="primary")
                yield Button(t("dialog.cancel"), id="cancel")

    @on(Button.Pressed)
    def handle_button(self, event: Button.Pressed) -> None:
        event.stop()
        if event.button.id != "ok":
            self.dismiss(None)
            return
        try:
            port = int(self.query_one("#broker-port", Input).value.strip())
        except ValueError:
            self.query_one("#broker-error", Label).update("Invalid port")
            return
        username = self.query_one("#broker-username", Input).value.strip() or None
        password = self.query_one("#broker-password", Input).value or None
        if username is None:
            password = None
        result = deepcopy(self.initial)
        result.update({
            "name": self.query_one("#broker-name", Input).value.strip(),
            "enabled": bool(self.initial.get("enabled", True)),
            "host": self.query_one("#broker-host", Input).value.strip(),
            "port": port,
            "transport": str(self.query_one("#broker-transport", Select).value),
            "ws_path": str(self.initial.get("ws_path") or "/mqtt"),
            "tls": self.query_one("#broker-tls", Checkbox).value,
            "ca_certs": self.initial.get("ca_certs"),
            "username": username,
            "password": password,
            "client_id": self.initial.get("client_id"),
            "topic_prefix": str(self.initial.get("topic_prefix") or "tsc"),
            "qos": int(self.initial.get("qos") or 1),
            "keepalive_seconds": int(self.initial.get("keepalive_seconds") or 30),
            "session_expiry_hours": int(self.initial.get("session_expiry_hours") or 168),
        })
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
            yield Select(BOT_TYPES, value=str(item.get("type") or "openai_chat"), allow_blank=False, id="bot-type")
            yield Label(t("setup.bot_compat"), classes="field-label")
            yield Select(COMPAT_OPTIONS, value=str(item.get("compatibility") or "generic"),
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


class ConfigSettingsDialog(Dialog[dict[str, Any]]):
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
            (t("setup.notify_mode_none"), "none"),
            (t("setup.notify_mode_bell"), "bell"),
            (t("setup.notify_mode_osc"), "osc"),
            (t("setup.notify_mode_both"), "both"),
        ]
        with Vertical(classes="dialog -wide -config"):
            yield Label(t("setup.config_title"), classes="dialog-title")
            with Horizontal(id="config-tabs"):
                yield Button(t("setup.tab_general"), id="cfg-tab-general")
                yield Button(t("setup.tab_brokers"), id="cfg-tab-brokers")
                yield Button(t("setup.tab_bots"), id="cfg-tab-bots")

            with Vertical(id="cfg-pane-general"):
                yield Label(t("setup.notify_mode_label"), classes="field-label")
                yield Select(notify_options, value=str(app_section.get("notification_mode") or "bell"),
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
            if index is not None and 0 <= index < len(self.brokers):
                self.edit_broker(index)
        elif button_id == "cfg-broker-toggle":
            index = self.query_one("#cfg-broker-list", OptionList).highlighted
            if index is not None and 0 <= index < len(self.brokers):
                self.brokers[index]["enabled"] = not bool(self.brokers[index].get("enabled", True))
                self.refresh_lists()
        elif button_id == "cfg-broker-del":
            index = self.query_one("#cfg-broker-list", OptionList).highlighted
            if index is not None and 0 <= index < len(self.brokers):
                self.brokers.pop(index)
                self.refresh_lists()
        elif button_id == "cfg-bot-add":
            self.edit_bot(None)
        elif button_id == "cfg-bot-edit":
            index = self.query_one("#cfg-bot-list", OptionList).highlighted
            if index is not None and 0 <= index < len(self.bots):
                self.edit_bot(index)
        elif button_id == "cfg-bot-del":
            index = self.query_one("#cfg-bot-list", OptionList).highlighted
            if index is not None and 0 <= index < len(self.bots):
                self.bots.pop(index)
                self.refresh_lists()
        elif button_id == "cfg-save":
            self.save_settings()

    @work
    async def edit_broker(self, index: int | None) -> None:
        title = t("setup.add_broker") if index is None else t("setup.edit_broker")
        initial = None if index is None else self.brokers[index]
        result = await self.app.push_screen_wait(BrokerEditDialog(title, initial))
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
        notify_mode = str(self.query_one("#cfg-notify-mode", Select).value)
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
