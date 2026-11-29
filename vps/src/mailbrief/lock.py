"""Non-blocking process lock (PRD §3.2 F2.1).

`fcntl.flock(LOCK_EX | LOCK_NB)` on one file serializes cron runs, `/mail`
commands and the optional HTTP trigger. The kernel releases the lock when the
owning process exits, so a crashed run never leaves a stale lock to clean up.
The file stores only the PID; it never contains mail content.
"""

from __future__ import annotations

import fcntl
import os
from pathlib import Path


class LockError(RuntimeError):
    pass


class ProcessLock:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self._fd: int | None = None

    @property
    def acquired(self) -> bool:
        return self._fd is not None

    def acquire(self) -> bool:
        if self._fd is not None:
            return True
        try:
            fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        except OSError as exc:
            raise LockError(f"cannot open lock file {self.path}: {exc}") from exc
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            return False
        except OSError as exc:
            os.close(fd)
            raise LockError(f"cannot lock {self.path}: {exc}") from exc
        self._fd = fd
        try:
            os.ftruncate(fd, 0)
            os.lseek(fd, 0, os.SEEK_SET)
            os.write(fd, f"{os.getpid()}\n".encode("ascii"))
        except OSError:
            # The lock itself is held; a diagnostic PID write failure is not
            # a reason to release it.
            pass
        return True

    def release(self) -> None:
        fd, self._fd = self._fd, None
        if fd is None:
            return
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    def __enter__(self) -> "ProcessLock":
        if not self.acquire():
            raise LockError(f"already locked: {self.path}")
        return self

    def __exit__(self, *_exc: object) -> None:
        self.release()


__all__ = ["LockError", "ProcessLock"]
