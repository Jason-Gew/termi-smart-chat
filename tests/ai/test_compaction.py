"""M2: 三级上下文主动压缩、OpenAI Responses 原生 compact 降级、群聊 @Bot /compact 与 Schema v4->v5 迁移测试。"""

import asyncio
import json
import sqlite3
from contextlib import closing
from pathlib import Path

import httpx
import pytest
from openai import AsyncOpenAI
from pydantic import SecretStr, ValidationError

from termi_smart_chat.ai.bot_service import LocalBotService, group_compact_target
from termi_smart_chat.ai.compaction import (
    effective_threshold_tokens,
    enforce_context_budget,
    fold_old_tool_results,
)
from termi_smart_chat.ai.tokens import TokenCounter
from termi_smart_chat.ai.tool_provider import ToolCallingProvider
from termi_smart_chat.ai.transport import ChatTransport, ResponsesTransport
from termi_smart_chat.config.ai_tool_config import WebSearchConfig
from termi_smart_chat.config.llm_config import AIConfig, BotConfig, BotType, ContextCompactionConfig
from termi_smart_chat.main import build_context, build_services
from termi_smart_chat.model.events import AIProgressChanged
from termi_smart_chat.model.exception import DomainError
from termi_smart_chat.model.message import Message, MessageStatus, MessageType
from termi_smart_chat.model.sessions import BotPermission, MemberRole, SessionMember, SessionType
from termi_smart_chat.model.user_meta import UserType
from termi_smart_chat.repository.ai_repository import SqliteAIRepository
from termi_smart_chat.repository.sqlite_repository import create_sqlite_engine
from termi_smart_chat.util.id_generator import new_message_uuid
from termi_smart_chat.util.time import utc_now
from tests.support import CollectSink


def _chat_sse(text: str, *, prompt_tokens: int = 120, completion_tokens: int = 20) -> str:
    events = [
        {
            "id": "c1", "object": "chat.completion.chunk", "created": 0, "model": "fake",
            "choices": [{"index": 0, "delta": {"content": text}, "finish_reason": None}],
        },
        {
            "id": "c1", "object": "chat.completion.chunk", "created": 0, "model": "fake",
            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
            "usage": {
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "total_tokens": prompt_tokens + completion_tokens,
            },
        },
    ]
    return "".join(f"data: {json.dumps(e)}\n\n" for e in events) + "data: [DONE]\n\n"


def _chat_completion_json(text: str, *, prompt_tokens: int = 150, completion_tokens: int = 40) -> dict:
    return {
        "id": "cmpl-summary-1",
        "object": "chat.completion",
        "created": 0,
        "model": "fake",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": "stop"}],
        "usage": {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
        },
    }


def _responses_sse(text: str, *, input_tokens: int = 180, output_tokens: int = 30) -> str:
    events = [
        {
            "type": "response.output_text.delta",
            "delta": text,
            "item_id": "msg_1",
            "output_index": 0,
            "content_index": 0,
            "sequence_number": 1,
        },
        {
            "type": "response.completed",
            "sequence_number": 2,
            "response": {
                "id": "resp_1",
                "object": "response",
                "created_at": 0,
                "status": "completed",
                "model": "gpt-6.1-sol",
                "output": [{
                    "type": "message",
                    "id": "msg_1",
                    "role": "assistant",
                    "status": "completed",
                    "content": [{"type": "output_text", "text": text, "annotations": []}],
                }],
                "parallel_tool_calls": False,
                "tool_choice": "auto",
                "tools": [],
                "usage": {
                    "input_tokens": input_tokens,
                    "output_tokens": output_tokens,
                    "total_tokens": input_tokens + output_tokens,
                    "input_tokens_details": {"cached_tokens": 0},
                    "output_tokens_details": {"reasoning_tokens": 0},
                },
            },
        },
    ]
    return "".join(f"data: {json.dumps(e)}\n\n" for e in events)


def _seed_messages(svc, session, bot_user, pairs: int, *, payload_repeat: int = 1) -> list[Message]:
    created: list[Message] = []
    for idx in range(1, pairs + 1):
        u_msg = svc.bots._new_message(
            session, svc.me.id, f"User turn {idx}: " + ("detail " * payload_repeat), MessageStatus.SENT
        )
        a_msg = svc.bots._new_message(
            session, bot_user.id, f"Assistant turn {idx}: " + ("answer " * payload_repeat), MessageStatus.RECEIVED
        )
        created.extend([u_msg, a_msg])
    return created


def test_compaction_config_validation_and_threshold_defaults():
    # Manual keep_recent enforces >= 4.
    with pytest.raises(ValidationError):
        ContextCompactionConfig(manual_keep_recent=3)
    with pytest.raises(ValidationError):
        ContextCompactionConfig(keep_recent_messages=2)

    # responses_compact is rejected on incompatible bot types/profiles.
    with pytest.raises(ValidationError):
        BotConfig(
            name="DS",
            type=BotType.OPENAI_CHAT,
            compatibility="deepseek",
            base_url="https://example.test/v1",
            model="deepseek-flash",
            api_key=SecretStr("sk-test"),
            compaction=ContextCompactionConfig(strategy="responses_compact"),
        )

    openai_bot = BotConfig(
        name="GPT",
        type=BotType.OPENAI_RESPONSES,
        compatibility="openai",
        base_url="https://example.test/v1",
        model="gpt-6.1-sol",
        api_key=SecretStr("sk-test"),
        compaction=ContextCompactionConfig(strategy="responses_compact"),
    )
    cfg = openai_bot.compaction
    assert cfg is not None
    # 200_000 window - 8192 reserve = 191_808 * 0.80 = 153_446
    assert effective_threshold_tokens(openai_bot, cfg) == int((200_000 - 8192) * 0.80)
    explicit = cfg.model_copy(update={"auto_threshold_tokens": 12000})
    assert effective_threshold_tokens(openai_bot, explicit) == 12000


def test_level1_fold_old_tool_results_and_level3_overflow_guard(tmp_path):
    big_search = json.dumps({
        "total": 5,
        "results": [
            {"title": f"Result {i}", "url": f"https://example.com/{i}", "snippet": "X" * 900}
            for i in range(5)
        ],
    })
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "q1"},
        {"role": "tool", "tool_call_id": "old-1", "content": big_search},
        {"role": "assistant", "content": "a1"},
        {"role": "user", "content": "q2"},
        {"role": "assistant", "content": "a2"},
        {"role": "user", "content": "q3"},
        {"role": "tool", "tool_call_id": "recent-1", "content": big_search},
        {"role": "assistant", "content": "a3"},
    ]
    folded = fold_old_tool_results(messages, keep_recent_messages=4, max_chars=800)
    assert len(folded[2]["content"]) <= 800
    assert json.loads(folded[2]["content"])["compacted"] is True
    # Recent tool result inside keep window stays intact.
    assert folded[7]["content"] == big_search

    counter = TokenCounter(cache_dir=tmp_path, allow_download=False)
    huge = [
        {"role": "system", "content": "System instructions"},
        *[{"role": "user" if i % 2 == 0 else "assistant", "content": f"msg {i} " + ("word " * 120)} for i in range(12)],
    ]
    trimmed = enforce_context_budget(huge, max_tokens=500, counter=counter, model="gpt-6.1-sol", compatibility="openai")
    assert trimmed[0]["role"] == "system"
    assert trimmed[-1]["content"] == huge[-1]["content"]
    assert len(trimmed) < len(huge)


async def test_manual_and_auto_summary_compaction_with_restart_and_stream_options_fallback(tmp_path):
    requests: list[tuple[str, dict]] = []
    reject_stream_options = True

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal reject_stream_options
        body = json.loads(request.content)
        requests.append((request.url.path, body))
        if body.get("stream"):
            if reject_stream_options and "stream_options" in body:
                reject_stream_options = False
                return httpx.Response(400, json={"error": {"message": "Unknown parameter: stream_options"}})
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=_chat_sse("Stream reply"))
        # Non-streaming compaction call
        return httpx.Response(200, json=_chat_completion_json("## Goals\nKeep schema v5 and keystore."))

    home = tmp_path / "app"
    (home / "config").mkdir(parents=True)
    (home / "config" / "config.yaml").write_text(
        """
brokers: []
ai:
  context_messages: 30
  timeout_seconds: 10
  compaction:
    enabled: true
    strategy: summary
    auto_threshold_tokens: 1000
    keep_recent_messages: 4
    manual_keep_recent: 4
  bots:
    - name: Demo Bot
      type: openai_chat
      compatibility: deepseek
      base_url: https://example.test/v1
      model: deepseek-flash
      api_key: sk-test-key
      system_prompt: Base system prompt.
""",
        encoding="utf-8",
    )
    ctx = build_context(home)
    me = ctx.auth.register("alice", "secret-pass")
    sink = CollectSink()
    svc = build_services(ctx, me, sink)

    def make_provider(bot, ai):
        client = AsyncOpenAI(api_key="sk-test-key", http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
        return ToolCallingProvider(bot, ai, ChatTransport(client, bot), WebSearchConfig(), None, ctx.ai_contexts, ctx.ai_calls)

    bots = LocalBotService(
        me, svc.active_config, ctx.users, ctx.sessions, ctx.messages, svc.chat, svc.groups, sink, ctx.ids,
        provider_factory=make_provider, contexts=ctx.ai_contexts,
        tokens=TokenCounter(tmp_path / "empty", allow_download=False),
    )
    svc.bots = bots
    try:
        session = bots.open_private("Demo Bot")
        bot_user = bots._bot_user("Demo Bot")

        # 4 messages (<= manual_keep_recent=4) -> nothing to compact.
        _seed_messages(svc, session, bot_user, pairs=2)
        too_few = await bots.compact(session.id)
        assert too_few.compacted is False and too_few.reason == "too_few_messages"

        # Add 2 more pairs -> 8 messages total -> manual /compact compacts oldest 4, keeps latest 4!
        _seed_messages(svc, session, bot_user, pairs=2)
        res = await bots.compact(session.id, instruction="preserve keystore design")
        assert res.compacted is True
        assert res.strategy == "summary"
        assert res.covered_count == 4
        assert "preserve keystore design" in requests[-1][1]["messages"][-1]["content"]

        # System notice added locally and stats updated.
        sys_msgs = [m for m in svc.chat.list_messages(session.id) if m.type == MessageType.SYSTEM]
        assert len(sys_msgs) == 1
        assert json.loads(sys_msgs[0].content)["key"] == "ai.compact_done"
        stats = bots.context_stats(session.id)
        assert stats is not None and stats.summary_count == 1 and stats.covered_messages == 4

        # Next chat turn uses summary + 4 kept messages + new question, and survives stream_options 400 fallback!
        reply_chunks = [c async for c in bots.chat(session.id, "Follow-up after compact")]
        assert "".join(reply_chunks).strip() == "Stream reply"
        chat_reqs = [body for _p, body in requests if body.get("stream")]
        assert len(chat_reqs) == 2  # first rejected stream_options, second succeeded without it
        sent_messages = chat_reqs[-1]["messages"]
        assert any("Keep schema v5 and keystore." in str(m.get("content")) for m in sent_messages if m.get("role") == "system")
        user_contents = [m["content"] for m in sent_messages if m.get("role") == "user"]
        assert len(user_contents) == 3  # 2 kept user turns + 1 new trigger

        # Auto-compaction triggers when threshold (1000 tokens) is exceeded.
        _seed_messages(svc, session, bot_user, pairs=5, payload_repeat=80)
        before_non_stream = sum(1 for _p, b in requests if not b.get("stream"))
        reply2 = [c async for c in bots.chat(session.id, "Trigger auto compact")]
        assert "".join(reply2).strip() == "Stream reply"
        after_non_stream = sum(1 for _p, b in requests if not b.get("stream"))
        assert after_non_stream == before_non_stream + 1
        assert any(isinstance(e, AIProgressChanged) and e.phase == "compacting" for e in sink.events)

        # Restart durability: new LocalBotService reads persisted summary from SQLite.
        reopened = LocalBotService(
            me, svc.active_config, ctx.users, ctx.sessions, ctx.messages, svc.chat, svc.groups, sink, ctx.ids,
            provider_factory=make_provider, contexts=ctx.ai_contexts,
            tokens=TokenCounter(tmp_path / "empty", allow_download=False),
        )
        try:
            reopened_stats = reopened.context_stats(session.id)
            assert reopened_stats is not None and reopened_stats.summary_count == 2
        finally:
            await reopened.close()
    finally:
        await bots.close()
        await svc.journal.close()
        ctx.users._engine.dispose()


async def test_openai_responses_native_compact_and_auto_fallback(tmp_path):
    requests: list[tuple[str, dict]] = []
    compact_status = 200

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        requests.append((request.url.path, body))
        if request.url.path.endswith("/responses/compact"):
            if compact_status != 200:
                return httpx.Response(compact_status, json={"error": {"message": "Not implemented"}})
            return httpx.Response(200, json={
                "id": "cmp_resp_1",
                "object": "response.compaction",
                "created_at": 1700000000,
                "output": [
                    {"type": "compaction", "id": "cmp_item_1", "encrypted_content": "enc_blob_v1"},
                ],
                "usage": {
                    "input_tokens": 900,
                    "output_tokens": 120,
                    "total_tokens": 1020,
                    "input_tokens_details": {"cached_tokens": 0},
                    "output_tokens_details": {"reasoning_tokens": 0},
                },
            })
        if body.get("stream"):
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=_responses_sse("Responses OK"))
        # Non-streaming fallback summary via responses.create
        return httpx.Response(200, json={
            "id": "resp_sum_1",
            "object": "response",
            "created_at": 1700000000,
            "status": "completed",
            "model": "gpt-6.1-sol",
            "output": [{
                "type": "message",
                "id": "msg_sum_1",
                "role": "assistant",
                "status": "completed",
                "content": [{"type": "output_text", "text": "## Fallback Summary\nRecovered cleanly.", "annotations": []}],
            }],
            "parallel_tool_calls": False,
            "tool_choice": "auto",
            "tools": [],
        })

    home = tmp_path / "resp"
    (home / "config").mkdir(parents=True)
    (home / "config" / "config.yaml").write_text(
        """
brokers: []
ai:
  context_messages: 30
  timeout_seconds: 10
  bots:
    - name: GPT Native
      type: openai_responses
      compatibility: openai
      base_url: https://example.test/v1
      model: gpt-6.1-sol
      api_key: sk-test-openai
      compaction:
        enabled: true
        strategy: responses_compact
        manual_keep_recent: 4
        fallback_to_summary: true
""",
        encoding="utf-8",
    )
    ctx = build_context(home)
    me = ctx.auth.register("alice", "secret-pass")
    sink = CollectSink()
    svc = build_services(ctx, me, sink)

    def make_provider(bot, ai):
        client = AsyncOpenAI(
            api_key="sk-test-openai",
            max_retries=0,
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        )
        return ToolCallingProvider(bot, ai, ResponsesTransport(client, bot), WebSearchConfig(), None, ctx.ai_contexts, ctx.ai_calls)

    bots = LocalBotService(
        me, svc.active_config, ctx.users, ctx.sessions, ctx.messages, svc.chat, svc.groups, sink, ctx.ids,
        provider_factory=make_provider, contexts=ctx.ai_contexts,
        tokens=TokenCounter(tmp_path / "empty", allow_download=False),
    )
    svc.bots = bots
    try:
        session = bots.open_private("GPT Native")
        bot_user = bots._bot_user("GPT Native")
        _seed_messages(svc, session, bot_user, pairs=4)

        # Native responses.compact() succeeds and persists encrypted compaction item.
        res1 = await bots.compact(session.id)
        assert res1.compacted is True
        assert res1.strategy == "responses_compact"
        assert res1.fallback_used is False
        assert any(path.endswith("/responses/compact") for path, _ in requests)

        # Next streamed Responses call replays encrypted compaction item as prefix.
        chunks = [c async for c in bots.chat(session.id, "Continue with native compact")]
        assert "".join(chunks).strip() == "Responses OK"
        stream_req = next(body for path, body in reversed(requests) if path.endswith("/responses") and body.get("stream"))
        assert any(item.get("type") == "compaction" and item.get("encrypted_content") == "enc_blob_v1" for item in stream_req["input"])

        # Simulate third-party gateway returning HTTP 501 -> auto fallback to summary!
        compact_status = 501
        _seed_messages(svc, session, bot_user, pairs=3)
        res2 = await bots.compact(session.id)
        assert res2.compacted is True
        assert res2.strategy == "summary"
        assert res2.fallback_used is True
        assert "Fallback Summary" in res2.summary_text
    finally:
        await bots.close()
        await svc.journal.close()
        ctx.users._engine.dispose()


async def test_group_bot_compact_permissions_and_reset_invalidation(tmp_path, monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if body.get("stream"):
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=_chat_sse("Group answer"))
        return httpx.Response(200, json=_chat_completion_json("## Group Summary\nAgreed on API v2."))

    home = tmp_path / "grp"
    (home / "config").mkdir(parents=True)
    (home / "config" / "config.yaml").write_text(
        """
brokers: []
ai:
  context_messages: 30
  timeout_seconds: 10
  bots:
    - name: GroupBot
      type: openai_chat
      compatibility: deepseek
      base_url: https://example.test/v1
      model: deepseek-flash
      api_key: sk-group-key
""",
        encoding="utf-8",
    )
    ctx = build_context(home)
    me = ctx.auth.register("alice", "secret-pass")
    sink = CollectSink()
    svc = build_services(ctx, me, sink)

    def make_provider(bot, ai):
        client = AsyncOpenAI(api_key="sk-group-key", http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
        return ToolCallingProvider(bot, ai, ChatTransport(client, bot), WebSearchConfig(), None, ctx.ai_contexts, ctx.ai_calls)

    bots = LocalBotService(
        me, svc.active_config, ctx.users, ctx.sessions, ctx.messages, svc.chat, svc.groups, sink, ctx.ids,
        provider_factory=make_provider, contexts=ctx.ai_contexts,
        tokens=TokenCounter(tmp_path / "empty", allow_download=False),
    )
    svc.bots = bots
    group = await svc.groups.create(None, "Dev Team", None)
    bot_user = bots._bot_user("GroupBot")
    stranger = me.model_copy(update={"id": ctx.ids.next_id(), "uuid": "stranger-uuid", "name": "bob", "type": UserType.PEER})
    ctx.users.save(stranger)
    perm = BotPermission(read_history=True, allowed_members=[me.uuid, stranger.uuid])
    now = utc_now()
    ctx.sessions.replace_members(group.id, [
        SessionMember(id=ctx.ids.next_id(), session_id=group.id, user_id=u.id, role=r,
                      bot_permission=perm if r == MemberRole.BOT else None, created_at=now, updated_at=now)
        for u, r in [(me, MemberRole.OWNER), (stranger, MemberRole.MEMBER), (bot_user, MemberRole.BOT)]
    ])

    delivered: list[int] = []
    async def fake_deliver(msg_id, **_kwargs):
        delivered.append(msg_id)
    monkeypatch.setattr(svc.chat, "deliver", fake_deliver)

    def add_msg(content: str, sender=me, mentions=()):
        msg = bots._new_message(group, sender.id, content, MessageStatus.SENT)
        msg.mentions = list(mentions)
        ctx.messages.update(msg)
        return msg

    async def dispatch(msg):
        await bots.on_group_message(group, msg)
        if bots._group_tasks:
            await asyncio.gather(*bots._group_tasks)

    try:
        assert group_compact_target("@GroupBot /compact keep API v2") == ("GroupBot", "keep API v2")
        assert group_compact_target("@GroupBot /compact") == ("GroupBot", None)
        assert group_compact_target("hello @GroupBot /compact") is None

        for i in range(6):
            add_msg(f"Group message {i}", sender=stranger if i % 2 else me)

        # Non-owner cannot compact.
        await dispatch(add_msg("@GroupBot /compact", sender=stranger, mentions=[bot_user.uuid]))
        assert ctx.ai_contexts.latest_summary(group.id, "GroupBot") is None

        # Bot owner compacts group context (keeps at least 4 recent messages).
        await dispatch(add_msg("@GroupBot /compact focus API v2", sender=me, mentions=[bot_user.uuid]))
        summary = ctx.ai_contexts.latest_summary(group.id, "GroupBot")
        assert summary is not None and "Agreed on API v2." in summary["summary_text"]

        # Subsequent turns include summary and exclude the /compact command & reply.
        trigger = add_msg("@GroupBot what did we decide?", sender=stranger, mentions=[bot_user.uuid])
        turns = bots._group_turns(group, trigger, bot_user, svc.active_config.ai.bots[0], perm)
        assert any("Agreed on API v2." in turn.content for turn in turns if turn.role == "system")
        assert all("/compact" not in turn.content for turn in turns)

        # @GroupBot /new invalidates prior group summaries cleanly.
        reset_msg = add_msg("@GroupBot /new", sender=me, mentions=[bot_user.uuid])
        await dispatch(reset_msg)
        after_reset = add_msg("@GroupBot fresh topic", sender=stranger, mentions=[bot_user.uuid])
        turns_after = bots._group_turns(group, after_reset, bot_user, svc.active_config.ai.bots[0], perm)
        assert all("Agreed on API v2." not in turn.content for turn in turns_after)
    finally:
        await bots.close()
        await svc.journal.close()
        ctx.users._engine.dispose()


def test_schema_v4_to_v5_migration_and_cascade_delete(tmp_path):
    db_file = tmp_path / "chat.db"
    # Build a genuine v4 schema DB by stripping ai_context_summary from tables.sql.
    ddl = (Path(__file__).resolve().parents[2] / "doc" / "tables.sql").read_text(encoding="utf-8")
    v4_sql = ddl.split("-- AI 上下文主动压缩摘要")[0]
    with closing(sqlite3.connect(db_file)) as conn:
        conn.executescript(v4_sql)
        conn.execute("PRAGMA user_version=4")
        conn.execute("INSERT INTO app_user (id, uuid, type, name) VALUES (1, 'u1', 'local', 'Alice')")
        conn.execute("INSERT INTO session (id, uuid, type, status, owner_user_id) VALUES (10, 's10', 'ai', 'active', 1)")
        conn.commit()

    engine = create_sqlite_engine(db_file)
    try:
        # Backup was created and user_version upgraded to latest schema version.
        assert list((tmp_path / "backups").glob("chat-*.db"))
        with closing(sqlite3.connect(db_file)) as conn:
            assert conn.execute("PRAGMA user_version").fetchone() == (6,)
        repo = SqliteAIRepository(engine, type("Ids", (), {"next_id": lambda self: 999})())
        repo.save_summary(
            session_id=10, bot_name="Bot", fingerprint="fp", strategy="summary",
            covered_until_message_id=50, summary_text="saved", source_message_count=4,
            tokens_before=400, tokens_after=80,
        )
        assert repo.latest_summary(10, "Bot")["summary_text"] == "saved"
        # Deleting session cascades cleanly to ai_context_summary.
        with engine.begin() as conn:
            conn.exec_driver_sql("DELETE FROM session WHERE id = 10")
        assert repo.latest_summary(10, "Bot") is None
    finally:
        engine.dispose()
