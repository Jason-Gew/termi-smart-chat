from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, Field

from termi_smart_chat.config.llm_config import BotConfig
from termi_smart_chat.model.message import Message
from termi_smart_chat.model.sessions import Session


@dataclass(frozen=True)
class CompactionResult:
    compacted: bool
    strategy: str = "summary"
    covered_count: int = 0
    tokens_before: int = 0
    tokens_after: int = 0
    covered_until_message_id: int = 0
    summary_text: str = ""
    fallback_used: bool = False
    reason: str | None = None


@dataclass(frozen=True)
class ContextStats:
    estimated_tokens: int
    threshold_tokens: int
    context_window: int
    strategy: str
    compaction_enabled: bool
    summary_count: int = 0
    covered_messages: int = 0
    last_tokens_before: int = 0
    last_tokens_after: int = 0

    @property
    def usage_percent(self) -> int:
        if self.threshold_tokens <= 0:
            return 0
        return min(999, int(round((self.estimated_tokens / self.threshold_tokens) * 100)))


class AIError(Exception):
    """服务商返回的 HTTP 错误；message 已脱敏，不含 API Key。"""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class AIIncomplete(Exception):
    """流中途结束、超时、连接错误或被取消；已生成的部分保留。"""


class ChatTurn(BaseModel):
    role: Literal["system", "user", "assistant"]
    content: str
    message_id: int | None = Field(default=None, exclude=True)


class AIChatRequest(BaseModel):
    turns: list[ChatTurn]
    session_id: int
    reply_message_id: int
    deadline: float | None = None
    progress: Callable[[str], None] | None = Field(default=None, exclude=True)
    compacted_prefix: list[dict] | None = Field(default=None, exclude=True)
    fold_tool_result_chars: int = Field(default=1200, exclude=True)
    keep_recent_protocol_turns: int = Field(default=4, exclude=True)
    on_usage: Callable[[list[dict], int], None] | None = Field(default=None, exclude=True)


class AIProvider(ABC):

    @property
    def protocol_fingerprint(self) -> str:
        return ""

    async def stream_request(self, request: AIChatRequest) -> AsyncIterator[str]:
        async for text in self.stream_chat(request.turns):
            yield text

    async def complete_text(
        self,
        messages: list[dict],
        *,
        max_output_tokens: int | None = None,
    ) -> str:
        turns = [ChatTurn(role=m["role"], content=str(m.get("content") or "")) for m in messages]
        return "".join([chunk async for chunk in self.stream_chat(turns)]).strip()

    async def compact_native(
        self,
        input_items: list[dict],
        *,
        instructions: str | None = None,
    ) -> list[dict]:
        from termi_smart_chat.ai.transport import NativeCompactionUnsupported
        raise NativeCompactionUnsupported("provider does not support native compaction")

    @abstractmethod
    def stream_chat(self, turns: list[ChatTurn]) -> AsyncIterator[str]:
        """按顺序产出文本增量；正常结束时直接返回，其他情况抛出 AIError 或 AIIncomplete。"""

    @abstractmethod
    async def close(self) -> None:
        ...


class BotService(ABC):

    @abstractmethod
    def local_bots(self) -> list[BotConfig]:
        ...

    @abstractmethod
    def get_bot(self, bot_name: str) -> BotConfig | None:
        ...

    @abstractmethod
    def open_private(self, bot_name: str) -> Session:
        ...

    @abstractmethod
    def new_private(self, bot_name: str) -> Session: ...

    @abstractmethod
    def private_sessions(self, bot_name: str) -> list[Session]: ...

    @abstractmethod
    def rename_private(self, session_id: int, name: str) -> None: ...

    @abstractmethod
    async def delete_private(self, session_id: int) -> None: ...

    @abstractmethod
    def reasoning_effort(self, session_id: int) -> str | None: ...

    @abstractmethod
    def set_reasoning_effort(self, session_id: int, effort: str | None) -> None: ...

    @abstractmethod
    def context_messages(self, session_id: int) -> int: ...

    @abstractmethod
    def set_context_messages(self, session_id: int, count: int | None) -> None: ...

    @abstractmethod
    async def compact(self, session_id: int, instruction: str | None = None) -> CompactionResult: ...

    @abstractmethod
    def context_stats(self, session_id: int) -> ContextStats | None: ...

    @abstractmethod
    def chat(self, session_id: int, content: str, reply_to: str | None = None) -> AsyncIterator[str]:
        """保存用户消息并流式生成回复，按顺序产出文本增量；界面通过 EventSink 的 MessageChanged 刷新。"""

    @abstractmethod
    def is_generating(self, session_id: int) -> bool:
        ...

    @abstractmethod
    async def cancel(self, session_id: int) -> None:
        ...

    @abstractmethod
    async def request_join(self, group_session_id: int, bot_name: str, *, preferred_alias: str | None = None) -> None:
        """把本机配置的 Bot 拉进群；群主本人发起时由界面随后设置权限。"""

    @abstractmethod
    async def on_group_message(self, session: Session, message: Message) -> None:
        """ChatService 的消息监听器；需要回答时在后台任务中生成，立即返回。"""

    @abstractmethod
    async def close(self) -> None:
        ...
