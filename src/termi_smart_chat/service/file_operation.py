import asyncio
import hashlib
import math
import mimetypes
import ntpath
import os
import re
import time
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import BinaryIO, Literal

from loguru import logger

from termi_smart_chat.config.app_config import AppConfig
from termi_smart_chat.config.file_transfer_config import FileTransferConfig
from termi_smart_chat.model.events import MessageChanged, SessionChanged, TransferChanged
from termi_smart_chat.model.exception import BrokerRejected, DomainError
from termi_smart_chat.model.file_transfer import (
    FileTransfer,
    TransferDirection,
    TransferStatus,
    TransferTransport,
)
from termi_smart_chat.model.journal import JournalState, JournalStateType
from termi_smart_chat.model.message import (
    CLIENT_MAX_PACKET,
    MAX_FILE_BYTES,
    EnvelopeType,
    FileAckPayload,
    FileCancelPayload,
    FileChunkPayload,
    FileCompletePayload,
    FileInlinePayload,
    FileP2PAnswerPayload,
    FileP2POfferPayload,
    FilePayload,
    Message,
    MessageStatus,
    MessageType,
)
from termi_smart_chat.model.sessions import Session, SessionStatus, SessionType
from termi_smart_chat.model.user_meta import User, UserType
from termi_smart_chat.repository.base import (
    FileTransferRepository,
    MessageRepository,
    SessionRepository,
    UserRepository,
)
from termi_smart_chat.service.base import (
    QUOTA_EXCEEDED,
    BrokerManager,
    ChatService,
    CryptoService,
    EnvelopeHandler,
    EventSink,
    FileService,
    InboundContext,
    KeyStore,
    Messenger,
)
from termi_smart_chat.service.file_transfer import (
    IceEndpoint,
    P2PTransferError,
    derive_p2p_auth_key,
    gather_ice_endpoint,
    generate_ephemeral_cert,
    receive_file_p2p,
    send_file_p2p,
)
from termi_smart_chat.util.id_generator import Snowflake, new_message_uuid, new_uuid4
from termi_smart_chat.util.logging import sanitize
from termi_smart_chat.util.open_path import open_path
from termi_smart_chat.util.time import utc_now
from termi_smart_chat.util.topics import direct_session_uuid

MAX_CHUNK = 256 * 1024
ENVELOPE_RESERVE = 4 * 1024
MQTT_PUBLISH_CONCURRENCY = 8
# 当前片被配额或超时拒绝后的退避。第 7 次仍失败则放弃这一片。
CHUNK_RETRY_DELAYS = (1, 2, 4, 8, 16, 30)
RECEIVE_TIMEOUT = timedelta(seconds=120)
FIRST_ACK_TIMEOUT = 30.0
ACK_IDLE_TIMEOUT = 30.0
INLINE_COMPLETE_TIMEOUT = 8.0
ACCEPT_WAIT_TIMEOUT = 300.0
P2P_CHUNK_SMALL = 256 * 1024
P2P_CHUNK_LARGE = 1024 * 1024
DB_SAVE_CHUNK_STRIDE = 8
DB_SAVE_INTERVAL_SECONDS = 0.25
UNSAFE_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f\x7f]')
_MAX_FILE_NAME_BYTES = 240  # 为临时文件的 .part 后缀留出空间。
_OPEN = frozenset({
    TransferStatus.PENDING_ACCEPT,
    TransferStatus.SENDING,
    TransferStatus.RECEIVING,
    TransferStatus.STALLED,
})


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


def p2p_chunk_size_for(size_bytes: int) -> int:
    if size_bytes <= 0:
        return 1
    return P2P_CHUNK_LARGE if size_bytes > 10 * 1024 * 1024 else P2P_CHUNK_SMALL


def pack_chunk_bits(indexes: set[int], count: int) -> bytes:
    """bit i 表示第 i 片。"""
    if count <= 0:
        return b""
    buf = bytearray((count + 7) // 8)
    for index in indexes:
        if 0 <= index < count:
            buf[index >> 3] |= 1 << (index & 7)
    return bytes(buf)


def pack_prefix_bits(done_chunks: int, count: int) -> bytes:
    if count <= 0 or done_chunks <= 0:
        return b""
    clamped = min(done_chunks, count)
    buf = bytearray((count + 7) // 8)
    full_bytes, rem = divmod(clamped, 8)
    for i in range(full_bytes):
        buf[i] = 0xFF
    if rem:
        buf[full_bytes] = (1 << rem) - 1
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


async def publish_with_retry(
    send: Callable[[], Awaitable[None]],
    *,
    pace: float,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> float:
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


def _open_binary(path: Path, mode: Literal["rb", "r+b", "w+b"]) -> BinaryIO:
    return path.open(mode)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while block := f.read(1024 * 1024):
            h.update(block)
    return h.hexdigest()


def _read_chunk(path: Path, offset: int, size: int) -> bytes:
    with path.open("rb") as f:
        f.seek(offset)
        return f.read(size)


def _write_chunk_handle(fh: BinaryIO, offset: int, data: bytes) -> None:
    fh.seek(offset)
    fh.write(data)


def _write_inline_atomic(part: Path, final: Path, data: bytes) -> None:
    part.parent.mkdir(parents=True, exist_ok=True)
    part.write_bytes(data)
    os.replace(part, final)


def _message_type_for(mime_type: str | None) -> MessageType:
    return MessageType.IMAGE if mime_type and mime_type.startswith("image/") else MessageType.FILE


def _completed(reason: str | None = None) -> JournalState:
    return JournalState(type=JournalStateType.COMPLETED, reason=reason)


def _rejected(reason: str) -> JournalState:
    return JournalState(type=JournalStateType.REJECTED, reason=reason)


def _cancel_task(task: asyncio.Task | None, *, skip_current: bool = True) -> None:
    if task is None or task.done():
        return
    if skip_current and task is asyncio.current_task():
        return
    task.cancel()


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
    since_save: int = 0
    last_save_mono: float = field(default_factory=time.monotonic)
    fh: BinaryIO | None = None
    io_lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    async def close_fh(self) -> None:
        fh = self.fh
        self.fh = None
        if fh is not None:
            with suppress(OSError):
                await asyncio.to_thread(fh.close)


@dataclass
class _Outgoing:
    transfer: FileTransfer
    message: Message
    session_id: int
    path: Path
    acked: set[int] = field(default_factory=set)
    inflight: set[int] = field(default_factory=set)
    credit: int = 20
    pace: float = 0.0
    updated: asyncio.Event = field(default_factory=asyncio.Event)
    saw_ack: bool = False
    complete: bool = False
    pump: asyncio.Task | None = None


@dataclass
class _P2POutgoing:
    transfer: FileTransfer
    message: Message
    session_id: int
    peer_id: int
    path: Path
    offer_nonce: bytes
    endpoint: IceEndpoint | None = None
    answer: FileP2PAnswerPayload | None = None
    peer_pending_accept: bool = False
    answer_event: asyncio.Event = field(default_factory=asyncio.Event)
    task: asyncio.Task | None = None
    cancelled: bool = False


@dataclass
class _PendingP2POffer:
    transfer: FileTransfer
    message: Message
    session_id: int
    sender_id: int
    payload: FileP2POfferPayload
    part_path: Path
    final_path: Path


@dataclass
class _P2PReceiving:
    transfer: FileTransfer
    message: Message
    session_id: int
    sender_id: int
    part_path: Path
    final_path: Path
    endpoint: IceEndpoint | None = None
    task: asyncio.Task | None = None
    cancelled: bool = False


async def _teardown_p2p(state: _P2POutgoing | _P2PReceiving, *, skip_current: bool = True) -> None:
    state.cancelled = True
    if isinstance(state, _P2POutgoing):
        state.answer_event.set()
    endpoint = state.endpoint
    state.endpoint = None
    if endpoint is not None:
        await endpoint.close()
    _cancel_task(state.task, skip_current=skip_current)


class MqttFileService(FileService, EnvelopeHandler):

    def __init__(
        self,
        me: User,
        config: AppConfig,
        file_dir: Path,
        users: UserRepository,
        sessions: SessionRepository,
        messages: MessageRepository,
        transfers: FileTransferRepository,
        broker: BrokerManager,
        messenger: Messenger,
        chat: ChatService,
        sink: EventSink,
        ids: Snowflake,
        *,
        crypto: CryptoService | None = None,
        keystore: KeyStore | None = None,
    ) -> None:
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
        self._crypto = crypto
        self._keystore = keystore
        self._receiving: dict[str, _Receiving] = {}
        self._outgoing: dict[str, _Outgoing] = {}
        self._p2p_outgoing: dict[str, _P2POutgoing] = {}
        self._p2p_receiving: dict[str, _P2PReceiving] = {}
        self._pending_offers: dict[str, _PendingP2POffer] = {}
        self._broker.add_connect_listener(self._on_broker_connected)

    def _ft_config(self) -> FileTransferConfig:
        cfg = getattr(self._config, "file_transfer", None)
        if isinstance(cfg, FileTransferConfig):
            return cfg
        # 兼容未携带 file_transfer 段的旧测试桩，默认退回纯 MQTT 行为。
        return FileTransferConfig(enabled=False, inline_max_kb=0)

    def _p2p_ready(self) -> bool:
        return self._ft_config().enabled and self._crypto is not None and self._keystore is not None

    def _direct_session_key(self, peer: User) -> bytes:
        crypto, keystore = self._crypto, self._keystore
        assert crypto is not None and keystore is not None
        if not peer.x25519_public:
            raise DomainError("error.peer_unreachable", name=peer.name)
        session_uuid = direct_session_uuid(self._me.uuid, peer.uuid)
        psk = keystore.get_psk(session_uuid)
        return crypto.direct_key(peer.x25519_public, session_uuid, psk)

    def _credit(self, session: Session) -> int:
        cfg = self._config.broker(session.broker)
        return cfg.receive_maximum if cfg is not None else 20

    def _max_file_bytes(self) -> int:
        return min(self._config.app.max_file_mb * 1024 * 1024, MAX_FILE_BYTES)

    def _make_p2p_callbacks(
        self, transfer: FileTransfer
    ) -> tuple[Callable[[TransferTransport], None], Callable[[int, float | None], None]]:
        def _on_connected(tr: TransferTransport) -> None:
            if transfer.transport != tr:
                transfer.transport = tr
                self._transfers.save(transfer)
                self._sink.emit(TransferChanged(transfer=transfer))

        def _on_progress(bytes_done: int, speed_bps: float | None) -> None:
            done = min(transfer.chunk_count, bytes_done // transfer.chunk_size) if transfer.chunk_size else 0
            if bytes_done >= transfer.size_bytes:
                done = transfer.chunk_count
            transfer.done_chunks = done
            transfer.received_bits = pack_prefix_bits(done, transfer.chunk_count)
            self._transfers.save(transfer)
            self._sink.emit(TransferChanged(transfer=transfer, speed_bps=speed_bps))

        return _on_connected, _on_progress

    def _resolve_inbound_direct(self, ctx: InboundContext) -> tuple[User, Session] | JournalState:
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
        return sender, session

    def _resolve_new_inbound_file(self, ctx: InboundContext, file_uuid: str) -> tuple[User, Session] | JournalState:
        resolved = self._resolve_inbound_direct(ctx)
        if isinstance(resolved, JournalState):
            return resolved
        if self._transfers.get_by_uuid(file_uuid) is not None or self._messages.get_by_uuid(ctx.envelope.uuid) is not None:
            return _completed("duplicate")
        return resolved

    def _load_open_mqtt_transfer(
        self, file_uuid: str, direction: TransferDirection
    ) -> tuple[FileTransfer, Message, Session] | None:
        transfer = self._transfers.get_by_uuid(file_uuid)
        if (
            transfer is None
            or transfer.direction != direction
            or transfer.status not in _OPEN
            or transfer.transport != TransferTransport.MQTT
        ):
            return None
        message = self._messages.get(transfer.message_id)
        if message is None:
            return None
        session = self._sessions.get(message.session_id)
        if session is None or session.type != SessionType.DIRECT:
            return None
        return transfer, message, session

    def _create_transfer_record(
        self,
        *,
        session_id: int,
        sender_user_id: int,
        message_uuid: str,
        message_status: MessageStatus,
        sent_at: datetime,
        received_at: datetime | None,
        direction: TransferDirection,
        file_uuid: str,
        file_name: str,
        display_name: str,
        mime_type: str | None,
        size_bytes: int,
        sha256: str,
        chunk_size: int,
        chunk_count: int,
        local_path: Path,
        status: TransferStatus,
        transport: TransferTransport,
        done_chunks: int = 0,
        received_bits: bytes = b"",
    ) -> tuple[Message, FileTransfer]:
        now = utc_now()
        message = Message(
            id=self._ids.next_id(),
            uuid=message_uuid,
            session_id=session_id,
            sender_user_id=sender_user_id,
            type=_message_type_for(mime_type),
            content=display_name,
            status=message_status,
            sent_at=sent_at,
            received_at=received_at,
            created_at=now,
            updated_at=now,
        )
        self._messages.add(message)
        transfer = FileTransfer(
            id=self._ids.next_id(),
            uuid=file_uuid,
            message_id=message.id,
            direction=direction,
            file_name=file_name,
            mime_type=mime_type,
            size_bytes=size_bytes,
            sha256=sha256,
            chunk_size=chunk_size,
            chunk_count=chunk_count,
            done_chunks=done_chunks,
            received_bits=received_bits,
            local_path=str(local_path),
            status=status,
            transport=transport,
            created_at=now,
            updated_at=now,
        )
        self._transfers.save(transfer)
        self._sink.emit(MessageChanged(message=message, is_new=True))
        if direction == TransferDirection.RECEIVE:
            self._sink.emit(SessionChanged(session_id=session_id))
        self._sink.emit(TransferChanged(transfer=transfer))
        return message, transfer

    def _create_inbound_transfer(
        self,
        ctx: InboundContext,
        session: Session,
        sender: User,
        *,
        file_uuid: str,
        file_name: str,
        safe_name: str,
        mime_type: str | None,
        size_bytes: int,
        sha256: str,
        chunk_size: int,
        chunk_count: int,
        local_path: Path,
        status: TransferStatus,
        transport: TransferTransport,
        done_chunks: int = 0,
        received_bits: bytes = b"",
    ) -> tuple[Message, FileTransfer]:
        return self._create_transfer_record(
            session_id=session.id,
            sender_user_id=sender.id,
            message_uuid=ctx.envelope.uuid,
            message_status=MessageStatus.RECEIVED,
            sent_at=ctx.envelope.sent_at,
            received_at=ctx.first_received_at,
            direction=TransferDirection.RECEIVE,
            file_uuid=file_uuid,
            file_name=file_name,
            display_name=safe_name,
            mime_type=mime_type,
            size_bytes=size_bytes,
            sha256=sha256,
            chunk_size=chunk_size,
            chunk_count=chunk_count,
            local_path=local_path,
            status=status,
            transport=transport,
            done_chunks=done_chunks,
            received_bits=received_bits,
        )

    def _persist_transfer_message(self, transfer: FileTransfer, message: Message) -> None:
        self._transfers.save(transfer)
        self._messages.update(message)
        self._sink.emit(TransferChanged(transfer=transfer))
        self._sink.emit(MessageChanged(message=message, is_new=False))

    @staticmethod
    def _mark_send_failed(transfer: FileTransfer, message: Message, error: BaseException) -> None:
        reason = getattr(error, "reason", None)
        logger.error(
            "send file failed: {}{}",
            sanitize(getattr(error, "error_code", error)),
            f" ({sanitize(reason)})" if reason else "",
        )
        if transfer.status != TransferStatus.DONE:
            transfer.status = TransferStatus.FAILED
            message.status = MessageStatus.FAILED

    async def _send_p2p_decline(self, session: Session, file_uuid: str, reason: str) -> None:
        with suppress(DomainError, OSError, ValueError):
            await self._send(
                session,
                EnvelopeType.FILE_P2P_ANSWER,
                FileP2PAnswerPayload(file_uuid=file_uuid, accepted=False, reason=reason),
            )

    # -------------------------------- send --------------------------------#

    async def _send(
        self,
        session: Session,
        envelope_type: EnvelopeType,
        payload,
        envelope_uuid: str | None = None,
        sent_at: datetime | None = None,
    ) -> None:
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
        peer = self._users.get(session.peer_user_id or 0)
        if peer is None:
            raise DomainError("error.session_not_found")
        path = path.expanduser()
        if not path.is_file():
            raise DomainError("error.file_not_found", path=path)
        size = path.stat().st_size
        if size > self._max_file_bytes():
            raise DomainError("error.file_too_large", max=self._config.app.max_file_mb)
        if not self._broker.is_connected(session.broker):
            raise DomainError("error.broker_unavailable", broker=session.broker or "-")

        ft = self._ft_config()
        sha = await asyncio.to_thread(_sha256_file, path)
        mime = mimetypes.guess_type(path.name)[0]
        mqtt_chunk = chunk_size_for(self._broker.max_packet_size(session.broker or ""))
        use_inline = ft.inline_max_kb > 0 and size <= min(ft.inline_max_kb * 1024, mqtt_chunk)
        use_p2p = (not use_inline) and self._p2p_ready()

        if (
            not use_inline
            and not use_p2p
            and size > ft.mqtt_fallback_max_mb * 1024 * 1024
            and getattr(self._config, "file_transfer", None) is not None
        ):
            raise DomainError("error.p2p_failed_suggest_turn")

        if use_inline:
            chunk, count, transport = max(size, 1), (1 if size > 0 else 0), TransferTransport.MQTT_INLINE
        elif use_p2p:
            chunk = p2p_chunk_size_for(size)
            count = math.ceil(size / chunk) if size > 0 else 0
            transport = TransferTransport.P2P_QUIC
        else:
            chunk = mqtt_chunk
            count = math.ceil(size / chunk) if chunk else 0
            transport = TransferTransport.MQTT

        resolved_path = path.resolve()
        message, transfer = self._create_transfer_record(
            session_id=session.id,
            sender_user_id=self._me.id,
            message_uuid=new_message_uuid(),
            message_status=MessageStatus.SENDING,
            sent_at=utc_now(),
            received_at=None,
            direction=TransferDirection.SEND,
            file_uuid=new_uuid4(),
            file_name=path.name,
            display_name=path.name,
            mime_type=mime,
            size_bytes=size,
            sha256=sha,
            chunk_size=chunk,
            chunk_count=count,
            local_path=resolved_path,
            status=TransferStatus.SENDING,
            transport=transport,
        )

        if use_inline:
            return await self._send_inline(session, message, transfer, resolved_path, mqtt_chunk)
        if use_p2p:
            return await self._send_p2p_or_fallback(session, peer, message, transfer, resolved_path, mqtt_chunk)
        return await self._send_mqtt(session, message, transfer, resolved_path)

    async def _run_outgoing(
        self,
        session: Session,
        message: Message,
        transfer: FileTransfer,
        path: Path,
        body: Callable[[_Outgoing], Awaitable[Message | None]],
    ) -> Message:
        state = _Outgoing(
            transfer=transfer,
            message=message,
            session_id=session.id,
            path=path,
            credit=self._credit(session),
        )
        self._outgoing[transfer.uuid] = state
        state.pump = asyncio.current_task()
        handed_off = False
        try:
            result = await body(state)
            if result is not None:
                handed_off = transfer.uuid not in self._outgoing and state.transfer.status == TransferStatus.SENDING
                return result
            return state.message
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
            if not handed_off:
                self._persist_transfer_message(state.transfer, state.message)

    async def _send_inline(
        self,
        session: Session,
        message: Message,
        transfer: FileTransfer,
        path: Path,
        mqtt_chunk: int,
    ) -> Message:
        logger.info("send file inline ({} bytes)", transfer.size_bytes)

        async def _body(state: _Outgoing) -> Message | None:
            raw = await asyncio.to_thread(path.read_bytes)
            payload = FileInlinePayload(
                file_uuid=transfer.uuid,
                name=transfer.file_name,
                mime_type=transfer.mime_type,
                size_bytes=transfer.size_bytes,
                sha256=transfer.sha256,
                data=raw,
            )
            state.pace = await publish_with_retry(
                lambda: self._send(
                    session,
                    EnvelopeType.FILE_INLINE,
                    payload,
                    envelope_uuid=message.uuid,
                    sent_at=message.sent_at,
                ),
                pace=state.pace,
            )
            if not state.complete:
                state.updated.clear()
                if not state.complete:
                    with suppress(TimeoutError):
                        await asyncio.wait_for(state.updated.wait(), INLINE_COMPLETE_TIMEOUT)
            if state.complete or state.transfer.status == TransferStatus.CANCELLED:
                return state.message
            # 旧版对端不识别 FILE_INLINE 时，自动无缝回退标准 MQTT 分片。
            logger.info("inline file not acknowledged; falling back to MQTT chunks: {}", transfer.uuid)
            self._outgoing.pop(transfer.uuid, None)
            return await self._fallback_to_mqtt(session, message, transfer, path, mqtt_chunk)

        return await self._run_outgoing(session, message, transfer, path, _body)

    async def _send_p2p_or_fallback(
        self,
        session: Session,
        peer: User,
        message: Message,
        transfer: FileTransfer,
        path: Path,
        mqtt_chunk: int,
    ) -> Message:
        ft = self._ft_config()
        p2p = _P2POutgoing(
            transfer=transfer,
            message=message,
            session_id=session.id,
            peer_id=peer.id,
            path=path,
            offer_nonce=os.urandom(32),
            task=asyncio.current_task(),
        )
        self._p2p_outgoing[transfer.uuid] = p2p
        logger.info("send file via P2P ({} bytes, chunk={}x{})", transfer.size_bytes, transfer.chunk_size, transfer.chunk_count)
        try:
            endpoint = await gather_ice_endpoint(controlling=True, config=ft)
            p2p.endpoint = endpoint
            await self._send(
                session,
                EnvelopeType.FILE_P2P_OFFER,
                FileP2POfferPayload(
                    file_uuid=transfer.uuid,
                    name=transfer.file_name,
                    mime_type=transfer.mime_type,
                    size_bytes=transfer.size_bytes,
                    sha256=transfer.sha256,
                    chunk_size=transfer.chunk_size,
                    chunk_count=transfer.chunk_count,
                    offer_nonce=p2p.offer_nonce,
                    ice_ufrag=endpoint.ufrag,
                    ice_pwd=endpoint.pwd,
                    candidates=endpoint.candidates,
                ),
                envelope_uuid=message.uuid,
                sent_at=message.sent_at,
            )

            answer = await self._wait_p2p_answer(p2p, ft)
            if p2p.cancelled or transfer.status == TransferStatus.CANCELLED:
                raise DomainError("error.file_cancelled")
            if not answer.accepted:
                if answer.reason == "rejected":
                    raise DomainError("error.p2p_peer_rejected")
                if answer.reason == "file_too_large":
                    raise DomainError("error.p2p_peer_file_too_large")
                raise P2PTransferError(answer.reason or "peer_declined")

            if not answer.cert_fp or not answer.answer_nonce or not answer.ice_ufrag or not answer.ice_pwd:
                raise P2PTransferError("incomplete_p2p_answer")

            session_key = self._direct_session_key(peer)
            auth_key = derive_p2p_auth_key(session_key, p2p.offer_nonce, answer.answer_nonce)
            on_connected, on_progress = self._make_p2p_callbacks(transfer)

            used_transport = await send_file_p2p(
                endpoint=endpoint,
                remote_ufrag=answer.ice_ufrag,
                remote_pwd=answer.ice_pwd,
                remote_candidates=answer.candidates,
                expected_cert_fp=answer.cert_fp,
                auth_key=auth_key,
                file_uuid=transfer.uuid,
                file_path=path,
                file_size=transfer.size_bytes,
                expected_sha256=transfer.sha256,
                timeout=float(ft.p2p_timeout_seconds),
                on_connected=on_connected,
                on_progress=on_progress,
            )
            transfer.transport = used_transport
            transfer.status = TransferStatus.DONE
            transfer.done_chunks = transfer.chunk_count
            transfer.received_bits = pack_prefix_bits(transfer.chunk_count, transfer.chunk_count)
            message.status = MessageStatus.SENT
            self._persist_transfer_message(transfer, message)
            logger.info("file send completed via {}: {} bytes", used_transport, transfer.size_bytes)
            return message
        except asyncio.CancelledError:
            if transfer.status != TransferStatus.CANCELLED:
                self._fail_transfer_direct(transfer, message, DomainError("error.file_cancelled"))
            raise
        except P2PTransferError as e:
            if e.fatal:
                err = DomainError("error.crypto_failed") if (
                    "cert" in e.reason or "auth" in e.reason
                ) else DomainError("error.file_transfer_failed")
                self._fail_transfer_direct(transfer, message, err)
                raise err from e
            fallback_limit = ft.mqtt_fallback_max_mb * 1024 * 1024
            if transfer.size_bytes <= fallback_limit and not p2p.cancelled and transfer.status != TransferStatus.CANCELLED:
                logger.warning("P2P failed ({}); falling back to MQTT for {} bytes", sanitize(e.reason), transfer.size_bytes)
                self._p2p_outgoing.pop(transfer.uuid, None)
                endpoint_to_close = p2p.endpoint
                p2p.endpoint = None
                if endpoint_to_close is not None:
                    await endpoint_to_close.close()
                return await self._fallback_to_mqtt(session, message, transfer, path, mqtt_chunk)
            err = DomainError("error.p2p_failed_suggest_turn")
            self._fail_transfer_direct(transfer, message, err)
            raise err from e
        except (DomainError, OSError, ValueError) as e:
            if transfer.status != TransferStatus.CANCELLED:
                self._fail_transfer_direct(transfer, message, e)
            raise
        finally:
            self._p2p_outgoing.pop(transfer.uuid, None)
            endpoint_to_close = p2p.endpoint
            p2p.endpoint = None
            if endpoint_to_close is not None:
                await endpoint_to_close.close()

    @staticmethod
    async def _wait_p2p_answer(p2p: _P2POutgoing, ft: FileTransferConfig) -> FileP2PAnswerPayload:
        deadline = time.monotonic() + float(ft.p2p_timeout_seconds)
        extended = False
        while p2p.answer is None:
            if p2p.cancelled:
                raise DomainError("error.file_cancelled")
            if p2p.peer_pending_accept and not extended:
                extended = True
                deadline = time.monotonic() + ACCEPT_WAIT_TIMEOUT
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise P2PTransferError("p2p_answer_timeout")
            p2p.answer_event.clear()
            if p2p.answer is not None or p2p.cancelled:
                continue
            with suppress(TimeoutError):
                await asyncio.wait_for(p2p.answer_event.wait(), timeout=remaining)
        if p2p.cancelled:
            raise DomainError("error.file_cancelled")
        answer = p2p.answer
        if answer is None:
            raise P2PTransferError("p2p_answer_timeout")
        return answer

    async def _fallback_to_mqtt(
        self,
        session: Session,
        message: Message,
        transfer: FileTransfer,
        path: Path,
        mqtt_chunk: int,
    ) -> Message:
        count = math.ceil(transfer.size_bytes / mqtt_chunk) if mqtt_chunk else 0
        transfer.transport = TransferTransport.MQTT
        transfer.chunk_size = mqtt_chunk
        transfer.chunk_count = count
        transfer.done_chunks = 0
        transfer.received_bits = b""
        transfer.status = TransferStatus.SENDING
        self._transfers.save(transfer)
        self._sink.emit(TransferChanged(transfer=transfer))
        return await self._send_mqtt(session, message, transfer, path)

    async def _send_mqtt(self, session: Session, message: Message, transfer: FileTransfer, path: Path) -> Message:
        logger.info(
            "send file via MQTT {} bytes in {} chunks of {}",
            transfer.size_bytes,
            transfer.chunk_count,
            transfer.chunk_size,
        )

        async def _body(state: _Outgoing) -> None:
            await self._publish_offer(state, session)
            await self._pump(state, first_ack=True)

        return await self._run_outgoing(session, message, transfer, path, _body)

    async def _publish_offer(self, state: _Outgoing, session: Session) -> None:
        transfer, message = state.transfer, state.message
        state.pace = await publish_with_retry(
            lambda: self._send(
                session,
                EnvelopeType.FILE,
                FilePayload(
                    file_uuid=transfer.uuid,
                    name=transfer.file_name,
                    mime_type=transfer.mime_type,
                    size_bytes=transfer.size_bytes,
                    sha256=transfer.sha256,
                    chunk_size=transfer.chunk_size,
                    chunk_count=transfer.chunk_count,
                ),
                envelope_uuid=message.uuid,
                sent_at=message.sent_at,
            ),
            pace=state.pace,
        )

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

    async def _send_single_chunk(self, session: Session, state: _Outgoing, index: int) -> None:
        transfer = state.transfer
        state.inflight.add(index)
        try:
            data = await asyncio.to_thread(
                _read_chunk, state.path, index * transfer.chunk_size, transfer.chunk_size
            )
            payload = FileChunkPayload(file_uuid=transfer.uuid, index=index, data=data)
            new_pace = await publish_with_retry(
                lambda: self._send(session, EnvelopeType.FILE_CHUNK, payload),
                pace=state.pace,
            )
            if new_pace > state.pace:
                state.pace = new_pace
        except BaseException:
            state.inflight.discard(index)
            raise

    async def _send_available(self, state: _Outgoing) -> None:
        session = self._sessions.get(state.session_id)
        if session is None:
            raise DomainError("error.session_not_found")
        active_session: Session = session
        transfer = state.transfer
        missing = [i for i in range(transfer.chunk_count) if i not in state.acked and i not in state.inflight]
        room = max(0, state.credit - len(state.inflight))
        batch = missing[:room]
        if not batch:
            return
        if state.pace == 0.0 and len(batch) > 1:
            sem = asyncio.Semaphore(min(len(batch), MQTT_PUBLISH_CONCURRENCY))

            async def _worker(chunk_index: int) -> None:
                async with sem:
                    if state.complete or state.transfer.status == TransferStatus.CANCELLED:
                        return
                    _pace = float(state.pace)
                    if _pace > 0.0:
                        await asyncio.sleep(_pace)
                    await self._send_single_chunk(active_session, state, chunk_index)

            await asyncio.gather(*(_worker(idx) for idx in batch))
            return

        for index in batch:
            pace = float(state.pace)
            if pace > 0.0:
                await asyncio.sleep(pace)
            await self._send_single_chunk(active_session, state, index)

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

    def _fail_transfer_direct(self, transfer: FileTransfer, message: Message, error: BaseException) -> None:
        self._mark_send_failed(transfer, message, error)
        self._persist_transfer_message(transfer, message)

    def _fail_send(self, state: _Outgoing, error: BaseException) -> None:
        self._mark_send_failed(state.transfer, state.message, error)
        self._outgoing.pop(state.transfer.uuid, None)

    def _adopt_send(self, file_uuid: str) -> _Outgoing | None:
        existing = self._outgoing.get(file_uuid)
        if existing is not None:
            return existing
        loaded = self._load_open_mqtt_transfer(file_uuid, TransferDirection.SEND)
        if loaded is None:
            return None
        transfer, message, session = loaded
        state = _Outgoing(
            transfer=transfer,
            message=message,
            session_id=session.id,
            path=Path(transfer.local_path),
            acked=unpack_chunk_bits(transfer.received_bits, transfer.chunk_count),
            credit=self._credit(session),
        )
        self._outgoing[file_uuid] = state
        return state

    def _ensure_pump(self, state: _Outgoing) -> None:
        if state.complete or state.transfer.status == TransferStatus.DONE:
            return
        pump = state.pump
        if pump is not None and not pump.done():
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
            self._persist_transfer_message(state.transfer, state.message)

    # -------------------------------- accept / reject / cancel --------------------------------#

    async def accept_transfer(self, message_id: int) -> None:
        transfer = self._transfers.get_by_message(message_id)
        if transfer is None or transfer.status != TransferStatus.PENDING_ACCEPT:
            raise DomainError("error.cannot_accept_transfer")
        pending = self._pending_offers.pop(transfer.uuid, None)
        if pending is None:
            raise DomainError("error.cannot_accept_transfer")
        session = self._sessions.get(pending.session_id)
        if session is None or session.type != SessionType.DIRECT or not self._broker.is_connected(session.broker):
            raise DomainError("error.broker_unavailable", broker=session.broker if session else "-")
        pending.transfer.status = TransferStatus.RECEIVING
        self._transfers.save(pending.transfer)
        self._sink.emit(TransferChanged(transfer=pending.transfer))
        self._launch_p2p_receive(
            transfer=pending.transfer,
            message=pending.message,
            session=session,
            sender_id=pending.sender_id,
            payload=pending.payload,
            part_path=pending.part_path,
            final_path=pending.final_path,
        )

    async def reject_transfer(self, message_id: int) -> None:
        transfer = self._transfers.get_by_message(message_id)
        if transfer is None or transfer.status != TransferStatus.PENDING_ACCEPT:
            raise DomainError("error.cannot_cancel_transfer")
        pending = self._pending_offers.pop(transfer.uuid, None)
        transfer.status = TransferStatus.CANCELLED
        self._transfers.save(transfer)
        self._sink.emit(TransferChanged(transfer=transfer))
        if pending is not None:
            session = self._sessions.get(pending.session_id)
            if session is not None and session.type == SessionType.DIRECT and self._broker.is_connected(session.broker):
                await self._send_p2p_decline(session, transfer.uuid, "rejected")

    async def cancel_transfer(self, message_id: int) -> None:
        transfer = self._transfers.get_by_message(message_id)
        message = self._messages.get(message_id)
        if transfer is None or transfer.status not in _OPEN:
            raise DomainError("error.cannot_cancel_transfer")
        if transfer.status == TransferStatus.PENDING_ACCEPT and transfer.direction == TransferDirection.RECEIVE:
            await self.reject_transfer(message_id)
            return
        await self._abort_transfer(transfer, message, notify_peer=True)

    async def cancel_session_transfers(self, session_id: int) -> None:
        for transfer in self._transfers.list_by_session(session_id):
            if transfer.status in _OPEN:
                message = self._messages.get(transfer.message_id)
                await self._abort_transfer(transfer, message, notify_peer=False)

    async def _abort_transfer(self, transfer: FileTransfer, message: Message | None, *, notify_peer: bool) -> None:
        if transfer.direction == TransferDirection.SEND:
            p2p = self._p2p_outgoing.pop(transfer.uuid, None)
            if p2p is not None:
                p2p.transfer.status = TransferStatus.CANCELLED
                p2p.message.status = MessageStatus.FAILED
                await _teardown_p2p(p2p, skip_current=True)
            state = self._outgoing.pop(transfer.uuid, None)
            if state is not None:
                state.complete = True
                state.transfer.status = TransferStatus.CANCELLED
                state.message.status = MessageStatus.FAILED
                state.updated.set()
                _cancel_task(state.pump, skip_current=True)
            transfer.status = TransferStatus.CANCELLED
            if message is not None:
                message.status = MessageStatus.FAILED
                self._messages.update(message)
                self._sink.emit(MessageChanged(message=message, is_new=False))
        else:
            self._pending_offers.pop(transfer.uuid, None)
            p2p_recv = self._p2p_receiving.pop(transfer.uuid, None)
            if p2p_recv is not None:
                await _teardown_p2p(p2p_recv, skip_current=True)
            recv = self._receiving.pop(transfer.uuid, None)
            if recv is not None:
                await recv.close_fh()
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

    async def close(self) -> None:
        for p2p in list(self._p2p_outgoing.values()):
            await _teardown_p2p(p2p, skip_current=False)
        self._p2p_outgoing.clear()

        for p2p_recv in list(self._p2p_receiving.values()):
            await _teardown_p2p(p2p_recv, skip_current=False)
        self._p2p_receiving.clear()
        self._pending_offers.clear()

        for recv in list(self._receiving.values()):
            await recv.close_fh()

    # -------------------------------- receive --------------------------------#

    def handled_types(self) -> frozenset[EnvelopeType]:
        return frozenset({
            EnvelopeType.FILE,
            EnvelopeType.FILE_INLINE,
            EnvelopeType.FILE_P2P_OFFER,
            EnvelopeType.FILE_P2P_ANSWER,
            EnvelopeType.FILE_CHUNK,
            EnvelopeType.FILE_ACK,
            EnvelopeType.FILE_RESUME,
            EnvelopeType.FILE_COMPLETE,
            EnvelopeType.FILE_CANCEL,
        })

    async def handle(self, ctx: InboundContext) -> JournalState:
        if ctx.session is not None and ctx.session.type == SessionType.GROUP:
            logger.info("ignore group file envelope {}", ctx.envelope.type)
            return _rejected("group_file")
        kind = ctx.envelope.type
        if kind == EnvelopeType.FILE:
            return await self._on_file(ctx)
        if kind == EnvelopeType.FILE_INLINE:
            return await self._on_file_inline(ctx)
        if kind == EnvelopeType.FILE_P2P_OFFER:
            return await self._on_p2p_offer(ctx)
        if kind == EnvelopeType.FILE_P2P_ANSWER:
            return await self._on_p2p_answer(ctx)
        if kind == EnvelopeType.FILE_CHUNK:
            return await self._on_chunk(ctx)
        if kind == EnvelopeType.FILE_COMPLETE:
            return await self._on_complete(ctx)
        if kind == EnvelopeType.FILE_CANCEL:
            return await self._on_cancel(ctx)
        return await self._on_progress(ctx)

    async def _on_file_inline(self, ctx: InboundContext) -> JournalState:
        payload: FileInlinePayload = ctx.payload  # type: ignore[assignment]
        resolved = self._resolve_new_inbound_file(ctx, payload.file_uuid)
        if isinstance(resolved, JournalState):
            return resolved
        sender, session = resolved
        if payload.size_bytes > self._max_file_bytes() or len(payload.data) != payload.size_bytes:
            return _rejected("invalid_file")
        if hashlib.sha256(payload.data).hexdigest() != payload.sha256.lower():
            return _rejected("checksum")

        name = safe_file_name(payload.name)
        final_path = (self._file_dir / payload.file_uuid.replace("/", "_")) / name
        await asyncio.to_thread(_write_inline_atomic, part_path_for(final_path), final_path, payload.data)

        chunk_count = 1 if payload.size_bytes > 0 else 0
        _, transfer = self._create_inbound_transfer(
            ctx,
            session,
            sender,
            file_uuid=payload.file_uuid,
            file_name=payload.name,
            safe_name=name,
            mime_type=payload.mime_type,
            size_bytes=payload.size_bytes,
            sha256=payload.sha256,
            chunk_size=max(payload.size_bytes, 1),
            chunk_count=chunk_count,
            local_path=final_path,
            status=TransferStatus.DONE,
            transport=TransferTransport.MQTT_INLINE,
            done_chunks=chunk_count,
            received_bits=pack_prefix_bits(chunk_count, chunk_count),
        )
        logger.info("file inline received: {} bytes", payload.size_bytes)
        await self._send(
            session,
            EnvelopeType.FILE_COMPLETE,
            FileCompletePayload(file_uuid=transfer.uuid, sha256=transfer.sha256),
        )
        return _completed()

    async def _on_p2p_offer(self, ctx: InboundContext) -> JournalState:
        payload: FileP2POfferPayload = ctx.payload  # type: ignore[assignment]
        resolved = self._resolve_new_inbound_file(ctx, payload.file_uuid)
        if isinstance(resolved, JournalState):
            return resolved
        sender, session = resolved
        expected = math.ceil(payload.size_bytes / payload.chunk_size) if payload.chunk_size else 0
        if payload.size_bytes > MAX_FILE_BYTES or payload.chunk_count != expected:
            return _rejected("invalid_file")

        if payload.size_bytes > self._max_file_bytes():
            await self._send_p2p_decline(session, payload.file_uuid, "file_too_large")
            return _rejected("file_too_large")

        if not self._p2p_ready():
            await self._send_p2p_decline(session, payload.file_uuid, "p2p_disabled")
            return _completed("p2p_disabled")

        ft = self._ft_config()
        needs_confirm = payload.size_bytes > ft.confirm_above_mb * 1024 * 1024
        name = safe_file_name(payload.name)
        final_path = (self._file_dir / payload.file_uuid.replace("/", "_")) / name
        part_path = part_path_for(final_path)
        message, transfer = self._create_inbound_transfer(
            ctx,
            session,
            sender,
            file_uuid=payload.file_uuid,
            file_name=payload.name,
            safe_name=name,
            mime_type=payload.mime_type,
            size_bytes=payload.size_bytes,
            sha256=payload.sha256,
            chunk_size=payload.chunk_size,
            chunk_count=payload.chunk_count,
            local_path=final_path,
            status=TransferStatus.PENDING_ACCEPT if needs_confirm else TransferStatus.RECEIVING,
            transport=TransferTransport.P2P_QUIC,
        )

        if needs_confirm:
            self._pending_offers[payload.file_uuid] = _PendingP2POffer(
                transfer=transfer,
                message=message,
                session_id=session.id,
                sender_id=sender.id,
                payload=payload,
                part_path=part_path,
                final_path=final_path,
            )
            logger.info("large file awaiting user confirmation: {} bytes", payload.size_bytes)
            await self._send_p2p_decline(session, payload.file_uuid, "pending_accept")
            return _completed()

        self._launch_p2p_receive(
            transfer=transfer,
            message=message,
            session=session,
            sender_id=sender.id,
            payload=payload,
            part_path=part_path,
            final_path=final_path,
        )
        return _completed()

    def _launch_p2p_receive(
        self,
        *,
        transfer: FileTransfer,
        message: Message,
        session: Session,
        sender_id: int,
        payload: FileP2POfferPayload,
        part_path: Path,
        final_path: Path,
    ) -> None:
        state = _P2PReceiving(
            transfer=transfer,
            message=message,
            session_id=session.id,
            sender_id=sender_id,
            part_path=part_path,
            final_path=final_path,
        )
        self._p2p_receiving[transfer.uuid] = state
        state.task = asyncio.create_task(
            self._run_p2p_receive(state, session, payload),
            name=f"p2p-recv-{transfer.uuid}",
        )

    async def _run_p2p_receive(
        self,
        state: _P2PReceiving,
        session: Session,
        payload: FileP2POfferPayload,
    ) -> None:
        ft = self._ft_config()
        transfer = state.transfer
        try:
            sender = self._users.get(state.sender_id)
            if sender is None:
                raise P2PTransferError("unknown_sender")
            endpoint = await gather_ice_endpoint(controlling=False, config=ft)
            state.endpoint = endpoint
            cert = generate_ephemeral_cert()
            answer_nonce = os.urandom(32)
            session_key = self._direct_session_key(sender)
            auth_key = derive_p2p_auth_key(session_key, payload.offer_nonce, answer_nonce)

            await self._send(
                session,
                EnvelopeType.FILE_P2P_ANSWER,
                FileP2PAnswerPayload(
                    file_uuid=transfer.uuid,
                    accepted=True,
                    cert_fp=cert.fingerprint,
                    answer_nonce=answer_nonce,
                    ice_ufrag=endpoint.ufrag,
                    ice_pwd=endpoint.pwd,
                    candidates=endpoint.candidates,
                ),
            )

            on_connected, on_progress = self._make_p2p_callbacks(transfer)
            used_transport = await receive_file_p2p(
                endpoint=endpoint,
                cert=cert,
                remote_ufrag=payload.ice_ufrag,
                remote_pwd=payload.ice_pwd,
                remote_candidates=payload.candidates,
                auth_key=auth_key,
                file_uuid=transfer.uuid,
                part_path=state.part_path,
                final_path=state.final_path,
                expected_size=transfer.size_bytes,
                expected_sha256=transfer.sha256,
                resume_offset=0,
                timeout=float(ft.p2p_timeout_seconds),
                on_connected=on_connected,
                on_progress=on_progress,
            )
            transfer.transport = used_transport
            transfer.status = TransferStatus.DONE
            transfer.done_chunks = transfer.chunk_count
            transfer.received_bits = pack_prefix_bits(transfer.chunk_count, transfer.chunk_count)
            self._transfers.save(transfer)
            self._sink.emit(TransferChanged(transfer=transfer))
            logger.info("file received via {}: {} bytes", used_transport, transfer.size_bytes)
        except asyncio.CancelledError:
            return
        except (P2PTransferError, DomainError, OSError, ValueError) as e:
            if not state.cancelled and transfer.status not in (TransferStatus.DONE, TransferStatus.CANCELLED):
                # 若发送端随后为 ≤10 MiB 文件回退到 MQTT，_on_file 会接管并重置为 RECEIVING。
                if transfer.transport in (TransferTransport.P2P_QUIC, TransferTransport.P2P_TURN):
                    logger.warning("P2P receive failed ({}): {}", transfer.uuid, sanitize(e))
                    transfer.status = TransferStatus.FAILED
                    self._transfers.save(transfer)
                    self._sink.emit(TransferChanged(transfer=transfer))
        finally:
            self._p2p_receiving.pop(transfer.uuid, None)
            endpoint_to_close = state.endpoint
            state.endpoint = None
            if endpoint_to_close is not None:
                await endpoint_to_close.close()

    async def _on_p2p_answer(self, ctx: InboundContext) -> JournalState:
        payload: FileP2PAnswerPayload = ctx.payload  # type: ignore[assignment]
        p2p = self._p2p_outgoing.get(payload.file_uuid)
        if p2p is None:
            return _completed("unknown_transfer")
        sender = ctx.sender
        if sender is None or sender.id != p2p.peer_id:
            return _rejected("sender_mismatch")
        if not payload.accepted and payload.reason == "pending_accept":
            p2p.peer_pending_accept = True
            p2p.answer_event.set()
            return _completed("pending_accept")
        p2p.answer = payload
        p2p.answer_event.set()
        return _completed()

    async def _start_mqtt_receive(
        self,
        transfer: FileTransfer,
        session: Session,
        sender: User,
        part_path: Path,
        final_path: Path,
    ) -> None:
        recv = _Receiving(
            transfer=transfer,
            session_id=session.id,
            sender_id=sender.id,
            part_path=part_path,
            final_path=final_path,
        )
        self._receiving[transfer.uuid] = recv
        await self._send_progress(recv, resume=False)
        if transfer.chunk_count == 0:
            await self._finish(recv)

    async def _on_file(self, ctx: InboundContext) -> JournalState:
        payload: FilePayload = ctx.payload  # type: ignore[assignment]
        resolved = self._resolve_inbound_direct(ctx)
        if isinstance(resolved, JournalState):
            return resolved
        sender, session = resolved

        expected = math.ceil(payload.size_bytes / payload.chunk_size) if payload.chunk_size else 0
        valid_payload = payload.size_bytes <= self._max_file_bytes() and payload.chunk_count == expected

        existing = self._transfers.get_by_uuid(payload.file_uuid)
        if existing is not None:
            # 若同一 file_uuid 先尝试了 P2P 失败，发送端随后自动降级到 MQTT，则复用同一条记录。
            if (
                existing.direction == TransferDirection.RECEIVE
                and existing.status not in (TransferStatus.DONE, TransferStatus.CANCELLED)
                and existing.transport in (TransferTransport.P2P_QUIC, TransferTransport.P2P_TURN)
            ):
                p2p_recv = self._p2p_receiving.pop(payload.file_uuid, None)
                if p2p_recv is not None:
                    await _teardown_p2p(p2p_recv, skip_current=False)
                if not valid_payload:
                    return _rejected("invalid_file")
                final_path = Path(existing.local_path)
                part = part_path_for(final_path)
                await asyncio.to_thread(final_path.parent.mkdir, parents=True, exist_ok=True)
                await asyncio.to_thread(part.write_bytes, b"")
                existing.chunk_size = payload.chunk_size
                existing.chunk_count = payload.chunk_count
                existing.done_chunks = 0
                existing.received_bits = b""
                existing.transport = TransferTransport.MQTT
                existing.status = TransferStatus.RECEIVING
                self._transfers.save(existing)
                self._sink.emit(TransferChanged(transfer=existing))
                await self._start_mqtt_receive(existing, session, sender, part, final_path)
                return _completed("fallback_mqtt")
            return _completed("duplicate")

        if self._messages.get_by_uuid(ctx.envelope.uuid) is not None:
            return _completed("duplicate")
        if not valid_payload:
            return _rejected("invalid_file")

        name = safe_file_name(payload.name)
        folder = self._file_dir / payload.file_uuid.replace("/", "_")
        final_path = folder / name
        part = part_path_for(final_path)
        await asyncio.to_thread(folder.mkdir, parents=True, exist_ok=True)
        await asyncio.to_thread(part.write_bytes, b"")
        _, transfer = self._create_inbound_transfer(
            ctx,
            session,
            sender,
            file_uuid=payload.file_uuid,
            file_name=payload.name,
            safe_name=name,
            mime_type=payload.mime_type,
            size_bytes=payload.size_bytes,
            sha256=payload.sha256,
            chunk_size=payload.chunk_size,
            chunk_count=payload.chunk_count,
            local_path=final_path,
            status=TransferStatus.RECEIVING,
            transport=TransferTransport.MQTT,
        )
        logger.info("file receive started (MQTT): {} bytes", payload.size_bytes)
        await self._start_mqtt_receive(transfer, session, sender, part, final_path)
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

        async with recv.io_lock:
            fh = recv.fh
            if fh is None:
                fh = await asyncio.to_thread(_open_binary, recv.part_path, "r+b")
                recv.fh = fh
            await asyncio.to_thread(_write_chunk_handle, fh, payload.index * transfer.chunk_size, payload.data)

        recv.received.add(payload.index)
        recv.last_at = utc_now()
        recv.since_ack += 1
        recv.since_save += 1
        transfer.received_bits = pack_chunk_bits(recv.received, transfer.chunk_count)
        transfer.done_chunks = len(recv.received)
        was_stalled = transfer.status == TransferStatus.STALLED
        if was_stalled:
            transfer.status = TransferStatus.RECEIVING

        session = self._sessions.get(recv.session_id)
        credit = self._credit(session) if session is not None else 20
        should_ack = recv.since_ack >= max(1, credit // 2)
        is_last = len(recv.received) == transfer.chunk_count
        now_mono = time.monotonic()
        if (
            is_last
            or should_ack
            or was_stalled
            or len(recv.received) <= 2
            or recv.since_save >= DB_SAVE_CHUNK_STRIDE
            or now_mono - recv.last_save_mono >= DB_SAVE_INTERVAL_SECONDS
        ):
            recv.since_save = 0
            recv.last_save_mono = now_mono
            self._transfers.save(transfer)
            self._sink.emit(TransferChanged(transfer=transfer))

        if is_last:
            await self._finish(recv)
            return _completed()
        if should_ack:
            await self._send_progress(recv, resume=False)
            recv.since_ack = 0
        return _completed()

    def _bind_stored(self, file_uuid: str) -> _Receiving | None:
        loaded = self._load_open_mqtt_transfer(file_uuid, TransferDirection.RECEIVE)
        if loaded is None:
            return None
        transfer, message, _session = loaded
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
        recv = _Receiving(
            transfer=transfer,
            session_id=message.session_id,
            sender_id=message.sender_user_id,
            part_path=part,
            final_path=final,
            received=received,
            last_at=transfer.updated_at,
        )
        self._receiving[transfer.uuid] = recv
        return recv

    async def _send_progress(self, recv: _Receiving, *, resume: bool) -> None:
        session = self._sessions.get(recv.session_id)
        if session is None or session.type != SessionType.DIRECT:
            return
        payload = FileAckPayload(
            file_uuid=recv.transfer.uuid,
            received_bits=recv.transfer.received_bits or b"",
            credit=self._credit(session),
        )
        kind = EnvelopeType.FILE_RESUME if resume else EnvelopeType.FILE_ACK
        await self._send(session, kind, payload)

    async def _finish(self, recv: _Receiving) -> None:
        self._receiving.pop(recv.transfer.uuid, None)
        await recv.close_fh()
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
                    await self._send(
                        session,
                        EnvelopeType.FILE_COMPLETE,
                        FileCompletePayload(file_uuid=transfer.uuid, sha256=transfer.sha256),
                    )
            else:
                logger.error("file checksum mismatch")
                transfer.status = TransferStatus.FAILED
        except OSError as e:
            logger.error("finish file failed: {}", sanitize(e))
            transfer.status = TransferStatus.FAILED
        self._transfers.save(transfer)
        self._sink.emit(TransferChanged(transfer=transfer))

    def _resolve_outgoing_inbound(self, ctx: InboundContext, file_uuid: str) -> _Outgoing | JournalState:
        state = self._adopt_send(file_uuid)
        if state is None:
            existing = self._transfers.get_by_uuid(file_uuid)
            if existing is not None and existing.status == TransferStatus.DONE:
                return _completed("duplicate")
            return _rejected("unknown_transfer")
        sender = ctx.sender
        session = self._sessions.get(state.session_id)
        if sender is None or session is None or sender.id != session.peer_user_id:
            return _rejected("sender_mismatch")
        return state

    async def _on_progress(self, ctx: InboundContext) -> JournalState:
        payload: FileAckPayload = ctx.payload  # type: ignore[assignment]
        resolved = self._resolve_outgoing_inbound(ctx, payload.file_uuid)
        if isinstance(resolved, JournalState):
            return resolved
        self._apply_remote_bits(resolved, payload)
        self._ensure_pump(resolved)
        return _completed()

    async def _on_complete(self, ctx: InboundContext) -> JournalState:
        payload: FileCompletePayload = ctx.payload  # type: ignore[assignment]
        resolved = self._resolve_outgoing_inbound(ctx, payload.file_uuid)
        if isinstance(resolved, JournalState):
            return resolved
        if payload.sha256 != resolved.transfer.sha256:
            return _rejected("checksum")
        resolved.complete = True
        resolved.transfer.status = TransferStatus.DONE
        resolved.transfer.done_chunks = resolved.transfer.chunk_count
        resolved.transfer.received_bits = pack_prefix_bits(resolved.transfer.chunk_count, resolved.transfer.chunk_count)
        resolved.message.status = MessageStatus.SENT
        logger.info("file send completed: {} bytes", resolved.transfer.size_bytes)
        self._persist_transfer_message(resolved.transfer, resolved.message)
        resolved.updated.set()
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
            if transfer.transport != TransferTransport.MQTT:
                continue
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
            if (
                session is None
                or session.broker != broker
                or session.status != SessionStatus.ACTIVE
                or recv.transfer.status == TransferStatus.DONE
            ):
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
                fh = recv.fh
                recv.fh = None
                if fh is not None:
                    with suppress(OSError):
                        fh.close()
                transfer.status = TransferStatus.STALLED
                self._transfers.save(transfer)
                self._sink.emit(TransferChanged(transfer=transfer))
                logger.warning("file receive stalled: {}", transfer.uuid)

    async def run(self) -> None:
        await self._restore()
        while True:
            await asyncio.sleep(10)
            self._mark_stale()
