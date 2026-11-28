"""Opt-in paid API smoke check. Run explicitly; never collected by pytest.

Reads existing config without modifying it; uses only a temporary database.
Outputs model IDs and result states, never credentials or provider error bodies.
"""
import asyncio
from pathlib import Path
import tempfile

import yaml
from sqlalchemy import insert, select

from termi_smart_chat.ai.base import AIChatRequest, ChatTurn
from termi_smart_chat.ai.openai_chat import create_provider
from termi_smart_chat.config.ai_tool_config import WebSearchConfig
from termi_smart_chat.config.llm_config import AIConfig, BotConfig
from termi_smart_chat.repository.ai_repository import SqliteAIRepository, calls
from termi_smart_chat.repository.sqlite_repository import create_sqlite_engine
from termi_smart_chat.repository.tables import app_user, session, session_message
from termi_smart_chat.util.id_generator import Snowflake
from termi_smart_chat.util.time import utc_now


async def main():
    data = yaml.safe_load(Path("config/config.yaml").read_text(encoding="utf-8"))
    raw_search = data.get("web_search")
    if raw_search is None:
        legacy = dict(data.get("tavily", {}))
        legacy.pop("enable", None)
        raw_search = {"tavily": legacy}
    cfg = WebSearchConfig.model_validate({**raw_search, "enabled": True, "max_tool_rounds": 2,
                                         "max_search_calls": 2})
    profiles = {"gpt-6.1-sol": "openai", "deepseek-flash": "deepseek", "deepseek-v4-flash": "deepseek",
                "deepseek-v4-pro": "deepseek", "glm-5.3": "glm", "qwen4-max": "qwen"}
    for raw in data.get("ai", {}).get("bots", []):
        if raw.get("model") not in profiles:
            continue
        bot = BotConfig.model_validate({**raw, "compatibility": profiles[raw["model"]], "web_search": True,
            "type": "openai_responses" if raw["model"] == "gpt-6.1-sol" else "openai_chat"})
        with tempfile.TemporaryDirectory() as directory:
            engine = create_sqlite_engine(Path(directory) / "smoke.db")
            repo = SqliteAIRepository(engine, Snowflake(0))
            with engine.begin() as conn:
                conn.execute(insert(app_user).values(id=1, uuid="u", type="local", name="smoke"))
                conn.execute(insert(session).values(id=2, uuid="s", type="ai", status="active", owner_user_id=1))
                for ident in range(10, 16):
                    conn.execute(insert(session_message).values(id=ident, uuid=str(ident), session_id=2,
                        sender_user_id=1, type="text", content="smoke", status="received", sent_at=utc_now()))
            provider = None
            try:
                def fresh():
                    return create_provider(bot, AIConfig(timeout_seconds=120), search_config=cfg,
                                           contexts=SqliteAIRepository(engine, repo.ids), calls=repo)

                provider = fresh()
                turns = [ChatTurn(role="user", content="Reply with exactly OK. No search needed.", message_id=10)]
                answer = "".join([s async for s in provider.stream_request(
                    AIChatRequest(turns=turns, session_id=2, reply_message_id=11))])
                if not answer.strip():
                    raise RuntimeError("empty normal answer")
                print(bot.model, "normal=passed", flush=True)
                turns += [ChatTurn(role="assistant", content=answer, message_id=11),
                          ChatTurn(role="user", message_id=12, content=(
                              "Use web_search now to find the official Tavily Python SDK documentation. "
                              "Name its asynchronous client class and cite the official URL. Answer under 80 words."))]
                answer = "".join([s async for s in provider.stream_request(
                    AIChatRequest(turns=turns, session_id=2, reply_message_id=13))])
                with engine.connect() as conn:
                    statuses = list(conn.execute(select(calls.c.status)).scalars())
                if "succeeded" not in statuses or "http" not in answer:
                    raise RuntimeError("no successful cited search")
                print(bot.model, "search=passed", flush=True)
                await provider.close()
                provider = fresh()
                turns += [ChatTurn(role="assistant", content=answer, message_id=13),
                          ChatTurn(role="user", message_id=14, content=(
                              "Using the sources you just found, repeat the async client class and its URL. "
                              "No further search needed; under 50 words."))]
                answer = "".join([s async for s in provider.stream_request(
                    AIChatRequest(turns=turns, session_id=2, reply_message_id=15))])
                if "AsyncTavilyClient" not in answer or "http" not in answer:
                    raise RuntimeError("replay answer missing expected evidence")
                print(bot.model, "restart_replay=passed", flush=True)
            except Exception as exc:
                print(bot.model, "FAILED", type(exc).__name__, flush=True)
                raise SystemExit(1) from None
            finally:
                if provider is not None:
                    await provider.close()
                engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
