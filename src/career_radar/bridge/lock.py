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
    """Another watcher holds the lock for this state file."""


def lock_path_for(state_path: Path) -> Path:
    return state_path.with_suffix(".lock")


@contextmanager
def single_instance(state_path: Path) -> Iterator[Path]:
    """Hold an exclusive non-blocking lock tied to `state_path` for the with-block.

    shortcut: the lock is per state file; two watchers started with different
    --state-file values are not excluded. Upgrade if multiple state files are used.
    """
    lock_path = lock_path_for(state_path)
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
