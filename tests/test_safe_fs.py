"""safe_fs: descriptor-based file operations. Everything happens below pytest's tmp_path."""

import errno
import fcntl
import os
import stat
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path
from types import SimpleNamespace

import pytest

from career_radar.bridge import safe_fs

UID = os.geteuid()


@pytest.fixture
def base(tmp_path: Path) -> Path:
    path = tmp_path / "base"
    path.mkdir(mode=0o700)
    os.chmod(path, 0o700)
    return path


@pytest.fixture
def base_fd(base: Path):
    fd = safe_fs.open_base(base)
    yield fd
    os.close(fd)


def reason_of(call) -> str:
    with pytest.raises(safe_fs.SafeFsError) as info:
        call()
    return info.value.reason


def mode_of(path: Path) -> int:
    return stat.S_IMODE(os.stat(path, follow_symlinks=False).st_mode)


def make_file(path: Path, data: bytes = b"x", mode: int = 0o600) -> None:
    path.write_bytes(data)
    os.chmod(path, mode)


def test_the_platform_is_supported(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(safe_fs, "_replace_probed", False)  # force the real os.replace probe to run
    safe_fs.check_supported()
    assert safe_fs._replace_probed is True


@pytest.mark.parametrize("error", [NotImplementedError("no dir_fd"), TypeError("unexpected keyword src_dir_fd")])
def test_check_supported_refuses_a_platform_whose_replace_lacks_dir_fd(
    monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    # os.rename may well be listed as dir_fd capable; that alone must not be enough.
    monkeypatch.setattr(safe_fs, "_replace_probed", False)

    def refuse(*args, **kwargs):
        raise error

    monkeypatch.setattr(os, "replace", refuse)
    assert reason_of(safe_fs.check_supported) == "unsupported_platform"
    assert safe_fs._replace_probed is False  # a failed probe is not remembered as success


def test_the_replace_probe_leaves_nothing_behind(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(safe_fs, "_replace_probed", False)
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.setattr(tempfile, "tempdir", None)  # make tempfile re-read TMPDIR
    safe_fs.check_supported()
    assert list(tmp_path.iterdir()) == []


def test_check_supported_names_the_missing_feature(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delattr(os, "O_NOFOLLOW")
    assert reason_of(safe_fs.check_supported) == "unsupported_platform"


# --- directories -------------------------------------------------------------------------------


def test_open_base_requires_an_absolute_path() -> None:
    assert reason_of(lambda: safe_fs.open_base(Path("relative/dir"))) == "bad_path"


def test_a_missing_base_is_not_created_unless_asked(tmp_path: Path) -> None:
    target = tmp_path / "new-base"
    assert reason_of(lambda: safe_fs.open_base(target)) == "not_found"
    assert not target.exists()
    os.close(safe_fs.open_base(target, create=True))
    assert mode_of(target) == 0o700


def test_the_base_may_not_be_a_symlink(tmp_path: Path, base: Path) -> None:
    link = tmp_path / "link"
    link.symlink_to(base)
    assert reason_of(lambda: safe_fs.open_base(link)) == "not_a_directory"


def test_a_symlink_in_an_ancestor_is_allowed(tmp_path: Path, base: Path) -> None:
    link = tmp_path / "link"
    link.symlink_to(tmp_path)
    os.close(safe_fs.open_base(link / "base"))


@pytest.mark.parametrize("mode", [0o770, 0o707, 0o777, 0o720, 0o702])
def test_a_base_writable_by_others_is_refused(base: Path, mode: int) -> None:
    os.chmod(base, mode)
    assert reason_of(lambda: safe_fs.open_base(base)) == "bad_mode"


@pytest.mark.parametrize("mode", [0o700, 0o755, 0o750])
def test_a_base_not_writable_by_others_is_accepted(base: Path, mode: int) -> None:
    os.chmod(base, mode)
    os.close(safe_fs.open_base(base))


def test_the_base_must_belong_to_the_expected_user(base: Path) -> None:
    assert reason_of(lambda: safe_fs.open_base(base, uid=UID + 1)) == "wrong_owner"


def test_open_subdir_creates_directories_with_mode_0700(base_fd: int, base: Path) -> None:
    os.close(safe_fs.open_subdir(base_fd, "child", create=True))
    assert mode_of(base / "child") == 0o700


def test_open_subdir_ignores_a_loose_umask(base_fd: int, base: Path) -> None:
    old = os.umask(0o000)
    try:
        os.close(safe_fs.open_subdir(base_fd, "child", create=True))
    finally:
        os.umask(old)
    assert mode_of(base / "child") == 0o700


def test_open_subdir_without_create_reports_not_found(base_fd: int) -> None:
    assert reason_of(lambda: safe_fs.open_subdir(base_fd, "missing")) == "not_found"


def test_open_subdir_refuses_a_symlink_even_to_a_good_directory(base_fd: int, base: Path) -> None:
    (base / "real").mkdir(mode=0o700)
    (base / "link").symlink_to(base / "real")
    assert reason_of(lambda: safe_fs.open_subdir(base_fd, "link")) == "not_a_directory"
    assert reason_of(lambda: safe_fs.open_subdir(base_fd, "link", create=True)) == "not_a_directory"


def test_open_subdir_refuses_a_dangling_symlink_when_creating(base_fd: int, base: Path) -> None:
    (base / "link").symlink_to(base / "nowhere")
    assert reason_of(lambda: safe_fs.open_subdir(base_fd, "link", create=True)) in {"not_a_directory", "os_error"}
    assert not (base / "nowhere").exists()


def test_open_subdir_refuses_a_regular_file(base_fd: int, base: Path) -> None:
    make_file(base / "file")
    assert reason_of(lambda: safe_fs.open_subdir(base_fd, "file")) == "not_a_directory"


# Every mode here still lets the owner open the directory for reading (a non-root user cannot open
# a 0o000 or 0o300 directory at all, which would fail for a different reason), so the refusal
# tested is purely "not exactly 0700".
@pytest.mark.parametrize("mode", [0o755, 0o750, 0o770, 0o777, 0o740, 0o500, 0o600, 0o400, 0o710])
def test_open_subdir_is_strict_about_the_mode(base_fd: int, base: Path, mode: int) -> None:
    directory = base / "child"
    directory.mkdir()
    os.chmod(directory, mode)
    try:
        assert reason_of(lambda: safe_fs.open_subdir(base_fd, "child")) == "bad_mode"
    finally:
        os.chmod(directory, 0o700)


def test_open_subdir_refuses_another_owner(base_fd: int, base: Path) -> None:
    (base / "child").mkdir(mode=0o700)
    assert reason_of(lambda: safe_fs.open_subdir(base_fd, "child", uid=UID + 1)) == "wrong_owner"


@pytest.mark.parametrize("name", ["", ".", "..", "a/b", "a\x00b", "x" * 256])
def test_names_with_path_syntax_are_refused(base_fd: int, name: str) -> None:
    assert reason_of(lambda: safe_fs.open_subdir(base_fd, name, create=True)) == "bad_name"
    assert reason_of(lambda: safe_fs.read_file(base_fd, name, max_bytes=10)) == "bad_name"
    assert reason_of(lambda: safe_fs.atomic_write(base_fd, name, b"x")) == "bad_name"


def test_open_path_walks_and_creates_nested_directories(base_fd: int, base: Path) -> None:
    fd = safe_fs.open_path(base_fd, ["a", "b", "c"], create=True)
    os.close(fd)
    for name in ("a", "a/b", "a/b/c"):
        assert mode_of(base / name) == 0o700


def test_open_path_refuses_a_link_in_the_middle(base_fd: int, base: Path) -> None:
    (base / "elsewhere").mkdir(mode=0o700)
    (base / "elsewhere" / "c").mkdir(mode=0o700)
    (base / "a").mkdir(mode=0o700)
    (base / "a" / "b").symlink_to(base / "elsewhere")
    assert reason_of(lambda: safe_fs.open_path(base_fd, ["a", "b", "c"])) == "not_a_directory"


def test_open_path_does_not_leak_descriptors_on_failure(base_fd: int, base: Path) -> None:
    before = len(os.listdir("/dev/fd"))
    for _ in range(20):
        with pytest.raises(safe_fs.SafeFsError):
            safe_fs.open_path(base_fd, ["a", "b"])
    assert len(os.listdir("/dev/fd")) <= before + 1  # +1: the listing's own descriptor


def ino(path: Path) -> int:
    return os.stat(path).st_ino


def record_dir_syncs(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Inode numbers of the directories passed to sync_dir, in call order."""
    seen: list[int] = []
    real = safe_fs.sync_dir

    def spy(fd: int) -> None:
        seen.append(os.fstat(fd).st_ino)
        real(fd)

    monkeypatch.setattr(safe_fs, "sync_dir", spy)
    return seen


def test_creating_a_directory_syncs_it_and_then_its_parent(
    base_fd: int, base: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = record_dir_syncs(monkeypatch)
    os.close(safe_fs.open_subdir(base_fd, "child", create=True))
    assert seen == [ino(base / "child"), ino(base)]  # the new directory first, then the directory holding it


def test_open_path_syncs_every_level_and_its_parent_in_order(
    base_fd: int, base: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = record_dir_syncs(monkeypatch)
    os.close(safe_fs.open_path(base_fd, ["a", "b"], create=True))
    assert seen == [ino(base / "a"), ino(base), ino(base / "a" / "b"), ino(base / "a")]


def test_opening_without_create_never_syncs(base_fd: int, base: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (base / "child").mkdir(mode=0o700)
    seen = record_dir_syncs(monkeypatch)
    os.close(safe_fs.open_subdir(base_fd, "child"))
    assert seen == []


def test_a_new_base_is_synced_and_then_the_directory_that_holds_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "fresh"
    seen = record_dir_syncs(monkeypatch)
    os.close(safe_fs.open_base(target, create=True))
    assert seen == [ino(target), ino(tmp_path)]


def test_a_failed_directory_sync_is_create_uncertain_and_the_directory_stays(
    base_fd: int, base: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(fd: int) -> None:
        raise safe_fs.SafeFsError("sync_failed", "injected")

    monkeypatch.setattr(safe_fs, "sync_dir", broken)
    assert reason_of(lambda: safe_fs.open_subdir(base_fd, "child", create=True)) == "create_uncertain"
    assert (base / "child").is_dir()
    assert reason_of(lambda: safe_fs.open_base(tmp_path / "fresh", create=True)) == "create_uncertain"
    assert (tmp_path / "fresh").is_dir()


def test_a_failed_sync_of_only_the_parent_is_create_uncertain_too(
    base_fd: int, base: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parent = os.fstat(base_fd).st_ino

    def parent_fails(fd: int) -> None:
        if os.fstat(fd).st_ino == parent:
            raise safe_fs.SafeFsError("sync_failed", "injected")

    monkeypatch.setattr(safe_fs, "sync_dir", parent_fails)
    assert reason_of(lambda: safe_fs.open_subdir(base_fd, "child", create=True)) == "create_uncertain"


def test_a_failed_directory_sync_after_the_rename_is_commit_uncertain(
    base_fd: int, base: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    safe_fs.atomic_write(base_fd, "f", b"old")

    def broken(fd: int) -> None:
        raise safe_fs.SafeFsError("sync_failed", "injected")

    monkeypatch.setattr(safe_fs, "sync_dir", broken)
    with pytest.raises(safe_fs.CommitUncertain) as info:
        safe_fs.atomic_write(base_fd, "f", b"new")
    assert info.value.reason == "commit_uncertain"
    assert (base / "f").read_bytes() == b"new"  # the file really was replaced
    assert sorted(p.name for p in base.iterdir()) == ["f"]


def test_failures_before_the_rename_are_ordinary_errors_not_commit_uncertain(
    base_fd: int, base: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    safe_fs.atomic_write(base_fd, "f", b"old")

    def broken_sync(fd: int) -> None:
        raise safe_fs.SafeFsError("sync_failed", "injected")

    monkeypatch.setattr(safe_fs, "sync_file", broken_sync)
    with pytest.raises(safe_fs.SafeFsError) as before_rename:
        safe_fs.atomic_write(base_fd, "f", b"new")
    assert not isinstance(before_rename.value, safe_fs.CommitUncertain) and before_rename.value.reason == "sync_failed"
    monkeypatch.undo()

    def broken_replace(*args, **kwargs):
        raise OSError(errno.EIO, "injected")

    monkeypatch.setattr(os, "replace", broken_replace)
    with pytest.raises(safe_fs.SafeFsError) as at_rename:
        safe_fs.atomic_write(base_fd, "f", b"new")
    assert not isinstance(at_rename.value, safe_fs.CommitUncertain) and at_rename.value.reason == "os_error"
    monkeypatch.undo()
    assert (base / "f").read_bytes() == b"old"


def test_low_level_os_errors_surface_as_safe_fs_errors_not_bare_oserrors(
    base_fd: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert reason_of(lambda: safe_fs._fstat(-1, "bad descriptor")) == "os_error"

    def broken(fd: int) -> int:
        raise OSError(errno.EMFILE, "too many open files")

    monkeypatch.setattr(os, "dup", broken)
    assert reason_of(lambda: safe_fs.open_path(base_fd, ["a"])) == "os_error"


def test_commit_uncertain_survives_as_its_own_exception_type() -> None:
    error = safe_fs.CommitUncertain("detail")
    assert isinstance(error, safe_fs.SafeFsError) and error.reason == "commit_uncertain"
    assert not isinstance(error, safe_fs.LockTimeout)


def test_list_names_is_sorted(base_fd: int, base: Path) -> None:
    for name in ("b", "a", "c"):
        make_file(base / name)
    assert safe_fs.list_names(base_fd) == ["a", "b", "c"]


# --- reading -----------------------------------------------------------------------------------


def test_read_file_returns_none_for_a_missing_file(base_fd: int) -> None:
    assert safe_fs.read_file(base_fd, "nope", max_bytes=10) is None


def test_read_file_returns_the_bytes(base_fd: int, base: Path) -> None:
    make_file(base / "f", b"hello")
    assert safe_fs.read_file(base_fd, "f", max_bytes=10) == b"hello"


def test_read_file_size_limit_boundary(base_fd: int, base: Path) -> None:
    make_file(base / "f", b"x" * 10)
    assert safe_fs.read_file(base_fd, "f", max_bytes=10) == b"x" * 10
    assert reason_of(lambda: safe_fs.read_file(base_fd, "f", max_bytes=9)) == "too_large"


def test_read_file_refuses_a_symlink(base_fd: int, base: Path) -> None:
    make_file(base / "real", b"secret")
    (base / "link").symlink_to(base / "real")
    assert reason_of(lambda: safe_fs.read_file(base_fd, "link", max_bytes=10)) == "symlink"


def test_read_file_refuses_a_dangling_symlink(base_fd: int, base: Path) -> None:
    (base / "link").symlink_to(base / "missing")
    assert reason_of(lambda: safe_fs.read_file(base_fd, "link", max_bytes=10)) == "symlink"


@pytest.mark.parametrize("mode", [0o644, 0o640, 0o660, 0o666, 0o700, 0o400, 0o604])
def test_read_file_is_strict_about_the_mode(base_fd: int, base: Path, mode: int) -> None:
    make_file(base / "f", b"x", mode)
    assert reason_of(lambda: safe_fs.read_file(base_fd, "f", max_bytes=10)) == "bad_mode"


def test_read_file_refuses_another_owner(base_fd: int, base: Path) -> None:
    make_file(base / "f")
    assert reason_of(lambda: safe_fs.read_file(base_fd, "f", max_bytes=10, uid=UID + 1)) == "wrong_owner"


def test_read_file_refuses_a_hard_link(base_fd: int, base: Path) -> None:
    make_file(base / "f")
    os.link(base / "f", base / "alias")
    assert reason_of(lambda: safe_fs.read_file(base_fd, "f", max_bytes=10)) == "hardlinked"


def test_read_file_refuses_a_directory_and_a_fifo_without_hanging(base_fd: int, base: Path) -> None:
    (base / "d").mkdir(mode=0o700)
    assert reason_of(lambda: safe_fs.read_file(base_fd, "d", max_bytes=10)) in {"not_a_file", "os_error"}
    os.mkfifo(base / "fifo", 0o600)
    assert reason_of(lambda: safe_fs.read_file(base_fd, "fifo", max_bytes=10)) == "not_a_file"


# --- atomic writing ----------------------------------------------------------------------------------


def test_atomic_write_creates_a_0600_file(base_fd: int, base: Path) -> None:
    safe_fs.atomic_write(base_fd, "f", b"data")
    assert (base / "f").read_bytes() == b"data" and mode_of(base / "f") == 0o600


def test_atomic_write_ignores_a_loose_umask(base_fd: int, base: Path) -> None:
    old = os.umask(0o000)
    try:
        safe_fs.atomic_write(base_fd, "f", b"data")
    finally:
        os.umask(old)
    assert mode_of(base / "f") == 0o600


def test_atomic_write_replaces_the_content_and_leaves_no_temp_file(base_fd: int, base: Path) -> None:
    safe_fs.atomic_write(base_fd, "f", b"one")
    safe_fs.atomic_write(base_fd, "f", b"two" * 100000)
    assert (base / "f").read_bytes() == b"two" * 100000
    assert sorted(p.name for p in base.iterdir()) == ["f"]


def test_atomic_write_does_not_follow_a_symlink_at_the_target(base_fd: int, base: Path, tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    make_file(outside, b"original")
    (base / "f").symlink_to(outside)
    safe_fs.atomic_write(base_fd, "f", b"new")
    assert outside.read_bytes() == b"original"  # the link itself was replaced, not written through
    assert not (base / "f").is_symlink() and (base / "f").read_bytes() == b"new"


def test_a_failed_sync_keeps_the_old_file_and_removes_the_temp_file(
    base_fd: int, base: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    safe_fs.atomic_write(base_fd, "f", b"old")

    def broken(fd: int) -> None:
        raise safe_fs.SafeFsError("sync_failed", "injected")

    monkeypatch.setattr(safe_fs, "sync_file", broken)
    assert reason_of(lambda: safe_fs.atomic_write(base_fd, "f", b"new")) == "sync_failed"
    assert (base / "f").read_bytes() == b"old"
    assert sorted(p.name for p in base.iterdir()) == ["f"]


def test_a_failed_rename_keeps_the_old_file_and_removes_the_temp_file(
    base_fd: int, base: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    safe_fs.atomic_write(base_fd, "f", b"old")

    def broken(*args, **kwargs):
        raise OSError(errno.EIO, "injected")

    monkeypatch.setattr(os, "replace", broken)
    assert reason_of(lambda: safe_fs.atomic_write(base_fd, "f", b"new")) == "os_error"
    monkeypatch.undo()
    assert (base / "f").read_bytes() == b"old"
    assert sorted(p.name for p in base.iterdir()) == ["f"]


def test_a_rename_without_dir_fd_support_is_an_error_not_a_silent_fallback(
    base_fd: int, base: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unsupported(*args, **kwargs):
        raise NotImplementedError("no dir_fd")

    monkeypatch.setattr(os, "replace", unsupported)
    assert reason_of(lambda: safe_fs.atomic_write(base_fd, "f", b"new")) == "unsupported_platform"
    monkeypatch.undo()
    assert list(base.iterdir()) == []


def test_a_failed_write_is_cleaned_up(base_fd: int, base: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(fd: int, data) -> int:
        raise OSError(errno.ENOSPC, "disk full")

    monkeypatch.setattr(os, "write", broken)
    assert reason_of(lambda: safe_fs.atomic_write(base_fd, "f", b"new")) == "os_error"
    monkeypatch.undo()
    assert list(base.iterdir()) == []


def test_a_write_without_progress_is_an_error(base_fd: int, base: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(os, "write", lambda fd, data: 0)
    assert reason_of(lambda: safe_fs.atomic_write(base_fd, "f", b"new")) == "short_write"
    monkeypatch.undo()
    assert list(base.iterdir()) == []


def test_partial_writes_are_continued(base_fd: int, base: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real_write = os.write
    monkeypatch.setattr(os, "write", lambda fd, data: real_write(fd, bytes(data)[:3]))
    safe_fs.atomic_write(base_fd, "f", b"0123456789")
    monkeypatch.undo()
    assert (base / "f").read_bytes() == b"0123456789"


def test_the_temp_file_name_is_unique_and_hidden(base_fd: int, base: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []
    real_replace = os.replace

    def spy(src, dst, **kwargs):
        seen.append(src)
        return real_replace(src, dst, **kwargs)

    monkeypatch.setattr(os, "replace", spy)
    safe_fs.atomic_write(base_fd, "f", b"1")
    safe_fs.atomic_write(base_fd, "f", b"2")
    assert len(set(seen)) == 2 and all(n.startswith(".f.") and n.endswith(".tmp") for n in seen)


# --- syncing -----------------------------------------------------------------------------------------


def test_full_sync_uses_fullfsync_when_the_platform_has_it(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple] = []
    monkeypatch.setattr(fcntl, "F_FULLFSYNC", 51, raising=False)
    monkeypatch.setattr(fcntl, "fcntl", lambda fd, op, *a: calls.append(("fcntl", op)) or 0)
    monkeypatch.setattr(os, "fsync", lambda fd: calls.append(("fsync",)))
    safe_fs.sync_file(0)
    assert calls == [("fcntl", 51)]


@pytest.mark.parametrize("code", [errno.ENOTSUP, errno.EOPNOTSUPP, errno.EINVAL, errno.ENOTTY])
def test_unsupported_fullfsync_falls_back_to_fsync(monkeypatch: pytest.MonkeyPatch, code: int) -> None:
    calls: list[str] = []

    def unsupported(fd, op, *a):
        raise OSError(code, "unsupported")

    monkeypatch.setattr(fcntl, "F_FULLFSYNC", 51, raising=False)
    monkeypatch.setattr(fcntl, "fcntl", unsupported)
    monkeypatch.setattr(os, "fsync", lambda fd: calls.append("fsync"))
    safe_fs.sync_dir(0)
    assert calls == ["fsync"]


@pytest.mark.parametrize("code", [errno.EIO, errno.ENOSPC, errno.EBADF])
def test_a_real_fullfsync_error_is_not_swallowed(monkeypatch: pytest.MonkeyPatch, code: int) -> None:
    calls: list[str] = []

    def failing(fd, op, *a):
        raise OSError(code, "real problem")

    monkeypatch.setattr(fcntl, "F_FULLFSYNC", 51, raising=False)
    monkeypatch.setattr(fcntl, "fcntl", failing)
    monkeypatch.setattr(os, "fsync", lambda fd: calls.append("fsync"))
    assert reason_of(lambda: safe_fs.sync_file(0)) == "sync_failed"
    assert calls == []  # no "try something weaker" after a real error


def test_without_fullfsync_plain_fsync_is_used_and_its_errors_surface(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delattr(fcntl, "F_FULLFSYNC", raising=False)
    calls: list[str] = []
    monkeypatch.setattr(os, "fsync", lambda fd: calls.append("fsync"))
    safe_fs.sync_file(0)
    assert calls == ["fsync"]

    def failing(fd):
        raise OSError(errno.EIO, "boom")

    monkeypatch.setattr(os, "fsync", failing)
    assert reason_of(lambda: safe_fs.sync_file(0)) == "sync_failed"


def test_real_sync_calls_work_on_a_real_directory_and_file(base_fd: int, base: Path) -> None:
    safe_fs.sync_dir(base_fd)
    fd = os.open(base / "f", os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        safe_fs.sync_file(fd)
    finally:
        os.close(fd)


# --- stale temporary files ---------------------------------------------------------------------------


def test_cleanup_removes_only_the_temp_files_of_that_name(base_fd: int, base: Path) -> None:
    # the uppercase name must differ from every drop name even on a case-insensitive filesystem
    keep = [".task.json.12.abcdef0123456789.tmp.bak", ".other.json.12.abcdef0123456789.tmp",
            ".task.json.x.abcdef0123456789.tmp", ".task.json.12.FEDCBA9876543210.tmp", "task.json", "notes"]
    drop = [".task.json.12.abcdef0123456789.tmp", ".task.json.99999.0123456789abcdef.tmp"]
    for name in keep + drop:
        make_file(base / name)
    assert safe_fs.cleanup_stale_tmp(base_fd, "task.json") == 2
    assert sorted(p.name for p in base.iterdir()) == sorted(keep)


def test_cleanup_with_nothing_to_do(base_fd: int) -> None:
    assert safe_fs.cleanup_stale_tmp(base_fd, "task.json") == 0


# --- locks -------------------------------------------------------------------------------------------


def test_a_lock_file_is_created_0600_and_kept_afterwards(base_fd: int, base: Path) -> None:
    with safe_fs.file_lock(base_fd, "a.lock", timeout=0):
        assert mode_of(base / "a.lock") == 0o600
    assert (base / "a.lock").exists()
    with safe_fs.file_lock(base_fd, "a.lock", timeout=0):  # and it can be taken again
        pass


def test_a_second_lock_on_the_same_file_times_out_using_the_injected_clock(base_fd: int) -> None:
    now = [0.0]
    sleeps: list[float] = []

    def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        now[0] += seconds

    with safe_fs.file_lock(base_fd, "a.lock", timeout=1):
        with pytest.raises(safe_fs.LockTimeout) as info:
            with safe_fs.file_lock(base_fd, "a.lock", timeout=1, poll_seconds=0.25, clock=lambda: now[0], sleep=sleep):
                pytest.fail("the second lock must not be acquired")
    assert info.value.reason == "lock_timeout"
    assert sleeps == [0.25] * 4  # polled until the deadline, no real waiting


def test_a_timeout_of_zero_tries_exactly_once(base_fd: int) -> None:
    with safe_fs.file_lock(base_fd, "a.lock", timeout=1):
        sleeps: list[float] = []
        with pytest.raises(safe_fs.LockTimeout):
            with safe_fs.file_lock(base_fd, "a.lock", timeout=0, sleep=sleeps.append):
                pass
        assert sleeps == []


def test_leaving_the_block_releases_the_lock_even_after_an_exception(base_fd: int) -> None:
    with pytest.raises(RuntimeError):
        with safe_fs.file_lock(base_fd, "a.lock", timeout=0):
            raise RuntimeError("inside")
    with safe_fs.file_lock(base_fd, "a.lock", timeout=0):
        pass


def test_different_lock_names_do_not_block_each_other(base_fd: int) -> None:
    with safe_fs.file_lock(base_fd, "a.lock", timeout=0):
        with safe_fs.file_lock(base_fd, "b.lock", timeout=0):
            pass


def test_the_lock_acquires_when_the_holder_leaves_during_the_wait(base_fd: int) -> None:
    holder = safe_fs.file_lock(base_fd, "a.lock", timeout=0)
    holder.__enter__()

    def release_then_sleep(seconds: float) -> None:
        holder.__exit__(None, None, None)

    with safe_fs.file_lock(base_fd, "a.lock", timeout=5, sleep=release_then_sleep):
        pass


def test_a_lock_symlink_is_refused(base_fd: int, base: Path) -> None:
    make_file(base / "real")
    (base / "a.lock").symlink_to(base / "real")
    assert reason_of(lambda: safe_fs.file_lock(base_fd, "a.lock", timeout=0).__enter__()) == "symlink"


@pytest.mark.parametrize("mode", [0o644, 0o666, 0o400])
def test_a_lock_file_with_a_bad_mode_is_refused(base_fd: int, base: Path, mode: int) -> None:
    make_file(base / "a.lock", b"", mode)
    assert reason_of(lambda: safe_fs.file_lock(base_fd, "a.lock", timeout=0).__enter__()) == "bad_mode"


def test_a_lock_file_of_another_owner_is_refused(base_fd: int, base: Path) -> None:
    make_file(base / "a.lock", b"")
    assert reason_of(lambda: safe_fs.file_lock(base_fd, "a.lock", timeout=0, uid=UID + 1).__enter__()) == "wrong_owner"




def _force_existing_lock_open_eacces(monkeypatch: pytest.MonkeyPatch) -> None:
    real_open = os.open

    def denied(name, flags, *args, **kwargs):
        if name == "a.lock" and not (flags & getattr(os, "O_EXCL", 0)):
            raise PermissionError(errno.EACCES, "permission denied", name)
        return real_open(name, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", denied)


def test_lock_eacces_is_bad_mode_only_for_our_regular_file_with_wrong_mode(
    base_fd: int, base: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_file(base / "a.lock", b"", 0o400)
    _force_existing_lock_open_eacces(monkeypatch)
    assert reason_of(lambda: safe_fs.file_lock(base_fd, "a.lock", timeout=0).__enter__()) == "bad_mode"


def test_lock_eacces_for_our_regular_file_with_expected_mode_stays_os_error(
    base_fd: int, base: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_file(base / "a.lock", b"", 0o600)
    _force_existing_lock_open_eacces(monkeypatch)
    assert reason_of(lambda: safe_fs.file_lock(base_fd, "a.lock", timeout=0).__enter__()) == "os_error"


@pytest.mark.parametrize(
    "reported",
    [
        SimpleNamespace(st_mode=stat.S_IFREG | 0o400, st_uid=UID + 1),
        SimpleNamespace(st_mode=stat.S_IFIFO | 0o400, st_uid=UID),
    ],
    ids=["other-owner", "non-regular"],
)
def test_lock_eacces_for_other_owner_or_non_regular_file_stays_os_error(
    base_fd: int, base: Path, monkeypatch: pytest.MonkeyPatch, reported
) -> None:
    make_file(base / "a.lock", b"", 0o400)
    real_stat = os.stat

    def diagnostic_stat(name, *args, **kwargs):
        if name == "a.lock":
            return reported
        return real_stat(name, *args, **kwargs)

    monkeypatch.setattr(os, "stat", diagnostic_stat)
    _force_existing_lock_open_eacces(monkeypatch)
    assert reason_of(lambda: safe_fs.file_lock(base_fd, "a.lock", timeout=0).__enter__()) == "os_error"


def test_lock_eacces_when_diagnostic_stat_fails_stays_os_error(
    base_fd: int, base: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_file(base / "a.lock", b"", 0o400)
    real_stat = os.stat

    def failing_stat(name, *args, **kwargs):
        if name == "a.lock":
            raise PermissionError(errno.EACCES, "stat denied", name)
        return real_stat(name, *args, **kwargs)

    monkeypatch.setattr(os, "stat", failing_stat)
    _force_existing_lock_open_eacces(monkeypatch)
    assert reason_of(lambda: safe_fs.file_lock(base_fd, "a.lock", timeout=0).__enter__()) == "os_error"


def test_lock_creation_eacces_stays_os_error_and_does_not_run_mode_diagnostics(
    base_fd: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_open, real_stat = os.open, os.stat
    stat_calls = 0

    def denied_create(name, flags, *args, **kwargs):
        if name == "a.lock":
            raise PermissionError(errno.EACCES, "directory denied", name)
        return real_open(name, flags, *args, **kwargs)

    def spy_stat(name, *args, **kwargs):
        nonlocal stat_calls
        if name == "a.lock":
            stat_calls += 1
        return real_stat(name, *args, **kwargs)

    monkeypatch.setattr(os, "open", denied_create)
    monkeypatch.setattr(os, "stat", spy_stat)
    assert reason_of(lambda: safe_fs.file_lock(base_fd, "a.lock", timeout=0).__enter__()) == "os_error"
    assert stat_calls == 0


def test_lock_descriptors_are_close_on_exec(base_fd: int, monkeypatch: pytest.MonkeyPatch) -> None:
    opened: list[int] = []
    real_open = os.open

    def spy(*args, **kwargs):
        fd = real_open(*args, **kwargs)
        opened.append(fd)
        return fd

    monkeypatch.setattr(os, "open", spy)
    with safe_fs.file_lock(base_fd, "a.lock", timeout=0):
        assert not os.get_inheritable(opened[-1])
        assert fcntl.fcntl(opened[-1], fcntl.F_GETFD) & fcntl.FD_CLOEXEC


def test_a_child_process_does_not_inherit_the_lock(base_fd: int, base: Path) -> None:
    with safe_fs.file_lock(base_fd, "a.lock", timeout=0):
        child = subprocess.run(["sleep", "0"], check=True)  # exec'd child; it would keep the lock if inherited
        assert child.returncode == 0
    with safe_fs.file_lock(base_fd, "a.lock", timeout=0):
        pass


LOCK_HOLDER = textwrap.dedent(
    """
    import fcntl, os, sys, time
    fd = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)
    print("locked", flush=True)
    time.sleep(60)
    """
)


def test_a_lock_held_by_another_process_blocks_until_that_process_is_killed(base_fd: int, base: Path) -> None:
    path = base / "a.lock"
    holder = subprocess.Popen([sys.executable, "-I", "-c", LOCK_HOLDER, str(path)], stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "locked"
        with pytest.raises(safe_fs.LockTimeout):
            with safe_fs.file_lock(base_fd, "a.lock", timeout=0.2, poll_seconds=0.02):
                pass
        holder.kill()  # a crash: the OS releases the lock
        holder.wait(timeout=10)
        with safe_fs.file_lock(base_fd, "a.lock", timeout=2):
            pass
    finally:
        if holder.poll() is None:
            holder.kill()
            holder.wait(timeout=10)
        holder.stdout.close()
