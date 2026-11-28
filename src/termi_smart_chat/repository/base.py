from abc import ABC, abstractmethod

from termi_smart_chat.model.file_transfer import FileTransfer
from termi_smart_chat.model.message import Message
from termi_smart_chat.model.sessions import Session, SessionActivity, SessionMember, SessionType
from termi_smart_chat.model.user_meta import User, UserType


class UserRepository(ABC):

    @abstractmethod
    def get_local(self) -> User | None:
        ...

    @abstractmethod
    def get(self, user_id: int) -> User | None:
        ...

    @abstractmethod
    def get_by_uuid(self, uuid: str) -> User | None:
        ...

    @abstractmethod
    def list_by_type(self, user_type: UserType) -> list[User]:
        ...

    @abstractmethod
    def save(self, user: User) -> User:
        ...


class SessionRepository(ABC):

    @abstractmethod
    def group_bot_context_start(self, session_id: int, bot_id: int) -> int:
        ...

    @abstractmethod
    def reset_group_bot_context(self, session_id: int, bot_id: int, after_message_id: int) -> None:
        ...

    @abstractmethod
    def get(self, session_id: int) -> Session | None:
        ...

    @abstractmethod
    def get_by_uuid(self, uuid: str) -> Session | None:
        ...

    @abstractmethod
    def list_by_type(self, session_type: SessionType) -> list[Session]:
        ...

    @abstractmethod
    def save(self, session: Session) -> Session:
        ...

    @abstractmethod
    def delete(self, session_id: int) -> None:
        """Delete session and dependent history atomically."""
        ...

    @abstractmethod
    def list_members(self, session_id: int) -> list[SessionMember]:
        ...

    @abstractmethod
    def replace_members(self, session_id: int, members: list[SessionMember]) -> None:
        ...


class MessageRepository(ABC):

    @abstractmethod
    def add(self, message: Message) -> bool:
        """uuid 重复时返回 False，表示幂等跳过。"""
        ...

    @abstractmethod
    def get(self, message_id: int) -> Message | None:
        ...

    @abstractmethod
    def get_by_uuid(self, uuid: str) -> Message | None:
        ...

    @abstractmethod
    def update(self, message: Message) -> None:
        ...

    @abstractmethod
    def delete(self, message_id: int) -> bool:
        """按 ID 删除单条本地消息；存在并删除返回 True。"""
        ...

    @abstractmethod
    def list_recent(self, session_id: int, limit: int, before_id: int | None = None) -> list[Message]:
        """按 id 升序返回 before_id 之前最近的 limit 条。"""
        ...

    @abstractmethod
    def list_until(self, session_id: int, target_message_id: int, min_limit: int = 50) -> list[Message]:
        """按 id 升序返回从目标消息附近（含目标）直至最新消息的窗口。"""
        ...

    @abstractmethod
    def first_text(self, session_id: int) -> Message | None:
        """会话里最早的一条非空文本，用作历史对话标题。"""
        ...

    @abstractmethod
    def delete_by_session(self, session_id: int) -> None:
        """删除该会话的全部消息。关联的文件记录随外键一并删除。"""
        ...

    @abstractmethod
    def count_unread(self, session_id: int, after_id: int | None, local_user_id: int) -> int:
        ...

    @abstractmethod
    def session_activity(self, local_user_id: int, local_user_uuid: str) -> dict[int, SessionActivity]:
        """批量汇总每个会话的未读数、未读 @我 数及最新非系统消息时间。"""
        ...

    @abstractmethod
    def mark_interrupted(self) -> int:
        """启动时调用：文本 sending 改为 failed，streaming 改为 incomplete。文件消息保留。"""
        ...


class FileTransferRepository(ABC):

    @abstractmethod
    def get_by_uuid(self, uuid: str) -> FileTransfer | None:
        ...

    @abstractmethod
    def get_by_message(self, message_id: int) -> FileTransfer | None:
        ...

    @abstractmethod
    def list_by_session(self, session_id: int) -> list[FileTransfer]:
        ...

    @abstractmethod
    def list_resumable(self) -> list[FileTransfer]:
        """点对点尚未结束的发送、接收和停滞传输。"""
        ...

    @abstractmethod
    def save(self, transfer: FileTransfer) -> FileTransfer:
        ...

    @abstractmethod
    def fail_unfinished(self) -> int:
        """启动时调用。只失败群文件，点对点传输留给续传。"""
        ...
