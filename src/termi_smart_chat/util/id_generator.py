import threading
import time
import uuid


class Snowflake:

    EPOCH = 1767225600000   # 2026-01-01 00:00:00 UTC
    WAIT_TIMEOUT = 0.005

    def __init__(self, worker_id: int = 0):
        if not 0 <= worker_id <= 1023:
            raise ValueError("worker_id must between 0 ~ 1023")
        self.worker_id = worker_id
        self._lock = threading.Lock()
        self._last_ms = -1
        self._seq = 0

    def next_id(self) -> int:
        with self._lock:
            ms = time.time_ns() // 1_000_000
            if ms < self._last_ms:
                raise RuntimeError(f"clock moved backwards by {self._last_ms - ms}ms")
            if ms == self._last_ms:
                seq = (self._seq + 1) & 0xFFF
                if seq == 0:
                    ms = self._wait_next_ms(self._last_ms)
            else:
                seq = 0
            self._last_ms, self._seq = ms, seq
            return ((ms - self.EPOCH) << 22) | (self.worker_id << 12) | seq

    def _wait_next_ms(self, last_ms: int) -> int:
        """等待进入下一毫秒；超时抛出异常且不修改内部状态。"""
        deadline = time.monotonic() + self.WAIT_TIMEOUT
        while True:
            ms = time.time_ns() // 1_000_000
            if ms > last_ms:
                return ms
            if time.monotonic() > deadline:
                raise RuntimeError("timed out waiting for next millisecond")
            time.sleep(0)


_default = Snowflake(0)


def next_id() -> int:
    return _default.next_id()


def compact_uuid(value: uuid.UUID | str) -> str:
    """规范 UUID 文本：32 位小写十六进制，不含 '-'。"""
    if isinstance(value, str):
        value = uuid.UUID(value)
    return value.hex


def new_uuid4() -> str:
    return compact_uuid(uuid.uuid4())


def new_uuid5(namespace: uuid.UUID, name: str) -> str:
    return compact_uuid(uuid.uuid5(namespace, name))


def new_message_uuid() -> str:
    return compact_uuid(uuid.uuid7())
