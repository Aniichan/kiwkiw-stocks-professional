"""Lock anti-dua-proses via flock (fix QC lock race/pid-reuse).

Kernel melepas flock saat proses mati; file rusak/pid reuse tidak relevan.
"""
from __future__ import annotations

import fcntl
import os
from pathlib import Path


class Lock:
    def __init__(self, path: str):
        self.path = Path(path)
        self.held = False
        self._fd = None

    def acquire(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            return False
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()}\n".encode())
        self._fd, self.held = fd, True
        return True

    def touch(self) -> None:
        if self.held:
            os.utime(self.path)

    def release(self) -> None:
        if self._fd is not None:
            try:
                fcntl.flock(self._fd, fcntl.LOCK_UN)
            finally:
                os.close(self._fd)
            self._fd = None
        self.held = False
