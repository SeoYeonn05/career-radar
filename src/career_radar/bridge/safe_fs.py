"""Small, strict file-system primitives for the task store (macOS and Linux). I/O only.

Rules that every function here follows
- Paths are walked with directory file descriptors (``dir_fd``) and ``O_NOFOLLOW``, so a symbolic
  link in any component below the base directory is refused, and there is no gap between "check the
  path" and "open the path". Ownership and permissions are checked with ``fstat`` on the OPEN
  descriptor: directories must be mode 0700 and files mode 0600, owned by the expected user.
  The base directory itself (for example ``~/.career-radar``, which the watcher also uses) only has
  to be owned by the user and not writable by group or others.
- A file is replaced atomically: a uniquely named temporary file (created 0600, ``O_EXCL``), data
  written, file synced, ``rename`` over the target, directory synced. A crash leaves either the old
  or the new complete file, plus at most a stray temporary file that is never read.
- Syncing uses ``F_FULLFSYNC`` where the platform has it (macOS: plain fsync does not flush the
  drive cache). Only "F_FULLFSYNC is not supported here" falls back to ``fsync``; any real I/O
  error stops the operation.
- Locks are ``flock`` locks on files that are never deleted. They are advisory, belong to the open
  file description, are released by the OS when the process ends (even after a crash) and are not
  inherited by child processes (descriptors are close-on-exec). They are meant for a local disk;
  network file systems are not supported.
- If the platform cannot do the descriptor-based operations, ``check_supported`` fails with a clear
  error. There is no silent fallback to path-based code. ``os.replace`` is not just looked up: it is
  tried once per process, with separate source and destination descriptors, in a scratch directory.
- Durability of directories: whenever a directory is opened with ``create=True`` the new (or
  existing) directory is synced first and then its PARENT, so the parent's entry survives a crash
  before anything is written below it. A sync failure there is ``create_uncertain``.
- Durability of a replaced file: a failure BEFORE the rename leaves the old file and is an ordinary
  error. A failure of the directory sync AFTER the rename is ``commit_uncertain``: the new content
  is in place but may not survive a crash. Callers must not retry it blindly; they must re-read.

This module never reads or writes the watcher's ``bridge-state.json`` or ``watcher.lock``.
"""

import errno
import fcntl
import logging
import os
import re
import secrets
import stat
import tempfile
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path

LOGGER = logging.getLogger(__name__)

DIR_MODE = 0o700
FILE_MODE = 0o600
_READ_CHUNK = 65536
# errno values that mean "this file system cannot do F_FULLFSYNC"; anything else is a real error.
_SYNC_UNSUPPORTED = frozenset({errno.ENOTSUP, errno.EOPNOTSUPP, errno.EINVAL, errno.ENOTTY})


class SafeFsError(Exception):
    """A path, file or lock is not acceptable. ``reason`` is a stable code."""

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason


class LockTimeout(SafeFsError):
    """The lock is held by another process (or another open file in this one)."""


class CommitUncertain(SafeFsError):
    """The file WAS replaced, but the directory sync that makes the rename durable failed.

    ``reason`` is ``commit_uncertain``. This is not an ordinary write failure: the new content is
    visible now and may or may not survive a crash. Do not retry blindly; re-read the file first.
    """

    def __init__(self, detail: str = "") -> None:
        super().__init__("commit_uncertain", detail)


def _flags(*names: str) -> int:
    value = 0
    for name in names:
        value |= getattr(os, name, 0)
    return value


_replace_probed = False  # set once os.replace has been shown to accept both directory descriptors


def _probe_replace_dir_fd() -> None:
    """Show, once per process, that ``os.replace`` works with ``src_dir_fd`` AND ``dst_dir_fd``.

    ``os.supports_dir_fd`` is a set of functions and says nothing about the two arguments of
    ``os.replace`` (and may list only ``os.rename``), so the real call is tried in a scratch
    directory: the source lives in one directory, the destination in another, each given by its own
    descriptor. Any refusal stops here with ``unsupported_platform``; there is no path-based fallback.
    """
    global _replace_probed
    if _replace_probed:
        return
    try:
        with tempfile.TemporaryDirectory(prefix="career-radar-probe-") as scratch:
            flags = _flags("O_RDONLY", "O_DIRECTORY", "O_CLOEXEC")
            for name in ("src", "dst"):
                os.mkdir(os.path.join(scratch, name), DIR_MODE)
            src_fd = os.open(os.path.join(scratch, "src"), flags)
            try:
                dst_fd = os.open(os.path.join(scratch, "dst"), flags)
                try:
                    created = os.open(
                        "probe", _flags("O_WRONLY", "O_CREAT", "O_EXCL", "O_CLOEXEC"), FILE_MODE, dir_fd=src_fd
                    )
                    os.close(created)
                    os.replace("probe", "moved", src_dir_fd=src_fd, dst_dir_fd=dst_fd)
                    if os.listdir(dst_fd) != ["moved"] or os.listdir(src_fd) != []:
                        raise SafeFsError("unsupported_platform", "os.replace ignored a directory descriptor")
                finally:
                    os.close(dst_fd)
            finally:
                os.close(src_fd)
    except (NotImplementedError, TypeError) as exc:
        raise SafeFsError("unsupported_platform", "os.replace does not accept src_dir_fd and dst_dir_fd") from exc
    except OSError as exc:
        raise _os_error(exc, "os.replace probe failed") from exc
    _replace_probed = True


def check_supported() -> None:
    """Raise SafeFsError unless descriptor-based file operations are available."""
    for name in ("O_DIRECTORY", "O_NOFOLLOW", "O_CLOEXEC"):
        if not hasattr(os, name):
            raise SafeFsError("unsupported_platform", f"os.{name} is not available")
    needed = (os.open, os.mkdir, os.stat, os.unlink)
    missing = [fn.__name__ for fn in needed if fn not in os.supports_dir_fd]
    if os.listdir not in os.supports_fd:
        missing.append("listdir(fd)")
    if missing:
        raise SafeFsError("unsupported_platform", f"no dir_fd support for: {', '.join(missing)}")
    _probe_replace_dir_fd()  # os.rename being listed is not enough: os.replace itself must work


def _uid(uid: int | None) -> int:
    return os.geteuid() if uid is None else uid


def _check_name(name: object) -> str:
    if (
        not isinstance(name, str) or not name or name in (".", "..") or "/" in name
        or "\x00" in name or len(name.encode("utf-8")) > 255
    ):
        raise SafeFsError("bad_name", repr(name)[:60])
    return name


def _os_error(exc: OSError, what: str) -> SafeFsError:
    return SafeFsError("os_error", f"{what}: {exc.strerror or exc}")


# --- directories --------------------------------------------------------------------------------


def _open_dir(name: str, dir_fd: int | None, *, follow: bool = False) -> int:
    flags = _flags("O_RDONLY", "O_DIRECTORY", "O_CLOEXEC") | (0 if follow else _flags("O_NOFOLLOW"))
    try:
        return os.open(name, flags, dir_fd=dir_fd)
    except FileNotFoundError:
        raise SafeFsError("not_found", name) from None
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            raise SafeFsError("not_a_directory", f"{name} is a symbolic link or not a directory") from exc
        raise _os_error(exc, f"cannot open directory {name}") from exc


def _fstat(fd: int, name: str) -> os.stat_result:
    try:
        return os.fstat(fd)
    except OSError as exc:  # keep the contract: this module raises SafeFsError, not bare OSError
        raise _os_error(exc, f"cannot inspect {name}") from exc


def _check_dir(fd: int, name: str, uid: int, *, strict: bool) -> None:
    info = _fstat(fd, name)
    if not stat.S_ISDIR(info.st_mode):
        raise SafeFsError("not_a_directory", name)
    if info.st_uid != uid:
        raise SafeFsError("wrong_owner", f"{name} is owned by uid {info.st_uid}, expected {uid}")
    mode = stat.S_IMODE(info.st_mode)
    if strict and mode != DIR_MODE:
        raise SafeFsError("bad_mode", f"directory {name} has mode {mode:04o}, expected {DIR_MODE:04o}")
    if not strict and mode & 0o022:
        raise SafeFsError("bad_mode", f"directory {name} is writable by group or others ({mode:04o})")


def _fchmod_dir(fd: int, name: str) -> None:
    try:
        os.fchmod(fd, DIR_MODE)
    except OSError as exc:
        raise _os_error(exc, f"cannot set the mode of {name}") from exc


def _persist_dir(fd: int, parent_fd: int, name: str) -> None:
    """Make ``name`` durable: sync the directory itself, THEN the parent that holds its entry.

    Without the second step a crash can lose the entry (and everything written below it) although
    every file below was synced. Used for every ``create=True`` open, so after ``open_path(...,
    create=True)`` each directory of the path has been synced with its parent. A failure leaves the
    directory in place but its durability unknown: ``create_uncertain``.
    """
    try:
        sync_dir(fd)
        sync_dir(parent_fd)
    except SafeFsError as exc:
        raise SafeFsError(
            "create_uncertain", f"directory {name} exists but its durability is not confirmed: {exc}"
        ) from exc


def open_base(path: Path, *, create: bool = False, uid: int | None = None) -> int:
    """Open the base directory (for example ``~/.career-radar``) and return its descriptor.

    Ancestors may be reached through links (macOS ``/tmp`` is one), but the base itself must not be
    a link. When ``create`` is true a missing base is made with mode 0700.
    """
    base = Path(path)
    if not base.is_absolute():
        raise SafeFsError("bad_path", f"{base} is not absolute")
    parent_fd = _open_dir(str(base.parent), None, follow=True)
    try:
        created = False
        try:
            fd = _open_dir(base.name, parent_fd)
        except SafeFsError as exc:
            if exc.reason != "not_found" or not create:
                raise
            try:
                os.mkdir(base.name, DIR_MODE, dir_fd=parent_fd)
                created = True
            except FileExistsError:
                pass
            except OSError as os_exc:
                raise _os_error(os_exc, f"cannot create {base}") from os_exc
            fd = _open_dir(base.name, parent_fd)
        try:
            if created:
                _fchmod_dir(fd, str(base))  # the umask may have removed bits
            _check_dir(fd, str(base), _uid(uid), strict=False)
            if create:
                _persist_dir(fd, parent_fd, str(base))  # parent = the directory that holds the base
        except BaseException:
            os.close(fd)
            raise
    finally:
        os.close(parent_fd)
    return fd


def open_subdir(parent_fd: int, name: str, *, create: bool = False, uid: int | None = None) -> int:
    """Open (or with ``create`` make, mode 0700) a directory below ``parent_fd``. Strict checks."""
    _check_name(name)
    created = False
    try:
        fd = _open_dir(name, parent_fd)
    except SafeFsError as exc:
        if exc.reason != "not_found" or not create:
            raise
        try:
            os.mkdir(name, DIR_MODE, dir_fd=parent_fd)
            created = True
        except FileExistsError:
            pass  # another process was first (or a link is in the way: the open below refuses it)
        except OSError as os_exc:
            raise _os_error(os_exc, f"cannot create directory {name}") from os_exc
        fd = _open_dir(name, parent_fd)
    try:
        if created:
            _fchmod_dir(fd, name)
        _check_dir(fd, name, _uid(uid), strict=True)
        if create:
            _persist_dir(fd, parent_fd, name)  # parent = ``parent_fd``, the directory holding ``name``
    except BaseException:
        os.close(fd)
        raise
    return fd


def open_path(
    parent_fd: int, parts: Sequence[str], *, create: bool = False, uid: int | None = None
) -> int:
    """Walk ``parts`` below ``parent_fd``; the caller closes the returned descriptor."""
    try:
        current = os.dup(parent_fd)
    except OSError as exc:
        raise _os_error(exc, "cannot duplicate a directory descriptor") from exc
    try:
        for part in parts:
            following = open_subdir(current, part, create=create, uid=uid)
            os.close(current)
            current = following
        return current
    except BaseException:
        os.close(current)
        raise


def list_names(dir_fd: int) -> list[str]:
    try:
        return sorted(os.listdir(dir_fd))
    except OSError as exc:
        raise _os_error(exc, "cannot list directory") from exc


# --- files ----------------------------------------------------------------------------------------


def _check_file(fd: int, name: str, uid: int) -> os.stat_result:
    info = _fstat(fd, name)
    if not stat.S_ISREG(info.st_mode):
        raise SafeFsError("not_a_file", name)
    if info.st_uid != uid:
        raise SafeFsError("wrong_owner", f"{name} is owned by uid {info.st_uid}, expected {uid}")
    mode = stat.S_IMODE(info.st_mode)
    if mode != FILE_MODE:
        raise SafeFsError("bad_mode", f"file {name} has mode {mode:04o}, expected {FILE_MODE:04o}")
    if info.st_nlink != 1:
        raise SafeFsError("hardlinked", f"{name} has {info.st_nlink} links")
    return info


def read_file(dir_fd: int, name: str, *, max_bytes: int, uid: int | None = None) -> bytes | None:
    """The file's bytes, or None if it does not exist. Refuses links, other owners, wrong modes,
    hard links and anything larger than ``max_bytes``."""
    _check_name(name)
    flags = _flags("O_RDONLY", "O_NOFOLLOW", "O_CLOEXEC", "O_NONBLOCK")  # NONBLOCK: never hang on a FIFO
    try:
        fd = os.open(name, flags, dir_fd=dir_fd)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise SafeFsError("symlink", f"{name} is a symbolic link") from exc
        raise _os_error(exc, f"cannot open {name}") from exc
    try:
        info = _check_file(fd, name, _uid(uid))
        if info.st_size > max_bytes:
            raise SafeFsError("too_large", f"{name} is {info.st_size} bytes (limit {max_bytes})")
        chunks: list[bytes] = []
        remaining = max_bytes + 1
        while remaining > 0:
            chunk = os.read(fd, min(_READ_CHUNK, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        data = b"".join(chunks)
        if len(data) > max_bytes:
            raise SafeFsError("too_large", f"{name} grew beyond {max_bytes} bytes")
        return data
    except OSError as exc:
        raise _os_error(exc, f"cannot read {name}") from exc
    finally:
        os.close(fd)


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise SafeFsError("short_write", "write returned no progress")
        view = view[written:]


def _full_sync(fd: int, what: str) -> None:
    full = getattr(fcntl, "F_FULLFSYNC", None)
    if full is not None:
        try:
            fcntl.fcntl(fd, full)
            return
        except OSError as exc:
            if exc.errno not in _SYNC_UNSUPPORTED:
                raise SafeFsError("sync_failed", f"{what}: F_FULLFSYNC failed: {exc.strerror}") from exc
            # Not supported on this file system: the documented fallback is plain fsync below.
    try:
        os.fsync(fd)
    except OSError as exc:
        raise SafeFsError("sync_failed", f"{what}: fsync failed: {exc.strerror}") from exc


def sync_file(fd: int) -> None:
    _full_sync(fd, "file")


def sync_dir(fd: int) -> None:
    _full_sync(fd, "directory")


def _discard(dir_fd: int, tmp_name: str) -> None:
    try:
        os.unlink(tmp_name, dir_fd=dir_fd)
    except FileNotFoundError:
        pass
    except OSError as exc:
        LOGGER.warning("could not remove temporary file %s: %s", tmp_name, exc)


def atomic_write(dir_fd: int, name: str, data: bytes) -> None:
    """Replace (or create) ``name`` so that readers see the old or the new complete content."""
    _check_name(name)
    tmp = f".{name}.{os.getpid()}.{secrets.token_hex(8)}.tmp"
    fd: int | None = None
    try:
        fd = os.open(
            tmp, _flags("O_WRONLY", "O_CREAT", "O_EXCL", "O_NOFOLLOW", "O_CLOEXEC"), FILE_MODE, dir_fd=dir_fd
        )
        os.fchmod(fd, FILE_MODE)
        _write_all(fd, data)
        sync_file(fd)
        closing, fd = fd, None  # never close the same descriptor twice, even if close() fails
        os.close(closing)
        try:
            os.replace(tmp, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        except NotImplementedError as exc:
            raise SafeFsError("unsupported_platform", "rename with directory descriptors is unavailable") from exc
    except OSError as exc:
        if fd is not None:
            os.close(fd)
        _discard(dir_fd, tmp)
        raise _os_error(exc, f"cannot write {name}") from exc
    except BaseException:
        if fd is not None:
            os.close(fd)
        _discard(dir_fd, tmp)
        raise
    # Past this point the new file IS in place. A failure now must not look like "nothing happened".
    try:
        sync_dir(dir_fd)
    except SafeFsError as exc:
        raise CommitUncertain(f"{name} was replaced but the directory sync failed: {exc}") from exc


def cleanup_stale_tmp(dir_fd: int, name: str) -> int:
    """Remove leftover temporary files of ``atomic_write(name)``. Call only while holding the lock
    that serializes writers of ``name``; returns how many were removed."""
    pattern = re.compile(rf"\.{re.escape(name)}\.[0-9]+\.[0-9a-f]{{16}}\.tmp", re.ASCII)
    removed = 0
    for entry in list_names(dir_fd):
        if pattern.fullmatch(entry):
            try:
                os.unlink(entry, dir_fd=dir_fd)
                removed += 1
            except FileNotFoundError:
                continue
            except OSError as exc:
                raise _os_error(exc, f"cannot remove {entry}") from exc
    return removed


# --- locks ------------------------------------------------------------------------------------------


def _refuse_unexpected_mode(dir_fd: int, name: str, cause: OSError, uid: int) -> None:
    """Classify EACCES as bad_mode only for our own regular file with a non-private mode."""
    try:
        info = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except OSError:
        return  # cannot tell: preserve the original open error
    if not stat.S_ISREG(info.st_mode) or info.st_uid != uid:
        return  # a different file kind/owner is not evidence of a mode problem
    mode = stat.S_IMODE(info.st_mode)
    if mode != FILE_MODE:
        # This stat is diagnostic only. The failed open remains failed; no access decision relies on it.
        raise SafeFsError("bad_mode", f"file {name} has mode {mode:04o}, expected {FILE_MODE:04o}") from cause


def _open_lock_file(dir_fd: int, name: str, uid: int) -> int:
    base = _flags("O_RDWR", "O_NOFOLLOW", "O_CLOEXEC", "O_NONBLOCK")
    created = False
    try:
        fd = os.open(name, base | _flags("O_CREAT", "O_EXCL"), FILE_MODE, dir_fd=dir_fd)
        created = True
    except FileExistsError:
        try:
            fd = os.open(name, base, dir_fd=dir_fd)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise SafeFsError("symlink", f"{name} is a symbolic link") from exc
            if exc.errno == errno.EACCES:  # a read-only lock file cannot be opened O_RDWR: say why
                _refuse_unexpected_mode(dir_fd, name, exc, uid)
            raise _os_error(exc, f"cannot open lock {name}") from exc
    except OSError as exc:
        raise _os_error(exc, f"cannot create lock {name}") from exc
    try:
        if created:
            os.fchmod(fd, FILE_MODE)
        _check_file(fd, name, uid)
    except BaseException:
        os.close(fd)
        raise
    return fd


@contextmanager
def file_lock(
    dir_fd: int,
    name: str,
    *,
    timeout: float,
    uid: int | None = None,
    poll_seconds: float = 0.05,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> Iterator[None]:
    """Hold an exclusive ``flock`` on ``name`` (created if missing, never deleted).

    Non-blocking attempts are repeated until ``timeout`` seconds have passed, then LockTimeout is
    raised. Closing the descriptor (leaving the block, or the process ending) releases the lock.
    The lock is not re-entrant: a second ``file_lock`` on the same file waits and then times out,
    even in the same process.
    """
    _check_name(name)
    fd = _open_lock_file(dir_fd, name, _uid(uid))
    try:
        deadline = clock() + timeout
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if clock() >= deadline:
                    raise LockTimeout("lock_timeout", f"{name} is held by another process") from None
                sleep(poll_seconds)
            except OSError as exc:
                raise SafeFsError("lock_failed", f"{name}: {exc.strerror}") from exc
        yield
    finally:
        os.close(fd)
