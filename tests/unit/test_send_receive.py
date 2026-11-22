"""消息发送、接收确认和分片投递。"""
import asyncio
import os
import threading
import time
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from termi_smart_chat.config.mqtt_config import BrokerConfig
from termi_smart_chat.model.exception import BrokerRejected
from termi_smart_chat.model.message import CLIENT_MAX_PACKET, Envelope, EnvelopeHeader, EnvelopeType, \
    FileChunkPayload, IncomingMessage
from termi_smart_chat.service.base import QUOTA_EXCEEDED, ack_rejection
from termi_smart_chat.service.file_operation import CHUNK_RETRY_DELAYS, MAX_CHUNK, chunk_size_for, publish_with_retry
from termi_smart_chat.service.mqtt_service import PahoBrokerManager, _release_client
from termi_smart_chat.util.id_generator import new_message_uuid
from termi_smart_chat.util.time import utc_now


class _Reason:
    def __init__(self, value: int, failure: bool, name: str) -> None:
        self.value = value
        self.is_failure = failure
        self._name = name

    def __str__(self) -> str:
        return self._name


def _chunk_wire_size(chunk_len: int) -> int:
    payload = FileChunkPayload(file_uuid="01234567-89ab-cdef-0123-456789abcdef", index=999_999,
                               data=os.urandom(chunk_len))
    header = EnvelopeHeader(
        uuid=new_message_uuid(), type=EnvelopeType.FILE_CHUNK,
        session_uuid="84b4bd1f-f8b5-544a-ab0a-e2c58f00f079",
        sender_uuid="b9dffabd-177f-4c07-a52e-dc18cb911384", sent_at=utc_now(),
    )
    ciphertext = AESGCM(os.urandom(32)).encrypt(os.urandom(12), payload.model_dump_json().encode(),
                                                header.canonical())
    envelope = Envelope(**header.model_dump(), nonce=os.urandom(12), ciphertext=ciphertext,
                        signature=os.urandom(64))
    return len(envelope.to_bytes())


def test_ack_rejection_marks_only_quota_retryable():
    assert ack_rejection("emqx", _Reason(0, False, "Success")) is None
    assert ack_rejection("emqx", None) is None
    quota = ack_rejection("emqx", _Reason(QUOTA_EXCEEDED, True, "Quota exceeded"))
    assert quota is not None and quota.retryable and quota.code == QUOTA_EXCEEDED
    other = ack_rejection("emqx", _Reason(144, True, "Topic name invalid"))
    assert other is not None and not other.retryable and other.code == 144


def test_chunk_envelope_fits_broker_packet():
    chunk = chunk_size_for(1024 * 1024)
    assert chunk < MAX_CHUNK
    assert _chunk_wire_size(chunk) <= CLIENT_MAX_PACKET
    for max_packet in (8 * 1024, 64 * 1024, 256 * 1024, 1024 * 1024):
        size = chunk_size_for(max_packet)
        assert 1 <= size <= MAX_CHUNK
        assert _chunk_wire_size(size) <= min(max_packet, CLIENT_MAX_PACKET)


async def test_quota_retry_backs_off_and_slows_the_next_chunk():
    calls = 0

    async def send() -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise BrokerRejected("emqx", "Quota exceeded", code=QUOTA_EXCEEDED, retryable=True)

    slept: list[float] = []

    async def sleep(seconds: float) -> None:
        slept.append(seconds)

    pace = await publish_with_retry(send, pace=0.0, sleep=sleep)
    assert calls == 2
    assert slept == [1]
    assert pace == 1


async def test_timeout_retries_without_slowing_later_chunks():
    calls = 0

    async def send() -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise BrokerRejected("emqx", "timeout", retryable=True)

    slept: list[float] = []

    async def sleep(seconds: float) -> None:
        slept.append(seconds)

    pace = await publish_with_retry(send, pace=0.0, sleep=sleep)
    assert calls == 2
    assert slept == [1]
    assert pace == 0.0


async def test_non_retryable_rejection_is_immediate():
    slept: list[float] = []

    async def send() -> None:
        raise BrokerRejected("emqx", "not sent", retryable=False)

    async def sleep(seconds: float) -> None:
        slept.append(seconds)

    with pytest.raises(BrokerRejected):
        await publish_with_retry(send, pace=0.0, sleep=sleep)
    assert slept == []


async def test_retries_stop_after_the_backoff_schedule():
    slept: list[float] = []

    async def send() -> None:
        raise BrokerRejected("emqx", "Quota exceeded", code=QUOTA_EXCEEDED, retryable=True)

    async def sleep(seconds: float) -> None:
        slept.append(seconds)

    with pytest.raises(BrokerRejected):
        await publish_with_retry(send, pace=0.0, sleep=sleep)
    assert slept == list(CHUNK_RETRY_DELAYS)


class _Sink:
    def emit(self, event: object) -> None:
        return None


class _MqttMsg:
    def __init__(self, payload: bytes) -> None:
        self.payload = payload
        self.qos = 1
        self.mid = 7
        self.topic = "tsc/in"
        self.retain = False


def _manager() -> PahoBrokerManager:
    cfg = BrokerConfig(name="emqx", host="127.0.0.1", port=1883, tls=False)
    return PahoBrokerManager(SimpleNamespace(brokers=[cfg]), _Sink())  # type: ignore[arg-type]


def _incoming() -> IncomingMessage:
    return IncomingMessage(
        broker="emqx", endpoint="127.0.0.1:1883", generation=1, mid=1, qos=1, topic="tsc/in",
        payload=b"a", retain=False, received_at=utc_now(),
    )


async def test_message_callback_returns_while_the_consumer_is_stalled():
    mgr = _manager()
    mgr._loop = asyncio.get_running_loop()
    mgr._queue = asyncio.Queue(maxsize=1)
    await mgr._queue.put(_incoming())
    mgr._ensure_pump()
    conn = next(iter(mgr._conns.values()))
    conn.client = SimpleNamespace(_thread_terminate=False, _sock=None, _sockpairW=None, _thread=None,
                                  disconnect=lambda: None, ack=lambda *args: None)
    conn.generation = 1
    finished = threading.Event()

    def call() -> None:
        mgr._on_message(conn, _MqttMsg(b"x" * 1024))
        finished.set()

    threading.Thread(target=call, daemon=True).start()
    try:
        assert finished.wait(1)
    finally:
        await mgr.stop()


def test_release_client_does_not_wait_for_an_inflight_publish():
    class _Client:
        def __init__(self) -> None:
            self._thread_terminate = False
            self._sock = None
            self._sockpairW = None
            self._thread = threading.Thread(target=self._spin, daemon=True)
            self._thread.start()

        def _spin(self) -> None:
            while not self._thread_terminate:
                time.sleep(0.01)

        def disconnect(self) -> None:
            return None

        def loop_stop(self) -> None:
            while True:
                time.sleep(1)

    client = _Client()
    started = time.perf_counter()
    _release_client(client)  # type: ignore[arg-type]
    assert time.perf_counter() - started < 1
    assert not client._thread.is_alive()
