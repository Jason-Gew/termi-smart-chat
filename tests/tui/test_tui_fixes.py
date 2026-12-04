"""回归测试：输入框换行快捷键、AI 会话下 Ctrl+N、群聊间距与 Bot 状态对齐、登录页密码提示交互。"""

import asyncio

import pytest
from textual.widgets import Button, Input, Label

from termi_smart_chat import i18n
from termi_smart_chat.ai.base import AIProvider
from termi_smart_chat.i18n import t
from termi_smart_chat.model.events import AIProgressChanged
from termi_smart_chat.model.message import MessageStatus
from termi_smart_chat.model.sessions import BotPermission, MemberRole, SessionMember
from termi_smart_chat.tui.app import TermiChatApp
from termi_smart_chat.tui.screens.dialogs import InviteDialog, SelectDialog
from termi_smart_chat.tui.screens.login import LoginScreen
from termi_smart_chat.tui.widgets.chat_view import AIProgress, Composer, MessageView
from tests.ai.helpers import config_with_bots
from tests.tui.test_p0_tui import setup_live
from tests.tui.test_upgrade import message, setup
from termi_smart_chat.main import build_context, build_services


async def test_composer_shift_enter_only_no_ctrl_j(tmp_path):
    app, svc = setup(tmp_path)
    previous = i18n.current()
    try:
        for language in ("zh_CN", "en_US"):
            i18n.load(language)
            assert "Ctrl+J" not in t("chat.placeholder")
        async with app.run_test(size=(140, 36)) as pilot:
            await pilot.pause()
            main = app.main_screen
            session = svc.bots.open_private("Test Bot")
            await main.open_session(session)
            await pilot.pause()
            composer = main.query_one(Composer)
            assert "Ctrl+J" not in composer.placeholder
            composer.focus()
            composer.insert("line1")
            await pilot.press("ctrl+j")
            await pilot.pause()
            assert composer.text == "line1"
            await pilot.press("shift+enter")
            await pilot.pause()
            composer.insert("line2")
            assert composer.text == "line1\nline2"
    finally:
        i18n.load(previous)
        await svc.bots.close()
        await svc.journal.close()
        svc.ctx.users._engine.dispose()


async def test_ctrl_n_opens_import_dialog_in_ai_only_chat(tmp_path):
    app, svc = setup(tmp_path)
    try:
        async with app.run_test(size=(140, 36)) as pilot:
            await pilot.pause()
            main = app.main_screen
            session = svc.bots.open_private("Test Bot")
            await main.open_session(session)
            await pilot.pause()
            initial_count = len(svc.bots.private_sessions("Test Bot"))

            await pilot.press("ctrl+n")
            await pilot.pause()
            assert isinstance(app.screen, SelectDialog)
            assert main.current.id == session.id
            assert len(svc.bots.private_sessions("Test Bot")) == initial_count

            await pilot.press("escape")
            await pilot.pause()

            # Ctrl+Shift+N still creates a new AI conversation.
            await pilot.press("ctrl+shift+n")
            await pilot.pause(0.2)
            assert main.current.id != session.id
            assert len(svc.bots.private_sessions("Test Bot")) == initial_count + 1
    finally:
        await svc.bots.close()
        await svc.journal.close()
        svc.ctx.users._engine.dispose()


async def test_group_chat_message_spacing_and_bot_progress_status(tmp_path):
    class SteppedGroupProvider(AIProvider):
        def __init__(self):
            self.entered_thinking = asyncio.Event()
            self.allow_search = asyncio.Event()
            self.entered_searching = asyncio.Event()
            self.allow_answer = asyncio.Event()

        async def stream_request(self, request):
            self.entered_thinking.set()
            await self.allow_search.wait()
            request.progress("searching")
            self.entered_searching.set()
            await self.allow_answer.wait()
            yield "Group bot reply."

        async def stream_chat(self, turns):
            yield "unused"

        async def close(self):
            pass

    app, svc = setup_live(tmp_path)
    provider = SteppedGroupProvider()
    svc.bots._provider_factory = lambda *_: provider
    try:
        async with app.run_test(size=(150, 40)) as pilot:
            await pilot.pause()
            main = app.main_screen
            group = await svc.groups.create(None, "AI Squad", None)
            bot_user = svc.bots._bot_user("Test Bot")
            members = list(svc.ctx.sessions.list_members(group.id))
            members.append(SessionMember(
                id=svc.ctx.ids.next_id(),
                session_id=group.id,
                user_id=bot_user.id,
                role=MemberRole.BOT,
                bot_permission=BotPermission(read_history=True, allowed_members=[svc.me.uuid]),
                created_at=group.created_at,
                updated_at=group.updated_at,
            ))
            svc.ctx.sessions.replace_members(group.id, members)
            await main.open_session(group)
            await pilot.pause()

            # Send a group message mentioning the bot and verify thinking -> searching -> idle status.
            composer = main.query_one(Composer)
            composer.focus()
            composer.insert("@Test-Bot~alice hello")
            await pilot.press("enter")

            await asyncio.wait_for(provider.entered_thinking.wait(), 3)
            await pilot.pause(0.1)
            status = main.query_one(AIProgress)
            assert not status.has_class("-hidden")
            assert t("ai.phase_thinking") in str(status.render())
            assert "Test-Bot~alice" in str(status.render())

            provider.allow_search.set()
            await asyncio.wait_for(provider.entered_searching.wait(), 3)
            await pilot.pause(0.1)
            assert not status.has_class("-hidden")
            assert t("ai.phase_searching") in str(status.render())

            # Switching away hides group progress; switching back restores it.
            ai_session = svc.bots.open_private("Test Bot")
            await main.open_session(ai_session)
            await pilot.pause()
            assert status.has_class("-hidden")
            await main.open_session(group)
            await pilot.pause()
            assert not status.has_class("-hidden")
            assert t("ai.phase_searching") in str(status.render())

            provider.allow_answer.set()
            for _ in range(40):
                await pilot.pause(0.1)
                if status.has_class("-hidden"):
                    break
            assert status.has_class("-hidden")

            # Follow-up consecutive user messages after bot reply; verify -continuation and 1 blank row between every pair.
            message(svc, group, "Follow up", sender=svc.me.id, status=MessageStatus.SENT)
            message(svc, group, "Second follow up", sender=svc.me.id, status=MessageStatus.SENT)
            await main.open_session(group)
            await pilot.pause(0.2)
            views = list(main.chat_view.query(MessageView))
            assert len(views) >= 5
            assert any(v.has_class("-self") for v in views)
            assert any(v.has_class("-bot") for v in views)
            assert views[-1].has_class("-continuation")
            for before, after in zip(views, views[1:]):
                assert after.region.y - before.region.bottom == 1
    finally:
        provider.allow_search.set()
        provider.allow_answer.set()
        await svc.bots.close()
        await svc.journal.close()
        svc.ctx.users._engine.dispose()


async def test_login_password_hint_hidden_until_clicked(tmp_path):
    home = tmp_path / "login_hint"
    (home / "config").mkdir(parents=True)
    (home / "config" / "config.yaml").write_text(
        config_with_bots("http://127.0.0.1:9/v1", {"Test Bot": "fake"}), encoding="utf-8"
    )
    ctx = build_context(home)
    ctx.auth.register("alice", "secret-alice", "my pet name")

    app = TermiChatApp(ctx, lambda user, sink: build_services(ctx, user, sink))
    try:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            assert isinstance(app.screen, LoginScreen)
            hint = app.screen.query_one("#saved-password-hint", Label)
            toggle = app.screen.query_one("#login-hint-toggle", Button)
            pwd_label = app.screen.query_one("#login-password-label", Label)

            # Password hint is hidden on initial render even though password input is focused.
            assert app.screen.focused.id == "login-password"
            assert hint.has_class("-hidden")
            assert not hint.display
            assert toggle.region.height == 1

            # Clicking the Hint symbol button reveals the hint; clicking again hides it.
            await pilot.click("#login-hint-toggle")
            await pilot.pause(0.25)
            assert not hint.has_class("-hidden")
            assert hint.display
            assert "my pet name" in str(hint.render())

            await pilot.click("#login-hint-toggle")
            await pilot.pause(0.25)
            assert hint.has_class("-hidden")
            assert not hint.display

            # Clicking the "Password" label also toggles the hint.
            await pilot.click(pwd_label)
            await pilot.pause()
            assert not hint.has_class("-hidden")
            assert hint.display

            await pilot.click(pwd_label)
            await pilot.pause()
            assert hint.has_class("-hidden")
    finally:
        ctx.users._engine.dispose()


async def test_login_without_password_hint_omits_toggle_button(tmp_path):
    home = tmp_path / "login_no_hint"
    (home / "config").mkdir(parents=True)
    (home / "config" / "config.yaml").write_text(
        config_with_bots("http://127.0.0.1:9/v1", {"Test Bot": "fake"}), encoding="utf-8"
    )
    ctx = build_context(home)
    ctx.auth.register("alice", "secret-alice")

    app = TermiChatApp(ctx, lambda user, sink: build_services(ctx, user, sink))
    try:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            assert isinstance(app.screen, LoginScreen)
            assert not list(app.screen.query("#login-hint-toggle"))
            assert not list(app.screen.query("#saved-password-hint"))
    finally:
        ctx.users._engine.dispose()


async def test_invite_qr_reuses_existing_png_without_recreating(tmp_path, monkeypatch):
    from termi_smart_chat.util.qr import read_qr_image, save_qr_png

    app, svc = setup(tmp_path)
    opened: list = []
    saved_calls: list = []

    def tracking_save(data, path):
        saved_calls.append(path)
        return save_qr_png(data, path)

    monkeypatch.setattr("termi_smart_chat.tui.screens.dialogs.open_path", lambda path: opened.append(path))
    monkeypatch.setattr("termi_smart_chat.tui.screens.dialogs.save_qr_png", tracking_save)

    try:
        async with app.run_test(size=(120, 36)) as pilot:
            await pilot.pause()
            invite = svc.contacts.export_invite("local")
            qr_dir = tmp_path / "qr"

            # First open + click generates the fixed-name PNG and opens it.
            app.push_screen(InviteDialog("Invite", invite, qr_dir))
            await pilot.pause()
            await pilot.click("#gen-qr")
            await pilot.pause(0.25)
            files = list(qr_dir.glob("invite-*.png"))
            assert len(files) == 1
            first_path = files[0]
            assert len(saved_calls) == 1
            assert opened == [first_path]
            assert read_qr_image(first_path) == invite
            assert str(app.screen.query_one("#invite-status", Label).content) == t("dialog.saved", path=first_path)

            # Clicking again inside the same dialog reuses the existing PNG without rewriting it.
            await pilot.click("#gen-qr")
            await pilot.pause(0.25)
            assert list(qr_dir.glob("invite-*.png")) == [first_path]
            assert len(saved_calls) == 1
            assert opened == [first_path, first_path]
            assert str(app.screen.query_one("#invite-status", Label).content) == t("dialog.qr_opened", path=first_path)
            await pilot.press("escape")
            await pilot.pause()

            # Reopening the invite dialog later for the same invite also reuses the existing PNG directly.
            app.push_screen(InviteDialog("Invite", invite, qr_dir))
            await pilot.pause()
            await pilot.click("#gen-qr")
            await pilot.pause(0.25)
            assert list(qr_dir.glob("invite-*.png")) == [first_path]
            assert len(saved_calls) == 1
            assert opened == [first_path, first_path, first_path]
            await pilot.press("escape")
            await pilot.pause()

            # A different invite content gets its own deterministic PNG without clobbering the first.
            app.push_screen(InviteDialog("Invite 2", invite + "-other", qr_dir))
            await pilot.pause()
            await pilot.click("#gen-qr")
            await pilot.pause(0.25)
            assert len(list(qr_dir.glob("invite-*.png"))) == 2
            assert len(saved_calls) == 2
    finally:
        await svc.bots.close()
        await svc.journal.close()
        svc.ctx.users._engine.dispose()
