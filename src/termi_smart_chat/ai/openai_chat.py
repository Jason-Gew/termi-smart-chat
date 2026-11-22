from collections.abc import AsyncIterator

import openai
from loguru import logger
from openai import AsyncOpenAI

from termi_smart_chat.ai.base import AIError, AIIncomplete, AIProvider, ChatTurn
from termi_smart_chat.config.llm_config import AIConfig, BotConfig, BotType
from termi_smart_chat.util.logging import sanitize

CONNECT_TIMEOUT = 10


class OpenAIChatProvider(AIProvider):
    """OpenAI 兼容的 Chat Completions；stream=True 的 SSE 由 SDK 解析。"""

    def __init__(self, bot: BotConfig, ai: AIConfig) -> None:
        self._name = bot.name
        self._model = bot.model
        self._api_key = bot.api_key.get_secret_value()
        self._client = AsyncOpenAI(
            api_key=self._api_key,
            base_url=bot.base_url,
            max_retries=0,
            timeout=openai.Timeout(ai.timeout_seconds, connect=CONNECT_TIMEOUT),
        )

    async def stream_chat(self, turns: list[ChatTurn]) -> AsyncIterator[str]:
        finished = False
        try:
            stream = await self._client.chat.completions.create(
                model=self._model,
                messages=[t.model_dump() for t in turns],  # type: ignore[misc]
                stream=True,
            )
            async with stream:
                async for chunk in stream:
                    if not chunk.choices:
                        continue
                    choice = chunk.choices[0]
                    if choice.delta.content:
                        yield choice.delta.content
                    finished = finished or choice.finish_reason is not None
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


def create_provider(bot: BotConfig, ai: AIConfig) -> AIProvider:
    match bot.type:
        case BotType.OPENAI_CHAT:
            return OpenAIChatProvider(bot, ai)
    raise ValueError(f"unsupported bot type: {bot.type}")
