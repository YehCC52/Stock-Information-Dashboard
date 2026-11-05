"""Serialize report and review publication across processes and threads."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import date
import os
from pathlib import Path
import threading


_guard = threading.Lock()
_locks: dict[str, threading.RLock] = {}
_active = threading.local()


@contextmanager
def report_publication_lock(directory: Path, report_date: date, *, read_only: bool = False):
    path = directory.resolve() / f".{report_date.isoformat()}.publish.lock"
    key = str(path)
    with _guard:
        mutex = _locks.setdefault(key, threading.RLock())
    with mutex:
        active = getattr(_active, "paths", set())
        if key in active or (read_only and not path.exists()):
            yield
            return
        if not read_only:
            path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("rb" if read_only else "a+b") as handle:
            if os.name == "nt":
                import msvcrt
                if not read_only and path.stat().st_size == 0:
                    handle.write(b"\0")
                    handle.flush()
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_SH if read_only else fcntl.LOCK_EX)
            _active.paths = active | {key}
            try:
                yield
            finally:
                _active.paths = active
                if os.name == "nt":
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
