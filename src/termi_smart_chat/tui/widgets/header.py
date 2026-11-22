from textual.app import ComposeResult
from textual.containers import Horizontal
from textual.widgets import Button, Label

from termi_smart_chat.i18n import t
from termi_smart_chat.model.broker import BrokerStatus


class HeaderButton(Button):
    pass


class AppHeader(Horizontal):

    def __init__(self, user_name: str, **kwargs) -> None:
        super().__init__(**kwargs)
        self._user_name = user_name

    def compose(self) -> ComposeResult:
        yield Label(t("app.title"), id="app-title")
        yield HeaderButton("", id="mqtt-status")
        yield Label(t("header.no_session"), id="e2ee-status")
        yield Label("", id="header-spacer")
        yield Label("", id="total-unread", markup=False)
        yield HeaderButton("", id="requests", classes="-hidden")
        yield HeaderButton(t("header.lang"), id="lang-toggle")
        yield HeaderButton(self._user_name, id="user-menu")

    def set_broker_status(self, statuses: dict[str, BrokerStatus]) -> None:
        enabled = [s for s in statuses.values() if s.enabled]
        connected = sum(1 for s in enabled if s.connected)
        button = self.query_one("#mqtt-status", Button)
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
