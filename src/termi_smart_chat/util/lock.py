import os
from pathlib import Path

import psutil


class InstanceLockError(RuntimeError):
    pass


class InstanceLock:
    """data/.lock 单实例锁，内容为 PID；残留锁中的 PID 不在运行时自动接管。"""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._held = False

    def acquire(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        for _ in range(2):
            try:
                fd = os.open(self._path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                pid = self._read_pid()
                if pid is not None and pid != os.getpid() and psutil.pid_exists(pid):
                    raise InstanceLockError(f"another instance is running (pid {pid})")
                self._path.unlink(missing_ok=True)
                continue
            with os.fdopen(fd, "w", encoding="ascii") as f:
                f.write(str(os.getpid()))
            self._held = True
            return
        raise InstanceLockError(f"cannot acquire lock {self._path}")

    def release(self) -> None:
        if self._held:
            self._path.unlink(missing_ok=True)
            self._held = False

    def _read_pid(self) -> int | None:
        try:
            return int(self._path.read_text(encoding="ascii").strip())
        except (OSError, ValueError):
            return None

    def __enter__(self) -> "InstanceLock":
        self.acquire()
        return self

    def __exit__(self, *exc: object) -> None:
        self.release()
