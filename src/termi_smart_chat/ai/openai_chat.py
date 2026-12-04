from collections.abc import AsyncIterator
from urllib.parse import urlparse

import openai
from loguru import logger
from openai import AsyncOpenAI, AsyncStream
from openai.types.chat import (
    ChatCompletionAssistantMessageParam, ChatCompletionChunk, ChatCompletionMessageParam,
    ChatCompletionSystemMessageParam, ChatCompletionUserMessageParam,
)

from termi_smart_chat.ai.base import AIError, AIIncomplete, AIProvider, ChatTurn
from termi_smart_chat.config.llm_config import AIConfig, BotConfig, BotType
from termi_smart_chat.util.logging import sanitize

CONNECT_TIMEOUT = 10
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def _build_openai_client(bot: BotConfig, ai: AIConfig) -> AsyncOpenAI:
    timeout = openai.Timeout(ai.timeout_seconds, connect=CONNECT_TIMEOUT)
    host = (urlparse(bot.base_url).hostname or "").lower()
    http_client = openai.DefaultAsyncHttpxClient(trust_env=False, timeout=timeout) if host in _LOOPBACK_HOSTS else None
    return AsyncOpenAI(
        api_key=bot.api_key.get_secret_value(),
        base_url=bot.base_url,
        max_retries=0,
        timeout=timeout,
        http_client=http_client,
    )


def _chat_message(turn: ChatTurn) -> ChatCompletionMessageParam:
    if turn.role == "system":
        return ChatCompletionSystemMessageParam(role="system", content=turn.content)
    if turn.role == "user":
        return ChatCompletionUserMessageParam(role="user", content=turn.content)
    return ChatCompletionAssistantMessageParam(role="assistant", content=turn.content)


class OpenAIChatProvider(AIProvider):
    """OpenAI 兼容的 Chat Completions；stream=True 的 SSE 由 SDK 解析。"""

    def __init__(self, bot: BotConfig, ai: AIConfig) -> None:
        self._name = bot.name
        self._model = bot.model
        self._api_key = bot.api_key.get_secret_value()
        self._client = _build_openai_client(bot, ai)

    async def stream_chat(self, turns: list[ChatTurn]) -> AsyncIterator[str]:
        finished = False
        try:
            stream: AsyncStream[ChatCompletionChunk] = await self._client.chat.completions.create(
                model=self._model,
                messages=[_chat_message(turn) for turn in turns],
                stream=True,
            )
            async with stream:
                async for chunk in stream:
                    if not chunk.choices:
                        continue
                    choice = chunk.choices[0]
                    if choice.delta.content:
                        yield choice.delta.content
                    finished = finished or choice.finish_reason == "stop"
        except openai.APIStatusError as e:
            raise AIError(self._redact(_status_message(e)), e.status_code) from None
        except (openai.APITimeoutError, openai.APIConnectionError) as e:
            logger.warning("bot {} stream interrupted: {}", self._name, self._redact(str(e)))
            raise AIIncomplete() from None
        except openai.APIError as e:
            logger.warning("bot {} stream error: {}", self._name, self._redact(str(e)))
            raise AIIncomplete() from None
        if not finished:
            raise AIIncomplete()

    async def close(self) -> None:
        await self._client.close()

    def _redact(self, text: str) -> str:
        if self._api_key:
            text = text.replace(self._api_key, "***")
        return sanitize(text)


def _status_message(e: openai.APIStatusError) -> str:
    body = e.body
    if isinstance(body, dict):
        error = body.get("error", body)
        if isinstance(error, dict) and error.get("message"):
            return str(error["message"])
    return e.message or f"HTTP {e.status_code}"


def create_provider(bot: BotConfig, ai: AIConfig, *, search_config=None, contexts=None, calls=None,
                    search_client=None) -> AIProvider:
    from termi_smart_chat.ai.tool_provider import ToolCallingProvider
    from termi_smart_chat.ai.tools import WebSearchTool
    from termi_smart_chat.ai.transport import ChatTransport, ResponsesTransport
    from termi_smart_chat.config.ai_tool_config import WebSearchConfig
    from termi_smart_chat.service.web_search import TavilyWebSearchClient

    search_config = search_config or WebSearchConfig()
    client = _build_openai_client(bot, ai)
    transport_type = ResponsesTransport if bot.type == BotType.OPENAI_RESPONSES else ChatTransport
    tool = None
    if search_config.enabled and bot.web_search:
        tool = WebSearchTool(search_client or TavilyWebSearchClient(search_config.tavily),
                             max_results=search_config.tavily.max_results)
    return ToolCallingProvider(bot, ai, transport_type(client, bot), search_config, tool, contexts, calls)
