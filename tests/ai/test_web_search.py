import asyncio
import json

import httpx
import pytest
from openai import AsyncOpenAI
from pydantic import ValidationError
from sqlalchemy import delete, insert, select, text
from sqlalchemy.exc import IntegrityError
from tavily.errors import TimeoutError as TavilyTimeoutError

from termi_smart_chat.ai.base import AIChatRequest, AIIncomplete, ChatTurn
from termi_smart_chat.ai.openai_chat import create_provider
from termi_smart_chat.ai.tool_provider import ToolCallingProvider
from termi_smart_chat.ai.tools import SearchError, SearchResult, SearchResponse, WebSearchClient, WebSearchTool
from termi_smart_chat.ai.transport import ChatTransport, ResponsesTransport
from termi_smart_chat.config.ai_tool_config import WebSearchConfig
from termi_smart_chat.config.llm_config import AIConfig, BotConfig
from termi_smart_chat.repository.ai_repository import SqliteAIRepository, calls, invocations, protocol, searches
from termi_smart_chat.repository.sqlite_repository import create_sqlite_engine
from termi_smart_chat.repository.tables import app_user, session, session_message
from termi_smart_chat.service.web_search import TavilyWebSearchClient
from termi_smart_chat.util.id_generator import Snowflake
from termi_smart_chat.util.time import utc_now


class FakeSearch(WebSearchClient):
    def __init__(self, error=None, wait=False):
        self.requests, self.error, self.wait = [], error, wait
        self.started = asyncio.Event()

    async def search(self, request):
        self.requests.append(request)
        self.started.set()
        if self.wait:
            await asyncio.Event().wait()
        if self.error:
            raise self.error
        return SearchResponse(total=1, results=[SearchResult(
            title="Example", url="https://example.com/source", snippet="Evidence" * 600, source="fake", raw={"debug":"hidden"})])


def chat_event(delta, finish=None):
    return {"id": "c1", "object": "chat.completion.chunk", "created": 0, "model": "fake",
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}


def tool_events(arguments='{"query":"test"}', count=1):
    first, last = [], []
    for index in range(count):
        first.append({"index": index, "id": f"call-{index}", "type": "function",
                      "function": {"name": "web_search", "arguments": arguments[:7]}})
        last.append({"index": index, "function": {"arguments": arguments[7:]}})
    return [chat_event({"reasoning_content": "think", "tool_calls": first}),
            chat_event({"reasoning_content": " more", "tool_calls": last}, "tool_calls")]


def answer_events(finish="stop"):
    return [chat_event({"reasoning_content": "answer reasoning", "content": "Answer [source](https://example.com/source)"}),
            chat_event({}, finish)]


def response_events(tool=False):
    reasoning = {"type": "reasoning", "id": "rs1", "summary": [], "encrypted_content": "encrypted"}
    item = ({"type": "function_call", "id": "fc1", "call_id": "call-0", "name": "web_search",
             "arguments": '{"query":"test"}', "status": "completed"} if tool else
            {"type": "message", "id": "msg1", "role": "assistant", "status": "completed",
             "content": [{"type": "output_text", "text": "Answer", "annotations": []}]})
    events = [] if tool else [{"type": "response.output_text.delta", "delta": "Answer",
                               "item_id": "msg1", "output_index": 1, "content_index": 0, "sequence_number": 1}]
    events.append({"type": "response.completed", "sequence_number": 2, "response": {
        "id": "resp1", "object": "response", "created_at": 0, "status": "completed", "model": "fake",
        "output": [reasoning, item], "parallel_tool_calls": False, "tool_choice": "auto", "tools": []}})
    return events


def make_provider(batches, repo=None, fake=None, responses=False, **config):
    requests = []

    def handler(request):
        requests.append(json.loads(request.content))
        events = batches.pop(0)
        data = "".join(f"data: {json.dumps(event)}\n\n" for event in events)
        if not responses:
            data += "data: [DONE]\n\n"
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=data)

    client = AsyncOpenAI(api_key="sk-fake", http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    bot = BotConfig(name="test", type="openai_responses" if responses else "openai_chat", model="fake",
                    base_url="https://example.test/v1", api_key="sk-fake", compatibility="openai" if responses else "deepseek",
                    web_search=True)
    cfg = WebSearchConfig(enabled=True, tavily={"api_key": "tvly-fake"}, **config)
    fake = fake or FakeSearch()
    transport = ResponsesTransport(client, bot) if responses else ChatTransport(client, bot)
    return ToolCallingProvider(bot, AIConfig(timeout_seconds=5), transport, cfg, WebSearchTool(fake), repo, repo), requests, fake


@pytest.fixture
def repo(tmp_path):
    engine = create_sqlite_engine(tmp_path / "ai.db")
    with engine.begin() as conn:
        conn.execute(insert(app_user).values(id=1, uuid="u", type="local", name="u"))
        conn.execute(insert(session).values(id=2, uuid="s", type="ai", status="active", owner_user_id=1))
        for ident in range(10, 16):
            conn.execute(insert(session_message).values(id=ident, uuid=str(ident), session_id=2,
                sender_user_id=1, type="text", content="text", status="received", sent_at=utc_now()))
    yield SqliteAIRepository(engine, Snowflake(0))
    engine.dispose()


def request(reply=11, turns=None):
    return AIChatRequest(session_id=2, reply_message_id=reply, turns=turns or [
        ChatTurn(role="user", content="question", message_id=10)])


async def collect(provider, req=None):
    return "".join([part async for part in provider.stream_request(req or request())])


def test_search_json_schema_matches_argument_validation():
    from termi_smart_chat.ai.tools import SearchArguments

    definition = WebSearchTool(FakeSearch()).definition()
    expected = SearchArguments.model_json_schema()
    assert definition.name == "web_search"
    assert definition.parameters["type"] == expected["type"]
    assert definition.parameters["required"] == expected["required"]
    assert definition.parameters["additionalProperties"] is False
    assert set(definition.parameters["properties"]) == set(expected["properties"])
    for key in ("type", "minLength", "maxLength"):
        assert definition.parameters["properties"]["query"][key] == expected["properties"]["query"][key]


@pytest.mark.parametrize("model", ["deepseek-flash", "deepseek-v4-flash"])
@pytest.mark.parametrize("enabled,bot_enabled", [(False, False), (False, True), (True, False), (True, True)])
async def test_factory_registers_search_only_when_both_switches_enabled(monkeypatch, model, enabled, bot_enabled):
    requests = []
    batches = [tool_events(), answer_events()] if enabled and bot_enabled else [answer_events()]

    def handler(request):
        requests.append(json.loads(request.content))
        data = "".join(f"data: {json.dumps(event)}\n\n" for event in batches.pop(0))
        return httpx.Response(200, headers={"content-type": "text/event-stream"},
                              content=data + "data: [DONE]\n\n")

    client = AsyncOpenAI(api_key="sk-fake", http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    monkeypatch.setattr("termi_smart_chat.ai.openai_chat.AsyncOpenAI", lambda **kwargs: client)
    bot = BotConfig(name="DeepSeek", type="openai_chat", model=model,
                    base_url="https://example.test/v1", api_key="sk-fake", compatibility="deepseek",
                    web_search=bot_enabled)
    fake = FakeSearch()
    provider = create_provider(bot, AIConfig(), search_config=WebSearchConfig(
        enabled=enabled, tavily={"api_key": "tvly-fake"}), search_client=fake)
    try:
        assert "Answer" in await collect(provider)
        assert requests[0]["thinking"] == {"type": "enabled"}
        if enabled and bot_enabled:
            assert requests[0]["tools"] == [{"type": "function", "function": WebSearchTool(fake).definition().model_dump()}]
            assert requests[0]["tool_choice"] == "auto"
            assert len(fake.requests) == 1
            assert requests[1]["messages"][-2]["reasoning_content"] == "think more"
            assert requests[1]["messages"][-1]["tool_call_id"] == "call-0"
        else:
            assert "tools" not in requests[0]
            assert not fake.requests
    finally:
        await provider.close()


@pytest.mark.parametrize("responses", [False, True])
async def test_search_round_and_restart_replay(repo, responses):
    batches = [response_events(True), response_events()] if responses else [tool_events(), answer_events()]
    provider, requests, fake = make_provider(batches, repo, responses=responses)
    assert "Answer" in await collect(provider)
    followup = requests[1]["input" if responses else "messages"]
    if responses:
        assert requests[0]["tools"][0]["name"] == "web_search"
        assert requests[0]["tools"][0]["parameters"] == WebSearchTool(fake).definition().parameters
        assert requests[0]["store"] is False
        assert followup[2]["encrypted_content"] == "encrypted"
        assert followup[-1]["type"] == "function_call_output"
    else:
        assert followup[-2]["reasoning_content"] == "think more"
        assert followup[-1]["tool_call_id"] == "call-0"
    with repo.engine.connect() as conn:
        call = conn.execute(select(calls)).mappings().one()
        assert call["status"] == "succeeded"
        assert len(json.loads(call["result_content"])["results"][0]["snippet"]) == 2000
        assert "debug" not in call["result_content"]
        assert repo.get_search(call["id"])["parameters"]["timeout_seconds"] <= 5
        assert conn.execute(select(invocations.c.status)).scalar_one() == "succeeded"
    await provider.close()
    # New repository/provider instances simulate process restart, without remote response IDs.
    restored = SqliteAIRepository(repo.engine, repo.ids)
    provider, requests, _ = make_provider([response_events() if responses else answer_events()], restored, responses=responses)
    turns = [ChatTurn(role="user", content="question", message_id=10),
             ChatTurn(role="assistant", content="display only", message_id=11),
             ChatTurn(role="user", content="followup", message_id=12)]
    await collect(provider, request(13, turns))
    encoded = json.dumps(requests[0])
    assert "call-0" in encoded and "display only" not in encoded
    assert ("encrypted" if responses else "answer reasoning") in encoded
    # Permission/context-window filtering excludes the entire chain if its input isn't visible.
    assert restored.history(2, "test", provider.fingerprint, {11}) == {}
    assert restored.history(2, "test", provider.fingerprint, {11, 12, 13}) == {}
    assert restored.history(2, "test", "changed-model", {10, 11}) == {}
    await provider.close()


@pytest.mark.parametrize("error,status,code", [(SearchError("search_timeout"), "timeout", "search_timeout"),
    (SearchError("search_auth_failed"), "failed", "search_auth_failed")])
async def test_tool_failure_is_persisted_and_returned(repo, error, status, code):
    provider, requests, _ = make_provider([tool_events(), answer_events()], repo, FakeSearch(error=error))
    await collect(provider)
    with repo.engine.connect() as conn:
        call = conn.execute(select(calls)).mappings().one()
        assert call["status"] == status and call["error_code"] == code
        assert repo.get_search(call["id"])["status"] == status
    assert code in requests[1]["messages"][-1]["content"]
    await provider.close()


async def test_cancel_does_not_become_search_failure(repo):
    fake = FakeSearch(wait=True)
    provider, _, _ = make_provider([tool_events(count=2)], repo, fake)
    task = asyncio.create_task(collect(provider))
    await fake.started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    with repo.engine.connect() as conn:
        assert list(conn.execute(select(calls.c.status)).scalars()) == ["cancelled", "cancelled"]
        assert conn.execute(select(invocations.c.status)).scalar_one() == "cancelled"
    assert repo.history(2, "test", provider.fingerprint, {10, 11}) == {}
    await provider.close()


async def test_budget_multiple_calls_and_invalid_arguments(repo):
    provider, requests, fake = make_provider([tool_events(count=2), answer_events()], repo, max_search_calls=1)
    await collect(provider)
    assert len(fake.requests) == 1 and "tools" not in requests[1]
    with repo.engine.connect() as conn:
        assert list(conn.execute(select(calls.c.status).order_by(calls.c.call_index)).scalars()) == ["succeeded", "cancelled"]
    await provider.close()

    provider, requests, fake = make_provider([tool_events("{broken"), answer_events()], max_tool_rounds=1)
    await collect(provider)
    assert not fake.requests and any("invalid_arguments" in (m.get("content") or "") for m in requests[1]["messages"])
    await provider.close()


@pytest.mark.parametrize("finish", ["length", "content_filter", None])
async def test_non_success_finish_is_incomplete(finish):
    provider, _, _ = make_provider([answer_events(finish)])
    with pytest.raises(AIIncomplete):
        await collect(provider)
    await provider.close()


def test_config_current_search_and_timeout(tmp_path):
    import yaml
    from termi_smart_chat.config.app_config import load_app_config
    brokers = [{"name": "local", "host": "localhost", "port": 1883, "tls": False}]
    (tmp_path / "config").mkdir()
    config_file = tmp_path / "config" / "config.yaml"
    config_file.write_text(yaml.safe_dump({"brokers": brokers, "web_search": {
        "enabled": True, "tavily": {"api_key": "secret", "max_results": 3}}}), encoding="utf-8")
    config = load_app_config(tmp_path)
    assert config.web_search.enabled and config.web_search.tavily.max_results == 3
    for values in ({"timeout_seconds": 0}, {"enabled": True}, {"timeout_seconds": 3601}):
        with pytest.raises(ValidationError):
            WebSearchConfig(**values)
    # Legacy top-level settings are ignored, even when the current section is present.
    config_file.write_text(yaml.safe_dump({"brokers": brokers, "tavily": {"enable": True},
                                          "web_search": {"timeout_seconds": 30}}), encoding="utf-8")
    config = load_app_config(tmp_path)
    assert not config.web_search.enabled and config.web_search.timeout_seconds == 30


async def test_tavily_sdk_timeout_mapping_and_parameters(monkeypatch):
    cfg = WebSearchConfig(tavily={"api_key": "tvly-fake"})
    client = TavilyWebSearchClient(cfg.tavily)
    received = {}

    async def search(self, **kwargs):
        received.update(kwargs)
        raise TavilyTimeoutError(kwargs["timeout"])

    from tavily import AsyncTavilyClient
    monkeypatch.setattr(AsyncTavilyClient, "search", search)
    from termi_smart_chat.ai.tools import SearchRequest
    with pytest.raises(SearchError, match="search_timeout"):
        await client.search(SearchRequest(query="test", timeout_seconds=300, max_results=3, time_range="day", language="zh-CN"))
    assert received["timeout"] == 120 and received["include_answer"] is False
    assert received["auto_parameters"] is False
    assert received["max_results"] == 3
    assert received["time_range"] == "day" and received["language"] == "zh-CN"


async def test_tavily_normalizes_result_and_releases_sdk(monkeypatch):
    from tavily import AsyncTavilyClient
    from termi_smart_chat.ai.tools import SearchRequest
    closed = []
    original_close = AsyncTavilyClient.close

    async def search(self, **kwargs):
        return {"results": [{"title": "Title", "url": "https://example.com", "content": "short",
                             "raw_content": "long", "score": 0.9, "published_date": "2026-11-23"}]}

    async def close(self):
        closed.append(True)
        await original_close(self)

    monkeypatch.setattr(AsyncTavilyClient, "search", search)
    monkeypatch.setattr(AsyncTavilyClient, "close", close)
    client = TavilyWebSearchClient(WebSearchConfig(tavily={"api_key": "test"}).tavily)
    response = await client.search(SearchRequest(query="test"))
    assert closed == [True] and response.total == 1
    result = response.results[0]
    assert (result.snippet, result.content, result.source, result.score, result.published_at) == (
        "short", "long", "tavily", 0.9, "2026-11-23")
    assert result.raw["raw_content"] == "long" and "raw=" not in repr(result)


def test_unfinished_recovery_status_extensibility_and_cascade(repo):
    ident = repo.begin(session_id=2, reply_message_id=11, bot_name="test", fingerprint="fp", input_ids=[10])
    call = repo.create_call(ai_invocation_id=ident, round_index=1, call_index=0, tool_call_id="x",
                            tool_name="web_search", arguments_raw="{}")
    repo.recover()
    assert repo.get_call(call)["status"] == "cancelled"
    with repo.engine.begin() as conn:
        conn.execute(text("UPDATE ai_function_call SET status='future_status'"))
        conn.execute(delete(session_message).where(session_message.c.id == 11))
        assert conn.execute(select(calls)).first() is None
        assert conn.execute(select(invocations)).first() is None


async def test_real_timeout_and_overall_deadline(repo):
    provider, _, _ = make_provider([tool_events(), answer_events()], repo, FakeSearch(wait=True), timeout_seconds=1)
    await collect(provider)
    with repo.engine.connect() as conn:
        assert conn.execute(select(calls.c.status)).scalar_one() == "timeout"
        assert conn.execute(select(searches.c.parameters)).scalar_one()["timeout_seconds"] == 1
    await provider.close()
    provider, _, _ = make_provider([tool_events()], repo, FakeSearch(wait=True))
    req = request(13)
    req.deadline = asyncio.get_running_loop().time() + 0.05
    with pytest.raises(AIIncomplete):
        await collect(provider, req)
    with repo.engine.connect() as conn:
        row = conn.execute(select(invocations).where(invocations.c.reply_message_id == 13)).mappings().one()
        assert row["status"] == "timeout"
        call = conn.execute(select(calls).where(calls.c.ai_invocation_id == row["id"])).mappings().one()
        assert call["status"] == "timeout" and call["error_code"] == "answer_timeout"
    await provider.close()


async def test_multiround_budget_and_unknown_function():
    provider, requests, fake = make_provider([tool_events(), tool_events(), answer_events()], max_tool_rounds=2)
    await collect(provider)
    assert len(fake.requests) == 2 and "tools" not in requests[-1]
    await provider.close()
    events = tool_events()
    events[0]["choices"][0]["delta"]["tool_calls"][0]["function"]["name"] = "unknown"
    provider, requests, fake = make_provider([events, answer_events()])
    await collect(provider)
    assert not fake.requests and "unknown_tool" in requests[1]["messages"][-1]["content"]
    await provider.close()


@pytest.mark.parametrize("profile", ["generic", "openai", "deepseek", "glm", "qwen"])
async def test_profile_parameters(profile):
    provider, requests, _ = make_provider([answer_events()])
    provider.bot.compatibility = profile
    await collect(provider)
    if profile in ("glm", "deepseek"):
        assert requests[0]["thinking"] == {"type": "enabled"}
    else:
        assert "thinking" not in requests[0]
    assert requests[0]["tool_choice"] == "auto"
    await provider.close()


@pytest.mark.parametrize("responses", [False, True])
async def test_reasoning_effort_and_progress_survive_tool_rounds(responses):
    batches = [response_events(True), response_events()] if responses else [tool_events(), answer_events()]
    provider, requests, fake = make_provider(batches, responses=responses)
    provider.bot.reasoning_effort = "high"
    phases = []
    req = request()
    req.progress = phases.append
    try:
        assert "Answer" in await collect(provider, req)
        assert len(requests) == 2 and len(fake.requests) == 1
        for payload in requests:
            if responses:
                assert payload["reasoning"] == {"effort": "high"}
                assert "reasoning_effort" not in payload
            else:
                assert payload["reasoning_effort"] == "high"
                assert payload["thinking"] == {"type": "enabled"}
        assert "searching" in phases
        assert "thinking" in phases
        assert phases[-1] == "answering"
    finally:
        await provider.close()


@pytest.mark.parametrize("event", ["response.failed", "response.incomplete"])
async def test_responses_failure(event):
    provider, _, _ = make_provider([[{"type": event, "sequence_number": 0, "response": {}}]], responses=True)
    with pytest.raises(AIIncomplete):
        await collect(provider)
    await provider.close()


def test_tool_and_search_transaction_rolls_back(repo):
    ident = repo.begin(session_id=2, reply_message_id=11, bot_name="test", fingerprint="fp", input_ids=[10])
    call = repo.create_call(ai_invocation_id=ident, round_index=1, call_index=0, tool_call_id="x",
                            tool_name="web_search", arguments_raw="{}")
    repo.start_call(call, {"query": "q"})
    with pytest.raises(IntegrityError):
        repo.finish_call(call, {"status": "succeeded", "result_content": "result"},
                         {"provider": None, "query": "q", "parameters": {}, "status": "succeeded"})
    assert repo.get_call(call)["status"] == "running"
    assert repo.get_search(call) is None


async def test_complete_storage_cascade(repo):
    provider, _, _ = make_provider([tool_events(), answer_events()], repo)
    await collect(provider)
    with repo.engine.begin() as conn:
        assert conn.execute(select(searches)).first() is not None
        conn.execute(delete(session_message).where(session_message.c.id == 11))
        for table in (searches, calls, protocol, invocations):
            assert conn.execute(select(table)).first() is None
    await provider.close()


async def test_search_in_bot_service_keeps_tool_data_out_of_chat(tmp_path):
    from tests.ai.fake_llm import FakeLLM
    from tests.ai.helpers import make_services
    with FakeLLM() as server:
        svc = make_services(tmp_path, server.base_url, {"Fake Bot": "fake"})
        provider, _, _ = make_provider([tool_events(), answer_events()], svc.ctx.ai_contexts)
        svc.bots._provider_factory = lambda bot, ai: provider
        chat = svc.bots.open_private("Fake Bot")
        output = "".join([part async for part in svc.bots.chat(chat.id, "search please")])
        stored = svc.chat.list_messages(chat.id)[-1]
        assert stored.content == output and "Answer" in output
        assert "think more" not in output and "arguments" not in output
        with svc.ctx.ai_contexts.engine.connect() as conn:
            assert conn.execute(select(searches)).first() is not None
        await svc.bots.close()
        await svc.journal.close()


def _user_dsml(query: str) -> str:
    """Doubled fullwidth bars and a space before the tag, as leaked by V4 Flash."""
    bar = "\uFF5C" * 2
    return (
        f"<{bar}DSML{bar} calls> <{bar}DSML{bar} invoke name=\"web_search\"> "
        f"<{bar}DSML{bar} parameter name=\"query\" string=\"true\">{query}</{bar}DSML{bar} parameter> "
        f"</{bar}DSML{bar} invoke> </{bar}DSML{bar} calls>"
    )


async def test_deepseek_dsml_text_runs_web_search_on_the_first_turn():
    query = "下周 财经日历 非农 12月4日 2026 美联储 静默期"
    sample = _user_dsml(query)
    provider, requests, fake = make_provider([
        [chat_event({"reasoning_content": "need calendar", "content": "先查一下。\n" + sample[:24]}),
         chat_event({"content": sample[24:]}, "stop")],
        answer_events(),
    ])
    try:
        output = await collect(provider)
        assert "先查一下。" in output and "Answer" in output
        assert "DSML" not in output and "\uFF5C" not in output
        assert fake.requests[0].query == query
        assert requests[0]["tools"][0]["function"]["name"] == "web_search"
        assistant = requests[1]["messages"][-2]
        assert assistant["reasoning_content"] == "need calendar"
        assert "DSML" not in json.dumps(assistant, ensure_ascii=False)
        call = assistant["tool_calls"][0]
        assert call["id"].startswith("dsml_")
        assert call["function"]["name"] == "web_search"
        assert json.loads(call["function"]["arguments"]) == {"query": query}
        assert requests[1]["messages"][-1]["tool_call_id"] == call["id"]
    finally:
        await provider.close()


async def test_other_profiles_do_not_execute_dsml_text():
    provider, _, fake = make_provider([[chat_event({"content": _user_dsml("gold")}, "stop")]])
    provider.bot.compatibility = "generic"
    try:
        output = await collect(provider)
        assert "DSML" in output and not fake.requests
    finally:
        await provider.close()


async def test_truncated_dsml_is_not_stored_as_the_answer():
    bar = "\uFF5C"
    broken = f"<{bar}DSML{bar} calls><{bar}DSML{bar} invoke name=\"web_search\">"
    provider, _, fake = make_provider([[chat_event({"content": broken}, "stop")]])
    try:
        with pytest.raises(AIIncomplete):
            await collect(provider)
        assert not fake.requests
    finally:
        await provider.close()


async def test_dsml_after_search_budget_stays_hidden_and_answer_continues():
    query = "Broadcom AVGO stock November 24 2026 premarket falls semiconductor retreat"
    sample = "\n\n" + _user_dsml(query).replace("> <", ">\n<")
    provider, requests, fake = make_provider(
        [tool_events(), [chat_event({"content": sample}, "stop")], answer_events()],
        max_tool_rounds=1, max_search_calls=1)
    try:
        output = await collect(provider)
        assert "Answer" in output
        assert "DSML" not in output and "\uFF5C" not in output and query not in output
        assert len(fake.requests) == 1
        assert "tools" not in requests[1] and "tools" not in requests[2]
        assert requests[2]["messages"][-1]["role"] == "user"
        assert "DSML" not in json.dumps(requests[2]["messages"], ensure_ascii=False)
        assert len(requests) == 3
    finally:
        await provider.close()


async def test_stalled_dsml_stream_still_runs_search(monkeypatch):
    monkeypatch.setattr("termi_smart_chat.ai.transport.DSML_IDLE_SECONDS", 0.05)
    query = "gold price"
    sample = _user_dsml(query)
    requests = []
    answer = answer_events()

    class Pause(httpx.AsyncByteStream):
        async def __aiter__(self):
            event = chat_event({"reasoning_content": "search", "content": sample})
            yield f"data: {json.dumps(event)}\n\n".encode()
            await asyncio.sleep(30)
            yield b"data: [DONE]\n\n"

        async def aclose(self):
            return None

    def handler(request):
        requests.append(json.loads(request.content))
        if len(requests) == 1:
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=Pause())
        data = "".join(f"data: {json.dumps(event)}\n\n" for event in answer) + "data: [DONE]\n\n"
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=data)

    client = AsyncOpenAI(api_key="sk-fake", http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    bot = BotConfig(name="test", type="openai_chat", model="deepseek-v4-flash",
                    base_url="https://example.test/v1", api_key="sk-fake", compatibility="deepseek", web_search=True)
    fake = FakeSearch()
    provider = ToolCallingProvider(
        bot, AIConfig(timeout_seconds=5), ChatTransport(client, bot),
        WebSearchConfig(enabled=True, tavily={"api_key": "tvly-fake"}), WebSearchTool(fake))
    try:
        output = await collect(provider)
        assert "Answer" in output and "DSML" not in output
        assert fake.requests[0].query == query
        assert requests[1]["messages"][-2]["tool_calls"][0]["function"]["name"] == "web_search"
    finally:
        await provider.close()


@pytest.mark.parametrize("limits,reason", [({"max_search_calls": 1}, "max_search_calls"),
                                         ({"max_tool_rounds": 1}, "max_tool_rounds")])
async def test_budget_reason_and_proactive_answer_prompt(repo, limits, reason):
    provider, requests, fake = make_provider([tool_events(), tool_events(), answer_events()], repo, **limits)
    try:
        assert "Answer" in await collect(provider)
        assert len(fake.requests) == 1
        assert "No further web_search" in requests[1]["messages"][-1]["content"]
        with repo.engine.connect() as conn:
            content = conn.execute(select(calls.c.result_content).where(calls.c.error_code == "budget_exceeded")).scalar_one()
        assert json.loads(content)["error"]["reason"] == reason
    finally:
        await provider.close()


async def test_search_logs_have_bounded_redacted_input_and_output():
    from loguru import logger
    lines = []
    sink = logger.add(lambda msg: lines.append(str(msg)), format="{message}")
    provider, _, _ = make_provider([tool_events(), answer_events()])
    try:
        await collect(provider)
        assert any("AI round input:" in line and "question" in line for line in lines)
        assert any("AI round output:" in line and "Answer" in line for line in lines)
        assert any("AI tool finished:" in line and "test" in line and "Evidence" in line for line in lines)
        preview = provider._preview("sk-fake tvly-fake\n" + "x" * 3000)
        assert "sk-fake" not in preview and "tvly-fake" not in preview and "\n" not in preview
        assert len(preview) < 1250
    finally:
        logger.remove(sink)
        await provider.close()


async def test_delete_session_cascades_ai_history(repo):
    from termi_smart_chat.repository.sqlite_repository import SqliteSessionRepository
    provider, _, _ = make_provider([tool_events(), answer_events()], repo)
    try:
        await collect(provider)
        SqliteSessionRepository(repo.engine).delete(2)
        with repo.engine.connect() as conn:
            for table in (session, session_message, invocations, protocol, calls, searches):
                assert conn.execute(select(table)).first() is None
    finally:
        await provider.close()
