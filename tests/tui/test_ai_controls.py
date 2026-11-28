import asyncio

import pytest

from textual.widgets import Button, Label, Markdown

from termi_smart_chat.i18n import t
from termi_smart_chat.model.events import AIProgressChanged, MessageChanged
from termi_smart_chat.model.message import MessageStatus
from termi_smart_chat.tui.format import format_date
from termi_smart_chat.tui.widgets.chat_view import MessageView
from tests.tui.test_upgrade import message, setup


async def test_new_chat_and_history_buttons(tmp_path, monkeypatch):
    app, svc = setup(tmp_path)
    async with app.run_test(size=(160, 40)) as pilot:
        await pilot.pause()
        main = app.main_screen
        original = svc.bots.open_private("Test Bot")
        message(svc, original, "Old context\nkept as title", sender=svc.me.id)
        message(svc, original, "later reply should not become the title")
        await main.open_session(original)
        actions = main.query_one("#ai-actions")
        labels = [str(button.label) for button in actions.query(Button)]
        assert labels == [t("ai.new_chat"), t("ai.history"), t("ai.reasoning")]
        assert not list(main.query("#btn-ai-stop"))
        assert actions.region.y < main.query_one("#message-list").region.y
        buttons = list(actions.query(Button))
        widths = [button.region.width for button in buttons]
        assert [button.region.y for button in buttons] == [buttons[0].region.y] * 3
        assert buttons[0].region.x < buttons[1].region.x < buttons[2].region.x
        assert buttons[0].region.x <= actions.region.x + 2
        assert buttons[2].region.right >= actions.region.right - 2
        assert max(widths) - min(widths) <= 1 and min(widths) > 16, widths
        await pilot.click("#btn-ai-new")
        await pilot.pause(0.3)
        fresh = main.current
        assert fresh.id != original.id
        assert not list(main.chat_view.query(MessageView))
        assert fresh.uuid[:8] in str(main.query_one("#chat-subtitle", Label).render())
        assert svc.chat.list_messages(original.id)[0].content == "Old context\nkept as title"

        async def choose(dialog):
            assert {value for _, value in dialog._options} == {str(original.id), str(fresh.id)}
            labels = {value: label for label, value in dialog._options}
            assert labels[str(original.id)] == f"{format_date(original.created_at)} : Old context kept as title"
            assert labels[str(fresh.id)] == f"{format_date(fresh.created_at)} : {t('ai.empty_context')}"
            return str(original.id)

        monkeypatch.setattr(main, "_ask", choose)
        await pilot.click("#btn-ai-history")
        await pilot.pause(0.3)
        assert main.current.id == original.id
        assert list(main.chat_view.query(MessageView))[0].message.content == "Old context\nkept as title"


async def test_slow_markdown_does_not_block_ui_events_and_coalesces(tmp_path, monkeypatch):
    app, svc = setup(tmp_path)
    async with app.run_test(size=(160, 40)) as pilot:
        await pilot.pause()
        main = app.main_screen
        session = svc.bots.open_private("Test Bot")
        initial = message(svc, session, "", status=MessageStatus.STREAMING)
        await main.open_session(session)
        started, release = asyncio.Event(), asyncio.Event()
        calls = []
        original = MessageView.update_message

        async def slow_update(view, msg):
            calls.append(msg.content)
            started.set()
            await release.wait()
            await original(view, msg)

        monkeypatch.setattr(MessageView, "update_message", slow_update)
        try:
            await asyncio.wait_for(main.handle_event(MessageChanged(
                message=initial.model_copy(update={"content": "First"}), is_new=False)), 0.5)
            await asyncio.wait_for(started.wait(), 2)
            for n in range(30):
                await main.handle_event(MessageChanged(message=initial.model_copy(update={"content": f"Update {n}"}), is_new=False))
            await asyncio.wait_for(main.handle_event(AIProgressChanged(session_id=session.id, phase="searching")), 0.5)
            assert not main.query_one("#ai-progress").has_class("-hidden")
            await pilot.press("f6")
            assert main.has_class("-info-hidden")
        finally:
            release.set()
        await pilot.pause(0.4)
        assert calls == ["First", "Update 29"]
        assert list(main.chat_view.query(MessageView))[0].message.content == "Update 29"


async def test_streamed_markdown_reference_and_session_switch(tmp_path):
    app, svc = setup(tmp_path)
    async with app.run_test(size=(160, 40)) as pilot:
        await pilot.pause()
        main = app.main_screen
        session = svc.bots.open_private("Test Bot")
        initial = message(svc, session, "See [source][ref].\n\n", status=MessageStatus.STREAMING)
        await main.open_session(session)
        complete = initial.model_copy(update={"content": initial.content + "[ref]: https://example.com\n",
                                              "status": MessageStatus.RECEIVED})
        await main.handle_event(MessageChanged(message=complete, is_new=False))
        await pilot.pause(0.4)
        body = main.chat_view.query_one(Markdown)
        assert body.source == complete.content
        paragraph = body.query_one("MarkdownParagraph")
        assert paragraph._content.plain == "See source."
        assert any(span.style.meta.get("@click") for span in paragraph._content.spans)
        main.chat_view.queue_message(complete)
        fresh = svc.bots.new_private("Test Bot")
        await main.open_session(fresh)
        await main.handle_event(MessageChanged(message=complete, is_new=False))
        await pilot.pause(0.3)
        assert not list(main.chat_view.query(MessageView))


async def test_reasoning_selector_filters_by_model(tmp_path, monkeypatch):
    app, svc = setup(tmp_path)
    cfg = svc.ctx.config.ai.bots[0]
    cfg.model, cfg.compatibility = "z-ai/glm-5.3-flash", "glm"
    async with app.run_test(size=(160, 40)) as pilot:
        await pilot.pause()
        main = app.main_screen
        session = svc.bots.open_private("Test Bot")
        await main.open_session(session)

        async def choose(dialog):
            assert [value for _, value in dialog._options] == ["default", "low", "high", "max"]
            return "low"

        monkeypatch.setattr(main, "_ask", choose)
        await pilot.click("#btn-ai-reasoning")
        await pilot.pause(0.3)
        assert svc.bots.reasoning_effort(session.id) == "low"
        assert "low" not in str(main.query_one("#chat-subtitle", Label).render())
        assert t("info.reasoning", effort="low") in [str(label.render()) for label in main.info_panel.query(Label)]


async def test_context_settings_and_toolbar_themes(tmp_path):
    from textual.widgets import Input

    app, svc = setup(tmp_path)
    async with app.run_test(size=(160, 40)) as pilot:
        await pilot.pause()
        main = app.main_screen
        session = svc.bots.open_private("Test Bot")
        await main.open_session(session)
        actions = main.query_one("#ai-actions")
        for theme in ("terminal-light", "terminal-dark"):
            app.theme = theme
            await pilot.pause()
            background = actions.background_colors[1]
            assert background != main.query_one("#message-list").background_colors[1]
            assert all(button.background_colors[1] == background for button in actions.query(Button))

        await pilot.click("#btn-ai-context")
        field = app.screen.query_one("#field-count", Input)
        assert field.value == str(svc.ctx.config.ai.context_messages)
        field.value = "0"
        await pilot.click("#ok")
        await pilot.pause()
        assert svc.bots.context_messages(session.id) == 0
        assert t("info.context", count=0) in [str(label.render()) for label in main.info_panel.query(Label)]

        await pilot.click("#btn-ai-context")
        app.screen.query_one("#field-count", Input).value = ""
        await pilot.click("#ok")
        await pilot.pause()
        assert svc.bots.context_messages(session.id) == svc.ctx.config.ai.context_messages


async def test_stop_and_new_chat_during_search(tmp_path):
    from termi_smart_chat.ai.base import AIProvider

    class WaitingProvider(AIProvider):
        def __init__(self):
            self.started = asyncio.Event()

        async def stream_request(self, request):
            request.progress("searching")
            self.started.set()
            await asyncio.Event().wait()
            yield "unreachable"

        async def stream_chat(self, turns):
            yield "unused"

        async def close(self):
            pass

    app, svc = setup(tmp_path)
    provider = WaitingProvider()
    svc.bots._provider_factory = lambda *_: provider
    async with app.run_test(size=(160, 40)) as pilot:
        await pilot.pause()
        main = app.main_screen
        session = svc.bots.open_private("Test Bot")
        await main.open_session(session)
        main._send("Search for something")
        await asyncio.wait_for(provider.started.wait(), 2)
        await main._refresh_current()
        send = main.query_one("#btn-send", Button)
        assert str(send.label) == t("ai.stop")
        assert not send.disabled
        assert send.region.y > main.query_one("#message-list").region.y
        await pilot.click("#btn-send")
        await pilot.pause(0.3)
        assert not svc.bots.is_generating(session.id)
        assert str(main.query_one("#btn-send", Button).label) == t("chat.send")
        assert svc.chat.list_messages(session.id)[-1].status == MessageStatus.INCOMPLETE
        provider.started.clear()
        main._send("Search again")
        await asyncio.wait_for(provider.started.wait(), 2)
        await pilot.click("#btn-ai-new")
        await pilot.pause(0.3)
        assert main.current.id != session.id
        assert not svc.bots.is_generating(session.id)
        assert svc.chat.list_messages(main.current.id) == []
        # Delete a conversation while its provider is waiting in web search.
        active = main.current
        provider.started.clear()
        main._send("Search before deleting")
        await asyncio.wait_for(provider.started.wait(), 2)
        await pilot.click("#btn-ai-history")
        await pilot.pause()
        await pilot.press("delete")
        await pilot.pause()
        await pilot.click("#ok")
        await pilot.pause()
        assert not svc.bots.is_generating(active.id)
        assert svc.ctx.sessions.get(active.id) is None
        assert main.current.id != active.id
        assert main.query_one("#ai-progress").has_class("-hidden")
        await pilot.press("escape")


async def test_history_rename_and_delete_in_dialog(tmp_path):
    from textual.widgets import Input, OptionList
    app, svc = setup(tmp_path)
    async with app.run_test(size=(160, 40)) as pilot:
        await pilot.pause()
        main = app.main_screen
        session = svc.bots.open_private("Test Bot")
        message(svc, session, "saved question", sender=svc.me.id)
        await main.open_session(session)
        await pilot.click("#btn-ai-history")
        await pilot.pause()
        app.screen.query_one("#select-options", OptionList).highlighted = 0
        await pilot.click("#history-rename")
        await pilot.pause()
        app.screen.query_one("#field-title", Input).value = "Renamed conversation"
        await pilot.click("#ok")
        await pilot.pause()
        assert svc.ctx.sessions.get(session.id).name == "Renamed conversation"
        options = app.screen.query_one("#select-options", OptionList)
        assert "Renamed conversation" in str(options.get_option_at_index(0).prompt)
        options.highlighted = 0
        await pilot.click("#history-delete")
        await pilot.pause()
        await pilot.click("#cancel")
        await pilot.pause()
        assert svc.ctx.sessions.get(session.id) is not None
        app.screen.query_one("#select-options", OptionList).highlighted = 0
        await pilot.click("#history-delete")
        await pilot.pause()
        await pilot.click("#ok")
        await pilot.pause()
        assert svc.ctx.sessions.get(session.id) is None
        assert svc.chat.list_messages(session.id) == []
        assert main.current.id != session.id
        await pilot.click("#cancel")


async def test_history_mouse_keyboard_and_selection_restore(tmp_path):
    from textual.widgets import Input, OptionList
    from termi_smart_chat.tui.screens.dialogs import AIHistoryDialog, ConfirmDialog
    app, svc = setup(tmp_path)
    async with app.run_test(size=(160, 40)) as pilot:
        await pilot.pause()
        main = app.main_screen
        older = svc.bots.new_private("Test Bot")
        newer = svc.bots.new_private("Test Bot")
        await main.open_session(newer)
        await pilot.click("#btn-ai-history")
        await pilot.pause()
        options = app.screen.query_one(OptionList)
        # Textual OptionList has one border cell around its content.
        await pilot.click(options, offset=(3, 2))
        assert isinstance(app.screen, AIHistoryDialog)
        assert options.highlighted == 1
        await pilot.hover(options, offset=(3, 1))
        assert options.highlighted == 1
        await pilot.press("delete")
        await pilot.pause()
        assert isinstance(app.screen, ConfirmDialog)
        await pilot.press("escape")
        await pilot.pause()
        assert app.screen.query_one(OptionList).highlighted == 1
        await pilot.click("#history-rename")
        await pilot.pause()
        field = app.screen.query_one(Input)
        field.value = "ABC"
        field.cursor_position = 0
        field.focus()
        await pilot.press("delete")
        assert field.value == "BC"
        await pilot.press("escape")
        await pilot.pause()
        assert app.screen.query_one(OptionList).highlighted == 1
        await pilot.click("#select-options", offset=(3, 2), times=2)
        await pilot.pause()
        assert app.screen is main and main.current.id == older.id
        await pilot.click("#btn-ai-history")
        await pilot.pause()
        await pilot.press("down", "enter")
        await pilot.pause()
        assert app.screen is main and main.current.id == older.id
        await pilot.click("#btn-ai-history")
        await pilot.pause()
        await pilot.press("down", "delete")
        await pilot.pause()
        await pilot.click("#ok")
        await pilot.pause()
        assert svc.ctx.sessions.get(older.id) is None
        assert app.screen.query_one(OptionList).highlighted == 0
        assert main.current.id == newer.id
        await pilot.press("escape")


@pytest.mark.parametrize("size,language", [((160, 40), "en_US"), ((160, 40), "zh_CN"),
                                          ((90, 26), "en_US"), ((90, 26), "zh_CN")])
async def test_compact_ai_toolbar_and_animated_status(tmp_path, size, language):
    from textual.containers import VerticalScroll
    from termi_smart_chat import i18n
    from termi_smart_chat.tui.widgets.chat_view import AIProgress
    app, svc = setup(tmp_path)
    previous_language = i18n.current()
    i18n.load(language)
    try:
        async with app.run_test(size=size) as pilot:
            await pilot.pause()
            main = app.main_screen
            session = svc.bots.open_private("Test Bot")
            for index in range(15):
                message(svc, session, f"Previous message {index}")
            await main.open_session(session)
            for collapsed in (False, True):
                main.set_class(collapsed, "-info-hidden")
                await pilot.pause()
                actions = main.query_one("#ai-actions")
                assert actions.region.height == 1
                for button in actions.query(Button):
                    assert button.region.height == 1
                    assert button.content_region.height == 1
                    assert button.region.right <= main.chat_view.region.right
                    assert button.content_region.width >= len(str(button.label))
            await main.handle_event(AIProgressChanged(session_id=session.id, phase="thinking"))
            await pilot.pause()
            status = main.query_one(AIProgress)
            assert status.region.height == 1
            assert status.region.bottom == main.query_one("#composer-row").region.y
            assert status.region.y >= main.query_one("#message-list").region.bottom
            scroll = main.query_one("#message-list", VerticalScroll)
            scroll.scroll_to(y=0, animate=False)
            await pilot.pause()
            rendered = str(status.render())
            await pilot.pause(0.18)
            assert str(status.render()) != rendered
            assert scroll.scroll_y == 0
            status_y = status.region.y
            await main.handle_event(AIProgressChanged(session_id=session.id, phase="searching"))
            await pilot.pause()
            assert status.region.y == status_y
            assert t("ai.phase_searching") in str(status.render())
            if language == "zh_CN":
                from tests.tui.test_upgrade import capture
                capture(app, f"ai-controls-{size[0]}")
            other = svc.bots.new_private("Test Bot")
            await main.open_session(other)
            await pilot.pause()
            assert status.has_class("-hidden")
            await main.open_session(session)
            await pilot.pause()
            assert not status.has_class("-hidden")
            await main.handle_event(AIProgressChanged(session_id=session.id, phase="idle"))
            await pilot.pause()
            assert status.has_class("-hidden") and str(status.render()) == ""
    finally:
        i18n.load(previous_language)


async def test_history_scroll_survives_management_and_delete_selects_neighbor(tmp_path):
    from textual.widgets import OptionList
    app, svc = setup(tmp_path)
    async with app.run_test(size=(110, 30)) as pilot:
        await pilot.pause()
        main = app.main_screen
        for index in range(35):
            session = svc.bots.new_private("Test Bot")
            svc.bots.rename_private(session.id, f"Conversation {index}")
        await main.open_session(session)
        await pilot.click("#btn-ai-history")
        await pilot.pause()
        options = app.screen.query_one(OptionList)
        options.highlighted = 25
        options.scroll_to_highlight()
        await pilot.pause(0.4)
        scroll_y = options.scroll_y
        assert scroll_y > 0
        removed_id = int(options.get_option_at_index(25).id)
        neighbor_id = options.get_option_at_index(26).id
        await pilot.click("#history-rename")
        await pilot.pause()
        await pilot.press("escape")
        await pilot.pause()
        options = app.screen.query_one(OptionList)
        assert options.highlighted == 25 and options.scroll_y == scroll_y
        await pilot.press("delete")
        await pilot.pause()
        await pilot.click("#ok")
        await pilot.pause()
        options = app.screen.query_one(OptionList)
        assert options.highlighted == 25
        assert options.get_option_at_index(25).id == neighbor_id
        assert svc.ctx.sessions.get(removed_id) is None
        await pilot.press("escape")


@pytest.mark.parametrize("size,language", [((160, 40), "zh_CN"), ((90, 26), "en_US")])
async def test_conversation_headers_are_one_line(tmp_path, size, language):
    from termi_smart_chat import i18n
    from termi_smart_chat.model.sessions import SessionType, SessionMember, MemberRole
    from termi_smart_chat.util.id_generator import new_uuid4
    app, svc = setup(tmp_path)
    previous = i18n.current()
    i18n.load(language)
    try:
        async with app.run_test(size=size) as pilot:
            await pilot.pause()
            main = app.main_screen
            ai = svc.bots.open_private("Test Bot")
            await main.open_session(ai)
            await pilot.pause()
            title = main.query_one("#chat-title", Label)
            detail = main.query_one("#chat-subtitle", Label)
            assert str(title.render()) == "Test Bot"
            assert str(detail.render()) == f" | {ai.uuid[:8]}"
            info = [str(label.render()) for label in main.info_panel.query(Label)]
            assert t("info.model", model="fake") in info
            assert t("info.context", count=svc.ctx.config.ai.context_messages) in info
            assert t("info.reasoning", effort=t("ai.default")) in info
            assert title.region.y == detail.region.y
            assert main.query_one("#chat-header").content_region.height == 1
            assert main.query_one("#chat-header").region.height == 2
            peer = svc.ctx.users.get(ai.peer_user_id)
            direct = svc.chat.get_or_create_direct(peer)
            await main.open_session(direct)
            await pilot.pause()
            assert str(title.render()) == peer.display_name
            assert str(detail.render()) == " | " + t(f"presence.{svc.presence.get(peer.id).state}")
            group = ai.model_copy(update={"id": svc.ctx.ids.next_id(), "uuid": new_uuid4(),
                                         "type": SessionType.GROUP, "name": "Group [literal]",
                                         "peer_user_id": None})
            svc.ctx.sessions.save(group)
            members = [SessionMember(id=svc.ctx.ids.next_id(), session_id=group.id, user_id=user.id,
                                     role=role, created_at=group.created_at, updated_at=group.updated_at)
                       for user, role in [(svc.me, MemberRole.OWNER), (peer, MemberRole.BOT)]]
            svc.ctx.sessions.replace_members(group.id, members)
            await main.open_session(group)
            await pilot.pause()
            assert str(title.render()) == "Group [literal]"
            assert str(detail.render()) == " | " + t("chat.group_counts", humans=1, bots=1)
            assert title.region.y == detail.region.y
            assert main.query_one("#chat-header").content_region.height == 1
            assert main.query_one("#chat-header").region.height == 2
            svc.ctx.sessions.replace_members(group.id, members[:1])
            await main._refresh_current()
            assert str(detail.render()) == " | " + t("chat.group_counts", humans=1, bots=0)
            group.name = "A very long group name " * 10
            svc.ctx.sessions.save(group)
            await main._refresh_current()
            await pilot.pause()
            assert title.region.height == detail.region.height == 1
            assert detail.region.right <= main.chat_view.region.right
    finally:
        i18n.load(previous)
