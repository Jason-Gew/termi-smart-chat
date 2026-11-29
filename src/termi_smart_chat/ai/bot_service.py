import asyncio
import re
import time
from collections.abc import AsyncIterator, Callable
from datetime import timedelta

from loguru import logger

from termi_smart_chat.ai.base import AIChatRequest, AIError, AIIncomplete, AIProvider, BotService, ChatTurn
from termi_smart_chat.ai.openai_chat import create_provider
from termi_smart_chat.ai.reasoning import reasoning_options
from termi_smart_chat.config.app_config import AppConfig
from termi_smart_chat.config.llm_config import MAX_CONTEXT_MESSAGES, AIConfig, BotConfig
from termi_smart_chat.i18n import t
from termi_smart_chat.model.events import AIProgressChanged, MessageChanged, SessionChanged
from termi_smart_chat.model.exception import DomainError
from termi_smart_chat.model.message import Message, MessageStatus, MessageType
from termi_smart_chat.model.sessions import BotPermission, MemberRole, Session, SessionStatus, SessionType
from termi_smart_chat.model.user_meta import User, UserType
from termi_smart_chat.repository.base import MessageRepository, SessionRepository, UserRepository
from termi_smart_chat.service.base import ChatService, EventSink, GroupService
from termi_smart_chat.util.id_generator import Snowflake, new_message_uuid, new_uuid4
from termi_smart_chat.util.logging import message_context, sanitize
from termi_smart_chat.util.mentions import member_handle
from termi_smart_chat.util.time import utc_now
from termi_smart_chat.util.topics import bot_uuid

REFRESH_INTERVAL = 0.05
GROUP_TRIGGER_WINDOW = timedelta(minutes=10)
CONTEXT_STATUSES = frozenset({MessageStatus.SENT, MessageStatus.RECEIVED, MessageStatus.INCOMPLETE})


def group_reset_target(content: str) -> str | None:
    # Match the composer's @Name completion; retain the original slash alias
    # so existing reset messages remain excluded from model context.
    match = re.fullmatch(r"[@/](.+?)\s+/(?:new|new-chat|new-session)", content.strip())
    return match[1] if match else None

ProviderFactory = Callable[[BotConfig, AIConfig], AIProvider]


class LocalBotService(BotService):
    """本机托管的 Bot：AI 私聊只在本地流式生成；群里被 @ 时生成完整回答后经群 Topic 发布。"""

    def __init__(self, me: User, config: AppConfig, users: UserRepository, sessions: SessionRepository,
                 messages: MessageRepository, chat: ChatService, groups: GroupService, sink: EventSink,
                 ids: Snowflake, provider_factory: ProviderFactory = create_provider) -> None:
        self._me = me
        self._config = config
        self._users = users
        self._sessions = sessions
        self._messages = messages
        self._chat = chat
        self._groups = groups
        self._sink = sink
        self._ids = ids
        self._provider_factory = provider_factory
        self._providers: dict[tuple[str, str | None], AIProvider] = {}
        self._reasoning: dict[int, str | None] = {}
        self._context_messages: dict[int, int] = {}
        self._private: dict[int, asyncio.Task] = {}
        self._group_tasks: set[asyncio.Task] = set()
        self._group_locks: dict[tuple[int, str], asyncio.Lock] = {}
        chat.add_listener(self.on_group_message)

    # -------------------------------- bots -------------------------------- #

    def local_bots(self) -> list[BotConfig]:
        return list(self._config.ai.bots)

    def get_bot(self, bot_name: str) -> BotConfig | None:
        return next((b for b in self._config.ai.bots if b.name == bot_name), None)

    def _provider(self, bot: BotConfig) -> AIProvider:
        key = (bot.name, bot.reasoning_effort)
        provider = self._providers.get(key)
        if provider is None:
            provider = self._provider_factory(bot, self._config.ai)
            self._providers[key] = provider
        return provider

    def _bot_user(self, bot_name: str) -> User:
        uuid = bot_uuid(self._me.uuid, bot_name)
        user = self._users.get_by_uuid(uuid)
        if user is not None:
            return user
        now = utc_now()
        return self._users.save(User(id=self._ids.next_id(), uuid=uuid, type=UserType.BOT, name=bot_name,
                                     host_user_id=self._me.id, verified=True, created_at=now, updated_at=now))

    # ---------------------------- private chat ---------------------------- #

    def open_private(self, bot_name: str) -> Session:
        sessions = self.private_sessions(bot_name)
        return sessions[0] if sessions else self.new_private(bot_name)

    def private_sessions(self, bot_name: str) -> list[Session]:
        if self.get_bot(bot_name) is None:
            raise DomainError("error.bot_not_found")
        bot = self._bot_user(bot_name)
        return sorted((s for s in self._sessions.list_by_type(SessionType.AI)
                       if s.peer_user_id == bot.id and s.owner_user_id == self._me.id), key=lambda s: s.id, reverse=True)

    def new_private(self, bot_name: str) -> Session:
        if self.get_bot(bot_name) is None:
            raise DomainError("error.bot_not_found")
        bot = self._bot_user(bot_name)
        now = utc_now()
        session = Session(id=self._ids.next_id(), uuid=new_uuid4(), type=SessionType.AI, status=SessionStatus.ACTIVE,
                          name=bot_name, owner_user_id=self._me.id, peer_user_id=bot.id, created_at=now,
                          updated_at=now)
        self._sessions.save(session)
        self._sink.emit(SessionChanged(session_id=session.id))
        return session

    def _session_bot(self, session_id: int) -> BotConfig:
        session = self._sessions.get(session_id)
        if session is None or session.type != SessionType.AI or session.owner_user_id != self._me.id:
            raise DomainError("error.session_not_found")
        user = self._users.get(session.peer_user_id or 0)
        cfg = self.get_bot(user.name) if user else None
        if cfg is None:
            raise DomainError("error.bot_not_found")
        return cfg

    def rename_private(self, session_id: int, name: str) -> None:
        self._session_bot(session_id)
        name = name.strip()
        if not name:
            raise DomainError("ai.invalid_title")
        session = self._sessions.get(session_id)
        session.name = name
        self._sessions.save(session)
        self._sink.emit(SessionChanged(session_id=session_id))

    async def delete_private(self, session_id: int) -> None:
        self._session_bot(session_id)
        await self.cancel(session_id)
        self._sessions.delete(session_id)
        self._reasoning.pop(session_id, None)
        self._context_messages.pop(session_id, None)
        self._sink.emit(SessionChanged(session_id=session_id))

    def reasoning_effort(self, session_id: int) -> str | None:
        cfg = self._session_bot(session_id)
        return self._reasoning.get(session_id, cfg.reasoning_effort)

    def set_reasoning_effort(self, session_id: int, effort: str | None) -> None:
        cfg = self._session_bot(session_id)
        if self.is_generating(session_id):
            raise DomainError("error.ai_busy")
        if effort is not None and effort not in reasoning_options(cfg.model, cfg.compatibility):
            raise DomainError("ai.unsupported_reasoning")
        if effort is None:
            self._reasoning.pop(session_id, None)
        else:
            self._reasoning[session_id] = effort
        self._sink.emit(SessionChanged(session_id=session_id))

    def is_generating(self, session_id: int) -> bool:
        task = self._private.get(session_id)
        return task is not None and not task.done()

    def context_messages(self, session_id: int) -> int:
        self._session_bot(session_id)
        return self._context_messages.get(session_id, self._config.ai.context_messages)

    def set_context_messages(self, session_id: int, count: int | None) -> None:
        self._session_bot(session_id)
        if count is None:
            self._context_messages.pop(session_id, None)
        elif 0 <= count <= MAX_CONTEXT_MESSAGES:
            self._context_messages[session_id] = count
        else:
            raise DomainError("ai.invalid_context", max_count=MAX_CONTEXT_MESSAGES)
        self._sink.emit(SessionChanged(session_id=session_id))

    async def chat(self, session_id: int, content: str, reply_to: str | None = None) -> AsyncIterator[str]:
        session = self._sessions.get(session_id)
        if session is None or session.type != SessionType.AI:
            raise DomainError("error.session_not_found")
        bot_user = self._users.get(session.peer_user_id or 0)
        cfg = self.get_bot(bot_user.name) if bot_user else None
        if bot_user is None or cfg is None:
            raise DomainError("error.bot_not_found")
        if self.is_generating(session_id):
            raise DomainError("error.ai_busy")
        cfg = cfg.model_copy(update={"reasoning_effort": self.reasoning_effort(session_id)})
        content = content.strip("\n")
        if not content.strip():
            raise DomainError("error.empty_message")

        trigger = self._new_message(session, self._me.id, content, MessageStatus.SENT, reply_to=reply_to)
        turns = self._private_turns(session, bot_user, cfg, trigger)
        reply = self._new_message(session, bot_user.id, "", MessageStatus.STREAMING)
        deltas: asyncio.Queue[str | None] = asyncio.Queue()
        task = asyncio.create_task(self._generate(cfg, turns, reply, deltas), name=f"ai-{session_id}")
        self._private[session_id] = task
        task.add_done_callback(lambda _: self._private_done(session_id, task, reply, deltas))
        self._sink.emit(SessionChanged(session_id=session_id))
        while (delta := await deltas.get()) is not None:
            yield delta

    def _private_done(self, session_id: int, task: asyncio.Task, reply: Message,
                      deltas: asyncio.Queue[str | None]) -> None:
        # Cancellation before _generate starts still has to release the consumer.
        if reply.status == MessageStatus.STREAMING:
            reply.status = MessageStatus.INCOMPLETE
            self._messages.update(reply)
            self._sink.emit(MessageChanged(message=reply.model_copy(), is_new=False))
        deltas.put_nowait(None)
        if self._private.get(session_id) is task:
            del self._private[session_id]
        self._sink.emit(SessionChanged(session_id=session_id))

    def _private_turns(self, session: Session, bot: User, cfg: BotConfig, trigger: Message) -> list[ChatTurn]:
        turns = [ChatTurn(role="system", content=cfg.system_prompt)] if cfg.system_prompt else []
        count = self._context_messages.get(session.id, self._config.ai.context_messages)
        history = self._messages.list_recent(session.id, count, before_id=trigger.id) if count else []
        for m in history:
            if m.type != MessageType.TEXT or m.status not in CONTEXT_STATUSES or not m.content.strip():
                continue
            turns.append(ChatTurn(role="assistant" if m.sender_user_id == bot.id else "user", content=m.content,
                                  message_id=m.id))
        turns.append(ChatTurn(role="user", content=trigger.content, message_id=trigger.id))
        return turns

    async def cancel(self, session_id: int) -> None:
        task = self._private.get(session_id)
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    # ---------------------------- Generation ---------------------------- #

    def _new_message(self, session: Session, sender_id: int, content: str, status: MessageStatus,
                     reply_to: str | None = None) -> Message:
        now = utc_now()
        message = Message(id=self._ids.next_id(), uuid=new_message_uuid(), session_id=session.id,
                          sender_user_id=sender_id, type=MessageType.TEXT, content=content, reply_to_uuid=reply_to,
                          status=status, sent_at=now, received_at=now, created_at=now, updated_at=now)
        self._messages.add(message)
        self._sink.emit(MessageChanged(message=message.model_copy(), is_new=True))
        return message

    async def _generate(self, cfg: BotConfig, turns: list[ChatTurn], reply: Message,
                        deltas: asyncio.Queue[str | None] | None = None) -> str | None:
        """流式生成到 reply；返回失败原因，成功或未完成返回 None。状态写入 reply.status。"""
        parts: list[str] = []
        last_emit = 0.0
        error: str | None = None
        phase = ""

        def progress(value: str) -> None:
            nonlocal phase
            if value != phase:
                phase = value
                self._sink.emit(AIProgressChanged(session_id=reply.session_id, phase=value))

        with message_context(reply.uuid):
            logger.info("AI request started: {}", cfg.name)
            try:
                progress("thinking")
                async with asyncio.timeout(self._config.ai.timeout_seconds) as budget:
                    request = AIChatRequest(turns=turns, session_id=reply.session_id, reply_message_id=reply.id,
                                            deadline=budget.when(), progress=progress)
                    async for delta in self._provider(cfg).stream_request(request):
                        progress("answering")
                        parts.append(delta)
                        if deltas is not None:
                            deltas.put_nowait(delta)
                        if time.monotonic() - last_emit >= REFRESH_INTERVAL:
                            last_emit = time.monotonic()
                            reply.content = "".join(parts)
                            self._sink.emit(MessageChanged(message=reply.model_copy(), is_new=False))
                reply.status = MessageStatus.RECEIVED
            except AIError as e:
                logger.error("bot {} request failed: {} {}", cfg.name, e.status_code, e)
                error = f"HTTP {e.status_code}: {e}" if e.status_code else str(e)
                reply.status = MessageStatus.FAILED
            except AIIncomplete:
                reply.status = MessageStatus.INCOMPLETE
            except TimeoutError:
                logger.warning("bot {} timed out after {}s", cfg.name, self._config.ai.timeout_seconds)
                reply.status = MessageStatus.INCOMPLETE
            except asyncio.CancelledError:
                reply.status = MessageStatus.INCOMPLETE
                logger.info("AI request cancelled: {}", cfg.name)
                raise
            except Exception as e:  # noqa: BLE001 - surface any provider bug as a failed reply
                logger.exception("bot {} crashed: {}", cfg.name, sanitize(e))
                error = sanitize(e)
                reply.status = MessageStatus.FAILED
            finally:
                content = "".join(parts)
                if reply.status == MessageStatus.FAILED:
                    content = f"{content}\n\n> {t('error.ai_failed', reason=error)}" if content else \
                        t("error.ai_failed", reason=error)
                elif reply.status == MessageStatus.STREAMING:
                    reply.status = MessageStatus.INCOMPLETE
                # 正常回答结束后补一个换行，避免下一条内容贴在末行。
                if reply.status == MessageStatus.RECEIVED and content and not content.endswith("\n"):
                    content += "\n"
                    if deltas is not None:
                        deltas.put_nowait("\n")
                reply.content = content
                reply.updated_at = utc_now()
                self._messages.update(reply)
                logger.info("AI request finished: {} ({})", cfg.name, reply.status)
                self._sink.emit(MessageChanged(message=reply.model_copy(), is_new=False))
                progress("idle")
        return error

    # ---------------------------- Groups ---------------------------- #

    async def request_join(self, group_session_id: int, bot_name: str, *,
                           preferred_alias: str | None = None) -> None:
        await self._groups.request_bot_join(group_session_id, bot_name, preferred_alias=preferred_alias)

    async def on_group_message(self, session: Session, message: Message) -> None:
        if session.type != SessionType.GROUP or session.status != SessionStatus.ACTIVE:
            return
        if message.type != MessageType.TEXT:
            return
        if utc_now() - message.sent_at > GROUP_TRIGGER_WINDOW:
            return
        sender = self._users.get(message.sender_user_id)
        if sender is None or sender.type == UserType.BOT:
            return
        member_pairs = self._groups.members(session.id)
        users_by_id = {user.id: user for user, _ in member_pairs}
        members = {user.id: (user, member) for user, member in member_pairs}
        reset_target = group_reset_target(message.content)
        if message.mentions:
            mentions = message.mentions
        elif reset_target is not None:
            mentions = [
                user.uuid for user, member in member_pairs
                if member.role == MemberRole.BOT
                and member_handle(user, member, member_pairs, users_by_id).casefold() == reset_target.casefold()
            ]
            if not mentions:
                mentions = [
                    user.uuid for user, member in member_pairs
                    if member.role == MemberRole.BOT and user.name.casefold() == reset_target.casefold()
                ]
        else:
            mentions = []
        for mention in dict.fromkeys(mentions):
            bot = self._users.get_by_uuid(mention)
            if bot is None or bot.type != UserType.BOT or bot.host_user_id != self._me.id:
                continue
            entry = members.get(bot.id)
            cfg = self.get_bot(bot.name)
            if entry is None or entry[1].role != MemberRole.BOT or cfg is None:
                continue
            permission = entry[1].bot_permission or BotPermission()
            if reset_target is None and sender.uuid not in permission.allowed_members:
                logger.info("bot {} ignores mention from {} (not allowed)", bot.name, sender.uuid)
                continue
            task = asyncio.create_task(self._answer_group(session, message, sender, bot, cfg, permission),
                                       name=f"bot-{bot.name}")
            self._group_tasks.add(task)
            task.add_done_callback(self._group_tasks.discard)

    def _group_turns(self, session: Session, trigger: Message, bot: User, cfg: BotConfig,
                     permission: BotPermission) -> list[ChatTurn]:
        member_pairs = self._groups.members(session.id)
        users_by_id = {user.id: user for user, _ in member_pairs}
        member_map = {user.id: (user, member) for user, member in member_pairs}
        bot_entry = member_map.get(bot.id)
        bot_label = member_handle(bot, bot_entry[1], member_pairs, users_by_id) if bot_entry else bot.name
        prompt = t("ai.group_prompt", group=session.name or "-", bot=bot_label)
        system = f"{cfg.system_prompt}\n\n{prompt}" if cfg.system_prompt else prompt
        turns = [ChatTurn(role="system", content=system)]
        boundary = self._sessions.group_bot_context_start(session.id, bot.id)
        if permission.read_history and self._config.ai.context_messages > 0:
            history = self._messages.list_recent(session.id, self._config.ai.context_messages, before_id=trigger.id)
            history.append(trigger)
        else:
            history = [trigger]
        names: dict[int, str] = {}
        for m in history:
            if m.id <= boundary or group_reset_target(m.content) is not None:
                continue
            if m.reply_to_uuid and m.sender_user_id == bot.id:
                parent = self._messages.get_by_uuid(m.reply_to_uuid)
                if parent and (parent.id <= boundary or group_reset_target(parent.content) is not None):
                    continue
            if m.type != MessageType.TEXT or m.status not in CONTEXT_STATUSES | {MessageStatus.SENDING} \
                    or not m.content.strip():
                continue
            if m.sender_user_id == bot.id:
                turns.append(ChatTurn(role="assistant", content=m.content, message_id=m.id))
                continue
            if m.sender_user_id not in names:
                entry = member_map.get(m.sender_user_id)
                if entry is not None:
                    names[m.sender_user_id] = member_handle(entry[0], entry[1], member_pairs, users_by_id)
                else:
                    user = self._users.get(m.sender_user_id)
                    names[m.sender_user_id] = user.name if user else "?"
            turns.append(ChatTurn(role="user", content=f"{names[m.sender_user_id]}: {m.content}", message_id=m.id))
        return turns

    async def _answer_group(self, session: Session, trigger: Message, sender: User, bot: User, cfg: BotConfig,
                            permission: BotPermission) -> None:
        lock = self._group_locks.setdefault((session.id, cfg.name), asyncio.Lock())
        async with lock:
            current = next((member for user, member in self._groups.members(session.id) if user.id == bot.id), None)
            if current is None or current.role != MemberRole.BOT:
                return
            permission = current.bot_permission or BotPermission()
            if group_reset_target(trigger.content) is not None:
                if sender.id != bot.host_user_id:
                    key = "ai.group_reset_denied"
                else:
                    if trigger.id <= self._sessions.group_bot_context_start(session.id, bot.id):
                        return
                    self._sessions.reset_group_bot_context(session.id, bot.id, trigger.id)
                    key = "ai.group_reset_done"
                reply = self._new_message(session, bot.id, t(key), MessageStatus.RECEIVED, reply_to=trigger.uuid)
                await self._deliver_group_reply(reply)
                return
            if sender.uuid not in permission.allowed_members:
                return
            if trigger.id <= self._sessions.group_bot_context_start(session.id, bot.id):
                return
            await self._answer_group_locked(session, trigger, sender, bot, cfg, permission)

    async def _answer_group_locked(self, session: Session, trigger: Message, sender: User, bot: User, cfg: BotConfig,
                                   permission: BotPermission) -> None:
        turns = self._group_turns(session, trigger, bot, cfg, permission)
        reply = self._new_message(session, bot.id, "", MessageStatus.STREAMING, reply_to=trigger.uuid)
        logger.info("bot {} answering {} in group {}", bot.name, trigger.uuid, session.uuid)
        try:
            await self._generate(cfg, turns, reply)
        except asyncio.CancelledError:
            return
        if reply.status == MessageStatus.INCOMPLETE:
            reply.content = f"{reply.content}\n\n{t('ai.incomplete')}" if reply.content.strip() else \
                t("error.ai_failed", reason=t("error.ai_interrupted"))
            self._messages.update(reply)
        await self._deliver_group_reply(reply)

    async def _deliver_group_reply(self, reply: Message) -> None:
        try:
            await self._chat.deliver(reply.id, truncate_suffix=t("ai.truncated"))
        except DomainError as e:
            logger.error("publish bot reply failed: {}", e.error_code)

    async def close(self) -> None:
        tasks = [*self._private.values(), *self._group_tasks]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._private.clear()
        for provider in self._providers.values():
            try:
                await provider.close()
            except Exception as e:  # noqa: BLE001 - shutdown best effort
                logger.debug("close provider failed: {}", sanitize(e))
        self._providers.clear()
