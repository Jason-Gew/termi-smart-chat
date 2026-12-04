"""Bounded, thread-safe diagnostic stream. Never touches Textual from a sink."""
import re
from collections import deque
from collections.abc import Iterable
from dataclasses import dataclass
from threading import Lock

from loguru import logger

from termi_smart_chat.model import constant


def redact(value: str) -> str:
    value = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", value)
    value = "".join(c if c.isprintable() else " " for c in value)
    value = re.sub(r"(?i)(bearer\s+)\S+", r"\1[redacted]", value)
    value = re.sub(r'''(?i)((?:password|passwd|token|api[_-]?key|secret|authorization|psk)["']?\s*[=:]\s*)(?:"[^"]*"|'[^']*'|[^\s&,;]+)''',
                   r"\1[redacted]", value)
    value = re.sub(r"(https?://)[^/\s@]+@", r"\1[redacted]@", value)
    value = re.sub(r"(https?://[^\s?#]+)[?#]\S*", r"\1?[redacted]", value)
    value = re.sub(r"\bsk-[A-Za-z0-9_-]+", "[redacted]", value)
    return value[:4096]


@dataclass(frozen=True)
class LogEntry:
    sequence: int
    time: str
    level: int
    level_name: str
    module: str
    text: str


class UiLogBuffer:

    def __init__(self, capacity: int = 2000, secrets: tuple[str, ...] = ()) -> None:
        if capacity < 1:
            raise ValueError("capacity must be positive")
        self._secrets = tuple(s for s in secrets if s)
        self._lock = Lock()
        self._entries: deque[LogEntry] = deque(maxlen=capacity)
        self.sequence = 0
        self.dropped = 0

    def sink(self, message) -> None:
        try:
            self._store(message)

        except (RuntimeError, Exception):
            # A diagnostic view must neither recurse into logging nor write to the TUI terminal.
            return

    def add_secrets(self, secrets: Iterable[str]) -> None:
        additions = [s for s in secrets if s]
        if not additions:
            return
        with self._lock:
            self._secrets = tuple(dict.fromkeys((*self._secrets, *additions)))

    def _store(self, message) -> None:
        record = message.record
        module = record["name"] or ""
        if not module.startswith("termi_smart_chat"):
            return
        text = record["message"]
        with self._lock:
            active_secrets = self._secrets
        for secret in active_secrets:
            text = text.replace(secret, "[redacted]")
        with self._lock:
            self.sequence += 1
            if len(self._entries) == self._entries.maxlen:
                self.dropped += 1
            self._entries.append(LogEntry(self.sequence, record["time"].strftime(constant.LOG_TIME_FORMAT),
                                          record["level"].no, record["level"].name, module,
                                          redact(text)))

    def read(self, after: int, limit: int = 100) -> list[LogEntry]:
        with self._lock:
            return [entry for entry in self._entries if entry.sequence > after][:limit]

    def install(self) -> int:
        return logger.add(self.sink, level="DEBUG", format="{message}", catch=True,
                          diagnose=False, backtrace=False)

