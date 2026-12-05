"""ICE (aioice) + QUIC (aioquic) P2P encrypted binary file transfer engine."""

from __future__ import annotations

import asyncio
import hashlib
import os
import ssl
import struct
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Literal

import aioice
from aioquic.buffer import Buffer
from aioquic.quic.configuration import QuicConfiguration
from aioquic.quic.connection import QuicConnection
from aioquic.quic.events import (
    ConnectionTerminated,
    HandshakeCompleted,
    QuicEvent,
    StreamDataReceived,
    StreamReset,
)
from aioquic.quic.packet import pull_quic_header
from loguru import logger

from termi_smart_chat.config.file_transfer_config import FileTransferConfig
from termi_smart_chat.model.file_transfer import TransferTransport
from termi_smart_chat.service.file_transfer.crypto_auth import (
    EphemeralCert,
    cert_fingerprint,
    compute_client_mac,
    compute_server_mac,
    verify_mac,
)
from termi_smart_chat.util.logging import sanitize

P2P_ALPN = "tsc-file-1"
_MAGIC = b"TSCF"
_PROTO_VERSION = 1
_MSG_RESUME_STATE = 0x01
_MSG_PROGRESS_ACK = 0x02
_MSG_COMPLETE_ACK = 0x03

_DUMMY_PEER_ADDR = ("127.0.0.1", 1)
_QUIC_MAX_DATAGRAM_SIZE = 1200
_QUIC_MAX_DATA = 8 * 1024 * 1024
_QUIC_MAX_STREAM_DATA = 4 * 1024 * 1024
_STREAM_READ_CHUNK = 256 * 1024
_INFLIGHT_WINDOW = 8 * 1024 * 1024
_ACK_INTERVAL_BYTES = 1024 * 1024
_ACK_INTERVAL_SECONDS = 0.2
_PROGRESS_INTERVAL_SECONDS = 0.2
_GATHER_TIMEOUT_SECONDS = 5.0
_HANDSHAKE_TIMEOUT_FLOOR = 6.0
_CLOSE_DRAIN_SECONDS = 0.25

ProgressCallback = Callable[[int, float | None], None]


def _open_binary(path: Path, mode: Literal["rb", "r+b", "w+b"]) -> BinaryIO:
    return path.open(mode)


def _base_quic_config(*, is_client: bool, cert: EphemeralCert | None = None) -> QuicConfiguration:
    if is_client:
        return QuicConfiguration(
            is_client=True,
            alpn_protocols=[P2P_ALPN],
            verify_mode=ssl.CERT_NONE,
            server_name="tsc.local",
            max_datagram_size=_QUIC_MAX_DATAGRAM_SIZE,
            max_data=_QUIC_MAX_DATA,
            max_stream_data=_QUIC_MAX_STREAM_DATA,
            idle_timeout=30.0,
        )
    assert cert is not None
    return QuicConfiguration(
        is_client=False,
        alpn_protocols=[P2P_ALPN],
        certificate=cert.certificate,
        private_key=cert.private_key,
        max_datagram_size=_QUIC_MAX_DATAGRAM_SIZE,
        max_data=_QUIC_MAX_DATA,
        max_stream_data=_QUIC_MAX_STREAM_DATA,
        idle_timeout=30.0,
    )


class P2PTransferError(Exception):
    """Raised when P2P ICE/QUIC setup or streaming fails."""

    def __init__(self, reason: str, *, fatal: bool = False) -> None:
        super().__init__(reason)
        self.reason = reason
        # fatal=True means cryptographic/integrity failure (never silently fall back).
        self.fatal = fatal


@dataclass
class IceEndpoint:
    connection: aioice.Connection
    ufrag: str
    pwd: str
    candidates: list[str]

    async def close(self) -> None:
        with suppress(Exception):
            await self.connection.close()


def _create_ice_connection(
    *,
    controlling: bool,
    stun_server: tuple[str, int] | None,
    config: FileTransferConfig,
) -> aioice.Connection:
    turn = config.turn
    turn_server = turn.host_port() if turn is not None else None
    turn_username = turn.username if turn is not None else None
    turn_password = turn.password.get_secret_value() if (turn is not None and turn.password is not None) else None
    turn_transport = turn.transport if turn is not None else "udp"
    return aioice.Connection(
        ice_controlling=controlling,
        components=1,
        stun_server=stun_server,
        turn_server=turn_server,
        turn_username=turn_username,
        turn_password=turn_password,
        turn_transport=turn_transport,
    )


async def gather_ice_endpoint(*, controlling: bool, config: FileTransferConfig) -> IceEndpoint:
    """Gather local (and optional STUN/TURN) ICE candidates, falling back to host-only LAN."""
    stun_list = config.stun_endpoints()
    attempts: list[tuple[str, int] | None] = [*stun_list[:2], None] if stun_list else [None]
    last_error: Exception | None = None

    for stun in attempts:
        conn = _create_ice_connection(controlling=controlling, stun_server=stun, config=config)
        try:
            await asyncio.wait_for(conn.gather_candidates(), timeout=_GATHER_TIMEOUT_SECONDS)
            if conn.local_candidates:
                return IceEndpoint(
                    connection=conn,
                    ufrag=conn.local_username,
                    pwd=conn.local_password,
                    candidates=[c.to_sdp() for c in conn.local_candidates],
                )
            await conn.close()
        except Exception as e:  # noqa: BLE001 - fall back to next STUN or host-only
            last_error = e
            logger.debug("ICE gather with stun={} failed: {}", stun, sanitize(e))
            with suppress(Exception):
                await conn.close()

    raise P2PTransferError(f"ice_gather_failed: {last_error or 'no candidates'}")


async def _connect_ice(
    endpoint: IceEndpoint,
    *,
    remote_ufrag: str,
    remote_pwd: str,
    remote_candidates: list[str],
    timeout: float,
) -> TransferTransport:
    conn = endpoint.connection
    conn.remote_username = remote_ufrag
    conn.remote_password = remote_pwd
    added = 0
    for raw in remote_candidates:
        try:
            cand = aioice.Candidate.from_sdp(raw)
        except ValueError:
            continue
        await conn.add_remote_candidate(cand)
        added += 1
    if added == 0:
        raise P2PTransferError("ice_no_remote_candidates")
    await conn.add_remote_candidate(None)
    try:
        await asyncio.wait_for(conn.connect(), timeout=timeout)
    except TimeoutError:
        raise P2PTransferError("ice_connect_timeout") from None
    except Exception as e:  # noqa: BLE001
        raise P2PTransferError(f"ice_connect_failed: {e}") from e

    nominated = getattr(conn, "_nominated", {})
    pair = nominated.get(1) if isinstance(nominated, dict) else None
    if pair is not None:
        local_type = getattr(getattr(pair, "local_candidate", None), "type", "")
        remote_type = getattr(getattr(pair, "remote_candidate", None), "type", "")
        if local_type == "relay" or remote_type == "relay":
            return TransferTransport.P2P_TURN
    return TransferTransport.P2P_QUIC


class _QuicIceBridge:
    """Sans-I/O aioquic QuicConnection bridged onto an established aioice.Connection."""

    def __init__(self, ice_conn: aioice.Connection, quic: QuicConnection) -> None:
        self._ice = ice_conn
        self._quic = quic
        self._loop = asyncio.get_running_loop()
        self._timer: asyncio.TimerHandle | None = None
        self._timer_at: float | None = None
        self._tx_wake = asyncio.Event()
        self._handshake_done = asyncio.Event()
        self._closed = asyncio.Event()
        self._close_error: Exception | None = None
        self._rx_buf = bytearray()
        self._rx_eof = False
        self._rx_event = asyncio.Event()
        self._stream_id: int | None = None
        self._rx_task: asyncio.Task | None = None
        self._tx_task: asyncio.Task | None = None

    def start(self) -> None:
        self._rx_task = asyncio.create_task(self._rx_loop(), name="p2p-quic-rx")
        self._tx_task = asyncio.create_task(self._tx_loop(), name="p2p-quic-tx")
        self.flush_soon()

    def flush_soon(self) -> None:
        self._tx_wake.set()

    async def flush_now(self) -> None:
        await self._send_pending()

    async def wait_peer_close(self, timeout: float = 0.5) -> None:
        with suppress(TimeoutError):
            await asyncio.wait_for(self._closed.wait(), timeout=timeout)

    def _fail_bridge(self, error: P2PTransferError) -> None:
        if not self._closed.is_set():
            self._close_error = error
            self._rx_eof = True
            self._rx_event.set()
            self._handshake_done.set()
            self._closed.set()

    def _arm_timer(self) -> None:
        timer_at = self._quic.get_timer()
        timer = self._timer
        if timer is not None and self._timer_at != timer_at:
            timer.cancel()
            self._timer = None
        if self._timer is None and timer_at is not None:
            self._timer = self._loop.call_at(timer_at, self._on_timer)
        self._timer_at = timer_at

    def _on_timer(self) -> None:
        now = max(self._timer_at or 0.0, self._loop.time())
        self._timer = None
        self._timer_at = None
        if self._closed.is_set():
            return
        self._quic.handle_timer(now=now)
        self._drain_events()
        self.flush_soon()

    def _drain_events(self) -> None:
        while True:
            event = self._quic.next_event()
            if event is None:
                break
            self._handle_event(event)

    def _handle_event(self, event: QuicEvent) -> None:
        if isinstance(event, HandshakeCompleted):
            self._handshake_done.set()
        elif isinstance(event, StreamDataReceived):
            if self._stream_id is None:
                self._stream_id = event.stream_id
            if event.stream_id == self._stream_id:
                if event.data:
                    self._rx_buf.extend(event.data)
                if event.end_stream:
                    self._rx_eof = True
                self._rx_event.set()
        elif isinstance(event, StreamReset):
            if self._stream_id is None or event.stream_id == self._stream_id:
                self._fail_bridge(P2PTransferError(f"quic_stream_reset:{event.error_code}"))
        elif isinstance(event, ConnectionTerminated):
            if self._close_error is None and event.error_code != 0:
                self._close_error = P2PTransferError(
                    f"quic_terminated:{event.error_code}:{event.reason_phrase or ''}"
                )
            self._rx_eof = True
            self._rx_event.set()
            self._handshake_done.set()
            self._closed.set()

    async def _rx_loop(self) -> None:
        try:
            while not self._closed.is_set():
                data = await self._ice.recv()
                if not data:
                    break
                self._quic.receive_datagram(data, _DUMMY_PEER_ADDR, now=self._loop.time())
                self._drain_events()
                self.flush_soon()
        except asyncio.CancelledError:
            return
        except Exception as e:  # noqa: BLE001
            self._fail_bridge(P2PTransferError(f"ice_recv_failed: {e}"))

    async def _tx_loop(self) -> None:
        try:
            while not self._closed.is_set():
                await self._tx_wake.wait()
                self._tx_wake.clear()
                await self._send_pending()
        except asyncio.CancelledError:
            return
        except Exception as e:  # noqa: BLE001
            self._fail_bridge(P2PTransferError(f"ice_send_failed: {e}"))

    async def _send_pending(self) -> None:
        datagrams = self._quic.datagrams_to_send(now=self._loop.time())
        for data, _addr in datagrams:
            await self._ice.send(data)
        self._arm_timer()

    async def wait_handshake(self, timeout: float) -> None:
        try:
            await asyncio.wait_for(self._handshake_done.wait(), timeout=timeout)
        except TimeoutError:
            raise P2PTransferError("quic_handshake_timeout") from None
        err = self._close_error
        if err is not None:
            raise err

    def peer_cert_fingerprint(self) -> str | None:
        raw = self._quic.tls.peer_certificates
        certs = raw() if callable(raw) else raw
        if not certs:
            return None
        return cert_fingerprint(certs[0])

    def open_stream(self) -> int:
        stream_id = self._quic.get_next_available_stream_id(is_unidirectional=False)
        self._stream_id = stream_id
        return stream_id

    @property
    def stream_id(self) -> int | None:
        return self._stream_id

    def send_stream(self, stream_id: int, data: bytes, *, end_stream: bool = False) -> None:
        err = self._close_error
        if err is not None:
            raise err
        self._quic.send_stream_data(stream_id, data, end_stream=end_stream)
        self.flush_soon()

    async def _wait_rx(self, deadline: float | None) -> None:
        self._rx_event.clear()
        if deadline is None:
            await self._rx_event.wait()
            return
        remaining = deadline - self._loop.time()
        if remaining <= 0:
            raise P2PTransferError("stream_read_timeout")
        try:
            await asyncio.wait_for(self._rx_event.wait(), timeout=remaining)
        except TimeoutError:
            raise P2PTransferError("stream_read_timeout") from None

    async def read_exact(self, n: int, *, timeout: float | None = None) -> bytes:
        deadline = (self._loop.time() + timeout) if timeout is not None else None
        while len(self._rx_buf) < n:
            err = self._close_error
            if err is not None:
                raise err
            if self._rx_eof:
                raise P2PTransferError("unexpected_eof")
            await self._wait_rx(deadline)
        out = bytes(self._rx_buf[:n])
        del self._rx_buf[:n]
        return out

    async def read_chunk(self, max_bytes: int, *, timeout: float | None = None) -> bytes:
        deadline = (self._loop.time() + timeout) if timeout is not None else None
        while not self._rx_buf:
            err = self._close_error
            if err is not None:
                raise err
            if self._rx_eof:
                return b""
            await self._wait_rx(deadline)
        take = min(len(self._rx_buf), max_bytes)
        out = bytes(self._rx_buf[:take])
        del self._rx_buf[:take]
        return out

    async def close(self, *, error_code: int = 0) -> None:
        timer = self._timer
        self._timer = None
        if timer is not None:
            timer.cancel()
        if not self._quic.is_closing():
            with suppress(Exception):
                self._quic.close(error_code=error_code)
                await self._send_pending()
                await asyncio.sleep(_CLOSE_DRAIN_SECONDS if error_code == 0 else 0.02)
        self._closed.set()
        tasks = [t for t in (self._rx_task, self._tx_task) if t is not None]
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)


class _SpeedMeter:
    """Exponential moving average throughput estimator in bytes/second."""

    def __init__(self, initial_bytes: int = 0) -> None:
        now = time.monotonic()
        self._start_time = now
        self._start_bytes = initial_bytes
        self._last_time = now
        self._last_bytes = initial_bytes
        self._ema: float | None = None

    def sample(self, total_bytes: int, *, final: bool = False) -> float | None:
        now = time.monotonic()
        dt = now - self._last_time
        if dt < 0.05:
            if final and self._ema is None:
                total_delta = max(0, total_bytes - self._start_bytes)
                if total_delta > 0:
                    self._ema = total_delta / max(now - self._start_time, 1e-4)
            return self._ema
        delta = max(0, total_bytes - self._last_bytes)
        instant = delta / dt
        self._ema = instant if self._ema is None else (0.4 * instant + 0.6 * self._ema)
        self._last_time = now
        self._last_bytes = total_bytes
        return self._ema


def _build_auth_hello(file_uuid: str, client_mac: bytes) -> bytes:
    uuid_bytes = file_uuid.encode("utf-8")
    return _MAGIC + bytes([_PROTO_VERSION]) + struct.pack("!H", len(uuid_bytes)) + uuid_bytes + client_mac


async def _read_auth_hello(bridge: _QuicIceBridge, timeout: float) -> tuple[str, bytes]:
    head = await bridge.read_exact(7, timeout=timeout)
    if head[:4] != _MAGIC or head[4] != _PROTO_VERSION:
        raise P2PTransferError("invalid_p2p_header", fatal=True)
    uuid_len = struct.unpack("!H", head[5:7])[0]
    if uuid_len == 0 or uuid_len > 128:
        raise P2PTransferError("invalid_p2p_uuid", fatal=True)
    body = await bridge.read_exact(uuid_len + 32, timeout=timeout)
    try:
        file_uuid = body[:uuid_len].decode("utf-8")
    except UnicodeDecodeError:
        raise P2PTransferError("invalid_p2p_uuid", fatal=True) from None
    return file_uuid, body[uuid_len:]


async def _connect_ice_and_notify(
    endpoint: IceEndpoint,
    *,
    remote_ufrag: str,
    remote_pwd: str,
    remote_candidates: list[str],
    timeout: float,
    on_connected: Callable[[TransferTransport], None] | None,
) -> TransferTransport:
    transport = await _connect_ice(
        endpoint,
        remote_ufrag=remote_ufrag,
        remote_pwd=remote_pwd,
        remote_candidates=remote_candidates,
        timeout=timeout,
    )
    if on_connected is not None:
        on_connected(transport)
    return transport


async def send_file_p2p(
    *,
    endpoint: IceEndpoint,
    remote_ufrag: str,
    remote_pwd: str,
    remote_candidates: list[str],
    expected_cert_fp: str,
    auth_key: bytes,
    file_uuid: str,
    file_path: Path,
    file_size: int,
    expected_sha256: str,
    timeout: float,
    on_connected: Callable[[TransferTransport], None] | None = None,
    on_progress: ProgressCallback | None = None,
) -> TransferTransport:
    """Connect ICE + QUIC as Client (Sender), verify server cert & HMAC, and stream the file."""
    transport = await _connect_ice_and_notify(
        endpoint,
        remote_ufrag=remote_ufrag,
        remote_pwd=remote_pwd,
        remote_candidates=remote_candidates,
        timeout=timeout,
        on_connected=on_connected,
    )

    quic = QuicConnection(configuration=_base_quic_config(is_client=True))
    loop = asyncio.get_running_loop()
    quic.connect(_DUMMY_PEER_ADDR, now=loop.time())
    bridge = _QuicIceBridge(endpoint.connection, quic)
    bridge.start()
    close_code = 0
    try:
        handshake_timeout = max(timeout, _HANDSHAKE_TIMEOUT_FLOOR)
        await bridge.wait_handshake(timeout=handshake_timeout)
        actual_fp = bridge.peer_cert_fingerprint()
        if not actual_fp or not verify_mac(
            expected_cert_fp.lower().encode("ascii"),
            actual_fp.lower().encode("ascii"),
        ):
            close_code = 0x100
            raise P2PTransferError("cert_fingerprint_mismatch", fatal=True)

        stream_id = bridge.open_stream()
        client_mac = compute_client_mac(auth_key, file_uuid, expected_cert_fp)
        bridge.send_stream(stream_id, _build_auth_hello(file_uuid, client_mac))

        # Read RESUME_STATE: [type=0x01][resume_offset:8B][server_mac:32B]
        header = await bridge.read_exact(1 + 8 + 32, timeout=handshake_timeout)
        if header[0] != _MSG_RESUME_STATE:
            close_code = 0x101
            raise P2PTransferError("unexpected_resume_frame", fatal=True)
        resume_offset = struct.unpack("!Q", header[1:9])[0]
        server_mac = header[9:41]
        expected_server_mac = compute_server_mac(auth_key, file_uuid, expected_cert_fp, resume_offset)
        if not verify_mac(expected_server_mac, server_mac):
            close_code = 0x102
            raise P2PTransferError("server_auth_mismatch", fatal=True)
        if resume_offset > file_size:
            close_code = 0x103
            raise P2PTransferError("invalid_resume_offset", fatal=True)

        acked = resume_offset
        ack_updated = asyncio.Event()
        complete_future: asyncio.Future[tuple[bool, str]] = loop.create_future()
        meter = _SpeedMeter(initial_bytes=resume_offset)
        last_progress_at = 0.0

        async def _control_reader() -> None:
            nonlocal acked, last_progress_at
            try:
                while True:
                    tag = await bridge.read_exact(1, timeout=60.0)
                    msg_type = tag[0]
                    if msg_type == _MSG_PROGRESS_ACK:
                        val = struct.unpack("!Q", await bridge.read_exact(8, timeout=30.0))[0]
                        if val > acked:
                            acked = min(val, file_size)
                            ack_updated.set()
                            now = time.monotonic()
                            if on_progress is not None and (
                                now - last_progress_at >= _PROGRESS_INTERVAL_SECONDS or acked == file_size
                            ):
                                last_progress_at = now
                                on_progress(acked, meter.sample(acked, final=(acked == file_size)))
                    elif msg_type == _MSG_COMPLETE_ACK:
                        body = await bridge.read_exact(33, timeout=30.0)
                        ok = body[0] == 1
                        sha_hex = body[1:33].hex()
                        acked = file_size
                        ack_updated.set()
                        if on_progress is not None:
                            on_progress(file_size, meter.sample(file_size, final=True))
                        if not complete_future.done():
                            complete_future.set_result((ok, sha_hex))
                        return
                    else:
                        raise P2PTransferError(f"unknown_control_tag:{msg_type}", fatal=True)
            except Exception as exc:  # noqa: BLE001
                ack_updated.set()
                if not complete_future.done():
                    complete_future.set_exception(exc)

        ctrl_task = asyncio.create_task(_control_reader(), name="p2p-send-ctrl")
        fh = await asyncio.to_thread(_open_binary, file_path, "rb")
        try:
            if resume_offset > 0:
                await asyncio.to_thread(fh.seek, resume_offset)
            sent = resume_offset
            while sent < file_size:
                if complete_future.done():
                    break
                while sent - acked >= _INFLIGHT_WINDOW and not complete_future.done():
                    ack_updated.clear()
                    if sent - acked < _INFLIGHT_WINDOW or complete_future.done():
                        break
                    await asyncio.wait_for(ack_updated.wait(), timeout=30.0)
                if complete_future.done():
                    break
                to_read = min(_STREAM_READ_CHUNK, file_size - sent)
                chunk = await asyncio.to_thread(fh.read, to_read)
                if not chunk:
                    raise P2PTransferError("source_file_truncated", fatal=True)
                sent += len(chunk)
                bridge.send_stream(stream_id, chunk, end_stream=(sent >= file_size))
                await asyncio.sleep(0)
            if resume_offset == file_size:
                bridge.send_stream(stream_id, b"", end_stream=True)

            ok, remote_sha = await asyncio.wait_for(complete_future, timeout=60.0)
            if not ok or remote_sha != expected_sha256.lower():
                close_code = 0x104
                raise P2PTransferError("remote_checksum_mismatch", fatal=True)
            return transport
        finally:
            await asyncio.to_thread(fh.close)
            if not ctrl_task.done():
                ctrl_task.cancel()
            await asyncio.gather(ctrl_task, return_exceptions=True)
    finally:
        await bridge.close(error_code=close_code)


async def receive_file_p2p(
    *,
    endpoint: IceEndpoint,
    cert: EphemeralCert,
    remote_ufrag: str,
    remote_pwd: str,
    remote_candidates: list[str],
    auth_key: bytes,
    file_uuid: str,
    part_path: Path,
    final_path: Path,
    expected_size: int,
    expected_sha256: str,
    resume_offset: int,
    timeout: float,
    on_connected: Callable[[TransferTransport], None] | None = None,
    on_progress: ProgressCallback | None = None,
) -> TransferTransport:
    """Connect ICE + QUIC as Server (Receiver), verify client HMAC, and stream into part_path."""
    transport = await _connect_ice_and_notify(
        endpoint,
        remote_ufrag=remote_ufrag,
        remote_pwd=remote_pwd,
        remote_candidates=remote_candidates,
        timeout=timeout,
        on_connected=on_connected,
    )

    cfg = _base_quic_config(is_client=False, cert=cert)
    handshake_timeout = max(timeout, _HANDSHAKE_TIMEOUT_FLOOR)

    try:
        first_datagram = await asyncio.wait_for(endpoint.connection.recv(), timeout=handshake_timeout)
    except TimeoutError:
        raise P2PTransferError("quic_initial_timeout") from None
    except Exception as e:  # noqa: BLE001
        raise P2PTransferError(f"quic_initial_recv_failed: {e}") from e

    try:
        quic_header = pull_quic_header(Buffer(data=first_datagram), host_cid_length=cfg.connection_id_length)
    except Exception as e:  # noqa: BLE001
        raise P2PTransferError(f"invalid_quic_initial: {e}") from e

    quic = QuicConnection(
        configuration=cfg,
        original_destination_connection_id=quic_header.destination_cid,
    )
    loop = asyncio.get_running_loop()
    quic.receive_datagram(first_datagram, _DUMMY_PEER_ADDR, now=loop.time())

    bridge = _QuicIceBridge(endpoint.connection, quic)
    bridge._drain_events()
    bridge.start()
    close_code = 0
    try:
        await bridge.wait_handshake(timeout=handshake_timeout)
        peer_uuid, client_mac = await _read_auth_hello(bridge, timeout=handshake_timeout)
        if peer_uuid != file_uuid:
            close_code = 0x101
            raise P2PTransferError("file_uuid_mismatch", fatal=True)
        expected_client_mac = compute_client_mac(auth_key, file_uuid, cert.fingerprint)
        if not verify_mac(expected_client_mac, client_mac):
            close_code = 0x102
            raise P2PTransferError("client_auth_mismatch", fatal=True)

        stream_id = bridge.stream_id
        if stream_id is None:
            close_code = 0x103
            raise P2PTransferError("missing_stream_id", fatal=True)

        actual_part_size = part_path.stat().st_size if part_path.is_file() else 0
        safe_resume = min(resume_offset, actual_part_size, expected_size)

        server_mac = compute_server_mac(auth_key, file_uuid, cert.fingerprint, safe_resume)
        bridge.send_stream(
            stream_id,
            bytes([_MSG_RESUME_STATE]) + struct.pack("!Q", safe_resume) + server_mac,
        )

        hasher = hashlib.sha256()
        await asyncio.to_thread(part_path.parent.mkdir, parents=True, exist_ok=True)
        mode: Literal["r+b", "w+b"] = "r+b" if part_path.is_file() else "w+b"
        fh = await asyncio.to_thread(_open_binary, part_path, mode)
        try:
            if safe_resume > 0:
                def _hash_prefix() -> None:
                    fh.seek(0)
                    remaining = safe_resume
                    while remaining > 0:
                        buf = fh.read(min(1024 * 1024, remaining))
                        if not buf:
                            break
                        hasher.update(buf)
                        remaining -= len(buf)
                    fh.truncate(safe_resume)
                    fh.seek(safe_resume)

                await asyncio.to_thread(_hash_prefix)
            else:
                await asyncio.to_thread(fh.truncate, 0)
                await asyncio.to_thread(fh.seek, 0)

            received = safe_resume
            last_ack_bytes = received
            last_ack_time = time.monotonic()
            last_progress_time = last_ack_time
            meter = _SpeedMeter(initial_bytes=received)

            while received < expected_size:
                chunk = await bridge.read_chunk(_STREAM_READ_CHUNK, timeout=60.0)
                if not chunk:
                    raise P2PTransferError("stream_truncated_before_eof")
                if received + len(chunk) > expected_size:
                    close_code = 0x105
                    raise P2PTransferError("received_exceeds_expected_size", fatal=True)
                await asyncio.to_thread(fh.write, chunk)
                hasher.update(chunk)
                received += len(chunk)
                now = time.monotonic()
                if received - last_ack_bytes >= _ACK_INTERVAL_BYTES or now - last_ack_time >= _ACK_INTERVAL_SECONDS:
                    last_ack_bytes = received
                    last_ack_time = now
                    bridge.send_stream(stream_id, bytes([_MSG_PROGRESS_ACK]) + struct.pack("!Q", received))
                if on_progress is not None and (
                    now - last_progress_time >= _PROGRESS_INTERVAL_SECONDS or received == expected_size
                ):
                    last_progress_time = now
                    on_progress(received, meter.sample(received, final=(received == expected_size)))

            await asyncio.to_thread(fh.flush)
        finally:
            await asyncio.to_thread(fh.close)

        actual_digest = hasher.digest()
        actual_hex = actual_digest.hex()
        ok = actual_hex == expected_sha256.lower() and part_path.stat().st_size == expected_size
        bridge.send_stream(
            stream_id,
            bytes([_MSG_COMPLETE_ACK, 1 if ok else 0]) + actual_digest,
            end_stream=True,
        )
        await bridge.flush_now()
        if ok:
            await bridge.wait_peer_close(timeout=0.5)
        if not ok:
            close_code = 0x104
            raise P2PTransferError("checksum_mismatch", fatal=True)

        await asyncio.to_thread(os.replace, part_path, final_path)
        return transport
    finally:
        await bridge.close(error_code=close_code)
