import asyncio
import json
from collections import OrderedDict
from datetime import datetime, timedelta
from typing import override

from loguru import logger
from pydantic import ValidationError

from termi_smart_chat.config.app_config import AppConfig
from termi_smart_chat.model.events import MessageChanged, MessageDeleted, Notice, PendingRequestsChanged, SessionChanged
from termi_smart_chat.model.exception import CryptoError, DomainError
from termi_smart_chat.model.journal import TERMINAL_STATES, JournalEntry, JournalState, JournalStateType, PendingRequest
from termi_smart_chat.model.message import (
    BASE_KEY_TYPES, CONTACT_CONTROL_TYPES, DIRECT_CHAT_TYPES, ENVELOPE_VERSION, GROUP_TYPES, INBOX_TYPES,
    PAYLOAD_TYPES, SENDER_KEYS_TYPES, SUPPORTED_ENVELOPE_VERSIONS, EmptyPayload, Envelope, EnvelopeType,
    IncomingMessage, Message, MessageStatus, MessageType, TextPayload,
)
from termi_smart_chat.model.sessions import MemberRole, NotifyMode, Session, SessionActivity, SessionStatus, SessionType
from termi_smart_chat.model.user_meta import User, UserType
from termi_smart_chat.repository.base import MessageRepository, SessionRepository, UserRepository
from termi_smart_chat.service.base import BrokerManager, ChatService, CryptoService, EnvelopeHandler, EventSink, KeyStore
from termi_smart_chat.service.base import InboundContext, MessageListener, Messenger, PresenceService, ReceiveJournal
from termi_smart_chat.util.id_generator import Snowflake, new_message_uuid
from termi_smart_chat.util.logging import message_context, sanitize
from termi_smart_chat.util.time import utc_now
from termi_smart_chat.util.topics import (
    direct_session_uuid, inbox_topic, sender_uuid_of_contact_control, user_uuid_of_presence,
)

FUTURE_TOLERANCE = timedelta(minutes=10)
PENDING_TTL = timedelta(days=7)
SEEN_LRU = 4096
WAITING_PER_GROUP = 200
TEXT_OVERHEAD = 8 * 1024


def _state(state_type: JournalStateType, **kwargs) -> JournalState:
    return JournalState(type=state_type, **kwargs)


COMPLETED = _state(JournalStateType.COMPLETED)


def rejected(reason: str) -> JournalState:
    return _state(JournalStateType.REJECTED, reason=reason)


class MqttChatService(ChatService):

    def __init__(self, me: User, config: AppConfig, users: UserRepository, sessions: SessionRepository,
                 messages: MessageRepository, crypto: CryptoService, keystore: KeyStore, broker: BrokerManager,
                 journal: ReceiveJournal, messenger: Messenger, presence: PresenceService, sink: EventSink,
                 ids: Snowflake) -> None:
        self._me = me
        self._config = config
        self._users = users
        self._sessions = sessions
        self._messages = messages
        self._crypto = crypto
        self._keystore = keystore
        self._broker = broker
        self._journal = journal
        self._messenger = messenger
        self._presence = presence
        self._sink = sink
        self._ids = ids
        self._handlers: dict[EnvelopeType, EnvelopeHandler] = {}
        self._listeners: list[MessageListener] = []
        self._seen: OrderedDict[str, None] = OrderedDict()
        self._waiting: dict[str, dict[str, tuple[IncomingMessage, datetime]]] = {}
        self._pending: dict[str, tuple[PendingRequest, InboundContext]] = {}
        self._notified_versions: set[int] = set()

    # -------------------------------- wiring -------------------------------- #

    @override
    def add_handler(self, handler: EnvelopeHandler) -> None:
        for envelope_type in handler.handled_types():
            self._handlers[envelope_type] = handler

    @override
    def add_listener(self, listener: MessageListener) -> None:
        self._listeners.append(listener)

    def inbox_topics(self) -> dict[str, list[str]]:
        return {b.name: [inbox_topic(b.topic_prefix, self._me.uuid)] for b in self._config.enabled_brokers()}

    # -------------------------------- inbound -------------------------------- #

    @override
    async def run(self) -> None:
        await self._recover()
        try:
            await self._journal.cleanup()
        except OSError as e:
            logger.warning("journal cleanup failed: {}", sanitize(e))
        async for incoming in self._broker.incoming():
            try:
                await self._on_incoming(incoming)
            except Exception as e:  # noqa: BLE001 - one bad message must not stop the consumer
                logger.exception("incoming processing failed: {}", sanitize(e))

    async def _on_incoming(self, incoming: IncomingMessage) -> None:
        if user_uuid_of_presence(incoming.topic) is not None:
            self._presence.on_presence(incoming)
            await self._broker.acknowledge(incoming)
            return
        if not self._is_known_topic(incoming):
            logger.warning("reject message on unexpected topic from {}", incoming.broker)
            await self._broker.acknowledge(incoming)
            return
        cfg = self._config.broker(incoming.broker)
        is_contact_ctrl = (
            cfg is not None
            and sender_uuid_of_contact_control(incoming.topic, cfg.topic_prefix, self._me.uuid) is not None
        )
        if incoming.retain and not incoming.topic.endswith("/announcement") and not is_contact_ctrl:
            logger.warning("reject retained business message from {}", incoming.broker)
            await self._broker.acknowledge(incoming)
            return
        if not incoming.payload:
            await self._broker.acknowledge(incoming)
            return
        try:
            journal_id = await self._journal.append_received(incoming)
        except OSError as e:
            logger.error("journal write failed, message not acknowledged: {}", sanitize(e))
            self._sink.emit(Notice(level="error", key="error.journal_write"))
            return
        await self._broker.acknowledge(incoming)
        await self._process(incoming, journal_id, incoming.received_at, None)

    def _is_known_topic(self, incoming: IncomingMessage) -> bool:
        cfg = self._config.broker(incoming.broker)
        if cfg is None:
            return False
        if incoming.topic == inbox_topic(cfg.topic_prefix, self._me.uuid):
            return True
        if sender_uuid_of_contact_control(incoming.topic, cfg.topic_prefix, self._me.uuid) is not None:
            return True
        return self._group_by_topic(incoming.broker, incoming.topic)[0] is not None

    def _group_by_topic(self, broker: str, topic: str) -> tuple[Session | None, bool]:
        for session in self._sessions.list_by_type(SessionType.GROUP):
            if session.broker != broker or not session.topic:
                continue
            if topic == session.msg_topic:
                return session, False
            if topic == session.announcement_topic:
                return session, True
        return None, False

    async def _process(self, incoming: IncomingMessage, journal_id: str | None, first_received_at: datetime,
                       prior: JournalState | None) -> None:
        try:
            envelope = await asyncio.to_thread(Envelope.model_validate_json, incoming.payload)

        except ValidationError:
            logger.warning("invalid envelope from {} ({} bytes)", incoming.broker, len(incoming.payload))
            await self._append(journal_id, rejected("invalid_envelope"), prior)
            return

        with message_context(envelope.uuid):
            try:
                state = await self._dispatch(incoming, envelope, journal_id, first_received_at, prior)

            except DomainError as e:
                logger.warning("processing failed: {}", e.error_code)
                state = rejected(e.error_code)
            if state.type == JournalStateType.WAITING_KEY and journal_id:
                group = self._waiting.setdefault(state.group_uuid or "", {})
                if len(group) < WAITING_PER_GROUP:
                    group[journal_id] = (incoming, first_received_at)

            await self._append(journal_id, state, prior)

    async def _append(self, journal_id: str | None, state: JournalState, prior: JournalState | None) -> None:
        if journal_id is None:
            return
        if prior is not None and prior.type == state.type and state.type != JournalStateType.DECISION:
            return
        try:
            await self._journal.append_state(journal_id, state)
        except OSError as e:
            logger.error("journal state write failed: {}", sanitize(e))

    async def _clear_retained_topic(self, broker: str, topic: str) -> None:
        if not self._broker.is_connected(broker):
            return
        try:
            await self._broker.publish(broker, topic, b"", qos=1, retain=True)
        except (DomainError, OSError, ValueError) as e:
            logger.debug("clear retained topic {} failed: {}", topic, sanitize(e))

    async def _dispatch(self, incoming: IncomingMessage, envelope: Envelope, journal_id: str | None,
                        first_received_at: datetime, prior: JournalState | None) -> JournalState:
        if envelope.version not in SUPPORTED_ENVELOPE_VERSIONS:
            logger.warning(
                "reject unsupported envelope version {} (supported: {})",
                envelope.version,
                sorted(SUPPORTED_ENVELOPE_VERSIONS),
            )
            if envelope.version not in self._notified_versions:
                self._notified_versions.add(envelope.version)
                if envelope.version > ENVELOPE_VERSION:
                    self._sink.emit(Notice(
                        level="warning",
                        key="error.envelope_version_newer",
                        params={"version": str(envelope.version), "supported": str(ENVELOPE_VERSION)},
                    ))
                else:
                    self._sink.emit(Notice(
                        level="warning",
                        key="error.envelope_version_unsupported",
                        params={"version": str(envelope.version)},
                    ))
            return rejected("unsupported_version")
        cfg = self._config.broker(incoming.broker)
        contact_ctrl_sender = (
            sender_uuid_of_contact_control(incoming.topic, cfg.topic_prefix, self._me.uuid)
            if cfg is not None else None
        )
        expiry = timedelta(hours=cfg.session_expiry_hours if cfg else 168) + timedelta(days=1)
        skip_past_expiry = contact_ctrl_sender is not None or (
            incoming.retain and incoming.topic.endswith("/announcement")
        )
        if ((not skip_past_expiry and envelope.sent_at < first_received_at - expiry)
                or envelope.sent_at > first_received_at + FUTURE_TOLERANCE):
            return rejected("stale")
        if prior is None and envelope.uuid in self._seen:
            return _state(JournalStateType.COMPLETED, reason="duplicate")

        sender = self._users.get_by_uuid(envelope.sender_uuid)
        if sender is not None and sender.type == UserType.LOCAL:
            return _state(JournalStateType.COMPLETED, reason="own")
        session: Session | None
        if contact_ctrl_sender is not None:
            if envelope.type not in CONTACT_CONTROL_TYPES or envelope.sender_uuid != contact_ctrl_sender:
                return rejected("type_not_allowed")
            if envelope.session_uuid != direct_session_uuid(self._me.uuid, envelope.sender_uuid):
                return rejected("session_mismatch")
            keys = self._sender_keys(envelope, sender)
            if keys is None:
                if incoming.retain:
                    await self._clear_retained_topic(incoming.broker, incoming.topic)
                return rejected("unknown_sender")
            x_pub, ed_pub = keys
            key = self._crypto.direct_key(x_pub, envelope.session_uuid, None)
            session = self._sessions.get_by_uuid(envelope.session_uuid)
        elif cfg is not None and incoming.topic == inbox_topic(cfg.topic_prefix, self._me.uuid):
            if envelope.type not in INBOX_TYPES:
                return rejected("type_not_allowed")
            if envelope.session_uuid != direct_session_uuid(self._me.uuid, envelope.sender_uuid):
                return rejected("session_mismatch")
            session = self._sessions.get_by_uuid(envelope.session_uuid)
            if envelope.type in DIRECT_CHAT_TYPES:
                if sender is None or sender.type != UserType.CONTACT:
                    return rejected("not_contact")
                if session is not None and session.status != SessionStatus.ACTIVE:
                    return rejected("not_contact")
            elif envelope.type == EnvelopeType.CONTACT_ACCEPT:
                if sender is None or sender.type != UserType.CONTACT:
                    return rejected("unexpected_accept")
            keys = self._sender_keys(envelope, sender)
            if keys is None:
                return rejected("unknown_sender")
            x_pub, ed_pub = keys
            psk = None if envelope.type in BASE_KEY_TYPES else self._keystore.get_psk(envelope.session_uuid)
            key = self._crypto.direct_key(x_pub, envelope.session_uuid, psk)
        else:
            session, is_announcement = self._group_by_topic(incoming.broker, incoming.topic)
            if session is None:
                return rejected("unknown_topic")
            allowed = {EnvelopeType.ANNOUNCEMENT} if is_announcement else GROUP_TYPES
            if envelope.type not in allowed or envelope.session_uuid != session.uuid:
                return rejected("type_not_allowed")
            if session.status != SessionStatus.ACTIVE:
                return rejected("session_inactive")
            member_ids = {m.user_id for m in self._sessions.list_members(session.id) if m.role != MemberRole.BOT}
            if sender is None or sender.id not in member_ids or not sender.ed25519_public:
                if envelope.key_version > session.key_version:
                    return _state(JournalStateType.WAITING_KEY, group_uuid=session.uuid,
                                  key_version=envelope.key_version, reason="unknown_member")
                return rejected("not_member")
            group_key = self._keystore.get_group_key(session.uuid, envelope.key_version)
            if group_key is None:
                return _state(JournalStateType.WAITING_KEY, group_uuid=session.uuid,
                              key_version=envelope.key_version, reason="key_missing")
            key = self._crypto.group_message_key(group_key, session.uuid, envelope.key_version,
                                                 self._keystore.get_psk(session.uuid))
            ed_pub = sender.ed25519_public

        try:
            payload = await asyncio.to_thread(
                self._crypto.decrypt, envelope, key, ed_pub, PAYLOAD_TYPES[envelope.type])
        except CryptoError as e:
            logger.error("decrypt failed for {} envelope: {}", envelope.type, e.error_code)
            name = (session.name if session and session.type == SessionType.GROUP else None) or (
                sender.display_name if sender else envelope.sender_uuid[:8])
            self._sink.emit(Notice(level="error", key="error.decrypt_failed", params={"name": name}))
            return rejected("decrypt_failed")
        self._remember(envelope.uuid)
        ctx = InboundContext(journal_id=journal_id, incoming=incoming, envelope=envelope, payload=payload,
                             sender=sender, session=session, first_received_at=first_received_at,
                             prior_state=prior)
        if envelope.type == EnvelopeType.TEXT:
            return await self._handle_text(ctx)
        if envelope.type == EnvelopeType.PSK_OFF:
            return await self._handle_psk_off(ctx)
        if envelope.type == EnvelopeType.PING:
            return await self._handle_ping(ctx)
        if envelope.type == EnvelopeType.PONG:
            return await self._handle_pong(ctx)
        handler = self._handlers.get(envelope.type)
        if handler is None:
            return rejected("no_handler")
        return await handler.handle(ctx)

    def _sender_keys(self, envelope: Envelope, sender: User | None) -> tuple[bytes, bytes] | None:
        offered = envelope.sender_keys
        if sender is not None and sender.x25519_public and sender.ed25519_public:
            if offered and (offered.x25519_public != sender.x25519_public
                            or offered.ed25519_public != sender.ed25519_public):
                self._sink.emit(Notice(level="error", key="error.key_changed", params={"name": sender.display_name}))
                return None
            return sender.x25519_public, sender.ed25519_public
        if envelope.type in SENDER_KEYS_TYPES and offered is not None:
            return offered.x25519_public, offered.ed25519_public
        return None

    def _remember(self, envelope_uuid: str) -> None:
        self._seen[envelope_uuid] = None
        self._seen.move_to_end(envelope_uuid)
        while len(self._seen) > SEEN_LRU:
            self._seen.popitem(last=False)

    async def _handle_text(self, ctx: InboundContext) -> JournalState:
        payload: TextPayload = ctx.payload  # type: ignore[assignment]
        sender = ctx.sender
        if sender is None:
            return rejected("unknown_sender")
        session = ctx.session
        if session is None:
            if sender.type != UserType.CONTACT:
                return rejected("not_contact")
            session = self.get_or_create_direct(sender)
        sender_user_id = sender.id
        if payload.bot_uuid:
            if session.type != SessionType.GROUP:
                return rejected("bot_outside_group")
            bot = self._users.get_by_uuid(payload.bot_uuid)
            members = {m.user_id: m for m in self._sessions.list_members(session.id)}
            if bot is None or bot.host_user_id != sender.id or bot.id not in members:
                return rejected("bot_not_active")
            sender_user_id = bot.id
        message = Message(
            id=self._ids.next_id(), uuid=ctx.envelope.uuid, session_id=session.id, sender_user_id=sender_user_id,
            type=MessageType.TEXT, content=payload.content, reply_to_uuid=payload.reply_to,
            mentions=payload.mentions, status=MessageStatus.RECEIVED, sent_at=ctx.envelope.sent_at,
            received_at=ctx.first_received_at, created_at=utc_now(), updated_at=utc_now(),
        )
        if self._messages.add(message):
            self._sink.emit(MessageChanged(message=message, is_new=True))
            self._sink.emit(SessionChanged(session_id=session.id))
            await self._notify_listeners(session, message)
        return COMPLETED

    # -------------------------------- recovery / waiting -------------------------------- #

    async def _recover(self) -> None:
        count = 0
        async for entry in self._journal.recover():
            count += 1
            try:
                await self._recover_entry(entry)
            except Exception as e:  # noqa: BLE001
                logger.exception("recover {} failed: {}", entry.journal_id, sanitize(e))
        if count:
            logger.info("recovered {} journal entries", count)

    async def _recover_entry(self, entry: JournalEntry) -> None:
        cfg = self._config.broker(entry.incoming.broker)
        if cfg is None or not cfg.enabled or cfg.endpoint != entry.incoming.endpoint:
            logger.warning("journal {} belongs to a removed or changed broker, paused", entry.journal_id)
            return
        now = utc_now()
        state = entry.state
        if state.type == JournalStateType.WAITING_KEY:
            if now - entry.first_received_at > timedelta(hours=cfg.session_expiry_hours, days=1):
                await self._journal.append_state(entry.journal_id, _state(JournalStateType.EXPIRED))
                self._sink.emit(Notice(level="warning", key="notice.waiting_expired"))
                return
        if state.type in (JournalStateType.PENDING_APPROVAL, JournalStateType.DECISION):
            expires = state.expires_at or entry.first_received_at + PENDING_TTL
            if state.type == JournalStateType.PENDING_APPROVAL and now > expires:
                await self._journal.append_state(entry.journal_id, _state(JournalStateType.EXPIRED))
                self._sink.emit(Notice(level="warning", key="notice.request_expired"))
                return
        prior = None if state.type == JournalStateType.RECEIVED else state
        await self._process(entry.incoming, entry.journal_id, entry.first_received_at, prior)

    async def retry_waiting(self, group_uuid: str) -> None:
        waiting = self._waiting.pop(group_uuid, {})
        for journal_id, (incoming, first_received_at) in waiting.items():
            await self._process(incoming, journal_id, first_received_at,
                                _state(JournalStateType.WAITING_KEY, group_uuid=group_uuid))

    # -------------------------------- pending approvals -------------------------------- #

    def register_pending(self, request: PendingRequest, ctx: InboundContext) -> None:
        self._pending[request.request_uuid] = (request, ctx)
        self._sink.emit(PendingRequestsChanged(requests=self.list_pending()))

    def get_pending(self, request_uuid: str) -> tuple[PendingRequest, InboundContext] | None:
        return self._pending.get(request_uuid)

    def list_pending(self) -> list[PendingRequest]:
        return [p for p, _ in self._pending.values()]

    async def resolve_pending(self, request_uuid: str, state: JournalState) -> None:
        item = self._pending.get(request_uuid)
        if item is None:
            return
        request, _ = item
        await self._journal.append_state(request.journal_id, state)
        if state.type in TERMINAL_STATES:
            self._pending.pop(request_uuid, None)
            self._sink.emit(PendingRequestsChanged(requests=self.list_pending()))

    # -------------------------------- sessions & sending --------------------------------#

    def get_or_create_direct(self, peer: User) -> Session:
        session_uuid = direct_session_uuid(self._me.uuid, peer.uuid)
        session = self._sessions.get_by_uuid(session_uuid)
        if session is not None:
            if session.broker != peer.broker:
                session.broker = peer.broker
                self._sessions.save(session)
            return session
        now = utc_now()
        session = Session(id=self._ids.next_id(), uuid=session_uuid, type=SessionType.DIRECT,
                          status=SessionStatus.ACTIVE, broker=peer.broker, owner_user_id=self._me.id,
                          peer_user_id=peer.id, created_at=now, updated_at=now)
        self._sessions.save(session)
        self._sink.emit(SessionChanged(session_id=session.id))
        return session

    def activate_direct(self, peer: User) -> Session:
        session_uuid = direct_session_uuid(self._me.uuid, peer.uuid)
        session = self._sessions.get_by_uuid(session_uuid)
        if session is not None:
            was_inactive = session.status != SessionStatus.ACTIVE
            changed = was_inactive or session.broker != peer.broker
            if was_inactive:
                session.status = SessionStatus.ACTIVE
                session.psk_enabled = False
                self._keystore.set_psk(session.uuid, None)
            session.broker = peer.broker
            if changed:
                self._sessions.save(session)
            if was_inactive:
                self.add_system_message(session.id, "system.contact_readded", name=peer.display_name)
                self._sink.emit(SessionChanged(session_id=session.id))
            return session
        return self.get_or_create_direct(peer)

    def _require_session(self, session_id: int) -> Session:
        session = self._sessions.get(session_id)
        if session is None:
            raise DomainError("error.session_not_found")
        return session

    async def send_text(self, session_id: int, content: str, mentions: list[str] | None = None,
                        reply_to: str | None = None, bot_uuid: str | None = None) -> Message:
        session = self._require_session(session_id)
        if session.type == SessionType.AI:
            raise DomainError("error.use_bot_service")
        local_group = session.is_local_ai_group
        if not local_group and not session.psk_enabled:
            raise DomainError("error.psk_required")
        if session.status != SessionStatus.ACTIVE:
            raise DomainError("error.session_inactive")
        content = content.strip("\n")
        if not content.strip():
            raise DomainError("error.empty_message")
        limit = None if local_group else self._text_limit(session)
        if limit is not None and len(content.encode()) > limit:
            raise DomainError("error.text_too_long")
        sender_id = self._me.id
        if bot_uuid:
            bot = self._users.get_by_uuid(bot_uuid)
            if bot is None or bot.host_user_id != self._me.id:
                raise DomainError("error.bot_not_found")
            sender_id = bot.id
        now = utc_now()
        status = MessageStatus.SENT if local_group else MessageStatus.SENDING
        message = Message(id=self._ids.next_id(), uuid=new_message_uuid(), session_id=session.id,
                          sender_user_id=sender_id, type=MessageType.TEXT, content=content,
                          reply_to_uuid=reply_to, mentions=mentions or [], status=status,
                          sent_at=now, created_at=now, updated_at=now)
        self._messages.add(message)
        self._sink.emit(MessageChanged(message=message, is_new=True))
        if not local_group:
            await self._deliver(session, message, bot_uuid)
        if session.type == SessionType.GROUP and bot_uuid is None:
            await self._notify_listeners(session, message)
        return message

    def _text_limit(self, session: Session) -> int | None:
        """明文字节上限；加密和 base64 后约放大 4/3，另留出信封开销。"""
        if not self._broker.is_connected(session.broker):
            return None
        return (self._broker.max_packet_size(session.broker or "") - TEXT_OVERHEAD) * 3 // 4

    async def _notify_listeners(self, session: Session, message: Message) -> None:
        for listener in self._listeners:
            try:
                await listener(session, message)
            except Exception as e:  # noqa: BLE001
                logger.error("message listener failed: {}", sanitize(e))

    async def deliver(self, message_id: int, truncate_suffix: str | None = None) -> Message:
        message = self._messages.get(message_id)
        if message is None or message.type != MessageType.TEXT:
            raise DomainError("error.cannot_resend")
        session = self._require_session(message.session_id)
        if session.type == SessionType.AI:
            raise DomainError("error.use_bot_service")
        if session.status != SessionStatus.ACTIVE:
            raise DomainError("error.session_inactive")
        if session.is_local_ai_group:
            message.sent_at = utc_now()
            message.status = MessageStatus.RECEIVED
            self._messages.update(message)
            self._sink.emit(MessageChanged(message=message, is_new=False))
            return message
        limit = self._text_limit(session)
        if limit is not None and len(message.content.encode()) > limit:
            if truncate_suffix is None:
                raise DomainError("error.text_too_long")
            keep = limit - len(truncate_suffix.encode()) - 2
            message.content = message.content.encode()[:keep].decode(errors="ignore") + "\n\n" + truncate_suffix
        sender = self._users.get(message.sender_user_id)
        bot_uuid = sender.uuid if sender is not None and sender.type == UserType.BOT else None
        message.sent_at = utc_now()
        message.status = MessageStatus.SENDING
        self._messages.update(message)
        self._sink.emit(MessageChanged(message=message, is_new=False))
        await self._deliver(session, message, bot_uuid)
        return message

    async def _deliver(self, session: Session, message: Message, bot_uuid: str | None = None) -> None:
        payload = TextPayload(content=message.content, mentions=message.mentions, reply_to=message.reply_to_uuid,
                              bot_uuid=bot_uuid)
        try:
            if session.type == SessionType.DIRECT:
                peer = self._users.get(session.peer_user_id or 0)
                if peer is None:
                    raise DomainError("error.session_not_found")
                await self._messenger.send_direct(peer, EnvelopeType.TEXT, payload, envelope_uuid=message.uuid,
                                                  sent_at=message.sent_at)
            else:
                await self._messenger.send_group(session, EnvelopeType.TEXT, payload, envelope_uuid=message.uuid,
                                                 sent_at=message.sent_at)
            message.status = MessageStatus.SENT
        except (DomainError, ValueError):
            message.status = MessageStatus.FAILED
            logger.warning("message delivery failed: {}", message.uuid)
            raise
        finally:
            self._messages.update(message)
            self._sink.emit(MessageChanged(message=message, is_new=False))

    async def resend(self, message_id: int) -> Message:
        message = self._messages.get(message_id)
        if message is None or message.status != MessageStatus.FAILED or message.type != MessageType.TEXT:
            raise DomainError("error.cannot_resend")
        session = self._require_session(message.session_id)
        bot = self._users.get(message.sender_user_id)
        bot_uuid = bot.uuid if bot is not None and bot.type == UserType.BOT else None
        message.sent_at = utc_now()
        message.status = MessageStatus.SENDING
        self._messages.update(message)
        self._sink.emit(MessageChanged(message=message, is_new=False))
        await self._deliver(session, message, bot_uuid)
        return message

    def add_system_message(self, session_id: int, key: str, notify: bool = True, **params: str) -> Message:
        now = utc_now()
        content = json.dumps({"key": key, "params": params}, ensure_ascii=False)
        message = Message(id=self._ids.next_id(), uuid=new_message_uuid(), session_id=session_id,
                          sender_user_id=self._me.id, type=MessageType.SYSTEM, content=content,
                          status=MessageStatus.RECEIVED, sent_at=now, received_at=now, created_at=now,
                          updated_at=now)
        self._messages.add(message)
        if notify:
            self._sink.emit(MessageChanged(message=message, is_new=True))
        return message

    def list_messages(self, session_id: int, before_id: int | None = None, limit: int = 50) -> list[Message]:
        return self._messages.list_recent(session_id, limit, before_id)

    def list_messages_until(self, session_id: int, target_message_id: int, min_limit: int = 50) -> list[Message]:
        return self._messages.list_until(session_id, target_message_id, min_limit)

    def delete_local_message(self, message_id: int) -> None:
        message = self._messages.get(message_id)
        if message is None:
            raise DomainError("error.message_not_found")
        if self._messages.delete(message_id):
            self._sink.emit(MessageDeleted(session_id=message.session_id, message_id=message_id))
            self._sink.emit(SessionChanged(session_id=message.session_id))

    def set_pinned(self, session_id: int, pinned: bool) -> None:
        session = self._require_session(session_id)
        if session.pinned == pinned:
            return
        session.pinned = pinned
        self._sessions.save(session)
        self._sink.emit(SessionChanged(session_id=session_id))

    def set_notify_mode(self, session_id: int, mode: NotifyMode) -> None:
        session = self._require_session(session_id)
        if session.notify_mode == mode:
            return
        session.notify_mode = mode
        self._sessions.save(session)
        self._sink.emit(SessionChanged(session_id=session_id))

    def session_activity(self) -> dict[int, SessionActivity]:
        return self._messages.session_activity(self._me.id, self._me.uuid)

    def mark_read(self, session_id: int, message_id: int) -> None:
        session = self._sessions.get(session_id)
        if session is None:
            return
        if session.last_read_message_id is None or message_id > session.last_read_message_id:
            session.last_read_message_id = message_id
            self._sessions.save(session)

    def unread_count(self, session_id: int) -> int:
        session = self._sessions.get(session_id)
        if session is None:
            return 0
        return self._messages.count_unread(session_id, session.last_read_message_id, self._me.id)

    async def set_psk(self, session_id: int, psk: bytes | None) -> None:
        session = self._require_session(session_id)
        if session.type == SessionType.AI or session.is_local_ai_group:
            raise DomainError("error.psk_not_supported")
        if psk is None:
            await self._disable_psk(session)
            return
        self._keystore.set_psk(session.uuid, psk)
        session.psk_enabled = True
        self._sessions.save(session)
        self.add_system_message(session.id, "system.psk_saved")
        if await self._send_probe(session, EnvelopeType.PING):
            self.add_system_message(session.id, "system.psk_ping_sent")
        else:
            self.add_system_message(session.id, "system.psk_ping_failed")
        self._sink.emit(SessionChanged(session_id=session.id))

    async def _disable_psk(self, session: Session) -> None:
        if not session.psk_enabled and self._keystore.get_psk(session.uuid) is None:
            return
        notified = await self._send_psk_off(session)
        self._forget_psk(session, remote=False)
        if not notified:
            raise DomainError("error.psk_peer_not_notified")

    async def _send_psk_off(self, session: Session) -> bool:
        """用尚未停用的密钥发出停用通知。失败时本机仍会停用。"""
        try:
            if session.type == SessionType.DIRECT:
                peer = self._users.get(session.peer_user_id or 0)
                if peer is None:
                    return False
                await self._messenger.send_direct(peer, EnvelopeType.PSK_OFF, EmptyPayload())
            else:
                await self._messenger.send_group(session, EnvelopeType.PSK_OFF, EmptyPayload())
        except (DomainError, ValueError) as e:
            logger.error("psk disable notify failed: {}", sanitize(e))
            return False
        return True

    async def _send_probe(self, session: Session, envelope_type: EnvelopeType) -> bool:
        try:
            if session.type == SessionType.DIRECT:
                peer = self._users.get(session.peer_user_id or 0)
                if peer is None:
                    return False
                await self._messenger.send_direct(peer, envelope_type, EmptyPayload())
            else:
                await self._messenger.send_group(session, envelope_type, EmptyPayload())
        except (DomainError, ValueError) as e:
            logger.error("key probe send failed: {}", sanitize(e))
            return False
        return True

    def _forget_psk(self, session: Session, remote: bool) -> None:
        self._keystore.set_psk(session.uuid, None)
        session.psk_enabled = False
        self._sessions.save(session)
        key = "system.psk_disabled_remote" if remote else "system.psk_disabled"
        self.add_system_message(session.id, key)
        self._sink.emit(SessionChanged(session_id=session.id))

    def _confirm_psk(self, session: Session) -> None:
        if self._keystore.psk_confirmed(session.uuid):
            return
        self._keystore.set_psk_confirmed(session.uuid, True)
        self._sink.emit(SessionChanged(session_id=session.id))

    def _session_of(self, ctx: InboundContext) -> Session | None:
        if ctx.session is not None:
            return ctx.session
        if ctx.sender is None or ctx.sender.type != UserType.CONTACT:
            return None
        return self.get_or_create_direct(ctx.sender)

    async def _handle_psk_off(self, ctx: InboundContext) -> JournalState:
        session = self._session_of(ctx)
        if session is None:
            return rejected("not_contact")
        if session.psk_enabled or self._keystore.get_psk(session.uuid) is not None:
            self._forget_psk(session, remote=True)
            name = ctx.sender.display_name if ctx.sender else (session.name or "-")
            self._sink.emit(Notice(key="notice.psk_disabled", params={"name": name}))
        return COMPLETED

    async def _handle_ping(self, ctx: InboundContext) -> JournalState:
        session = self._session_of(ctx)
        if session is None or not session.psk_enabled:
            return rejected("psk_off")
        self._confirm_psk(session)
        sent = await self._send_probe(session, EnvelopeType.PONG)
        self.add_system_message(session.id, "system.psk_pong_sent" if sent else "system.psk_pong_failed")
        return COMPLETED

    async def _handle_pong(self, ctx: InboundContext) -> JournalState:
        session = self._session_of(ctx)
        if session is None or not session.psk_enabled:
            return rejected("psk_off")
        self._confirm_psk(session)
        self.add_system_message(session.id, "system.psk_pong")
        return COMPLETED
