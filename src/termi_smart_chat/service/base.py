from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from datetime import datetime
from pathlib import Path

from pydantic import BaseModel, ConfigDict

from termi_smart_chat.model.broker import BrokerStatus
from termi_smart_chat.model.events import UiEvent
from termi_smart_chat.model.exception import BrokerRejected
from termi_smart_chat.model.journal import JournalEntry, JournalState, PendingRequest
from termi_smart_chat.model.message import Envelope, EnvelopeHeader, EnvelopeType, IncomingMessage, Message
from termi_smart_chat.model.sessions import BotPermission, NotifyMode, Session, SessionActivity, SessionMember
from termi_smart_chat.model.user_meta import IdentityKeys, Invite, Presence, User

# MQTT 5 PUBACK：Quota exceeded。连接保持，但这一条发布被拒绝。
QUOTA_EXCEEDED = 151


def ack_rejection(broker: str, rc: object) -> BrokerRejected | None:
    """把 PUBACK/PUBCOMP 的失败原因码转成可区分的异常。成功或空结果返回 None。"""
    if not getattr(rc, "is_failure", False):
        return None
    raw = getattr(rc, "value", None)
    code = raw if isinstance(raw, int) else None
    return BrokerRejected(broker, str(rc), code=code, retryable=code == QUOTA_EXCEEDED)


class EventSink(ABC):

    @abstractmethod
    def emit(self, event: UiEvent) -> None:
        ...


class KeyStore(ABC):

    @abstractmethod
    def exists(self, user_uuid: str) -> bool:
        ...

    @abstractmethod
    def create(self, user_uuid: str, password: str) -> IdentityKeys:
        ...

    @abstractmethod
    def unlock(self, user_uuid: str, password: str) -> IdentityKeys:
        ...

    @abstractmethod
    def change_password(self, old_password: str, new_password: str) -> None:
        ...

    @abstractmethod
    def get_group_key(self, group_uuid: str, version: int) -> bytes | None:
        ...

    @abstractmethod
    def put_group_key(self, group_uuid: str, version: int, key: bytes) -> None:
        ...

    @abstractmethod
    def get_psk(self, session_uuid: str) -> bytes | None:
        ...

    @abstractmethod
    def reveal_psk(self, session_uuid: str, password: str) -> bytes | None:
        """Verify the login password before returning the stored PSK, without reloading state."""
        ...

    @abstractmethod
    def set_psk(self, session_uuid: str, psk: bytes | None) -> None:
        ...

    @abstractmethod
    def psk_confirmed(self, session_uuid: str) -> bool:
        ...

    @abstractmethod
    def set_psk_confirmed(self, session_uuid: str, confirmed: bool) -> None:
        ...

    @abstractmethod
    def is_unlocked(self) -> bool:
        ...

    @abstractmethod
    def get_secret(self, key: str) -> str | None:
        ...

    @abstractmethod
    def set_secret(self, key: str, value: str | None) -> None:
        ...

    @abstractmethod
    def update_secrets(self, updates: Mapping[str, str | None]) -> None:
        ...

    @abstractmethod
    def list_secret_keys(self) -> tuple[str, ...]:
        ...

    @abstractmethod
    def reveal_secret(self, key: str, password: str) -> str | None:
        """Verify the login password before returning the stored secret, without reloading state."""
        ...


class CryptoService(ABC):
    """实现类在构造时持有本机已解锁的身份密钥，encrypt 用其中的 Ed25519 私钥签名。"""

    @abstractmethod
    def fingerprint(self, ed25519_public: bytes, x25519_public: bytes) -> str:
        ...

    @abstractmethod
    def direct_key(self, peer_x25519_public: bytes, session_uuid: str, psk: bytes | None) -> bytes:
        ...

    @abstractmethod
    def group_message_key(self, group_key: bytes, group_uuid: str, key_version: int, psk: bytes | None) -> bytes:
        ...

    @abstractmethod
    def encrypt(self, header: EnvelopeHeader, payload: BaseModel, key: bytes) -> Envelope:
        """AES-256-GCM 加密 payload，并写入 Ed25519 签名。"""

    @abstractmethod
    def decrypt[T: BaseModel](self, envelope: Envelope, key: bytes, sender_ed25519_public: bytes,
                              payload_type: type[T]) -> T:
        """先验签，再解密，最后用 payload_type 校验。失败抛 CryptoError。"""

    @abstractmethod
    def sign(self, data: bytes) -> bytes:
        ...

    @abstractmethod
    def verify(self, ed25519_public: bytes, data: bytes, signature: bytes) -> bool:
        ...


class AuthService(ABC):

    @abstractmethod
    def is_registered(self) -> bool:
        ...

    @abstractmethod
    def register(self, name: str, password: str, password_hint: str | None = None) -> User:
        ...

    @abstractmethod
    def login(self, password: str) -> User:
        ...

    @abstractmethod
    def identity(self) -> IdentityKeys:
        """登录或注册成功后返回已解锁的身份密钥。"""
        ...

    @abstractmethod
    def change_password(self, old_password: str, new_password: str) -> None:
        ...


class ReceiveJournal(ABC):
    """临时接收信息写入 journal.db；实现通过专用单线程执行提交。"""

    @abstractmethod
    async def append_received(self, incoming: IncomingMessage) -> str:
        """提交后返回 journal_id，不负责 MQTT ACK。"""
        ...

    @abstractmethod
    async def append_state(self, journal_id: str, state: JournalState) -> None:
        """更新状态并提交；JournalState 不包含解密密钥。"""
        ...

    @abstractmethod
    def recover(self) -> AsyncIterator[JournalEntry]:
        """校验载荷并迭代非终态记录。"""
        ...

    @abstractmethod
    async def cleanup(self) -> None:
        """仅删除满足保留条件的终态行。"""
        ...

    @abstractmethod
    async def close(self) -> None:
        ...


class BrokerManager(ABC):
    """MQTT Broker 与发送/订阅管理"""

    @abstractmethod
    async def start(self, user: User) -> None:
        ...

    @abstractmethod
    async def stop(self) -> None:
        ...

    @abstractmethod
    async def publish(self, broker: str, topic: str, payload: bytes, *, qos: int | None = None,
                      retain: bool = False) -> None:
        ...

    @abstractmethod
    async def subscribe(self, broker: str, topics: list[str]) -> None:
        """已连接时等待 SUBACK，所有 Topic 授权成功后才返回；未连接时登记，连接成功后自动订阅。"""
        ...

    @abstractmethod
    async def unsubscribe(self, broker: str, topics: list[str]) -> None:
        ...

    @abstractmethod
    def status(self) -> dict[str, BrokerStatus]:
        ...

    @abstractmethod
    def is_connected(self, broker: str | None) -> bool:
        ...

    @abstractmethod
    def max_packet_size(self, broker: str) -> int:
        ...

    @abstractmethod
    def incoming(self) -> AsyncIterator[IncomingMessage]:
        """提供尚未确认的入站事件，包含当前连接代次和 MQTT 投递句柄。"""
        ...

    @abstractmethod
    async def acknowledge(self, incoming: IncomingMessage) -> None:
        """仅确认当前连接上的有效投递；调用方必须先完成 WAL 刷盘或明确拒收。"""
        ...

    @abstractmethod
    def add_connect_listener(self, listener: Callable[[str], Awaitable[None]]) -> None:
        """每次某个 Broker 连接成功后，在事件循环中调用 listener(broker_name)。"""
        ...

    def presence_generation(self, broker: str) -> int:
        """返回指定 Broker 当前连接使用的跨重启单调 Presence 代次。"""
        return 0


class Messenger(ABC):
    """构造、加密并发布业务信封。"""

    @abstractmethod
    async def send_direct(self, peer: User, envelope_type: EnvelopeType, payload: BaseModel, *,
                          with_sender_keys: bool = False, envelope_uuid: str | None = None,
                          sent_at: datetime | None = None) -> Envelope:
        ...

    @abstractmethod
    async def clear_contact_control(self, peer: User) -> None:
        """清除本方发布在对方联系人控制 Topic 上的 retain 报文。"""
        ...

    @abstractmethod
    async def send_group(self, session: Session, envelope_type: EnvelopeType, payload: BaseModel, *,
                         envelope_uuid: str | None = None, sent_at: datetime | None = None) -> Envelope:
        ...


class InboundContext(BaseModel):
    """已验签解密的入站信封。"""
    model_config = ConfigDict(arbitrary_types_allowed=True)

    journal_id: str | None
    incoming: IncomingMessage
    envelope: Envelope
    payload: BaseModel
    sender: User | None
    session: Session | None
    first_received_at: datetime
    prior_state: JournalState | None = None


class EnvelopeHandler(ABC):
    """处理某几类入站信封，返回需要写入 WAL 的状态。"""

    @abstractmethod
    def handled_types(self) -> frozenset[EnvelopeType]:
        ...

    @abstractmethod
    async def handle(self, ctx: InboundContext) -> JournalState:
        ...


class ContactService(ABC):
    @abstractmethod
    def set_remark(self, user_id: int, remark: str | None) -> None:
        ...


    @abstractmethod
    def my_invite(self, broker: str) -> Invite:
        ...

    @abstractmethod
    def export_invite(self, broker: str) -> str:
        ...

    @abstractmethod
    def parse_invite(self, source: str | Path) -> Invite:
        ...

    @abstractmethod
    async def request_contact(self, invite: Invite) -> User:
        ...

    @abstractmethod
    async def accept_contact(self, request_uuid: str) -> User:
        ...

    @abstractmethod
    async def reject_contact(self, request_uuid: str) -> None:
        ...

    @abstractmethod
    def list_contacts(self) -> list[User]:
        ...

    @abstractmethod
    def mark_verified(self, user_id: int, verified: bool) -> None:
        ...

    @abstractmethod
    async def delete_contact(self, user_id: int) -> None:
        """在线发送 retain 删除通知并清理本机联系人及单聊记录。"""
        ...

    @abstractmethod
    async def readd_contact(self, user_id: int) -> User:
        """重新向已解除关系的历史联系人发起好友申请。"""
        ...

    @abstractmethod
    def delete_local_direct_session(self, session_id: int) -> None:
        """手动删除已处于只读状态的本地单聊会话及历史记录。"""
        ...


class PresenceService(ABC):

    @abstractmethod
    async def run(self) -> None:
        """定时发送心跳，每 30 秒重新计算状态。"""
        ...

    @abstractmethod
    async def publish_exit(self) -> None:
        """正常退出前调用。"""
        ...

    @abstractmethod
    async def watch(self, user: User) -> None:
        """订阅某个用户的 presence。"""
        ...

    @abstractmethod
    async def unwatch(self, user: User) -> None:
        """当用户不再是联系人且无共同活跃群聊时，退订其 presence。"""
        ...

    @abstractmethod
    def on_presence(self, incoming: IncomingMessage) -> None:
        ...

    @abstractmethod
    def get(self, user_id: int) -> Presence:
        ...

    @abstractmethod
    def save_all(self) -> None:
        """退出时把 last_seen_at 写入数据库。"""
        ...


MessageListener = Callable[[Session, Message], Awaitable[None]]


class ChatService(ABC):

    @abstractmethod
    async def run(self) -> None:
        """先恢复 WAL，再消费 BrokerManager.incoming()。"""
        ...

    @abstractmethod
    def add_handler(self, handler: EnvelopeHandler) -> None:
        ...

    @abstractmethod
    def add_listener(self, listener: MessageListener) -> None:
        """新文本消息入库后回调（Bot 托管使用）。"""
        ...

    @abstractmethod
    def get_or_create_direct(self, peer: User) -> Session:
        ...

    @abstractmethod
    def activate_direct(self, peer: User) -> Session:
        """创建或重新激活点对点单聊（重加联系人时将只读会话恢复为活跃并清空旧 PSK）。"""
        ...

    @abstractmethod
    async def send_text(self, session_id: int, content: str, mentions: list[str] | None = None,
                        reply_to: str | None = None, bot_uuid: str | None = None) -> Message:
        ...

    @abstractmethod
    async def resend(self, message_id: int) -> Message:
        ...

    @abstractmethod
    async def deliver(self, message_id: int, truncate_suffix: str | None = None) -> Message:
        """发布一条已在本地保存的文本消息（如托管端生成完毕的 Bot 回答）。

        超出报文上限时：给了 truncate_suffix 则截断并追加该后缀，否则抛出 DomainError。
        """

    @abstractmethod
    def add_system_message(self, session_id: int, key: str, notify: bool = True, **params: str) -> Message:
        """system 消息正文保存为 {"key", "params"} JSON，界面按当前语言渲染。"""
        ...

    @abstractmethod
    def list_messages(self, session_id: int, before_id: int | None = None, limit: int = 50) -> list[Message]:
        ...

    @abstractmethod
    def list_messages_until(self, session_id: int, target_message_id: int, min_limit: int = 50) -> list[Message]:
        ...

    @abstractmethod
    def delete_local_message(self, message_id: int) -> None:
        """仅删除本机数据库中的单条消息记录，不发送网络撤回。"""
        ...

    @abstractmethod
    def set_pinned(self, session_id: int, pinned: bool) -> None:
        ...

    @abstractmethod
    def set_notify_mode(self, session_id: int, mode: NotifyMode) -> None:
        ...

    @abstractmethod
    def session_activity(self) -> dict[int, SessionActivity]:
        ...

    @abstractmethod
    def mark_read(self, session_id: int, message_id: int) -> None:
        ...

    @abstractmethod
    def unread_count(self, session_id: int) -> int:
        ...

    @abstractmethod
    async def set_psk(self, session_id: int, psk: bytes | None) -> None:
        """写入或停用会话 PSK。停用时先用当前密钥通知对方，再立刻删除本机密钥和已解密的对话。"""
        ...

    @abstractmethod
    async def retry_waiting(self, group_uuid: str) -> None:
        """群密钥或群状态更新后，重试 waiting_key 的信封。"""
        ...

    @abstractmethod
    def register_pending(self, request: PendingRequest, ctx: InboundContext) -> None:
        ...

    @abstractmethod
    def get_pending(self, request_uuid: str) -> tuple[PendingRequest, InboundContext] | None:
        ...

    @abstractmethod
    def list_pending(self) -> list[PendingRequest]:
        ...

    @abstractmethod
    async def resolve_pending(self, request_uuid: str, state: JournalState) -> None:
        """追加决定或终态到 WAL；终态时移出待审批列表。"""
        ...


class GroupService(ABC):

    @abstractmethod
    def set_remark(self, session_id: int, remark: str | None) -> None: ...

    @abstractmethod
    async def create(self, broker: str | None, name: str, description: str | None) -> Session:
        ...

    @abstractmethod
    async def bind_broker(self, session_id: int, broker: str) -> Session:
        """将本地纯 AI 群聊绑定到指定 Broker，升级为端到端加密群聊（升级后须配置 PSK）。"""
        ...

    @abstractmethod
    def export_invite(self, session_id: int) -> str:
        ...

    @abstractmethod
    async def request_join(self, invite: Invite) -> None:
        ...

    @abstractmethod
    async def invite(self, session_id: int, user_id: int) -> None:
        ...

    @abstractmethod
    async def approve_join(self, request_uuid: str, approved: bool) -> None:
        ...

    @abstractmethod
    async def remove(self, session_id: int, user_id: int) -> None:
        ...

    @abstractmethod
    async def leave(self, session_id: int) -> None:
        ...

    @abstractmethod
    async def publish_announcement(self, session_id: int, content: str) -> None:
        ...

    @abstractmethod
    async def request_bot_join(self, session_id: int, bot_name: str, *, preferred_alias: str | None = None) -> User:
        """群主直接返回 Bot 用户（随后由群主调用 set_bot 授权）；成员发送 bot_join_request 与可选建议别名。"""
        ...

    @abstractmethod
    def members(self, session_id: int) -> list[tuple[User, SessionMember]]:
        ...

    @abstractmethod
    def suggest_bot_alias(self, session_id: int, bot_name: str, host_user_id: int, *,
                          exclude_bot_user_id: int | None = None) -> str:
        """按群内规则生成默认 Bot 别名（<bot>~<host> 或 <bot>~<host>#<uid后4位>）。"""
        ...

    @abstractmethod
    async def approve_bot(self, request_uuid: str, permission: BotPermission | None, *,
                          alias: str | None = None) -> None:
        """permission 为 None 表示拒绝。"""
        ...

    @abstractmethod
    async def set_bot(self, session_id: int, bot_user_id: int, permission: BotPermission | None, *,
                      alias: str | None = None) -> None:
        """None 表示移除。"""
        ...

    @abstractmethod
    def subscribe_topics(self) -> dict[str, list[str]]:
        """按 Broker 返回需要订阅的群 Topic。"""
        ...


class FileService(ABC):

    @abstractmethod
    async def send_file(self, session_id: int, path: Path) -> Message:
        ...

    @abstractmethod
    async def accept_transfer(self, message_id: int) -> None:
        """接受处于待确认状态的大文件传输并启动 P2P 接收。"""
        ...

    @abstractmethod
    async def reject_transfer(self, message_id: int) -> None:
        """拒绝处于待确认状态的大文件传输并通知对端。"""
        ...

    @abstractmethod
    async def cancel_transfer(self, message_id: int) -> None:
        """取消正在进行中的文件发送或接收，并尽力通知对端。"""
        ...

    @abstractmethod
    async def cancel_session_transfers(self, session_id: int) -> None:
        """本地中止指定会话下所有尚未完成的文件传输并清理临时文件。"""
        ...

    @abstractmethod
    def launch_file(self, message_id: int) -> None:
        """用系统程序打开已接收的文件。"""
        ...

    @abstractmethod
    async def run(self) -> None:
        """接收超时监控。"""
        ...

    async def close(self) -> None:
        """释放活跃的 P2P 连接与文件句柄。"""
        return None
