import asyncio

from textual import on, work
from textual.app import ComposeResult
from textual.containers import Center, Vertical
from textual.screen import Screen
from textual.widgets import Button, Input, Label, Static

from termi_smart_chat.i18n import t
from termi_smart_chat.model.exception import AuthError
from termi_smart_chat.model.user_meta import User
from termi_smart_chat.service.base import AuthService


class LoginScreen(Screen[User]):

    def __init__(self, auth: AuthService, local_name: str | None, password_hint: str | None = None) -> None:
        super().__init__()
        self._auth = auth
        self._registered = auth.is_registered()
        self._local_name = local_name
        self._password_hint = (password_hint or "").strip() or None
        if not self._registered:
            self.add_class("-register")

    def compose(self) -> ComposeResult:
        with Center(id="login-center"):
            with Vertical(id="login-box"):
                yield Label(t("app.title"), id="login-app-title")
                if self._registered:
                    yield Label(t("login.login_title"), classes="login-title")
                    yield Label(self._local_name or "", id="login-user", markup=False)
                else:
                    yield Label(t("login.register_title"), classes="login-title")
                    yield Label(t("login.name"), classes="field-label")
                    yield Input(id="login-name", classes="login-input")
                yield Label(t("login.password"), classes="field-label")
                if self._registered and self._password_hint:
                    yield Label(t("login.saved_hint", hint=self._password_hint), id="saved-password-hint",
                                markup=False)
                yield Input(password=True, id="login-password", classes="login-input")
                if not self._registered:
                    yield Label(t("login.confirm"), classes="field-label")
                    yield Input(password=True, id="login-confirm", classes="login-input")
                    yield Label(t("login.password_hint"), classes="field-label")
                    yield Input(placeholder=t("login.password_hint_placeholder"), id="login-password-hint",
                                classes="login-input")
                yield Label("", id="login-error", markup=False)
                yield Button(t("login.login") if self._registered else t("login.register"), id="login-submit",
                             variant="primary")
                yield Static(t("login.hint"), id="login-hint")

    def on_mount(self) -> None:
        self.query_one("#login-password" if self._registered else "#login-name", Input).focus()

    def _error(self, text: str) -> None:
        self.query_one("#login-error", Label).update(text)

    @on(Input.Submitted)
    @on(Button.Pressed, "#login-submit")
    def _submit(self) -> None:
        self._do_submit()

    @work(exclusive=True)
    async def _do_submit(self) -> None:
        password = self.query_one("#login-password", Input).value
        button = self.query_one("#login-submit", Button)
        try:
            if self._registered:
                button.disabled = True
                self._error(t("login.working"))
                user = await asyncio.to_thread(self._auth.login, password)
            else:
                name = self.query_one("#login-name", Input).value
                if password != self.query_one("#login-confirm", Input).value:
                    self._error(t("login.mismatch"))
                    return
                button.disabled = True
                self._error(t("login.working"))
                hint = self.query_one("#login-password-hint", Input).value
                user = await asyncio.to_thread(self._auth.register, name, password, hint)
        except AuthError as e:
            self._error(e.message)
            button.disabled = False
            return
        self.dismiss(user)
