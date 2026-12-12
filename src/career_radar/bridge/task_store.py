"""Task Store: one verified JSON document per task, below ``~/.career-radar/tasks``. I/O layer.

Layout (the base directory is injectable; the default is ``~/.career-radar``)::

    <base>/tasks/<owner-lower>/<repo-lower>/<task-id>/task.json
    <base>/tasks/<owner-lower>/<repo-lower>/.locks/<task-id>.lock
    <base>/tasks/<owner-lower>/<repo-lower>/.locks/publish.lock

The store is separate from the watcher: it never reads or writes ``bridge-state.json`` or
``watcher.lock`` and does not import state.py, lock.py or watcher.py. It calls no network, no git and
no Claude.

Writing one task (``update_task`` / ``LockedTask.update``)
  1. take the task lock (the publish lock first when both are needed: publish -> task, always)
  2. open the task directory with descriptors (no links, owner and modes checked)
  3. remove stray temporary files of an earlier crash (safe: we are the only writer)
  4. read ``task.json`` through the open descriptor (size limit) and verify it completely
  5. apply the caller's pure function
  6. check that no existing event was changed or removed, and that identity and limits are intact
  7. verify the new document completely (hash chain, replayed status/usage/approval)
  8. write a temporary file, sync it, rename it over ``task.json``, sync the directory
  The lock is held only for this read-modify-write, never while Claude or git would run.
  ``LockedTask`` stops working when the lock block ends (``lock_released``).
  If step 8 fails BEFORE the rename the old file is intact (an ordinary error). If only the final
  directory sync fails the new file is in place: ``commit_uncertain`` (see ``TaskStoreError.uncertain``).
  Creating directories (``create_task``) syncs each new directory and then its parent first;
  a failure there is ``create_uncertain``.

Nothing is repaired automatically: a document that fails verification raises and stays untouched.

Errors (two classes, both carry a stable ``reason``; SafeFsError never escapes)
- ``TaskStoreError``: the store, the file system and the locks (``busy``, ``lock_order``,
  ``lock_released``, ``already_exists``, ``commit_uncertain`` ...). ``.uncertain`` marks the outcomes
  where the change may already be on disk.
- ``task_record.TaskRecordError``: the CONTENT of a document or of a requested change (bad chain,
  bad transition, too large ...), including whatever a ``change`` function raises.
"""

import logging
import os
import re
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from career_radar.bridge import safe_fs, task_record
from career_radar.bridge.task_record import TaskRecord
from career_radar.bridge.tasks import Limits

LOGGER = logging.getLogger(__name__)

TASKS_DIR = "tasks"
LOCKS_DIR = ".locks"
TASK_FILE = "task.json"
PUBLISH_LOCK = "publish.lock"
DEFAULT_LOCK_TIMEOUT_SECONDS = 5.0
_TASK_DIR_RE = re.compile(r"[1-9][0-9]{0,14}", re.ASCII)

# Locks this thread holds, to enforce the order publish -> task and "one task lock at a time".
_held = threading.local()


# Outcomes where the disk may already hold the change: never retry these automatically, re-read first.
UNCERTAIN_REASONS = frozenset({"commit_uncertain", "create_uncertain"})


class TaskStoreError(Exception):
    """The store refused to do something. ``reason`` is a stable code (also used for file-system
    problems, where it is the SafeFsError reason, and ``busy`` when a lock timed out).

    ``uncertain`` is true for ``commit_uncertain`` (the file was replaced but the directory sync
    failed) and ``create_uncertain`` (a directory exists but its durability is unconfirmed). Unlike an
    ordinary failure the change may already be on disk, so callers must reload the task and decide;
    a blind retry could apply the change twice."""

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason

    @property
    def uncertain(self) -> bool:
        return self.reason in UNCERTAIN_REASONS


@dataclass(frozen=True)
class TaskListing:
    """Result of ``list_tasks``: readable tasks plus every entry that could not be read and why.
    A bad entry is reported, never skipped silently and never repaired."""

    tasks: tuple[TaskRecord, ...]
    problems: tuple[tuple[str, str], ...]  # (directory entry name, reason code)


def default_base() -> Path:
    return Path.home() / ".career-radar"


@contextmanager
def _translate() -> Iterator[None]:
    try:
        yield
    except safe_fs.LockTimeout as exc:
        raise TaskStoreError("busy", str(exc)) from exc
    except safe_fs.SafeFsError as exc:
        raise TaskStoreError(exc.reason, str(exc)) from exc


def _held_locks() -> list[str]:
    if not hasattr(_held, "items"):
        _held.items = []
    return _held.items


def _enter_lock(kind: str) -> None:
    held = _held_locks()
    if kind == "publish" and "task" in held:
        raise TaskStoreError("lock_order", "the publish lock must be taken before a task lock")
    if kind == "publish" and "publish" in held:
        raise TaskStoreError("lock_order", "the publish lock is already held by this thread")
    if kind == "task" and "task" in held:
        raise TaskStoreError("lock_order", "only one task lock may be held at a time")
    held.append(kind)


def _leave_lock() -> None:
    _held_locks().pop()


_LOCK_TOKEN = object()  # only task_lock() has it; see LockedTask.__init__


class LockedTask:
    """A task whose lock is held. Obtained from ``TaskStore.task_lock``; valid only inside the block.

    Guards (all raise TaskStoreError, before any file is touched):
    - ``lock_required``: it cannot be built directly, only by ``task_lock`` while this thread holds a
      task lock. (Python cannot stop code that deliberately reaches into private names; this stops
      accidental and casual bypasses.)
    - ``wrong_thread``: only the thread that took the lock may use it.
    - ``lock_released``: the block has ended; the descriptor is forgotten and never reused.
    - ``reentrant``: the ``change`` function must be pure and may not call back into this object
      (a nested update would be overwritten by the outer one and lose data).
    - ``reload_required``: after an uncertain write (``commit_uncertain``/``create_uncertain``) the
      next write is refused until ``load()`` has been called, so a retry is always a decision made
      from the re-read document, never a blind repeat.
    """

    def __init__(self, token: object, store: "TaskStore", repo: str, task_id: int, repo_fd: int) -> None:
        if token is not _LOCK_TOKEN or "task" not in _held_locks():
            raise TaskStoreError("lock_required", "a LockedTask is created only by TaskStore.task_lock")
        self._store = store
        self._repo = repo
        self._task_id = task_id
        self._repo_fd = repo_fd
        self._active = True
        self._owner = threading.get_ident()
        self._busy = False
        self._needs_reload = False

    def _deactivate(self) -> None:
        """Called by ``task_lock`` just before the lock is released. The descriptor is forgotten here
        because the block closes it: using the number later could hit an unrelated open file."""
        self._active = False
        self._repo_fd = -1

    def _guard(self) -> None:
        if threading.get_ident() != self._owner:
            raise TaskStoreError("wrong_thread", "a task lock may only be used by the thread that took it")
        if not self._active:
            raise TaskStoreError("lock_released", "this task lock has ended; take the lock again")
        if self._busy:
            raise TaskStoreError("reentrant", "do not use the task from inside its own change function")

    def load(self) -> TaskRecord:
        self._guard()
        self._busy = True
        try:
            record = self._store._read(self._repo_fd, self._repo, self._task_id)
        finally:
            self._busy = False
        self._needs_reload = False  # a successful re-read acknowledges an earlier uncertain write
        return record

    def _write(self, action: Callable[[], TaskRecord]) -> TaskRecord:
        self._guard()
        if self._needs_reload:
            raise TaskStoreError("reload_required", "an earlier write was uncertain; call load() first")
        self._busy = True
        try:
            return action()
        except TaskStoreError as exc:
            if exc.uncertain:
                self._needs_reload = True
            raise
        finally:
            self._busy = False

    def update(self, change: Callable[[TaskRecord], TaskRecord]) -> TaskRecord:
        """Apply the pure function ``change`` and store the result (steps 2-8 in the module doc)."""
        return self._write(lambda: self._update_locked(change))

    def _update_locked(self, change: Callable[[TaskRecord], TaskRecord]) -> TaskRecord:
        store = self._store
        with _translate():
            task_fd = safe_fs.open_subdir(self._repo_fd, str(self._task_id), uid=store._uid)
            try:
                safe_fs.cleanup_stale_tmp(task_fd, TASK_FILE)
                old = store._read_in(task_fd, self._repo, self._task_id)
                new = change(old)
                if not isinstance(new, TaskRecord):
                    raise TaskStoreError("bad_change", "the change function must return a TaskRecord")
                task_record.check_append_only(old, new)
                task_record.verify_record(new)
                if task_record.same_document(new, old):
                    return old
                safe_fs.atomic_write(task_fd, TASK_FILE, task_record.dumps(new))
                return new
            finally:
                os.close(task_fd)

    def _create(self, record: TaskRecord) -> TaskRecord:
        return self._write(lambda: self._create_locked(record))

    def _create_locked(self, record: TaskRecord) -> TaskRecord:
        store = self._store
        payload = task_record.dumps(record)
        with _translate():
            # create=True syncs the new task directory and then its parent (the repository directory),
            # so the directory entry is durable before task.json is written into it.
            task_fd = safe_fs.open_subdir(self._repo_fd, str(self._task_id), create=True, uid=store._uid)
            try:
                existing = safe_fs.read_file(
                    task_fd, TASK_FILE, max_bytes=task_record.MAX_FILE_BYTES, uid=store._uid
                )
                if existing is not None:
                    raise TaskStoreError("already_exists", f"task {self._task_id} already exists")
                safe_fs.cleanup_stale_tmp(task_fd, TASK_FILE)
                safe_fs.atomic_write(task_fd, TASK_FILE, payload)
            finally:
                os.close(task_fd)
        return record


class TaskStore:
    def __init__(
        self,
        base: Path | None = None,
        *,
        uid: int | None = None,
        lock_timeout: float = DEFAULT_LOCK_TIMEOUT_SECONDS,
    ) -> None:
        """``base`` and ``uid`` are injectable so tests never touch the real home directory."""
        with _translate():
            safe_fs.check_supported()  # unsupported_platform etc. arrive as TaskStoreError, like every other failure
        self._base = Path(base) if base is not None else default_base()
        self._uid = uid
        self._timeout = lock_timeout

    # --- paths -------------------------------------------------------------------------------

    def _open_repo(self, repo: str, *, create: bool) -> int:
        owner, name = task_record.repo_key(repo)
        base_fd = safe_fs.open_base(self._base, create=create, uid=self._uid)
        try:
            return safe_fs.open_path(base_fd, [TASKS_DIR, owner, name], create=create, uid=self._uid)
        finally:
            os.close(base_fd)

    def _read_in(self, task_fd: int, repo: str, task_id: int) -> TaskRecord:
        data = safe_fs.read_file(task_fd, TASK_FILE, max_bytes=task_record.MAX_FILE_BYTES, uid=self._uid)
        if data is None:
            raise TaskStoreError("missing_task_json", f"task {task_id} has no {TASK_FILE}")
        record = task_record.loads(data)
        if (
            task_record.repo_key(record.repo) != task_record.repo_key(repo)
            or record.task_id != task_id
        ):
            raise TaskStoreError("identity_mismatch", f"the document in task {task_id} belongs to another task")
        return record

    def _read(self, repo_fd: int, repo: str, task_id: int) -> TaskRecord:
        with _translate():
            task_fd = safe_fs.open_subdir(repo_fd, str(task_id), uid=self._uid)
            try:
                return self._read_in(task_fd, repo, task_id)
            finally:
                os.close(task_fd)

    # --- locks -------------------------------------------------------------------------------

    @contextmanager
    def task_lock(self, repo: str, task_id: int, *, create: bool = False) -> Iterator[LockedTask]:
        """Hold the task's lock. Only one task lock at a time, and never before the publish lock."""
        task_record.validate_task_id(task_id)
        _enter_lock("task")
        try:
            with _translate():
                repo_fd = self._open_repo(repo, create=create)
                try:
                    locks_fd = safe_fs.open_subdir(repo_fd, LOCKS_DIR, create=create, uid=self._uid)
                    try:
                        with safe_fs.file_lock(
                            locks_fd, f"{task_id}.lock", timeout=self._timeout, uid=self._uid
                        ):
                            locked = LockedTask(_LOCK_TOKEN, self, repo, task_id, repo_fd)
                            try:
                                yield locked
                            finally:
                                locked._deactivate()  # before the lock and the descriptors are released
                    finally:
                        os.close(locks_fd)
                finally:
                    os.close(repo_fd)
        finally:
            _leave_lock()

    @contextmanager
    def publish_lock(self, repo: str) -> Iterator[None]:
        """The repository-wide publish lock. A primitive only: nothing publishes in this version.
        Take it BEFORE any task lock (publish -> task); the reverse order raises ``lock_order``."""
        _enter_lock("publish")
        try:
            with _translate():
                repo_fd = self._open_repo(repo, create=True)
                try:
                    locks_fd = safe_fs.open_subdir(repo_fd, LOCKS_DIR, create=True, uid=self._uid)
                    try:
                        with safe_fs.file_lock(locks_fd, PUBLISH_LOCK, timeout=self._timeout, uid=self._uid):
                            yield
                    finally:
                        os.close(locks_fd)
                finally:
                    os.close(repo_fd)
        finally:
            _leave_lock()

    # --- public operations -------------------------------------------------------------------

    def create_task(
        self,
        repo: str,
        task_id: int,
        issue: int,
        limits: Limits,
        *,
        now: datetime,
        actor: str = "local",
    ) -> TaskRecord:
        """Create the task in ``requested``. Refuses to overwrite an existing task."""
        record = task_record.new_task(repo, task_id, issue, limits, now=now, actor=actor)
        with self.task_lock(repo, task_id, create=True) as locked:
            return locked._create(record)

    def load_task(self, repo: str, task_id: int) -> TaskRecord:
        """Read and fully verify a task. Needs no lock: a replace is atomic."""
        task_record.validate_task_id(task_id)
        with _translate():
            repo_fd = self._open_repo(repo, create=False)
            try:
                return self._read(repo_fd, repo, task_id)
            finally:
                os.close(repo_fd)

    def update_task(
        self, repo: str, task_id: int, change: Callable[[TaskRecord], TaskRecord]
    ) -> TaskRecord:
        with self.task_lock(repo, task_id) as locked:
            return locked.update(change)

    def list_tasks(self, repo: str) -> TaskListing:
        """Every task of one repository, ordered by id, plus a list of unreadable entries."""
        try:
            with _translate():
                repo_fd = self._open_repo(repo, create=False)
        except TaskStoreError as exc:
            if exc.reason == "not_found":
                return TaskListing((), ())
            raise
        tasks: list[TaskRecord] = []
        problems: list[tuple[str, str]] = []
        try:
            with _translate():
                names = safe_fs.list_names(repo_fd)
            for name in names:
                if name == LOCKS_DIR:
                    continue
                if _TASK_DIR_RE.fullmatch(name) is None:
                    problems.append((name, "unexpected_entry"))
                    continue
                try:
                    tasks.append(self._read(repo_fd, repo, int(name)))
                except (TaskStoreError, task_record.TaskRecordError) as exc:
                    problems.append((name, getattr(exc, "reason", type(exc).__name__)))
        finally:
            os.close(repo_fd)
        tasks.sort(key=lambda item: item.task_id)
        return TaskListing(tuple(tasks), tuple(problems))
