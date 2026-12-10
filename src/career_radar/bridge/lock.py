"""Single-instance lock so two watchers never answer the same comment.

Uses fcntl.flock (macOS/Linux). The OS releases the lock when the process exits,
even after a crash, so a stale lock file never blocks a restart.
"""

import fcntl
import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path


class AlreadyRunningError(Exception):
    """Another watcher already holds the global watcher lock."""


# One global lock for every watcher, independent of --state-file, repo or issue.
DEFAULT_LOCK_PATH = Path.home() / ".career-radar" / "watcher.lock"


@contextmanager
def single_instance(lock_path: Path | None = None) -> Iterator[Path]:
    """Hold an exclusive non-blocking global lock for the with-block.

    shortcut: one watcher at a time for this user account (the lock lives under
    ~/.career-radar; it also keeps the shared state file free of concurrent
    writes); move to per-issue locks when several issues must be watched in parallel.
    """
    lock_path = lock_path or DEFAULT_LOCK_PATH
    lock_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise AlreadyRunningError(
                f"another watcher is already running (lock: {lock_path}); "
                "stop it first or wait for it to finish"
            ) from exc
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()}\n".encode())  # informational only
        yield lock_path
    finally:
        os.close(fd)  # closing releases the flock
