import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field

from loguru import logger

from termi_smart_chat.ai.base import BotService
from termi_smart_chat.config.app_config import AppConfig, AppPaths
from termi_smart_chat.model.events import Notice
from termi_smart_chat.model.exception import DomainError
from termi_smart_chat.model.user_meta import IdentityKeys, User
from termi_smart_chat.repository.base import FileTransferRepository, MessageRepository, SessionRepository
from termi_smart_chat.repository.base import UserRepository
from termi_smart_chat.repository.ai_repository import AIContextRepository, ToolCallRepository
from termi_smart_chat.service.base import AuthService, BrokerManager, ChatService, ContactService, CryptoService
from termi_smart_chat.service.base import EventSink, FileService, GroupService, KeyStore, PresenceService, ReceiveJournal
from termi_smart_chat.util.id_generator import Snowflake
from termi_smart_chat.util.logging import sanitize
from termi_smart_chat.util.topics import contact_control_subscription, inbox_topic


@dataclass
class AppContext:
    """登录前即可使用的组件。"""
    config: AppConfig
    paths: AppPaths
    ids: Snowflake
    users: UserRepository
    sessions: SessionRepository
    messages: MessageRepository
    transfers: FileTransferRepository
    keystore: KeyStore
    auth: AuthService
    ai_contexts: AIContextRepository | None = None
    ai_calls: ToolCallRepository | None = None


@dataclass
class Services:
    """登录后组装的服务，字段只依赖抽象类。"""
    ctx: AppContext
    me: User
    identity: IdentityKeys
    sink: EventSink
    broker: BrokerManager
    journal: ReceiveJournal
    crypto: CryptoService
    presence: PresenceService
    chat: ChatService
    contacts: ContactService
    groups: GroupService
    files: FileService
    bots: BotService | None = None
    resolved_config: AppConfig | None = None
    missing_secrets: list[str] = field(default_factory=list)
    tasks: list[asyncio.Task] = field(default_factory=list)

    @property
    def active_config(self) -> AppConfig:
        return self.resolved_config if self.resolved_config is not None else self.ctx.config

    async def start(self) -> None:
        if self.ctx.ai_contexts:
            self.ctx.ai_contexts.recover()
        self.ctx.messages.mark_interrupted()
        self.ctx.transfers.fail_unfinished()
        if self.missing_secrets:
            self.sink.emit(Notice(
                key="error.keystore_secret_missing",
                level="warning",
                params={"refs": ", ".join(self.missing_secrets)},
            ))
        for cfg in self.active_config.enabled_brokers():
            await self.broker.subscribe(cfg.name, [
                inbox_topic(cfg.topic_prefix, self.me.uuid),
                contact_control_subscription(cfg.topic_prefix, self.me.uuid),
            ])
        for broker, topics in self.groups.subscribe_topics().items():
            try:
                await self.broker.subscribe(broker, topics)
            except DomainError as e:
                logger.error("subscribe groups on {} failed: {}", broker, e.error_code)
        await self.broker.start(self.me)
        for name, coro in (("chat", self.chat.run()), ("presence", self.presence.run()),
                           ("files", self.files.run())):
            task = asyncio.create_task(coro, name=name)
            task.add_done_callback(_log_task_end)
            self.tasks.append(task)

    async def stop(self) -> None:
        try:
            self.presence.save_all()
            await self.presence.publish_exit()
        except Exception as e:  # noqa: BLE001 - shutdown best effort
            logger.warning("presence shutdown failed: {}", sanitize(e))
        if self.bots is not None:
            await self.bots.close()
        await self.files.close()
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        self.tasks.clear()
        await self.broker.stop()
        await self.journal.close()


ServicesFactory = Callable[[User, EventSink], Services]


def _log_task_end(task: asyncio.Task) -> None:
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        logger.error("background task {} crashed: {}", task.get_name(), sanitize(exc))
