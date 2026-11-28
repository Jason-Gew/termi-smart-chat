import asyncio
import hashlib
import math
import mimetypes
import ntpath
import os
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from loguru import logger

from termi_smart_chat.config.app_config import AppConfig
from termi_smart_chat.model.events import MessageChanged, SessionChanged, TransferChanged
from termi_smart_chat.model.exception import BrokerRejected, DomainError
from termi_smart_chat.model.file_transfer import FileTransfer, TransferDirection, TransferStatus
from termi_smart_chat.model.journal import JournalState, JournalStateType
from termi_smart_chat.model.message import CLIENT_MAX_PACKET, EnvelopeType, FileAckPayload, FileCancelPayload, \
    FileChunkPayload, FileCompletePayload, FilePayload, Message, MessageStatus, MessageType
from termi_smart_chat.model.sessions import Session, SessionStatus, SessionType
from termi_smart_chat.model.user_meta import User, UserType
from termi_smart_chat.repository.base import FileTransferRepository, MessageRepository, SessionRepository, \
    UserRepository
from termi_smart_chat.service.base import QUOTA_EXCEEDED, BrokerManager, ChatService, EnvelopeHandler, EventSink, \
    FileService, InboundContext, Messenger
from termi_smart_chat.util.id_generator import Snowflake, new_message_uuid, new_uuid4
from termi_smart_chat.util.logging import sanitize
from termi_smart_chat.util.open_path import open_path
from termi_smart_chat.util.time import utc_now

MAX_CHUNK = 256 * 1024
ENVELOPE_RESERVE = 4 * 1024
CHUNK_PACE = 0.2
# 当前片被配额或超时拒绝后的退避。第 7 次仍失败则放弃这一片。
CHUNK_RETRY_DELAYS = (1, 2, 4, 8, 16, 30)
RECEIVE_TIMEOUT = timedelta(seconds=120)
FIRST_ACK_TIMEOUT = 30.0
ACK_IDLE_TIMEOUT = 30.0
UNSAFE_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f\x7f]')
_MAX_FILE_NAME_BYTES = 240  # 为临时文件的 .part 后缀留出空间。
_OPEN = frozenset({TransferStatus.SENDING, TransferStatus.RECEIVING, TransferStatus.STALLED})


def safe_file_name(name: str) -> str:
    base = name.replace("\\", "/").rsplit("/", 1)[-1]
    base = UNSAFE_CHARS.sub("_", base).strip(" .")
    if not base:
        base = "file"
    if len(base) > 120 or len(base.encode("utf-8")) > _MAX_FILE_NAME_BYTES:
        stem, dot, ext = base.rpartition(".")
        suffix = dot + ext if dot and len(ext) < 20 else ""
        stem = (stem if suffix else base)[:120 - len(suffix)]
        byte_limit = _MAX_FILE_NAME_BYTES - len(suffix.encode("utf-8"))
        base = (stem.encode("utf-8")[:byte_limit].decode("utf-8", errors="ignore") + suffix).rstrip(" .")
    return "_" + base if ntpath.isreserved(base) else base


def chunk_size_for(max_packet: int) -> int:
    """明文分片上限。data 进 JSON 时 base64 一次，密文进信封时再 base64 一次，膨胀约 16/9。"""
    room = min(max_packet, CLIENT_MAX_PACKET) - ENVELOPE_RESERVE
    if room < 16:
        return 1
    return max(1, min(MAX_CHUNK, room * 9 // 16))


def pack_chunk_bits(indexes: set[int], count: int) -> bytes:
    """bit i 表示第 i 片。"""
    if count <= 0:
        return b""
    buf = bytearray((count + 7) // 8)
    for index in indexes:
        if 0 <= index < count:
            buf[index >> 3] |= 1 << (index & 7)
    return bytes(buf)


def unpack_chunk_bits(blob: bytes | None, count: int) -> set[int]:
    if not blob or count <= 0:
        return set()
    found: set[int] = set()
    for index in range(count):
        byte = index >> 3
        if byte < len(blob) and blob[byte] & (1 << (index & 7)):
            found.add(index)
    return found


def part_path_for(final: Path) -> Path:
    return final.with_name(final.name + ".part")


async def publish_with_retry(send: Callable[[], Awaitable[None]], *, pace: float,
                             sleep: Callable[[float], Awaitable[None]] = asyncio.sleep) -> float:
    """发送一次。配额超出或应答超时则退避重试，配额拒绝后加大后续发送的间隔。"""
    attempt = 0
    while True:
        try:
            await send()
            return pace
        except BrokerRejected as e:
            if not e.retryable or attempt >= len(CHUNK_RETRY_DELAYS):
                raise
            wait = CHUNK_RETRY_DELAYS[attempt]
            attempt += 1
            if e.code == QUOTA_EXCEEDED:
                pace = wait
            logger.warning("publish rejected ({}); retry in {}s", sanitize(e.reason), wait)
            await sleep(wait)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while block := f.read(1024 * 1024):
            h.update(block)
    return h.hexdigest()


def _read_chunk(path: Path, offset: int, size: int) -> bytes:
    with open(path, "rb") as f:
        f.seek(offset)
        return f.read(size)


def _write_chunk(path: Path, offset: int, data: bytes) -> None:
    with open(path, "r+b") as f:
        f.seek(offset)
        f.write(data)


def _completed(reason: str | None = None) -> JournalState:
    return JournalState(type=JournalStateType.COMPLETED, reason=reason)


def _rejected(reason: str) -> JournalState:
    return JournalState(type=JournalStateType.REJECTED, reason=reason)


@dataclass
class _Receiving:
    transfer: FileTransfer
    session_id: int
    sender_id: int
    part_path: Path
    final_path: Path
    received: set[int] = field(default_factory=set)
    last_at: datetime = field(default_factory=utc_now)
    since_ack: int = 0


@dataclass
class _Outgoing:
    transfer: FileTransfer
    message: Message
    session_id: int
    path: Path
    acked: set[int] = field(default_factory=set)
    inflight: set[int] = field(default_factory=set)
    credit: int = 20
    pace: float = field(default_factory=lambda: CHUNK_PACE)
    updated: asyncio.Event = field(default_factory=asyncio.Event)
    saw_ack: bool = False
    complete: bool = False
    pump: asyncio.Task | None = None


class MqttFileService(FileService, EnvelopeHandler):

    def __init__(self, me: User, config: AppConfig, file_dir: Path, users: UserRepository,
                 sessions: SessionRepository, messages: MessageRepository, transfers: FileTransferRepository,
                 broker: BrokerManager, messenger: Messenger, chat: ChatService, sink: EventSink,
                 ids: Snowflake) -> None:
        self._me = me
        self._config = config
        self._file_dir = file_dir
        self._users = users
        self._sessions = sessions
        self._messages = messages
        self._transfers = transfers
        self._broker = broker
        self._messenger = messenger
        self._chat = chat
        self._sink = sink
        self._ids = ids
        self._receiving: dict[str, _Receiving] = {}
        self._outgoing: dict[str, _Outgoing] = {}
        self._broker.add_connect_listener(self._on_broker_connected)

    def _credit(self, session: Session) -> int:
        cfg = self._config.broker(session.broker)
        return cfg.receive_maximum if cfg is not None else 20

    # ---------------------------------------------------------------- send

    async def _send(self, session: Session, envelope_type: EnvelopeType, payload, envelope_uuid: str | None = None,
                    sent_at: datetime | None = None) -> None:
        if session.type != SessionType.DIRECT:
            raise DomainError("error.group_file_unsupported")
        peer = self._users.get(session.peer_user_id or 0)
        if peer is None:
            raise DomainError("error.session_not_found")
        await self._messenger.send_direct(peer, envelope_type, payload, envelope_uuid=envelope_uuid, sent_at=sent_at)

    async def send_file(self, session_id: int, path: Path) -> Message:
        session = self._sessions.get(session_id)
        if session is None or session.type == SessionType.AI:
            raise DomainError("error.session_not_found")
        if session.type == SessionType.GROUP:
            raise DomainError("error.group_file_unsupported")
        if not session.psk_enabled:
            raise DomainError("error.psk_required")
        if session.status != SessionStatus.ACTIVE:
            raise DomainError("error.session_inactive")
        path = path.expanduser()
        if not path.is_file():
            raise DomainError("error.file_not_found", path=path)
        size = path.stat().st_size
        limit = self._config.app.max_file_mb * 1024 * 1024
        if size > limit:
            raise DomainError("error.file_too_large", max=self._config.app.max_file_mb)
        if not self._broker.is_connected(session.broker):
            raise DomainError("error.broker_unavailable", broker=session.broker or "-")
        sha = await asyncio.to_thread(_sha256_file, path)
        mime = mimetypes.guess_type(path.name)[0]
        chunk = chunk_size_for(self._broker.max_packet_size(session.broker or ""))
        count = math.ceil(size / chunk) if chunk else 0
        now = utc_now()
        message = Message(id=self._ids.next_id(), uuid=new_message_uuid(), session_id=session.id,
                          sender_user_id=self._me.id,
                          type=MessageType.IMAGE if mime and mime.startswith("image/") else MessageType.FILE,
                          content=path.name, status=MessageStatus.SENDING, sent_at=now, created_at=now,
                          updated_at=now)
        self._messages.add(message)
        transfer = FileTransfer(id=self._ids.next_id(), uuid=new_uuid4(), message_id=message.id,
                                direction=TransferDirection.SEND, file_name=path.name, mime_type=mime,
                                size_bytes=size, sha256=sha, chunk_size=chunk, chunk_count=count,
                                local_path=str(path.resolve()), status=TransferStatus.SENDING, created_at=now,
                                updated_at=now)
        self._transfers.save(transfer)
        state = _Outgoing(transfer=transfer, message=message, session_id=session.id, path=path.resolve(),
                          credit=self._credit(session))
        self._outgoing[transfer.uuid] = state
        state.pump = asyncio.current_task()
        self._sink.emit(MessageChanged(message=message, is_new=True))
        self._sink.emit(TransferChanged(transfer=transfer))
        logger.info("send file {} bytes in {} chunks of {}", size, count, chunk)
        try:
            await self._publish_offer(state, session)
            await self._pump(state, first_ack=True)
        except asyncio.CancelledError:
            if state.transfer.status != TransferStatus.CANCELLED:
                self._fail_send(state, DomainError("error.file_cancelled"))
            raise
        except (DomainError, OSError, ValueError) as e:
            if state.transfer.status != TransferStatus.CANCELLED:
                self._fail_send(state, e)
            raise
        finally:
            if state.pump is asyncio.current_task():
                state.pump = None
            self._persist_send(state)
        return state.message

    async def _publish_offer(self, state: _Outgoing, session: Session) -> None:
        transfer, message = state.transfer, state.message
        state.pace = await publish_with_retry(lambda: self._send(
            session, EnvelopeType.FILE, FilePayload(
                file_uuid=transfer.uuid, name=transfer.file_name, mime_type=transfer.mime_type,
                size_bytes=transfer.size_bytes, sha256=transfer.sha256, chunk_size=transfer.chunk_size,
                chunk_count=transfer.chunk_count), envelope_uuid=message.uuid, sent_at=message.sent_at),
            pace=state.pace)

    async def _pump(self, state: _Outgoing, *, first_ack: bool) -> None:
        if first_ack and not state.saw_ack:
            pending = state.updated.is_set()
            state.updated.clear()
            if not pending:
                try:
                    await asyncio.wait_for(state.updated.wait(), FIRST_ACK_TIMEOUT)
                except TimeoutError:
                    raise DomainError("error.file_ack_timeout") from None
        while not state.complete:
            await self._send_available(state)
            if state.complete:
                return
            pending = state.updated.is_set()
            state.updated.clear()
            if pending:
                continue
            try:
                await asyncio.wait_for(state.updated.wait(), ACK_IDLE_TIMEOUT)
            except TimeoutError:
                if not state.saw_ack:
                    raise DomainError("error.file_ack_timeout") from None
                logger.info("file send paused for resume: {}", state.transfer.uuid)
                return

    async def _send_available(self, state: _Outgoing) -> None:
        session = self._sessions.get(state.session_id)
        if session is None:
            raise DomainError("error.session_not_found")
        transfer = state.transfer
        missing = [i for i in range(transfer.chunk_count) if i not in state.acked and i not in state.inflight]
        room = max(0, state.credit - len(state.inflight))
        for index in missing[:room]:
            if state.pace:
                await asyncio.sleep(state.pace)
            state.inflight.add(index)
            try:
                data = await asyncio.to_thread(_read_chunk, state.path, index * transfer.chunk_size,
                                               transfer.chunk_size)
                state.pace = await publish_with_retry(lambda index=index, data=data: self._send(
                    session, EnvelopeType.FILE_CHUNK,
                    FileChunkPayload(file_uuid=transfer.uuid, index=index, data=data)), pace=state.pace)
            except BaseException:
                state.inflight.discard(index)
                raise

    def _apply_remote_bits(self, state: _Outgoing, payload: FileAckPayload) -> None:
        transfer = state.transfer
        session = self._sessions.get(state.session_id)
        own = self._credit(session) if session is not None else payload.credit
        acked = unpack_chunk_bits(payload.received_bits, transfer.chunk_count)
        state.acked = acked
        state.inflight -= acked
        state.credit = max(1, min(payload.credit, own))
        state.saw_ack = True
        transfer.received_bits = pack_chunk_bits(acked, transfer.chunk_count)
        transfer.done_chunks = len(acked)
        if transfer.status == TransferStatus.STALLED:
            transfer.status = TransferStatus.SENDING
        self._transfers.save(transfer)
        self._sink.emit(TransferChanged(transfer=transfer))
        state.updated.set()

    def _fail_send(self, state: _Outgoing, error: BaseException) -> None:
        reason = getattr(error, "reason", None)
        logger.error("send file failed: {}{}", sanitize(getattr(error, "error_code", error)),
                     f" ({sanitize(reason)})" if reason else "")
        if state.transfer.status != TransferStatus.DONE:
            state.transfer.status = TransferStatus.FAILED
            state.message.status = MessageStatus.FAILED
        self._outgoing.pop(state.transfer.uuid, None)

    def _persist_send(self, state: _Outgoing) -> None:
        self._transfers.save(state.transfer)
        self._messages.update(state.message)
        self._sink.emit(TransferChanged(transfer=state.transfer))
        self._sink.emit(MessageChanged(message=state.message, is_new=False))

    def _adopt_send(self, file_uuid: str) -> _Outgoing | None:
        existing = self._outgoing.get(file_uuid)
        if existing is not None:
            return existing
        transfer = self._transfers.get_by_uuid(file_uuid)
        if transfer is None or transfer.direction != TransferDirection.SEND or transfer.status not in _OPEN:
            return None
        message = self._messages.get(transfer.message_id)
        if message is None:
            return None
        session = self._sessions.get(message.session_id)
        if session is None or session.type != SessionType.DIRECT:
            return None
        state = _Outgoing(transfer=transfer, message=message, session_id=session.id, path=Path(transfer.local_path),
                          acked=unpack_chunk_bits(transfer.received_bits, transfer.chunk_count),
                          credit=self._credit(session))
        self._outgoing[file_uuid] = state
        return state

    def _ensure_pump(self, state: _Outgoing) -> None:
        if state.complete or state.transfer.status == TransferStatus.DONE:
            return
        if state.pump is not None and not state.pump.done():
            state.updated.set()
            return
        state.pump = asyncio.create_task(self._resume_pump(state), name=f"file-{state.transfer.uuid}")

    async def _resume_pump(self, state: _Outgoing) -> None:
        try:
            await self._pump(state, first_ack=False)
        except asyncio.CancelledError:
            return
        except (DomainError, OSError, ValueError) as e:
            if state.transfer.status != TransferStatus.CANCELLED:
                self._fail_send(state, e)
        finally:
            if state.pump is asyncio.current_task():
                state.pump = None
            self._persist_send(state)

    async def cancel_transfer(self, message_id: int) -> None:
        transfer = self._transfers.get_by_message(message_id)
        message = self._messages.get(message_id)
        if transfer is None or transfer.status not in _OPEN:
            raise DomainError("error.cannot_cancel_transfer")
        await self._abort_transfer(transfer, message, notify_peer=True)

    async def cancel_session_transfers(self, session_id: int) -> None:
        for transfer in self._transfers.list_by_session(session_id):
            if transfer.status in _OPEN:
                message = self._messages.get(transfer.message_id)
                await self._abort_transfer(transfer, message, notify_peer=False)

    async def _abort_transfer(self, transfer: FileTransfer, message: Message | None, *, notify_peer: bool) -> None:
        if transfer.direction == TransferDirection.SEND:
            state = self._outgoing.pop(transfer.uuid, None)
            if state is not None:
                state.complete = True
                state.transfer.status = TransferStatus.CANCELLED
                state.message.status = MessageStatus.FAILED
                state.updated.set()
                pump = state.pump
                if pump is not None and not pump.done() and pump is not asyncio.current_task():
                    pump.cancel()
            transfer.status = TransferStatus.CANCELLED
            if message is not None:
                message.status = MessageStatus.FAILED
                self._messages.update(message)
                self._sink.emit(MessageChanged(message=message, is_new=False))
        else:
            recv = self._receiving.pop(transfer.uuid, None)
            part = recv.part_path if recv is not None else part_path_for(Path(transfer.local_path))
            await asyncio.to_thread(part.unlink, missing_ok=True)
            transfer.status = TransferStatus.CANCELLED
        self._transfers.save(transfer)
        self._sink.emit(TransferChanged(transfer=transfer))
        if notify_peer and message is not None:
            session = self._sessions.get(message.session_id)
            if session is not None and session.type == SessionType.DIRECT and self._broker.is_connected(session.broker):
                try:
                    await self._send(session, EnvelopeType.FILE_CANCEL, FileCancelPayload(file_uuid=transfer.uuid))
                except (DomainError, OSError, ValueError) as e:
                    logger.debug("file cancel notify failed: {}", sanitize(e))

    def launch_file(self, message_id: int) -> None:
        transfer = self._transfers.get_by_message(message_id)
        if transfer is None or transfer.status != TransferStatus.DONE:
            raise DomainError("error.file_not_ready")
        path = Path(transfer.local_path)
        if not path.is_file():
            raise DomainError("error.file_not_found", path=path)
        try:
            open_path(path)
        except OSError as e:
            raise DomainError("error.file_open_failed", path=path) from e

    # ---------------------------------------------------------------- receive

    def handled_types(self) -> frozenset[EnvelopeType]:
        return frozenset({
            EnvelopeType.FILE, EnvelopeType.FILE_CHUNK,
            EnvelopeType.FILE_ACK, EnvelopeType.FILE_RESUME, EnvelopeType.FILE_COMPLETE, EnvelopeType.FILE_CANCEL,
        })

    async def handle(self, ctx: InboundContext) -> JournalState:
        if ctx.session is not None and ctx.session.type == SessionType.GROUP:
            logger.info("ignore group file envelope {}", ctx.envelope.type)
            return _rejected("group_file")
        kind = ctx.envelope.type
        if kind == EnvelopeType.FILE:
            return await self._on_file(ctx)
        if kind == EnvelopeType.FILE_CHUNK:
            return await self._on_chunk(ctx)
        if kind == EnvelopeType.FILE_COMPLETE:
            return await self._on_complete(ctx)
        if kind == EnvelopeType.FILE_CANCEL:
            return await self._on_cancel(ctx)
        return await self._on_progress(ctx)

    async def _on_file(self, ctx: InboundContext) -> JournalState:
        payload: FilePayload = ctx.payload  # type: ignore[assignment]
        sender = ctx.sender
        if sender is None:
            return _rejected("unknown_sender")
        session = ctx.session
        if session is None:
            if sender.type != UserType.CONTACT:
                return _rejected("not_contact")
            session = self._chat.get_or_create_direct(sender)
        if session.type != SessionType.DIRECT:
            return _rejected("group_file")
        if self._transfers.get_by_uuid(payload.file_uuid) is not None \
                or self._messages.get_by_uuid(ctx.envelope.uuid) is not None:
            return _completed("duplicate")
        expected = math.ceil(payload.size_bytes / payload.chunk_size) if payload.chunk_size else 0
        if payload.size_bytes > 100 * 1024 * 1024 or payload.chunk_count != expected:
            return _rejected("invalid_file")
        name = safe_file_name(payload.name)
        folder = self._file_dir / payload.file_uuid.replace("/", "_")
        final_path = folder / name
        part = part_path_for(final_path)
        await asyncio.to_thread(folder.mkdir, parents=True, exist_ok=True)
        await asyncio.to_thread(part.write_bytes, b"")
        now = utc_now()
        is_image = bool(payload.mime_type and payload.mime_type.startswith("image/"))
        message = Message(id=self._ids.next_id(), uuid=ctx.envelope.uuid, session_id=session.id,
                          sender_user_id=sender.id, type=MessageType.IMAGE if is_image else MessageType.FILE,
                          content=name, status=MessageStatus.RECEIVED, sent_at=ctx.envelope.sent_at,
                          received_at=ctx.first_received_at, created_at=now, updated_at=now)
        self._messages.add(message)
        transfer = FileTransfer(id=self._ids.next_id(), uuid=payload.file_uuid, message_id=message.id,
                                direction=TransferDirection.RECEIVE, file_name=payload.name,
                                mime_type=payload.mime_type, size_bytes=payload.size_bytes, sha256=payload.sha256,
                                chunk_size=payload.chunk_size, chunk_count=payload.chunk_count,
                                local_path=str(final_path), status=TransferStatus.RECEIVING, created_at=now,
                                updated_at=now)
        self._transfers.save(transfer)
        recv = _Receiving(transfer=transfer, session_id=session.id, sender_id=sender.id, part_path=part,
                          final_path=final_path)
        self._receiving[payload.file_uuid] = recv
        logger.info("file receive started: {} bytes", payload.size_bytes)
        self._sink.emit(MessageChanged(message=message, is_new=True))
        self._sink.emit(SessionChanged(session_id=session.id))
        self._sink.emit(TransferChanged(transfer=transfer))
        await self._send_progress(recv, resume=False)
        if payload.chunk_count == 0:
            await self._finish(recv)
        return _completed()

    async def _on_chunk(self, ctx: InboundContext) -> JournalState:
        payload: FileChunkPayload = ctx.payload  # type: ignore[assignment]
        recv = self._receiving.get(payload.file_uuid) or self._bind_stored(payload.file_uuid)
        if recv is None:
            existing = self._transfers.get_by_uuid(payload.file_uuid)
            reason = "duplicate" if existing is not None else "orphan_chunk"
            logger.warning("file chunk {} index {} ignored: {}", payload.file_uuid, payload.index, reason)
            state = JournalStateType.COMPLETED if existing is not None else JournalStateType.REJECTED
            return JournalState(type=state, reason=reason)
        sender = ctx.sender
        if sender is None or sender.id != recv.sender_id:
            logger.warning("file chunk {} index {} ignored: sender_mismatch", payload.file_uuid, payload.index)
            return _rejected("sender_mismatch")
        transfer = recv.transfer
        if payload.index >= transfer.chunk_count or len(payload.data) > transfer.chunk_size:
            logger.warning("file chunk {} index {} ignored: invalid_chunk", payload.file_uuid, payload.index)
            return _rejected("invalid_chunk")
        if payload.index in recv.received:
            recv.last_at = utc_now()
            if transfer.status == TransferStatus.STALLED:
                transfer.status = TransferStatus.RECEIVING
                self._transfers.save(transfer)
                self._sink.emit(TransferChanged(transfer=transfer))
            return _completed("duplicate")
        await asyncio.to_thread(_write_chunk, recv.part_path, payload.index * transfer.chunk_size, payload.data)
        recv.received.add(payload.index)
        recv.last_at = utc_now()
        recv.since_ack += 1
        transfer.received_bits = pack_chunk_bits(recv.received, transfer.chunk_count)
        transfer.done_chunks = len(recv.received)
        if transfer.status == TransferStatus.STALLED:
            transfer.status = TransferStatus.RECEIVING
        self._transfers.save(transfer)
        self._sink.emit(TransferChanged(transfer=transfer))
        if len(recv.received) == transfer.chunk_count:
            await self._finish(recv)
            return _completed()
        session = self._sessions.get(recv.session_id)
        credit = self._credit(session) if session is not None else 20
        if recv.since_ack >= max(1, credit // 2):
            await self._send_progress(recv, resume=False)
            recv.since_ack = 0
        return _completed()

    def _bind_stored(self, file_uuid: str) -> _Receiving | None:
        transfer = self._transfers.get_by_uuid(file_uuid)
        if transfer is None or transfer.direction != TransferDirection.RECEIVE or transfer.status not in _OPEN:
            return None
        message = self._messages.get(transfer.message_id)
        if message is None:
            return None
        session = self._sessions.get(message.session_id)
        if session is None or session.type != SessionType.DIRECT:
            return None
        return self._bind_receive(transfer, message)

    def _bind_receive(self, transfer: FileTransfer, message: Message) -> _Receiving:
        final = Path(transfer.local_path)
        part = part_path_for(final)
        part.parent.mkdir(parents=True, exist_ok=True)
        if not part.exists() and not final.exists():
            part.write_bytes(b"")
            transfer.received_bits = b""
            transfer.done_chunks = 0
            self._transfers.save(transfer)
        received = unpack_chunk_bits(transfer.received_bits, transfer.chunk_count)
        recv = _Receiving(transfer=transfer, session_id=message.session_id, sender_id=message.sender_user_id,
                          part_path=part, final_path=final, received=received,
                          last_at=transfer.updated_at)
        self._receiving[transfer.uuid] = recv
        return recv

    async def _send_progress(self, recv: _Receiving, *, resume: bool) -> None:
        session = self._sessions.get(recv.session_id)
        if session is None or session.type != SessionType.DIRECT:
            return
        payload = FileAckPayload(file_uuid=recv.transfer.uuid, received_bits=recv.transfer.received_bits or b"",
                                 credit=self._credit(session))
        kind = EnvelopeType.FILE_RESUME if resume else EnvelopeType.FILE_ACK
        await self._send(session, kind, payload)

    async def _finish(self, recv: _Receiving) -> None:
        self._receiving.pop(recv.transfer.uuid, None)
        transfer = recv.transfer
        try:
            actual = await asyncio.to_thread(_sha256_file, recv.part_path)
            size = recv.part_path.stat().st_size
            if actual == transfer.sha256 and size == transfer.size_bytes:
                await asyncio.to_thread(os.replace, recv.part_path, recv.final_path)
                transfer.status = TransferStatus.DONE
                transfer.done_chunks = transfer.chunk_count
                logger.info("file receive completed: {} bytes", transfer.size_bytes)
                session = self._sessions.get(recv.session_id)
                if session is not None and session.type == SessionType.DIRECT:
                    await self._send(session, EnvelopeType.FILE_COMPLETE,
                                     FileCompletePayload(file_uuid=transfer.uuid, sha256=transfer.sha256))
            else:
                logger.error("file checksum mismatch")
                transfer.status = TransferStatus.FAILED
        except OSError as e:
            logger.error("finish file failed: {}", sanitize(e))
            transfer.status = TransferStatus.FAILED
        self._transfers.save(transfer)
        self._sink.emit(TransferChanged(transfer=transfer))

    async def _on_progress(self, ctx: InboundContext) -> JournalState:
        payload: FileAckPayload = ctx.payload  # type: ignore[assignment]
        state = self._adopt_send(payload.file_uuid)
        if state is None:
            existing = self._transfers.get_by_uuid(payload.file_uuid)
            if existing is not None and existing.status == TransferStatus.DONE:
                return _completed("duplicate")
            return _rejected("unknown_transfer")
        sender = ctx.sender
        session = self._sessions.get(state.session_id)
        if sender is None or session is None or sender.id != session.peer_user_id:
            return _rejected("sender_mismatch")
        self._apply_remote_bits(state, payload)
        self._ensure_pump(state)
        return _completed()

    async def _on_complete(self, ctx: InboundContext) -> JournalState:
        payload: FileCompletePayload = ctx.payload  # type: ignore[assignment]
        state = self._adopt_send(payload.file_uuid)
        if state is None:
            existing = self._transfers.get_by_uuid(payload.file_uuid)
            if existing is not None and existing.status == TransferStatus.DONE:
                return _completed("duplicate")
            return _rejected("unknown_transfer")
        session = self._sessions.get(state.session_id)
        sender = ctx.sender
        if sender is None or session is None or sender.id != session.peer_user_id:
            return _rejected("sender_mismatch")
        if payload.sha256 != state.transfer.sha256:
            return _rejected("checksum")
        state.complete = True
        state.transfer.status = TransferStatus.DONE
        state.transfer.done_chunks = state.transfer.chunk_count
        state.message.status = MessageStatus.SENT
        logger.info("file send completed: {} bytes", state.transfer.size_bytes)
        self._persist_send(state)
        state.updated.set()
        self._outgoing.pop(payload.file_uuid, None)
        return _completed()

    async def _on_cancel(self, ctx: InboundContext) -> JournalState:
        payload: FileCancelPayload = ctx.payload  # type: ignore[assignment]
        transfer = self._transfers.get_by_uuid(payload.file_uuid)
        if transfer is None:
            return _completed("unknown_transfer")
        message = self._messages.get(transfer.message_id)
        session = self._sessions.get(message.session_id) if message is not None else None
        if ctx.sender is None or session is None or ctx.sender.id != session.peer_user_id:
            return _rejected("sender_mismatch")
        if transfer.status in _OPEN:
            await self._abort_transfer(transfer, message, notify_peer=False)
        return _completed("cancelled")

    async def _restore(self) -> None:
        for transfer in self._transfers.list_resumable():
            message = self._messages.get(transfer.message_id)
            if message is None:
                continue
            session = self._sessions.get(message.session_id)
            if session is None or session.type != SessionType.DIRECT or session.status != SessionStatus.ACTIVE:
                continue
            if transfer.direction == TransferDirection.RECEIVE:
                recv = self._bind_receive(transfer, message)
                if self._broker.is_connected(session.broker):
                    await self._send_progress(recv, resume=True)
            else:
                self._adopt_send(transfer.uuid)

    async def _on_broker_connected(self, broker: str) -> None:
        for recv in list(self._receiving.values()):
            session = self._sessions.get(recv.session_id)
            if (session is None or session.broker != broker or session.status != SessionStatus.ACTIVE
                    or recv.transfer.status == TransferStatus.DONE):
                continue
            try:
                await self._send_progress(recv, resume=True)
            except (DomainError, OSError, ValueError) as e:
                logger.warning("file resume notify failed: {}", sanitize(e))

    def _mark_stale(self) -> None:
        now = utc_now()
        for recv in list(self._receiving.values()):
            transfer = recv.transfer
            if transfer.status != TransferStatus.RECEIVING:
                continue
            if now - recv.last_at > RECEIVE_TIMEOUT:
                transfer.status = TransferStatus.STALLED
                self._transfers.save(transfer)
                self._sink.emit(TransferChanged(transfer=transfer))
                logger.warning("file receive stalled: {}", transfer.uuid)

    async def run(self) -> None:
        await self._restore()
        while True:
            await asyncio.sleep(10)
            self._mark_stale()
