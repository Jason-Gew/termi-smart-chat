"""M1+M2+M3 TUI 端到端测试：/compact 命令、InfoPanel 统计与按钮、KeyStore 配置迁移。"""

import json

import httpx
from openai import AsyncOpenAI
from textual.widgets import Button, Checkbox, Input, Label
from yaml import safe_load

from termi_smart_chat.ai.bot_service import LocalBotService
from termi_smart_chat.ai.tokens import TokenCounter
from termi_smart_chat.ai.tool_provider import ToolCallingProvider
from termi_smart_chat.ai.transport import ChatTransport
from termi_smart_chat.config.ai_tool_config import WebSearchConfig
from termi_smart_chat.config.secrets import is_keystore_ref
from termi_smart_chat.i18n import t
from termi_smart_chat.model.message import MessageStatus, MessageType
from termi_smart_chat.tui.screens.setup import BotEditDialog, ConfigSettingsDialog
from termi_smart_chat.tui.widgets.chat_view import Composer
from tests.tui.test_upgrade import OfflineApp, message, setup


async def test_tui_slash_compact_command_and_info_panel_button(tmp_path):
    summary_calls: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        summary_calls.append(body)
        return httpx.Response(200, json={
            "id": "cmpl-tui-1",
            "object": "chat.completion",
            "created": 0,
            "model": "fake",
            "choices": [{
                "index": 0,
                "message": {"role": "assistant", "content": "## Summary\nPreserved TUI decision."},
                "finish_reason": "stop",
            }],
            "usage": {"prompt_tokens": 300, "completion_tokens": 50, "total_tokens": 350},
        })

    app, svc = setup(tmp_path)

    def make_provider(bot, ai):
        client = AsyncOpenAI(api_key="sk-test", http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
        return ToolCallingProvider(bot, ai, ChatTransport(client, bot), WebSearchConfig(), None, svc.ctx.ai_contexts, svc.ctx.ai_calls)

    bots = LocalBotService(
        svc.me, svc.active_config, svc.ctx.users, svc.ctx.sessions, svc.ctx.messages,
        svc.chat, svc.groups, app.sink, svc.ctx.ids,
        provider_factory=make_provider, contexts=svc.ctx.ai_contexts,
        tokens=TokenCounter(tmp_path / "empty", allow_download=False),
    )
    svc.bots = bots

    async with app.run_test(size=(160, 44)) as pilot:
        await pilot.pause()
        main = app.main_screen
        session = bots.open_private("Test Bot")
        bot_user = bots._bot_user("Test Bot")

        # Seed 6 messages (3 pairs) -> manual /compact will keep 4 and summarize oldest 2.
        for idx in range(3):
            message(svc, session, f"User msg {idx}", sender=svc.me.id, status=MessageStatus.SENT)
            message(svc, session, f"Bot reply {idx}", sender=bot_user.id, status=MessageStatus.RECEIVED)

        await main.open_session(session)
        await pilot.pause(0.2)

        # #ai-actions keeps original 3 buttons; #btn-ai-compact lives in InfoPanel.
        assert [str(b.label) for b in main.query_one("#ai-actions").query(Button)] == [
            t("ai.new_chat"), t("ai.history"), t("ai.reasoning")
        ]
        assert main.info_panel.query_one("#btn-ai-compact", Button).disabled is False

        # Trigger /compact with custom focus instruction via composer.
        composer = main.query_one(Composer)
        composer.focus()
        composer.insert("/compact preserve PySide6 architecture")
        await pilot.press("enter")
        await pilot.pause(0.4)

        assert len(summary_calls) == 1
        assert "preserve PySide6 architecture" in summary_calls[0]["messages"][-1]["content"]
        # /compact itself is not saved as a user message; a SYSTEM compact_done notice is added.
        msgs = svc.chat.list_messages(session.id)
        assert not any(m.content.startswith("/compact") for m in msgs)
        assert any(m.type == MessageType.SYSTEM and "ai.compact_done" in m.content for m in msgs)
        # InfoPanel reflects compacted summary count.
        info_texts = [str(lbl.render()) for lbl in main.info_panel.query(Label)]
        assert any("1" in text and ("已压缩" in text or "Compacted" in text) for text in info_texts)

        # Clicking #btn-ai-compact again with only 4 active messages does not call LLM.
        main.info_panel.query_one("#btn-ai-compact").scroll_visible(animate=False)
        await pilot.pause()
        await pilot.click("#btn-ai-compact")
        await pilot.pause(0.3)
        assert len(summary_calls) == 1

    await bots.close()
    await svc.journal.close()
    svc.ctx.users._engine.dispose()


async def test_tui_config_dialog_keystore_migration_and_preserve_secret(tmp_path):
    app, svc = setup(tmp_path)
    async with app.run_test(size=(140, 44)) as pilot:
        await pilot.pause()
        main = app.main_screen
        main.open_config_settings("general")
        await pilot.pause(0.2)
        dlg = app.screen
        assert isinstance(dlg, ConfigSettingsDialog)
        # Existing setup config uses plaintext API key -> migration button visible.
        assert dlg.query_one("#cfg-migrate-keystore", Button) is not None

        await pilot.click("#cfg-migrate-keystore")
        await pilot.pause(0.3)
        assert dlg.query_one("#cfg-enable-keystore", Checkbox).value is True
        cfg_file = svc.ctx.paths.config_file
        parsed = safe_load(cfg_file.read_text(encoding="utf-8"))
        assert parsed["app"]["enable_keystore"] is True
        bot_ref = parsed["ai"]["bots"][0]["api_key"]
        assert is_keystore_ref(bot_ref)

        # Open BotEditDialog for migrated bot: password field is blank placeholder, saving blank preserves keystore ref.
        await pilot.click("#cfg-tab-bots")
        await pilot.pause(0.1)
        bot_list = dlg.query_one("#cfg-bot-list")
        bot_list.highlighted = 0
        await pilot.click("#cfg-bot-edit")
        await pilot.pause(0.2)
        edit_dlg = app.screen
        assert isinstance(edit_dlg, BotEditDialog)
        assert edit_dlg.query_one("#bot-key", Input).value == ""
        assert edit_dlg.query_one("#bot-reveal-key", Button) is not None
        await pilot.click("#ok")
        await pilot.pause(0.2)
        assert dlg.bots[0]["api_key"] == bot_ref

        await pilot.click("#cfg-save")
        await pilot.pause(0.2)
        assert svc.ctx.config.app.enable_keystore is True

    await svc.bots.close()
    await svc.journal.close()
    svc.ctx.users._engine.dispose()
