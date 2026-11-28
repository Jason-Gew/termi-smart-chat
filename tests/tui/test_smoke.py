"""连上 Broker 后的界面冒烟：登录、建群、发消息、邀请和 AI 会话。"""
from pathlib import Path

import pytest

from termi_smart_chat import i18n
from termi_smart_chat.main import build_context, build_services
from termi_smart_chat.model.message import MessageStatus
from termi_smart_chat.model.sessions import SessionType
from termi_smart_chat.tui.app import TermiChatApp
from termi_smart_chat.tui.screens.dialogs import FormDialog, InviteDialog
from termi_smart_chat.tui.screens.login import LoginScreen
from termi_smart_chat.tui.screens.main import MainScreen
from termi_smart_chat.tui.widgets.chat_view import Composer, MessageView
from termi_smart_chat.tui.widgets.session_list import SessionEntry

from tests.ai.fake_llm import FakeLLM
from tests.ai.helpers import config_with_bots
from tests.support import PUBLIC_BROKER_CONFIG

pytestmark = pytest.mark.network


async def wait_until(pilot, predicate, timeout=20.0):
    for _ in range(int(timeout / 0.1)):
        if predicate():
            return
        await pilot.pause(0.1)
    raise AssertionError("timeout")


async def register(app: TermiChatApp, pilot, name: str = "alice") -> MainScreen:
    await wait_until(pilot, lambda: isinstance(app.screen, LoginScreen))
    app.screen.query_one("#login-name").value = name
    app.screen.query_one("#login-password").value = "secret1"
    app.screen.query_one("#login-confirm").value = "secret1"
    await pilot.click("#login-submit")
    await wait_until(pilot, lambda: isinstance(app.screen, MainScreen))
    await wait_until(pilot, lambda: app.services.broker.is_connected("emqx-public"))
    return app.screen


def make_app(home: Path, config: str) -> TermiChatApp:
    (home / "config").mkdir(parents=True)
    (home / "config" / "config.yaml").write_text(config, encoding="utf-8")
    ctx = build_context(home)
    return TermiChatApp(ctx, lambda me, sink: build_services(ctx, me, sink))


async def test_tui_smoke(tmp_path):
    with FakeLLM() as llm:
        config = config_with_bots(llm.base_url, {"Fake Bot": "slow"}, PUBLIC_BROKER_CONFIG)
        app = make_app(tmp_path / "home", config)
        async with app.run_test(size=(160, 48)) as pilot:
            main = await register(app, pilot)

            await pilot.press("ctrl+g")
            await wait_until(pilot, lambda: isinstance(app.screen, FormDialog))
            app.screen.query_one("#field-name").value = "Dev Team"
            await pilot.click("#ok")
            await wait_until(pilot, lambda: main.current is not None)
            await main.s.chat.set_psk(main.current.id, b"\x11" * 32)
            await main._refresh_current()

            composer = main.query_one(Composer)
            composer.focus()
            composer.insert("hello **world**")
            await pilot.press("enter")
            await wait_until(pilot, lambda: any(v.message.content == "hello **world**"
                                                for v in main.query(MessageView)))

            await pilot.press("ctrl+e")
            await wait_until(pilot, lambda: isinstance(app.screen, InviteDialog))
            await pilot.press("escape")

            bot_entry = next(e for e in main.query(SessionEntry) if e.data.kind == "bot")
            await pilot.click(bot_entry)
            await wait_until(pilot, lambda: main.current is not None and main.current.type == SessionType.AI)
            composer.focus()
            composer.insert("tell me something")
            await pilot.press("enter")
            await wait_until(pilot, lambda: any(v.message.status == MessageStatus.STREAMING
                                                for v in main.query(MessageView)))
            await wait_until(pilot, lambda: any(v.message.status == MessageStatus.RECEIVED
                                                and "Hello from **fake**" in v.message.content
                                                for v in main.query(MessageView)), timeout=10)

            lang = i18n.current()
            await pilot.click("#lang-toggle")
            await wait_until(pilot, lambda: i18n.current() != lang)
            await pilot.pause(0.5)
            assert main.current is not None
            await pilot.press("f6")
            await app.action_quit()
