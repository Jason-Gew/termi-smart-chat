import asyncio

from loguru import logger
from textual.app import App
from textual.binding import Binding
from textual.message import Message
from textual.theme import Theme

from termi_smart_chat import i18n
from termi_smart_chat.i18n import t
from termi_smart_chat.model import constant
from termi_smart_chat.model.events import UiEvent
from termi_smart_chat.model.user_meta import User
from termi_smart_chat.service.base import EventSink
from termi_smart_chat.service.container import AppContext, Services, ServicesFactory
from termi_smart_chat.tui.screens.login import LoginScreen
from termi_smart_chat.tui.screens.main import MainScreen
from termi_smart_chat.tui.theme_loader import DEFAULT_THEME, register_themes
from termi_smart_chat.util.logging import sanitize


class UiEventMessage(Message):

    def __init__(self, event: UiEvent) -> None:
        super().__init__()
        self.event = event


class AppEventSink(EventSink):

    def __init__(self, app: App) -> None:
        self._app = app

    def emit(self, event: UiEvent) -> None:
        self._app.post_message(UiEventMessage(event))


class TermiChatApp(App):
    """
    Main TUI App Entry
    """
    CSS_PATH = ["styles/app.tcss", "styles/login.tcss", "styles/main.tcss", "styles/dialogs.tcss"]
    TITLE = constant.APP_TITLE
    BINDINGS = [Binding("ctrl+q", "quit", priority=True, show=False)]
    ENABLE_COMMAND_PALETTE = True

    def __init__(self, ctx: AppContext, factory: ServicesFactory, log_buffer=None) -> None:
        self.left_width = ctx.config.app.sidebar_left_width
        self.right_width = ctx.config.app.sidebar_right_width
        self.startup_widths = (self.left_width, self.right_width)
        self.log_buffer = log_buffer
        super().__init__()
        self.ctx = ctx
        self._factory = factory
        self.user: User | None = None
        self.services: Services | None = None
        self.main_screen: MainScreen | None = None
        self._stopping = False
        self.sink = AppEventSink(self)

    def get_css_variables(self) -> dict[str, str]:
        return {**super().get_css_variables(), "sidebar-left": str(self.left_width),
                "sidebar-right": str(self.right_width)}

    def on_mount(self) -> None:
        skipped = register_themes(self, self.ctx.paths.user_theme_dir)
        i18n.load(self.ctx.config.app.language)
        self._apply_theme(self.ctx.config.app.theme)
        for file, reason in skipped:
            self.notify(t("notice.theme_skipped", file=file, reason=reason), severity="warning")
        self.theme_changed_signal.subscribe(self, self._on_theme_changed)
        local = self.ctx.users.get_local()
        self.push_screen(LoginScreen(self.ctx.auth, local.name if local else None,
                                     local.password_hint if local else None), self._on_login)

    def _apply_theme(self, name: str | None) -> None:
        if name in ("termi-light", "termi-dark"):
            name = "terminal-light" if name == "termi-light" else "terminal-dark"
        if name and name in self.available_themes:
            self.theme = name
            return
        if name and name != DEFAULT_THEME:
            self.notify(t("notice.theme_fallback", name=name), severity="warning")
        self.theme = DEFAULT_THEME

    def _on_theme_changed(self, theme: Theme) -> None:
        if self.user is not None and self.user.theme != theme.name:
            self.user.theme = theme.name
            self.ctx.users.save(self.user)

    def _on_login(self, user: User | None) -> None:
        if user is None:
            self.exit()
            return
        self.user = user
        if user.language:
            i18n.load(user.language)
        if user.theme:
            self._apply_theme(user.theme)
        services = self._factory(user, self.sink)
        screen = MainScreen(services, services.bots)
        self.services = services
        self.main_screen = screen
        self.push_screen(screen)
        self.run_worker(services.start(), name="services-start")

    async def on_ui_event_message(self, message: UiEventMessage) -> None:
        screen = self.main_screen
        if screen is None or not screen.is_mounted:
            return
        try:
            await screen.handle_event(message.event)
        except Exception as e:  # noqa: BLE001 - UI refresh errors must not kill the app
            logger.exception("ui event failed: {}", sanitize(e))


    async def action_quit(self) -> None:
        if not self._stopping:
            self._stopping = True
            if self.services is not None:
                try:
                    await asyncio.wait_for(self.services.stop(), 12)
                except TimeoutError:
                    logger.warning("services stop timed out")
                except Exception as e:  # noqa: BLE001
                    logger.warning("services stop failed: {}", sanitize(e))
        self.exit()
