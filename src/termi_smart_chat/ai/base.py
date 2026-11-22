from abc import ABC, abstractmethod
from collections.abc import AsyncIterator
from typing import Literal

from pydantic import BaseModel

from termi_smart_chat.config.llm_config import BotConfig
from termi_smart_chat.model.message import Message
from termi_smart_chat.model.sessions import Session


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


class AIProvider(ABC):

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
    def chat(self, session_id: int, content: str) -> AsyncIterator[str]:
        """保存用户消息并流式生成回复，按顺序产出文本增量；界面通过 EventSink 的 MessageChanged 刷新。"""

    @abstractmethod
    def is_generating(self, session_id: int) -> bool:
        ...

    @abstractmethod
    async def cancel(self, session_id: int) -> None:
        ...

    @abstractmethod
    async def request_join(self, group_session_id: int, bot_name: str) -> None:
        """把本机配置的 Bot 拉进群；群主本人发起时由界面随后设置权限。"""

    @abstractmethod
    async def on_group_message(self, session: Session, message: Message) -> None:
        """ChatService 的消息监听器；需要回答时在后台任务中生成，立即返回。"""

    @abstractmethod
    async def close(self) -> None:
        ...
