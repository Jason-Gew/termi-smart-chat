# noinspection PyPackageRequirements
from rich.text import Text
from textual import on
from textual.app import ComposeResult
from textual.containers import Horizontal, HorizontalGroup
from textual.widgets import Button, Label, Select

from termi_smart_chat.i18n import t
from termi_smart_chat.model import constant
from termi_smart_chat.model.broker import BrokerStatus


class HeaderButton(Button):
    pass


class AppHeader(Horizontal):

    def __init__(self, user_name: str, **kwargs) -> None:
        super().__init__(**kwargs)
        self._user_name = user_name
        self._compact = False

    def compose(self) -> ComposeResult:
        yield HeaderButton(f"{t('app.title')} {constant.POINT_DOWN}", id="user-menu")
        yield HeaderButton("", id="mqtt-status")
        yield Label(t("header.no_session"), id="e2ee-status")
        yield Label("", id="header-spacer")
        yield Label("", id="total-unread", markup=False)
        yield HeaderButton("", id="requests", classes="-hidden")
        yield HeaderButton(t("header.lang"), id="lang-toggle")
        with HorizontalGroup(id="header-preferences"):
            yield Select(
                [(Text(name), name) for name in sorted(self.app.available_themes)],
                value=self.app.theme, allow_blank=False, compact=True, id="theme-select", tooltip=t("header.theme"),
            )

    def set_compact(self, compact: bool) -> None:
        self._compact = compact
        if self.query("#user-menu"):
            self.query_one("#user-menu", Button).label = (
                constant.POINT_DOWN if compact else f"{t('app.title')} {constant.POINT_DOWN}"
            )

    def on_mount(self) -> None:
        self.watch(self.app, "theme", self._sync_theme, init=False)

    def _sync_theme(self, name: str) -> None:
        self.query_one("#theme-select", Select).value = name

    @on(Select.Changed, "#theme-select")
    def _set_theme(self, event: Select.Changed) -> None:
        if isinstance(event.value, str) and event.value == event.select.value and event.value != self.app.theme:
            self.app.theme = event.value

    def set_broker_status(self, statuses: dict[str, BrokerStatus]) -> None:
        enabled = [s for s in statuses.values() if s.enabled]
        connected = sum(1 for s in enabled if s.connected)
        button = self.query_one("#mqtt-status", Button)
        if not enabled:
            button.label = t("header.pure_ai_mode")
            button.set_class(False, "-ok")
            button.set_class(False, "-partial")
            button.set_class(False, "-down")
            button.set_class(True, "-ai")
            return
        button.set_class(False, "-ai")
        button.label = f"{t('header.mqtt', connected=connected, enabled=len(enabled))} {t('header.connected')}"
        button.set_class(connected == len(enabled) and connected > 0, "-ok")
        button.set_class(0 < connected < len(enabled), "-partial")
        button.set_class(connected == 0, "-down")

    def set_e2ee(self, text: str, state: str) -> None:
        label = self.query_one("#e2ee-status", Label)
        label.update(text)
        for name in ("-verified", "-unverified", "-group", "-ai", "-none"):
            label.set_class(name == f"-{state}", name)

    def set_requests(self, count: int) -> None:
        button = self.query_one("#requests", Button)
        button.label = t("header.requests", count=count)
        button.set_class(count == 0, "-hidden")
