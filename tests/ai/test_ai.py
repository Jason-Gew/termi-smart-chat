import asyncio

import pytest
from pydantic import SecretStr

from termi_smart_chat.ai.base import AIError, AIIncomplete, ChatTurn
from termi_smart_chat.ai.openai_chat import OpenAIChatProvider
from termi_smart_chat.config.llm_config import AIConfig, BotConfig
from termi_smart_chat.model.events import MessageChanged
from termi_smart_chat.model.exception import DomainError
from termi_smart_chat.model.message import MessageStatus

from tests.ai.fake_llm import API_KEY, FakeLLM
from tests.ai.helpers import make_services


def bot_config(base_url: str, model: str = "fake", name: str = "Fake Bot", key: str = API_KEY) -> BotConfig:
    return BotConfig(name=name, type="openai_chat", base_url=base_url, model=model, api_key=SecretStr(key))


async def collect(provider, turns):
    return [d async for d in provider.stream_chat(turns)]


async def test_openai_provider_stream_and_errors():
    turns = [ChatTurn(role="system", content="Be brief."),
             ChatTurn(role="user", content="hello", message_id=1),
             ChatTurn(role="assistant", content="Hello!", message_id=2),
             ChatTurn(role="user", content="hi", message_id=3)]
    ai = AIConfig(timeout_seconds=5)
    with FakeLLM() as llm:
        ok = OpenAIChatProvider(bot_config(llm.base_url), ai)
        assert "".join(await collect(ok, turns)).startswith("Hello from **fake**")
        assert llm.requests[-1]["messages"] == [
            {"role": "system", "content": "Be brief."},
            {"role": "user", "content": "hello"},
            {"role": "assistant", "content": "Hello!"},
            {"role": "user", "content": "hi"},
        ]
        assert llm.requests[-1]["stream"] is True
        await ok.close()

        bad = OpenAIChatProvider(bot_config(llm.base_url, key="sk-wrong"), ai)
        with pytest.raises(AIError) as info:
            await collect(bad, turns)
        assert info.value.status_code == 401
        await bad.close()

        leaky = OpenAIChatProvider(bot_config(llm.base_url, model="unauthorized"), ai)
        with pytest.raises(AIError) as info:
            await collect(leaky, turns)
        assert API_KEY not in str(info.value) and "***" in str(info.value)
        await leaky.close()

        cut = OpenAIChatProvider(bot_config(llm.base_url, model="cut"), ai)
        with pytest.raises(AIIncomplete):
            await collect(cut, turns)
        await cut.close()


async def test_private_ai_chat(tmp_path):
    with FakeLLM() as llm:
        svc = make_services(tmp_path, llm.base_url, {"Fake Bot": "fake", "Slow Bot": "slow",
                                                     "Broken Bot": "unauthorized"})
        bots = svc.bots
        assert [b.name for b in bots.local_bots()] == ["Fake Bot", "Slow Bot", "Broken Bot"]

        session = bots.open_private("Fake Bot")
        assert bots.open_private("Fake Bot").id == session.id
        deltas = [d async for d in bots.chat(session.id, "first question")]
        assert "".join(deltas).startswith("Hello from **fake**")
        await asyncio.sleep(0)
        assert not bots.is_generating(session.id)
        messages = svc.chat.list_messages(session.id)
        assert [m.status for m in messages] == [MessageStatus.SENT, MessageStatus.RECEIVED]
        assert messages[1].content == "".join(deltas)
        assert messages[1].content.endswith("\n")
        streamed = [e for e in svc.sink.events if isinstance(e, MessageChanged) and e.message.id == messages[1].id]
        assert streamed[0].message.status == MessageStatus.STREAMING
        assert streamed[-1].message.content == "".join(deltas)

        [d async for d in bots.chat(session.id, "second question")]
        request = llm.requests[-1]
        assert request["messages"][0] == {"role": "system", "content": "Be brief."}
        assert [m["role"] for m in request["messages"][1:]] == ["user", "assistant", "user"]

        slow = bots.open_private("Slow Bot")
        received: list[str] = []

        async def consume():
            async for d in bots.chat(slow.id, "long answer please"):
                received.append(d)
                if len(received) == 1:
                    with pytest.raises(DomainError):
                        async for _ in bots.chat(slow.id, "again"):
                            pass
                    await bots.cancel(slow.id)

        await consume()
        reply = svc.chat.list_messages(slow.id)[-1]
        assert reply.status == MessageStatus.INCOMPLETE and reply.content == received[0]

        broken = bots.open_private("Broken Bot")
        [d async for d in bots.chat(broken.id, "hello")]
        reply = svc.chat.list_messages(broken.id)[-1]
        assert reply.status == MessageStatus.FAILED and "401" in reply.content and API_KEY not in reply.content
        await bots.close()
        await svc.journal.close()


async def test_new_ai_conversation_has_independent_context(tmp_path):
    with FakeLLM() as llm:
        svc = make_services(tmp_path, llm.base_url, {"Fake Bot": "fake"})
        try:
            first = svc.bots.open_private("Fake Bot")
            [part async for part in svc.bots.chat(first.id, "old question")]
            second = svc.bots.new_private("Fake Bot")
            assert second.id != first.id and second.uuid != first.uuid
            assert svc.chat.list_messages(second.id) == []
            assert svc.bots.open_private("Fake Bot").id == second.id
            assert [s.id for s in svc.bots.private_sessions("Fake Bot")] == [second.id, first.id]
            [part async for part in svc.bots.chat(second.id, "new question")]
            assert [m["content"] for m in llm.requests[-1]["messages"]] == ["Be brief.", "new question"]
            assert len(svc.chat.list_messages(first.id)) == 2
            # Sessions are durable, and reopening the service finds both conversations.
            from termi_smart_chat.ai.bot_service import LocalBotService
            restored = LocalBotService(svc.me, svc.ctx.config, svc.ctx.users, svc.ctx.sessions,
                svc.ctx.messages, svc.chat, svc.groups, svc.sink, svc.ctx.ids)
            assert [s.id for s in restored.private_sessions("Fake Bot")] == [second.id, first.id]
            await restored.close()
        finally:
            await svc.bots.close()
            await svc.journal.close()


async def test_session_context_limit_changes_next_request(tmp_path):
    with FakeLLM() as llm:
        svc = make_services(tmp_path, llm.base_url, {"Fake Bot": "fake"})
        bots = svc.bots
        try:
            session = bots.new_private("Fake Bot")
            other = bots.new_private("Fake Bot")
            assert [part async for part in bots.chat(session.id, "first question")]
            bots.set_context_messages(session.id, 0)
            assert bots.context_messages(other.id) == svc.ctx.config.ai.context_messages
            assert [part async for part in bots.chat(session.id, "without history")]
            assert [m["content"] for m in llm.requests[-1]["messages"]] == ["Be brief.", "without history"]
            assert len(svc.chat.list_messages(session.id)) == 4

            bots.set_context_messages(session.id, 2)
            with pytest.raises(DomainError, match="ai.invalid_context"):
                bots.set_context_messages(session.id, 101)
            assert [part async for part in bots.chat(session.id, "with two prior messages")]
            messages = llm.requests[-1]["messages"]
            assert [m["role"] for m in messages] == ["system", "user", "assistant", "user"]
            assert messages[1]["content"] == "without history"

            bots.set_context_messages(session.id, None)
            assert bots.context_messages(session.id) == svc.ctx.config.ai.context_messages
            assert [part async for part in bots.chat(session.id, "back to default")]
            assert llm.requests[-1]["messages"][1]["content"] == "first question"
        finally:
            await bots.close()
            await svc.journal.close()


@pytest.mark.parametrize("model,compatibility", [("deepseek-flash", "deepseek"), ("z-ai/glm-5.3-flash", "glm")])
async def test_session_reasoning_does_not_leak_to_other_chats(tmp_path, model, compatibility):
    with FakeLLM() as llm:
        svc = make_services(tmp_path, llm.base_url, {"Fake Bot": "fake"})
        cfg = svc.ctx.config.ai.bots[0]
        cfg.model, cfg.compatibility = model, compatibility
        try:
            first = svc.bots.new_private("Fake Bot")
            second = svc.bots.new_private("Fake Bot")
            svc.bots.set_reasoning_effort(first.id, "low")
            assert svc.bots.reasoning_effort(first.id) == "low"
            assert svc.bots.reasoning_effort(second.id) is None
            [part async for part in svc.bots.chat(first.id, "question")]
            assert llm.requests[-1]["reasoning_effort"] == "low"
            assert llm.requests[-1]["model"] == model
            svc.bots.set_reasoning_effort(first.id, "high")
            [part async for part in svc.bots.chat(first.id, "follow-up")]
            assert llm.requests[-1]["reasoning_effort"] == "high"
            [part async for part in svc.bots.chat(second.id, "another question")]
            assert "reasoning_effort" not in llm.requests[-1]
            svc.bots.set_reasoning_effort(first.id, None)
            assert svc.bots.reasoning_effort(first.id) is None
            with pytest.raises(DomainError):
                svc.bots.set_reasoning_effort(first.id, "medium")
        finally:
            await svc.bots.close()
            await svc.journal.close()


async def test_cancel_before_generation_starts_releases_chat_consumer(tmp_path, monkeypatch):
    from termi_smart_chat.model.events import SessionChanged

    svc = make_services(tmp_path, "http://127.0.0.1:9/v1", {"Fake Bot": "fake"})
    session = svc.bots.open_private("Fake Bot")
    emit = svc.sink.emit

    def cancel_on_start(event):
        emit(event)
        if isinstance(event, SessionChanged) and svc.bots.is_generating(session.id):
            svc.bots._private[session.id].cancel()

    monkeypatch.setattr(svc.sink, "emit", cancel_on_start)
    try:
        async with asyncio.timeout(1):
            assert [part async for part in svc.bots.chat(session.id, "Cancel immediately")] == []
        assert not svc.bots.is_generating(session.id)
        assert svc.chat.list_messages(session.id)[-1].status == MessageStatus.INCOMPLETE
    finally:
        await svc.bots.close()
        await svc.journal.close()
