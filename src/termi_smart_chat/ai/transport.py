"""OpenAI SDK transports; one complete event carries replayable protocol output."""
import asyncio
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from uuid import uuid4

from loguru import logger
from openai import AsyncOpenAI

from termi_smart_chat.ai.base import AIIncomplete
from termi_smart_chat.ai.dsml import DsmlStream
from termi_smart_chat.ai.reasoning import reasoning_parameters
from termi_smart_chat.ai.tools import ToolDefinition
from termi_smart_chat.config.llm_config import BotConfig

# After a complete DSML tool call, don't wait out the whole request if the server stops sending.
DSML_IDLE_SECONDS = 3.0
_STREAM_END = object()
_STREAM_IDLE = object()


@dataclass
class FunctionCall:
    call_id: str
    name: str
    arguments: str
    item_id: str | None = None


@dataclass
class LLMEvent:
    text: str = ""
    phase: str = ""
    items: list[dict] = field(default_factory=list)
    calls: list[FunctionCall] = field(default_factory=list)
    complete: bool = False


async def _next_chunk(iterator: AsyncIterator):
    try:
        return await iterator.__anext__()
    except StopAsyncIteration:
        return _STREAM_END


async def read_stream_item(iterator: AsyncIterator, idle: float | None):
    """Next stream chunk, ``_STREAM_END`` when exhausted, or ``_STREAM_IDLE`` after ``idle`` seconds."""
    if idle is None:
        return await _next_chunk(iterator)
    incoming = asyncio.ensure_future(_next_chunk(iterator))
    pause = asyncio.ensure_future(asyncio.sleep(idle))
    try:
        done, _pending = await asyncio.wait({incoming, pause}, return_when=asyncio.FIRST_COMPLETED)
        if incoming in done:
            return incoming.result()
        return _STREAM_IDLE
    finally:
        pending = [task for task in (incoming, pause) if not task.done()]
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)


class LLMTransport(ABC):
    @abstractmethod
    def stream_round(self, messages: list[dict], tools: list[ToolDefinition]) -> AsyncIterator[LLMEvent]: ...

    @abstractmethod
    def tool_result(self, call: FunctionCall, content: str) -> dict: ...

    @abstractmethod
    async def close(self) -> None: ...


class ChatTransport(LLMTransport):
    def __init__(self, client: AsyncOpenAI, bot: BotConfig):
        self.client, self.bot = client, bot

    async def stream_round(self, messages: list[dict], tools: list[ToolDefinition]) -> AsyncIterator[LLMEvent]:
        kwargs = reasoning_parameters(self.bot)
        if tools:
            kwargs.update(tools=[{"type": "function", "function": t.model_dump()} for t in tools], tool_choice="auto")
        stream = await self.client.chat.completions.create(
            model=self.bot.model, messages=messages, stream=True, **kwargs)
        content, reasoning, refusal, finish = "", "", "", None
        functions: dict[int, dict] = {}
        extras = {}
        phase = ""
        # DeepSeek can write a tool call as DSML text instead of tool_calls, including after tools
        # were removed because the search budget was used up.
        dsml = DsmlStream() if self.bot.compatibility == "deepseek" else None
        async with stream:
            iterator = stream.__aiter__()
            while True:
                idle = DSML_IDLE_SECONDS if (
                    dsml is not None and dsml.calls and not dsml.pending and not functions) else None
                item = await read_stream_item(iterator, idle)
                if item is _STREAM_END or item is _STREAM_IDLE:
                    break
                chunk = item
                if not chunk.choices:
                    continue
                choice = chunk.choices[0]
                delta = choice.delta
                raw = delta.model_dump(exclude_none=True)
                visible = dsml.push(delta.content) if dsml is not None and delta.content else (delta.content or "")
                show = bool(visible or delta.refusal)
                next_phase = "answering" if show else "thinking"
                if (show or raw.get("reasoning_content")) and next_phase != phase:
                    phase = next_phase
                    yield LLMEvent(phase=phase)
                if visible:
                    content += visible
                    yield LLMEvent(text=visible)
                if delta.refusal:
                    refusal += delta.refusal
                    yield LLMEvent(text=delta.refusal)
                reasoning += raw.get("reasoning_content", "")
                # Only replay protocol extensions, never completion metadata.
                for key in ("reasoning_details", "reasoning_signature", "reasoning_content_encrypted"):
                    if key in raw:
                        value = raw[key]
                        if isinstance(value, str):
                            extras[key] = extras.get(key, "") + value
                        elif isinstance(value, list):
                            extras.setdefault(key, []).extend(value)
                        else:
                            extras[key] = value
                for part in delta.tool_calls or []:
                    entry = functions.setdefault(part.index, {"id": "", "type": "function",
                                                              "function": {"name": "", "arguments": ""}})
                    if part.id:
                        entry["id"] += part.id
                    if part.function:
                        entry["function"]["name"] += part.function.name or ""
                        entry["function"]["arguments"] += part.function.arguments or ""
                if choice.finish_reason:
                    finish = choice.finish_reason
        if dsml is not None:
            tail = dsml.flush()
            if tail:
                content += tail
                if phase != "answering":
                    phase = "answering"
                    yield LLMEvent(phase=phase)
                yield LLMEvent(text=tail)
        recovered = list(dsml.calls) if dsml is not None and not functions else []
        if functions and finish != "tool_calls":
            raise AIIncomplete()
        if not functions and not recovered and finish not in ("stop", "tool_calls"):
            raise AIIncomplete()
        if (dsml is not None and dsml.removed_markup and not recovered and not functions
                and not content.strip() and not refusal):
            raise AIIncomplete()
        assistant = {"role": "assistant", "content": content if content.strip() else None, **extras}
        if refusal:
            assistant["refusal"] = refusal
        if reasoning or self.bot.compatibility in ("deepseek", "qwen"):
            assistant["reasoning_content"] = reasoning
        calls = []
        if functions:
            assistant["tool_calls"] = [functions[k] for k in sorted(functions)]
            for entry in assistant["tool_calls"]:
                if not entry["id"] or not entry["function"]["name"]:
                    raise AIIncomplete()
                calls.append(FunctionCall(entry["id"], entry["function"]["name"], entry["function"]["arguments"]))
        elif recovered:
            logger.info("recovered DSML tool calls: count={}", len(recovered))
            entries = []
            for name, arguments in recovered:
                if not name:
                    raise AIIncomplete()
                call_id = f"dsml_{uuid4().hex}"
                entries.append({"id": call_id, "type": "function",
                                "function": {"name": name, "arguments": arguments}})
                calls.append(FunctionCall(call_id, name, arguments))
            assistant["tool_calls"] = entries
        elif finish == "tool_calls":
            raise AIIncomplete()
        yield LLMEvent(items=[assistant], calls=calls, complete=True)

    def tool_result(self, call: FunctionCall, content: str) -> dict:
        return {"role": "tool", "tool_call_id": call.call_id, "content": content}

    async def close(self) -> None:
        await self.client.close()


class ResponsesTransport(LLMTransport):
    def __init__(self, client: AsyncOpenAI, bot: BotConfig):
        self.client, self.bot = client, bot

    async def stream_round(self, messages: list[dict], tools: list[ToolDefinition]) -> AsyncIterator[LLMEvent]:
        kwargs = reasoning_parameters(self.bot, responses=True)
        if tools:
            kwargs["tools"] = [{"type": "function", **t.model_dump(), "strict": False} for t in tools]
        stream = await self.client.responses.create(
            model=self.bot.model, input=messages, stream=True, store=False,
            include=["reasoning.encrypted_content"], **kwargs)
        completed = None
        async with stream:
            async for event in stream:
                if event.type in ("response.output_text.delta", "response.refusal.delta"):
                    yield LLMEvent(text=event.delta)
                elif event.type == "response.completed":
                    completed = event.response
                elif event.type in ("response.failed", "response.incomplete", "error"):
                    raise AIIncomplete()
        if completed is None or completed.status != "completed":
            raise AIIncomplete()
        items = [item.model_dump(exclude_none=True) for item in completed.output]
        calls = [FunctionCall(item["call_id"], item["name"], item["arguments"], item.get("id"))
                 for item in items if item["type"] == "function_call"]
        yield LLMEvent(items=items, calls=calls, complete=True)

    def tool_result(self, call: FunctionCall, content: str) -> dict:
        return {"type": "function_call_output", "call_id": call.call_id, "output": content}

    async def close(self) -> None:
        await self.client.close()
