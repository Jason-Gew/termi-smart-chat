import asyncio
import json
import re
import time
from collections.abc import AsyncIterator, Callable
from datetime import timedelta

from loguru import logger

from termi_smart_chat.ai.base import (
    AIChatRequest, AIError, AIIncomplete, AIProvider, BotService, ChatTurn, CompactionResult, ContextStats,
)
from termi_smart_chat.ai.compaction import (
    ContextCompactor, effective_threshold_tokens, enforce_context_budget, format_summary_context,
)
from termi_smart_chat.ai.openai_chat import create_provider
from termi_smart_chat.ai.reasoning import reasoning_options
from termi_smart_chat.ai.tokens import TokenCalibrator, TokenCounter, model_context_window
from termi_smart_chat.config.app_config import AppConfig
from termi_smart_chat.config.llm_config import (
    MAX_CONTEXT_MESSAGES, MIN_KEEP_RECENT_MESSAGES, AIConfig, BotConfig, ContextCompactionConfig,
)
from termi_smart_chat.i18n import t
from termi_smart_chat.model.events import AIProgressChanged, MessageChanged, SessionChanged
from termi_smart_chat.model.exception import DomainError
from termi_smart_chat.model.message import Message, MessageStatus, MessageType
from termi_smart_chat.model.sessions import BotPermission, MemberRole, Session, SessionStatus, SessionType
from termi_smart_chat.model.user_meta import User, UserType
from termi_smart_chat.repository.ai_repository import AIContextRepository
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


def group_compact_target(content: str) -> tuple[str, str | None] | None:
    match = re.fullmatch(r"[@/](.+?)\s+/compact(?:\s+(.+))?", content.strip(), re.DOTALL)
    if not match:
        return None
    target = match[1].strip()
    instruction = match[2].strip() if match[2] else None
    return (target, instruction) if target else None


def _is_group_control_message(content: str) -> bool:
    return group_reset_target(content) is not None or group_compact_target(content) is not None

ProviderFactory = Callable[[BotConfig, AIConfig], AIProvider]


class LocalBotService(BotService):
    """本机托管的 Bot：AI 私聊只在本地流式生成；群里被 @ 时生成完整回答后经群 Topic 发布。"""

    def __init__(self, me: User, config: AppConfig, users: UserRepository, sessions: SessionRepository,
                 messages: MessageRepository, chat: ChatService, groups: GroupService, sink: EventSink,
                 ids: Snowflake, provider_factory: ProviderFactory = create_provider, *,
                 contexts: AIContextRepository | None = None,
                 tokens: TokenCounter | None = None) -> None:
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
        self._contexts = contexts
        self._tokens = tokens or TokenCounter()
        self._calibrator = TokenCalibrator()
        self._compactor = ContextCompactor(self._tokens, self._calibrator, contexts)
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

    def _compaction_config(self, cfg: BotConfig) -> ContextCompactionConfig:
        return self._config.ai.effective_compaction(cfg)

    def _summary_provider(self, comp_cfg: ContextCompactionConfig) -> AIProvider | None:
        if not comp_cfg.summary_bot:
            return None
        other = self.get_bot(comp_cfg.summary_bot)
        return self._provider(other) if other is not None else None

    def _latest_summary(self, session_id: int, bot_name: str, *, after_message_id: int = 0) -> dict | None:
        if self._contexts is None:
            return None
        return self._contexts.latest_summary(session_id, bot_name, after_message_id=after_message_id)

    def _emit_system_notice(self, session: Session, key: str, **params: object) -> Message:
        now = utc_now()
        payload = json.dumps({"key": key, "params": params}, ensure_ascii=False)
        msg = Message(
            id=self._ids.next_id(), uuid=new_message_uuid(), session_id=session.id,
            sender_user_id=self._me.id, type=MessageType.SYSTEM, content=payload,
            status=MessageStatus.RECEIVED, sent_at=now, received_at=now, created_at=now, updated_at=now,
        )
        self._messages.add(msg)
        self._sink.emit(MessageChanged(message=msg.model_copy(), is_new=True))
        return msg

    def _private_context_bundle(
        self,
        session: Session,
        bot: User,
        cfg: BotConfig,
        *,
        trigger: Message | None = None,
        full_window: bool = False,
    ) -> tuple[list[ChatTurn], dict | None, list[dict] | None]:
        summary = self._latest_summary(session.id, cfg.name)
        covered_until = int(summary["covered_until_message_id"]) if summary else 0
        compacted_prefix: list[dict] | None = None
        provider = self._provider(cfg) if summary and summary.get("strategy") == "responses_compact" else None

        turns: list[ChatTurn] = [ChatTurn(role="system", content=cfg.system_prompt)] if cfg.system_prompt else []
        if summary:
            if (
                summary.get("strategy") == "responses_compact"
                and provider is not None
                and summary.get("fingerprint") == provider.protocol_fingerprint
                and isinstance(summary.get("protocol_payload"), list)
            ):
                compacted_prefix = list(summary["protocol_payload"])
            elif summary.get("summary_text"):
                turns.append(ChatTurn(role="system", content=format_summary_context(str(summary["summary_text"]))))

        count = (
            MAX_CONTEXT_MESSAGES
            if full_window
            else self._context_messages.get(session.id, self._config.ai.context_messages)
        )
        before_id = trigger.id if trigger is not None else None
        history = self._messages.list_recent(session.id, count, before_id=before_id) if count else []
        for m in history:
            if m.id <= covered_until:
                continue
            if m.type != MessageType.TEXT or m.status not in CONTEXT_STATUSES or not m.content.strip():
                continue
            turns.append(ChatTurn(
                role="assistant" if m.sender_user_id == bot.id else "user",
                content=m.content,
                message_id=m.id,
            ))
        if trigger is not None:
            turns.append(ChatTurn(role="user", content=trigger.content, message_id=trigger.id))
        return turns, summary, compacted_prefix

    def context_stats(self, session_id: int) -> ContextStats | None:
        session = self._sessions.get(session_id)
        if session is None or session.type != SessionType.AI or session.owner_user_id != self._me.id:
            return None
        bot_user = self._users.get(session.peer_user_id or 0)
        cfg = self.get_bot(bot_user.name) if bot_user else None
        if bot_user is None or cfg is None:
            return None
        comp_cfg = self._compaction_config(cfg)
        turns, summary, compacted_prefix = self._private_context_bundle(session, bot_user, cfg)
        preview: list[dict] = []
        if compacted_prefix:
            preview.extend(compacted_prefix)
        preview.extend(turn.model_dump() for turn in turns)
        estimated = self._compactor.estimate_tokens(session.id, cfg, preview)
        window = model_context_window(cfg.model, cfg.compatibility, cfg.context_window)
        threshold = effective_threshold_tokens(cfg, comp_cfg)
        summary_cnt = self._contexts.summary_count(session.id, cfg.name) if self._contexts else 0
        return ContextStats(
            estimated_tokens=estimated,
            threshold_tokens=threshold,
            context_window=window,
            strategy=comp_cfg.strategy,
            compaction_enabled=comp_cfg.enabled,
            summary_count=summary_cnt,
            covered_messages=int(summary.get("source_message_count") or 0) if summary else 0,
            last_tokens_before=int(summary.get("tokens_before") or 0) if summary else 0,
            last_tokens_after=int(summary.get("tokens_after") or 0) if summary else 0,
        )

    async def compact(self, session_id: int, instruction: str | None = None) -> CompactionResult:
        session = self._sessions.get(session_id)
        if session is None or session.type != SessionType.AI or session.owner_user_id != self._me.id:
            raise DomainError("error.session_not_found")
        bot_user = self._users.get(session.peer_user_id or 0)
        cfg = self.get_bot(bot_user.name) if bot_user else None
        if bot_user is None or cfg is None:
            raise DomainError("error.bot_not_found")
        if self.is_generating(session_id):
            raise DomainError("error.ai_busy")

        cfg = cfg.model_copy(update={"reasoning_effort": self.reasoning_effort(session_id)})
        comp_cfg = self._compaction_config(cfg)
        provider = self._provider(cfg)
        turns, summary, _prefix = self._private_context_bundle(session, bot_user, cfg, full_window=True)
        self._sink.emit(AIProgressChanged(session_id=session_id, phase="compacting", bot_name=bot_user.name))
        try:
            result = await self._compactor.compact(
                session_id=session_id,
                bot=cfg,
                cfg=comp_cfg,
                provider=provider,
                turns=turns,
                previous_summary=summary,
                summary_provider=self._summary_provider(comp_cfg),
                manual=True,
                instruction=instruction,
                system_prompt=cfg.system_prompt,
                fingerprint=provider.protocol_fingerprint,
            )
            if result.compacted:
                self._emit_system_notice(
                    session,
                    "ai.compact_done",
                    count=result.covered_count,
                    before=result.tokens_before,
                    after=result.tokens_after,
                    strategy=result.strategy,
                )
                self._sink.emit(SessionChanged(session_id=session_id))
            return result
        except AIError as exc:
            raise DomainError("ai.compact_failed", reason=str(exc)) from None
        except AIIncomplete:
            raise DomainError("ai.compact_failed", reason=t("error.ai_interrupted")) from None
        finally:
            self._sink.emit(AIProgressChanged(session_id=session_id, phase="idle", bot_name=bot_user.name))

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
        turns, summary, compacted_prefix = self._private_context_bundle(session, bot_user, cfg, trigger=trigger)
        reply = self._new_message(session, bot_user.id, "", MessageStatus.STREAMING)
        deltas: asyncio.Queue[str | None] = asyncio.Queue()
        task = asyncio.create_task(
            self._generate(
                cfg, turns, reply, deltas,
                session=session, bot_user=bot_user, trigger=trigger,
                summary=summary, compacted_prefix=compacted_prefix,
            ),
            name=f"ai-{session_id}",
        )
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
        turns, _summary, _prefix = self._private_context_bundle(session, bot, cfg, trigger=trigger)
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

    async def _maybe_auto_compact(
        self,
        *,
        cfg: BotConfig,
        turns: list[ChatTurn],
        session: Session | None,
        bot_user: User | None,
        trigger: Message | None,
        summary: dict | None,
        compacted_prefix: list[dict] | None,
        progress: Callable[[str], None],
        rebuild: Callable[[], tuple[list[ChatTurn], dict | None, list[dict] | None]] | None = None,
        emit_system_notice: bool = False,
    ) -> tuple[list[ChatTurn], list[dict] | None]:
        comp_cfg = self._compaction_config(cfg)
        if session is None or bot_user is None or trigger is None or not comp_cfg.enabled:
            return turns, compacted_prefix

        provider = self._provider(cfg)
        preview: list[dict] = []
        if compacted_prefix:
            preview.extend(compacted_prefix)
        preview.extend(t_item.model_dump() for t_item in turns)

        prior_turns = [
            t_item for t_item in turns
            if t_item.role in ("user", "assistant") and t_item.message_id is not None and t_item.message_id != trigger.id
        ]
        if self._compactor.should_auto_compact(session.id, cfg, comp_cfg, preview, len(prior_turns)):
            progress("compacting")
            try:
                system_text = "\n\n".join(t_item.content for t_item in turns if t_item.role == "system") or cfg.system_prompt
                result = await self._compactor.compact(
                    session_id=session.id,
                    bot=cfg,
                    cfg=comp_cfg,
                    provider=provider,
                    turns=prior_turns,
                    previous_summary=summary,
                    summary_provider=self._summary_provider(comp_cfg),
                    manual=False,
                    system_prompt=system_text,
                    fingerprint=provider.protocol_fingerprint,
                )
                if result.compacted and rebuild is not None:
                    turns, _new_summary, compacted_prefix = rebuild()
                    if emit_system_notice:
                        self._emit_system_notice(
                            session,
                            "ai.compact_done",
                            count=result.covered_count,
                            before=result.tokens_before,
                            after=result.tokens_after,
                            strategy=result.strategy,
                        )
            except Exception as exc:  # noqa: BLE001 - auto-compaction failure must not break chat
                logger.warning("auto context compaction failed for bot {}: {}", cfg.name, sanitize(exc))

        # Level 3 overflow guard: ensure prompt stays within usable window budget.
        window = model_context_window(cfg.model, cfg.compatibility, cfg.context_window)
        usable = max(2048, window - comp_cfg.reserve_output_tokens)
        full_preview = [*(compacted_prefix or []), *(t_item.model_dump() for t_item in turns)]
        if self._compactor.estimate_tokens(session.id, cfg, full_preview) > usable:
            trimmed = enforce_context_budget(
                [t_item.model_dump() for t_item in turns],
                max_tokens=usable,
                counter=self._tokens,
                model=cfg.model,
                compatibility=cfg.compatibility,
                keep_recent=max(MIN_KEEP_RECENT_MESSAGES, comp_cfg.manual_keep_recent),
            )
            kept_contents = [(m.get("role"), m.get("content")) for m in trimmed]
            rebuilt: list[ChatTurn] = []
            idx = 0
            for turn in turns:
                if idx < len(kept_contents) and (turn.role, turn.content) == kept_contents[idx]:
                    rebuilt.append(turn)
                    idx += 1
            if rebuilt:
                turns = rebuilt
        return turns, compacted_prefix

    async def _generate(self, cfg: BotConfig, turns: list[ChatTurn], reply: Message,
                        deltas: asyncio.Queue[str | None] | None = None, *,
                        session: Session | None = None, bot_user: User | None = None,
                        trigger: Message | None = None, summary: dict | None = None,
                        compacted_prefix: list[dict] | None = None,
                        rebuild: Callable[[], tuple[list[ChatTurn], dict | None, list[dict] | None]] | None = None,
                        emit_compact_notice: bool = True,
                        bot_label: str | None = None) -> str | None:
        """流式生成到 reply；返回失败原因，成功或未完成返回 None。状态写入 reply.status。"""
        parts: list[str] = []
        last_emit = 0.0
        error: str | None = None
        phase = ""
        progress_bot = bot_label or (bot_user.name if bot_user is not None else cfg.name)

        def progress(value: str) -> None:
            nonlocal phase
            if value != phase:
                phase = value
                self._sink.emit(AIProgressChanged(session_id=reply.session_id, phase=value, bot_name=progress_bot))

        def on_usage(round_messages: list[dict], actual_input_tokens: int) -> None:
            estimated = self._tokens.count_messages(
                round_messages, model=cfg.model, compatibility=cfg.compatibility
            )
            self._calibrator.record(
                reply.session_id,
                cfg.name,
                estimated_tokens=estimated,
                actual_input_tokens=actual_input_tokens,
            )

        with message_context(reply.uuid):
            logger.info("AI request started: {}", cfg.name)
            try:
                comp_cfg = self._compaction_config(cfg)
                if rebuild is None and session is not None and bot_user is not None and trigger is not None:
                    rebuild = lambda: self._private_context_bundle(session, bot_user, cfg, trigger=trigger)
                turns, compacted_prefix = await self._maybe_auto_compact(
                    cfg=cfg,
                    turns=turns,
                    session=session,
                    bot_user=bot_user,
                    trigger=trigger,
                    summary=summary,
                    compacted_prefix=compacted_prefix,
                    progress=progress,
                    rebuild=rebuild,
                    emit_system_notice=emit_compact_notice and session is not None and session.type == SessionType.AI,
                )
                progress("thinking")
                async with asyncio.timeout(self._config.ai.timeout_seconds) as budget:
                    request = AIChatRequest(
                        turns=turns,
                        session_id=reply.session_id,
                        reply_message_id=reply.id,
                        deadline=budget.when(),
                        progress=progress,
                        compacted_prefix=compacted_prefix,
                        fold_tool_result_chars=comp_cfg.fold_tool_result_chars,
                        keep_recent_protocol_turns=max(MIN_KEEP_RECENT_MESSAGES, comp_cfg.manual_keep_recent),
                        on_usage=on_usage,
                    )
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
        compact_cmd = group_compact_target(message.content)
        control_target = reset_target or (compact_cmd[0] if compact_cmd is not None else None)
        if message.mentions:
            mentions = message.mentions
        elif control_target is not None:
            mentions = [
                user.uuid for user, member in member_pairs
                if member.role == MemberRole.BOT
                and member_handle(user, member, member_pairs, users_by_id).casefold() == control_target.casefold()
            ]
            if not mentions:
                mentions = [
                    user.uuid for user, member in member_pairs
                    if member.role == MemberRole.BOT and user.name.casefold() == control_target.casefold()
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
            if control_target is None and sender.uuid not in permission.allowed_members:
                logger.info("bot {} ignores mention from {} (not allowed)", bot.name, sender.uuid)
                continue
            task = asyncio.create_task(self._answer_group(session, message, sender, bot, cfg, permission),
                                       name=f"bot-{bot.name}")
            self._group_tasks.add(task)
            task.add_done_callback(self._group_tasks.discard)

    def _group_context_bundle(
        self,
        session: Session,
        trigger: Message | None,
        bot: User,
        cfg: BotConfig,
        permission: BotPermission,
        *,
        full_window: bool = False,
    ) -> tuple[list[ChatTurn], dict | None, list[dict] | None]:
        member_pairs = self._groups.members(session.id)
        users_by_id = {user.id: user for user, _ in member_pairs}
        member_map = {user.id: (user, member) for user, member in member_pairs}
        bot_entry = member_map.get(bot.id)
        bot_label = member_handle(bot, bot_entry[1], member_pairs, users_by_id) if bot_entry else bot.name
        prompt = t("ai.group_prompt", group=session.name or "-", bot=bot_label)
        system = f"{cfg.system_prompt}\n\n{prompt}" if cfg.system_prompt else prompt
        boundary = self._sessions.group_bot_context_start(session.id, bot.id)
        summary = self._latest_summary(session.id, cfg.name, after_message_id=boundary)
        covered_until = max(boundary, int(summary["covered_until_message_id"])) if summary else boundary
        compacted_prefix: list[dict] | None = None
        provider = self._provider(cfg) if summary and summary.get("strategy") == "responses_compact" else None

        turns = [ChatTurn(role="system", content=system)]
        if summary:
            if (
                summary.get("strategy") == "responses_compact"
                and provider is not None
                and summary.get("fingerprint") == provider.protocol_fingerprint
                and isinstance(summary.get("protocol_payload"), list)
            ):
                compacted_prefix = list(summary["protocol_payload"])
            elif summary.get("summary_text"):
                turns.append(ChatTurn(role="system", content=format_summary_context(str(summary["summary_text"]))))

        limit = MAX_CONTEXT_MESSAGES if full_window else self._config.ai.context_messages
        if permission.read_history and limit > 0:
            before_id = trigger.id if trigger is not None else None
            history = self._messages.list_recent(session.id, limit, before_id=before_id)
            if trigger is not None:
                history.append(trigger)
        else:
            history = [trigger] if trigger is not None else []
        names: dict[int, str] = {}
        for m in history:
            if m.id <= covered_until or _is_group_control_message(m.content):
                continue
            if m.reply_to_uuid and m.sender_user_id == bot.id:
                parent = self._messages.get_by_uuid(m.reply_to_uuid)
                if parent and (parent.id <= boundary or _is_group_control_message(parent.content)):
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
        return turns, summary, compacted_prefix

    def _group_turns(self, session: Session, trigger: Message, bot: User, cfg: BotConfig,
                     permission: BotPermission) -> list[ChatTurn]:
        turns, _summary, _prefix = self._group_context_bundle(session, trigger, bot, cfg, permission)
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
            compact_cmd = group_compact_target(trigger.content)
            if compact_cmd is not None:
                if sender.id != bot.host_user_id:
                    text = t("ai.group_compact_denied")
                else:
                    if trigger.id <= self._sessions.group_bot_context_start(session.id, bot.id):
                        return
                    text = await self._compact_group_locked(session, trigger, bot, cfg, permission, compact_cmd[1])
                reply = self._new_message(session, bot.id, text, MessageStatus.RECEIVED, reply_to=trigger.uuid)
                await self._deliver_group_reply(reply)
                return
            if sender.uuid not in permission.allowed_members:
                return
            if trigger.id <= self._sessions.group_bot_context_start(session.id, bot.id):
                return
            await self._answer_group_locked(session, trigger, sender, bot, cfg, permission)

    def _group_bot_label(self, session: Session, bot: User) -> str:
        member_pairs = self._groups.members(session.id)
        users_by_id = {user.id: user for user, _ in member_pairs}
        bot_entry = next((member for user, member in member_pairs if user.id == bot.id), None)
        return member_handle(bot, bot_entry, member_pairs, users_by_id) if bot_entry is not None else bot.name

    async def _compact_group_locked(
        self,
        session: Session,
        trigger: Message,
        bot: User,
        cfg: BotConfig,
        permission: BotPermission,
        instruction: str | None,
    ) -> str:
        comp_cfg = self._compaction_config(cfg)
        keep_min = max(MIN_KEEP_RECENT_MESSAGES, comp_cfg.manual_keep_recent)
        if not permission.read_history:
            return t("ai.group_compact_nothing", min_keep=keep_min)
        turns, summary, _prefix = self._group_context_bundle(
            session, trigger, bot, cfg, permission, full_window=True
        )
        prior_turns = [
            t_item for t_item in turns
            if t_item.role in ("user", "assistant") and t_item.message_id is not None and t_item.message_id < trigger.id
        ]
        provider = self._provider(cfg)
        system_prompt = "\n\n".join(t_item.content for t_item in turns if t_item.role == "system") or cfg.system_prompt
        bot_label = self._group_bot_label(session, bot)
        self._sink.emit(AIProgressChanged(session_id=session.id, phase="compacting", bot_name=bot_label))
        try:
            result = await self._compactor.compact(
                session_id=session.id,
                bot=cfg,
                cfg=comp_cfg,
                provider=provider,
                turns=prior_turns,
                previous_summary=summary,
                summary_provider=self._summary_provider(comp_cfg),
                manual=True,
                instruction=instruction,
                system_prompt=system_prompt,
                fingerprint=provider.protocol_fingerprint,
            )
        except AIError as exc:
            return t("ai.compact_failed", reason=str(exc))
        except AIIncomplete:
            return t("ai.compact_failed", reason=t("error.ai_interrupted"))
        finally:
            self._sink.emit(AIProgressChanged(session_id=session.id, phase="idle", bot_name=bot_label))
        if not result.compacted:
            return t("ai.group_compact_nothing", min_keep=keep_min)
        return t(
            "ai.group_compact_done",
            count=result.covered_count,
            before=result.tokens_before,
            after=result.tokens_after,
            strategy=result.strategy,
        )

    async def _answer_group_locked(self, session: Session, trigger: Message, sender: User, bot: User, cfg: BotConfig,
                                   permission: BotPermission) -> None:
        turns, summary, compacted_prefix = self._group_context_bundle(session, trigger, bot, cfg, permission)
        bot_label = self._group_bot_label(session, bot)
        reply = self._new_message(session, bot.id, "", MessageStatus.STREAMING, reply_to=trigger.uuid)
        logger.info("bot {} answering {} in group {}", bot.name, trigger.uuid, session.uuid)
        try:
            await self._generate(
                cfg, turns, reply,
                session=session, bot_user=bot, trigger=trigger,
                summary=summary, compacted_prefix=compacted_prefix,
                rebuild=lambda: self._group_context_bundle(session, trigger, bot, cfg, permission),
                emit_compact_notice=False,
                bot_label=bot_label,
            )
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
