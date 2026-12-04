from collections.abc import Callable
from pathlib import Path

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
from termi_smart_chat.tui.screens.setup import SetupResult, SetupScreen
from termi_smart_chat.tui.theme_loader import register_themes
from termi_smart_chat.tui.ui_logging import UiLogBuffer
from termi_smart_chat.ui.lifecycle import AppSessionLifecycle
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
    BINDINGS = [Binding(constant.APP_QUIT, "quit", priority=True, show=False)]
    ENABLE_COMMAND_PALETTE = True

    def __init__(
        self,
        ctx: AppContext | None,
        factory: ServicesFactory | None = None,
        log_buffer: UiLogBuffer | None = None,
        *,
        setup_root: Path | None = None,
        context_builder: Callable[[Path], AppContext] | None = None,
        services_builder: Callable[[AppContext, User, EventSink], Services] | None = None,
        on_context_ready: Callable[[AppContext], UiLogBuffer | None] | None = None,
    ) -> None:
        self.left_width = (
            ctx.config.app.sidebar_left_width if ctx is not None else constant.DEFAULT_SIDEBAR_LEFT_WIDTH
        )
        self.right_width = (
            ctx.config.app.sidebar_right_width if ctx is not None else constant.DEFAULT_SIDEBAR_RIGHT_WIDTH
        )
        self.startup_widths: tuple[int, int] = (self.left_width, self.right_width)
        self.log_buffer: UiLogBuffer | None = log_buffer
        super().__init__()
        self.lifecycle = AppSessionLifecycle(ctx)
        self._factory = factory
        self.setup_root = setup_root
        self.context_builder = context_builder
        self.services_builder = services_builder
        self.on_context_ready = on_context_ready
        self.main_screen: MainScreen | None = None
        self.setup_exit_message: str | None = None
        self._themes_registered = False
        self.sink = AppEventSink(self)

    @property
    def ctx(self) -> AppContext | None:
        return self.lifecycle.ctx

    @ctx.setter
    def ctx(self, value: AppContext | None) -> None:
        self.lifecycle.ctx = value

    @property
    def user(self) -> User | None:
        return self.lifecycle.user

    @user.setter
    def user(self, value: User | None) -> None:
        self.lifecycle.user = value

    @property
    def services(self) -> Services | None:
        return self.lifecycle.services

    @services.setter
    def services(self, value: Services | None) -> None:
        self.lifecycle.services = value

    @property
    def pending_secrets(self):
        return self.lifecycle.pending_secrets

    def get_css_variables(self) -> dict[str, str]:
        return {**super().get_css_variables(), "sidebar-left": str(self.left_width),
                "sidebar-right": str(self.right_width)}

    def _ensure_themes(self, user_theme_dir: Path) -> list[tuple[str, str]]:
        if self._themes_registered:
            return []
        self._themes_registered = True
        return register_themes(self, user_theme_dir)

    def on_mount(self) -> None:
        if self.ctx is None and self.setup_root is not None:
            i18n.load(i18n.FALLBACK)
            self._ensure_themes(self.setup_root / "config" / "themes")
            self._apply_theme(constant.DEFAULT_THEME)
            self.push_screen(SetupScreen(self.setup_root), self.handle_setup_done)
            return
        assert self.ctx is not None
        self.start_with_context(self.ctx)

    def handle_setup_done(self, result: SetupResult | Path | None) -> None:
        if result is None:
            self.exit()
            return
        if isinstance(result, SetupResult) and result.manual_edit:
            i18n.load(result.language)
            key = "setup.manual_edit_created" if result.template_created else "setup.manual_edit_exists"
            self.setup_exit_message = t(key, path=result.config_path)
            self.exit()
            return
        config_path = result.config_path if isinstance(result, SetupResult) else result
        if isinstance(result, SetupResult) and result.staged_secrets:
            self.pending_secrets.stage(result.staged_secrets)
        if config_path is None or self.setup_root is None or self.context_builder is None:
            self.exit()
            return
        ctx = self.context_builder(self.setup_root)
        self.ctx = ctx
        builder = self.services_builder
        if builder is not None:
            self._factory = lambda me, sink: builder(ctx, me, sink)
        if self.on_context_ready is not None:
            result = self.on_context_ready(ctx)
            if result is not None:
                self.log_buffer = result
        self.left_width = ctx.config.app.sidebar_left_width
        self.right_width = ctx.config.app.sidebar_right_width
        self.startup_widths = (self.left_width, self.right_width)
        self.refresh_css(animate=False)
        self.start_with_context(ctx)

    def start_with_context(self, ctx: AppContext) -> None:
        skipped = self._ensure_themes(ctx.paths.user_theme_dir)
        i18n.load(ctx.config.app.language)
        self._apply_theme(ctx.config.app.theme)
        for file, reason in skipped:
            self.notify(t("notice.theme_skipped", file=file, reason=reason), severity="warning")
        self.theme_changed_signal.subscribe(self, self._on_theme_changed)
        local = ctx.users.get_local()
        self.push_screen(LoginScreen(ctx.auth, local.name if local else None,
                                     local.password_hint if local else None), self._on_login)

    def _apply_theme(self, name: str | None) -> None:
        if name in constant.LEGACY_THEME_MAP:
            name = constant.LEGACY_THEME_MAP[name]
        if name and name in self.available_themes:
            self.theme = name
            return
        if name and name != constant.DEFAULT_THEME:
            self.notify(t("notice.theme_fallback", name=name), severity="warning")
        self.theme = constant.DEFAULT_THEME

    def _on_theme_changed(self, theme: Theme) -> None:
        if self.ctx is not None and self.user is not None and self.user.theme != theme.name:
            self.user.theme = theme.name
            self.ctx.users.save(self.user)

    def _on_login(self, user: User | None) -> None:
        if user is None:
            self.lifecycle.clear_pending_secrets()
            self.exit()
            return
        if user.theme:
            self._apply_theme(user.theme)
        assert self._factory is not None
        services = self.lifecycle.complete_login(
            user,
            self._factory,
            self.sink,
            on_secrets_resolved=self.log_buffer.add_secrets if self.log_buffer is not None else None,
        )
        screen = MainScreen(services, services.bots)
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
        await self.lifecycle.shutdown()
        self.exit()
