"""task_store: create/load/update/list and locking, always below pytest's tmp_path."""

import ast
import json
import os
import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from career_radar.bridge import safe_fs, task_record as tr, task_store
from career_radar.bridge.task_store import TaskStore, TaskStoreError
from career_radar.bridge.tasks import Limits, TaskStatus

REPO = "SeoYeonn05/career-radar"
T0 = datetime(2026, 12, 11, 1, 2, 3, tzinfo=UTC)


def later(seconds: int) -> datetime:
    return T0 + timedelta(seconds=seconds)


def limits() -> Limits:
    return Limits(
        max_calls_total=5, max_calls_per_kind={"design": 2}, max_elapsed_seconds=3600,
        max_review_rounds=2, block_on_unknown_cost=True,
    )


@pytest.fixture
def base(tmp_path: Path) -> Path:
    path = tmp_path / "career-radar-home"
    path.mkdir(mode=0o700)
    os.chmod(path, 0o700)
    return path


@pytest.fixture
def store(base: Path) -> TaskStore:
    return TaskStore(base, lock_timeout=0.2)


def task_dir(base: Path, task_id: int = 1234, repo: str = REPO) -> Path:
    owner, name = tr.repo_key(repo)
    return base / "tasks" / owner / name / str(task_id)


def reason_of(call) -> str:
    with pytest.raises((TaskStoreError, tr.TaskRecordError)) as info:
        call()
    return info.value.reason


def to_design_pending(record: tr.TaskRecord) -> tr.TaskRecord:
    return tr.transition(record, "design_pending", now=later(1), actor="watcher")


def mode_of(path: Path) -> int:
    return stat.S_IMODE(os.stat(path).st_mode)


# --- create / load -------------------------------------------------------------------------------


def test_create_then_load_round_trips(store: TaskStore, base: Path) -> None:
    created = store.create_task(REPO, 1234, 12, limits(), now=T0)
    loaded = store.load_task(REPO, 1234)
    assert tr.same_document(created, loaded) and loaded.status is TaskStatus.REQUESTED
    assert (task_dir(base) / "task.json").is_file()


def test_the_layout_and_permissions(store: TaskStore, base: Path) -> None:
    store.create_task(REPO, 1234, 12, limits(), now=T0)
    repo_dir = base / "tasks" / "seoyeonn05" / "career-radar"
    for directory in (base / "tasks", base / "tasks" / "seoyeonn05", repo_dir, repo_dir / "1234", repo_dir / ".locks"):
        assert mode_of(directory) == 0o700, directory
    assert mode_of(repo_dir / "1234" / "task.json") == 0o600
    assert mode_of(repo_dir / ".locks" / "1234.lock") == 0o600
    assert sorted(p.name for p in (repo_dir / "1234").iterdir()) == ["task.json"]  # no stray temp file


def test_repository_names_share_one_directory_regardless_of_case(store: TaskStore, base: Path) -> None:
    store.create_task("SeoYeonn05/Career-Radar", 1, 1, limits(), now=T0)
    assert store.load_task("seoyeonn05/CAREER-RADAR", 1).task_id == 1
    assert [p.name for p in (base / "tasks").iterdir()] == ["seoyeonn05"]


def test_creating_an_existing_task_is_refused_and_changes_nothing(store: TaskStore, base: Path) -> None:
    store.create_task(REPO, 1234, 12, limits(), now=T0)
    before = (task_dir(base) / "task.json").read_bytes()
    assert reason_of(lambda: store.create_task(REPO, 1234, 99, limits(), now=later(5))) == "already_exists"
    assert (task_dir(base) / "task.json").read_bytes() == before


def test_loading_a_missing_task_reports_not_found(store: TaskStore) -> None:
    assert reason_of(lambda: store.load_task(REPO, 1)) == "not_found"
    store.create_task(REPO, 2, 1, limits(), now=T0)
    assert reason_of(lambda: store.load_task(REPO, 1)) == "not_found"


def test_a_task_directory_without_a_document_is_reported(store: TaskStore, base: Path) -> None:
    store.create_task(REPO, 1, 1, limits(), now=T0)
    (task_dir(base, 1) / "task.json").unlink()
    assert reason_of(lambda: store.load_task(REPO, 1)) == "missing_task_json"


def test_invalid_arguments_are_refused_before_touching_the_disk(store: TaskStore, base: Path) -> None:
    assert reason_of(lambda: store.create_task("not-a-repo", 1, 1, limits(), now=T0)) == "bad_repo"
    assert reason_of(lambda: store.create_task(REPO, 0, 1, limits(), now=T0)) == "bad_field"
    assert reason_of(lambda: store.load_task(REPO, -5)) == "bad_field"
    assert list(base.iterdir()) == []


def test_a_document_belonging_to_another_task_is_refused(store: TaskStore, base: Path) -> None:
    store.create_task(REPO, 1, 1, limits(), now=T0)
    store.create_task(REPO, 2, 1, limits(), now=T0)
    (task_dir(base, 2) / "task.json").write_bytes((task_dir(base, 1) / "task.json").read_bytes())
    os.chmod(task_dir(base, 2) / "task.json", 0o600)
    assert reason_of(lambda: store.load_task(REPO, 2)) == "identity_mismatch"
    assert reason_of(lambda: store.update_task(REPO, 2, lambda r: r)) == "identity_mismatch"


# --- update ----------------------------------------------------------------------------------------


def test_update_applies_a_pure_change_and_persists_it(store: TaskStore) -> None:
    store.create_task(REPO, 1234, 12, limits(), now=T0)
    result = store.update_task(REPO, 1234, to_design_pending)
    assert result.status is TaskStatus.DESIGN_PENDING
    assert store.load_task(REPO, 1234).status is TaskStatus.DESIGN_PENDING
    assert len(store.load_task(REPO, 1234).events) == 2


def test_an_update_that_changes_nothing_does_not_rewrite_the_file(store: TaskStore, base: Path) -> None:
    store.create_task(REPO, 1234, 12, limits(), now=T0)
    path = task_dir(base) / "task.json"
    inode = os.stat(path).st_ino
    store.update_task(REPO, 1234, lambda record: record)
    assert os.stat(path).st_ino == inode


def test_an_illegal_transition_leaves_the_file_untouched(store: TaskStore, base: Path) -> None:
    store.create_task(REPO, 1234, 12, limits(), now=T0)
    before = (task_dir(base) / "task.json").read_bytes()
    assert reason_of(
        lambda: store.update_task(REPO, 1234, lambda r: tr.transition(r, "done", now=later(1), actor="local"))
    ) == "bad_transition"
    assert (task_dir(base) / "task.json").read_bytes() == before


def test_a_change_that_rewrites_history_is_refused(store: TaskStore, base: Path) -> None:
    store.create_task(REPO, 1234, 12, limits(), now=T0)
    store.update_task(REPO, 1234, to_design_pending)
    before = (task_dir(base) / "task.json").read_bytes()
    other = tr.new_task(REPO, 1234, 12, limits(), now=later(50))  # different history, same identity
    assert reason_of(lambda: store.update_task(REPO, 1234, lambda r: other)) == "not_append_only"
    assert (task_dir(base) / "task.json").read_bytes() == before


def test_a_change_that_returns_the_wrong_type_is_refused(store: TaskStore) -> None:
    store.create_task(REPO, 1234, 12, limits(), now=T0)
    assert reason_of(lambda: store.update_task(REPO, 1234, lambda r: {"status": "done"})) == "bad_change"


def test_an_exception_in_the_change_function_propagates_and_changes_nothing(store: TaskStore, base: Path) -> None:
    store.create_task(REPO, 1234, 12, limits(), now=T0)
    before = (task_dir(base) / "task.json").read_bytes()

    def explode(record):
        raise RuntimeError("caller bug")

    with pytest.raises(RuntimeError):
        store.update_task(REPO, 1234, explode)
    assert (task_dir(base) / "task.json").read_bytes() == before
    store.update_task(REPO, 1234, to_design_pending)  # and the lock was released


def test_update_of_a_missing_task_is_not_found(store: TaskStore) -> None:
    assert reason_of(lambda: store.update_task(REPO, 77, lambda r: r)) == "not_found"


def test_an_update_over_the_size_limit_fails_and_keeps_the_old_file(
    store: TaskStore, base: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store.create_task(REPO, 1234, 12, limits(), now=T0)
    before = (task_dir(base) / "task.json").read_bytes()
    monkeypatch.setattr(tr, "MAX_FILE_BYTES", len(before) + 10)
    assert reason_of(lambda: store.update_task(REPO, 1234, to_design_pending)) == "too_large"
    assert (task_dir(base) / "task.json").read_bytes() == before
    assert sorted(p.name for p in task_dir(base).iterdir()) == ["task.json"]


def test_the_500_event_limit_applies_through_the_store(store: TaskStore, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(safe_fs, "sync_file", lambda fd: None)  # ~1000 writes: skip the slow disk flushes
    monkeypatch.setattr(safe_fs, "sync_dir", lambda fd: None)
    store.create_task(REPO, 1234, 12, limits(), now=T0)
    for number in range(tr.MAX_EVENTS - 1):
        store.update_task(REPO, 1234, lambda r, n=number: tr.add_note(r, f"n{n}", now=later(n + 1), actor="local"))
    assert len(store.load_task(REPO, 1234).events) == tr.MAX_EVENTS
    assert reason_of(lambda: store.update_task(REPO, 1234, lambda r: tr.add_note(r, "x", now=later(999), actor="local"))) == "too_many_events"
    assert len(store.load_task(REPO, 1234).events) == tr.MAX_EVENTS


def test_a_failed_write_keeps_the_old_document(store: TaskStore, base: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store.create_task(REPO, 1234, 12, limits(), now=T0)
    before = (task_dir(base) / "task.json").read_bytes()

    def broken(fd: int) -> None:
        raise safe_fs.SafeFsError("sync_failed", "injected")

    monkeypatch.setattr(safe_fs, "sync_file", broken)
    assert reason_of(lambda: store.update_task(REPO, 1234, to_design_pending)) == "sync_failed"
    monkeypatch.undo()
    assert (task_dir(base) / "task.json").read_bytes() == before
    assert sorted(p.name for p in task_dir(base).iterdir()) == ["task.json"]


def test_a_leftover_temp_file_of_a_crash_is_cleaned_on_the_next_update(store: TaskStore, base: Path) -> None:
    store.create_task(REPO, 1234, 12, limits(), now=T0)
    stray = task_dir(base) / ".task.json.4242.0123456789abcdef.tmp"
    stray.write_bytes(b"{partial")
    os.chmod(stray, 0o600)
    assert store.load_task(REPO, 1234).status is TaskStatus.REQUESTED  # readers ignore it
    store.update_task(REPO, 1234, to_design_pending)
    assert not stray.exists()


# --- corruption is reported, never repaired ----------------------------------------------------------


def corrupt(base: Path, mutate) -> bytes:
    path = task_dir(base) / "task.json"
    data = json.loads(path.read_bytes())
    mutate(data)
    path.write_bytes(json.dumps(data).encode())
    return path.read_bytes()


def test_a_tampered_document_is_refused_on_load_and_on_update_and_stays_as_it_is(store: TaskStore, base: Path) -> None:
    store.create_task(REPO, 1234, 12, limits(), now=T0)
    store.update_task(REPO, 1234, to_design_pending)
    damaged = corrupt(base, lambda d: d["events"][0].update(actor="claude"))
    assert reason_of(lambda: store.load_task(REPO, 1234)) == "bad_chain"
    assert reason_of(lambda: store.update_task(REPO, 1234, to_design_pending)) == "bad_chain"
    assert (task_dir(base) / "task.json").read_bytes() == damaged


@pytest.mark.parametrize(
    ("raw", "reason"),
    [(b"{not json", "bad_json"), (b"\xff\xfe", "bad_utf8"), (b'{"schema": 2}', "future_schema"), (b"[]", "bad_field")],
)
def test_unreadable_documents_are_refused(store: TaskStore, base: Path, raw: bytes, reason: str) -> None:
    store.create_task(REPO, 1234, 12, limits(), now=T0)
    (task_dir(base) / "task.json").write_bytes(raw)
    assert reason_of(lambda: store.load_task(REPO, 1234)) == reason


def test_a_file_over_the_size_limit_is_refused_without_parsing(store: TaskStore, base: Path) -> None:
    store.create_task(REPO, 1234, 12, limits(), now=T0)
    (task_dir(base) / "task.json").write_bytes(b" " * (tr.MAX_FILE_BYTES + 1))
    assert reason_of(lambda: store.load_task(REPO, 1234)) == "too_large"


def test_a_symlinked_document_or_directory_is_refused(store: TaskStore, base: Path, tmp_path: Path) -> None:
    store.create_task(REPO, 1, 1, limits(), now=T0)
    store.create_task(REPO, 2, 1, limits(), now=T0)
    original = (task_dir(base, 1) / "task.json").read_bytes()
    (task_dir(base, 1) / "task.json").unlink()
    (task_dir(base, 1) / "task.json").symlink_to(task_dir(base, 2) / "task.json")
    assert reason_of(lambda: store.load_task(REPO, 1)) == "symlink"
    (task_dir(base, 1) / "task.json").unlink()
    (task_dir(base, 1) / "task.json").write_bytes(original)
    os.chmod(task_dir(base, 1) / "task.json", 0o600)

    moved = tmp_path / "moved"
    task_dir(base, 1).rename(moved)
    task_dir(base, 1).symlink_to(moved)
    assert reason_of(lambda: store.load_task(REPO, 1)) == "not_a_directory"
    assert reason_of(lambda: store.update_task(REPO, 1, lambda r: r)) == "not_a_directory"


def test_a_document_with_loose_permissions_is_refused(store: TaskStore, base: Path) -> None:
    store.create_task(REPO, 1234, 12, limits(), now=T0)
    os.chmod(task_dir(base) / "task.json", 0o644)
    assert reason_of(lambda: store.load_task(REPO, 1234)) == "bad_mode"


def test_a_symlinked_tasks_directory_is_refused(tmp_path: Path, base: Path) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir(mode=0o700)
    (base / "tasks").symlink_to(elsewhere)
    store = TaskStore(base)
    assert reason_of(lambda: store.create_task(REPO, 1, 1, limits(), now=T0)) == "not_a_directory"
    assert list(elsewhere.iterdir()) == []


def test_a_wrong_owner_is_refused(base: Path) -> None:
    store = TaskStore(base, uid=os.geteuid())
    store.create_task(REPO, 1, 1, limits(), now=T0)
    stranger = TaskStore(base, uid=os.geteuid() + 1)
    assert reason_of(lambda: stranger.load_task(REPO, 1)) == "wrong_owner"


# --- list ----------------------------------------------------------------------------------------------


def test_listing_an_unknown_repository_is_empty(store: TaskStore) -> None:
    listing = store.list_tasks(REPO)
    assert listing.tasks == () and listing.problems == ()


def test_listing_returns_tasks_in_id_order(store: TaskStore) -> None:
    for task_id in (30, 4, 200):
        store.create_task(REPO, task_id, 1, limits(), now=T0)
    store.create_task("someone/else", 5, 1, limits(), now=T0)
    listing = store.list_tasks(REPO)
    assert [t.task_id for t in listing.tasks] == [4, 30, 200] and listing.problems == ()


def test_listing_reports_bad_entries_instead_of_skipping_or_repairing_them(store: TaskStore, base: Path) -> None:
    store.create_task(REPO, 1, 1, limits(), now=T0)
    store.create_task(REPO, 2, 1, limits(), now=T0)
    (task_dir(base, 2) / "task.json").write_bytes(b"{broken")
    (task_dir(base, 1).parent / "stray-directory").mkdir(mode=0o700)
    (task_dir(base, 1).parent / "007").mkdir(mode=0o700)
    listing = store.list_tasks(REPO)
    assert [t.task_id for t in listing.tasks] == [1]
    assert dict(listing.problems) == {"2": "bad_json", "stray-directory": "unexpected_entry", "007": "unexpected_entry"}
    assert (task_dir(base, 2) / "task.json").read_bytes() == b"{broken"


def test_listing_ignores_the_locks_directory(store: TaskStore) -> None:
    store.create_task(REPO, 1, 1, limits(), now=T0)
    assert store.list_tasks(REPO).problems == ()


# --- locks ---------------------------------------------------------------------------------------------


def test_an_update_inside_the_same_threads_task_lock_is_refused_not_deadlocked(base: Path) -> None:
    first = TaskStore(base, lock_timeout=0.1)
    first.create_task(REPO, 1, 1, limits(), now=T0)
    with first.task_lock(REPO, 1):
        assert reason_of(lambda: first.update_task(REPO, 1, lambda r: r)) == "lock_order"


def test_the_os_lock_makes_a_competing_process_wait(base: Path, store: TaskStore) -> None:
    store.create_task(REPO, 1, 1, limits(), now=T0)
    locks_path = base / "tasks" / "seoyeonn05" / "career-radar" / ".locks"
    with store.task_lock(REPO, 1):
        fd = safe_fs.open_base(locks_path)
        try:
            with pytest.raises(safe_fs.LockTimeout):
                with safe_fs.file_lock(fd, "1.lock", timeout=0.05, poll_seconds=0.01):
                    pass
        finally:
            os.close(fd)
    with store.task_lock(REPO, 1):  # released again
        pass


def test_a_busy_lock_is_translated_to_the_busy_reason(base: Path, store: TaskStore, monkeypatch: pytest.MonkeyPatch) -> None:
    store.create_task(REPO, 1, 1, limits(), now=T0)

    class Busy:
        def __init__(self, *a, **k) -> None: ...
        def __enter__(self):
            raise safe_fs.LockTimeout("lock_timeout", "held elsewhere")
        def __exit__(self, *exc) -> None: ...

    monkeypatch.setattr(safe_fs, "file_lock", Busy)
    assert reason_of(lambda: store.update_task(REPO, 1, lambda r: r)) == "busy"
    monkeypatch.undo()
    with store.task_lock(REPO, 1):  # the failed attempt left no lock-order state behind
        pass


def test_a_locked_task_stops_working_when_the_block_ends(store: TaskStore) -> None:
    store.create_task(REPO, 1, 1, limits(), now=T0)
    with store.task_lock(REPO, 1) as locked:
        assert locked.load().task_id == 1
    assert reason_of(locked.load) == "lock_released"
    assert reason_of(lambda: locked.update(lambda r: r)) == "lock_released"
    assert reason_of(lambda: locked._create(tr.new_task(REPO, 1, 1, limits(), now=T0))) == "lock_released"


def test_a_released_lock_object_never_touches_a_descriptor(store: TaskStore, monkeypatch: pytest.MonkeyPatch) -> None:
    store.create_task(REPO, 1, 1, limits(), now=T0)
    with store.task_lock(REPO, 1) as locked:
        pass

    def forbidden(*args, **kwargs):
        raise AssertionError("a closed descriptor would have been used")

    for name in ("open_subdir", "read_file", "atomic_write", "cleanup_stale_tmp"):
        monkeypatch.setattr(safe_fs, name, forbidden)
    assert reason_of(locked.load) == "lock_released"
    assert reason_of(lambda: locked.update(lambda r: tr.add_note(r, "x", now=later(1), actor="local"))) == "lock_released"


def test_the_lock_object_is_dead_after_an_exception_in_the_block_too(store: TaskStore) -> None:
    store.create_task(REPO, 1, 1, limits(), now=T0)
    with pytest.raises(RuntimeError):
        with store.task_lock(REPO, 1) as locked:
            raise RuntimeError("inside")
    assert reason_of(locked.load) == "lock_released"


def test_a_new_lock_gives_a_working_object_and_the_old_one_stays_dead(store: TaskStore) -> None:
    store.create_task(REPO, 1, 1, limits(), now=T0)
    with store.task_lock(REPO, 1) as first:
        pass
    with store.task_lock(REPO, 1) as second:
        assert second.update(to_design_pending).status is TaskStatus.DESIGN_PENDING
        assert reason_of(first.load) == "lock_released"
    assert store.load_task(REPO, 1).status is TaskStatus.DESIGN_PENDING


def test_a_locked_task_cannot_be_built_directly(store: TaskStore) -> None:
    store.create_task(REPO, 1, 1, limits(), now=T0)
    with pytest.raises(TaskStoreError) as outside:
        task_store.LockedTask(object(), store, REPO, 1, 3)
    assert outside.value.reason == "lock_required"
    with store.task_lock(REPO, 1):  # even while this thread holds a task lock, only task_lock may build one
        with pytest.raises(TaskStoreError) as inside:
            task_store.LockedTask(object(), store, REPO, 1, 3)
        assert inside.value.reason == "lock_required"
        with pytest.raises(TaskStoreError) as without_token:
            task_store.LockedTask(None, store, REPO, 1, 3)
        assert without_token.value.reason == "lock_required"


def test_another_thread_cannot_use_the_lock(store: TaskStore, base: Path) -> None:
    import threading

    store.create_task(REPO, 1, 1, limits(), now=T0)
    before = (task_dir(base, 1) / "task.json").read_bytes()
    outcome: dict[str, str] = {}

    def intruder(locked) -> None:
        for name, call in (("load", locked.load), ("update", lambda: locked.update(to_design_pending))):
            try:
                call()
            except TaskStoreError as exc:
                outcome[name] = exc.reason

    with store.task_lock(REPO, 1) as locked:
        thread = threading.Thread(target=intruder, args=(locked,))
        thread.start()
        thread.join(timeout=10)
        assert not thread.is_alive()
        assert locked.load().status is TaskStatus.REQUESTED  # the owner still works
    assert outcome == {"load": "wrong_thread", "update": "wrong_thread"}
    assert (task_dir(base, 1) / "task.json").read_bytes() == before


def test_the_change_function_cannot_call_back_into_the_task(store: TaskStore, base: Path) -> None:
    store.create_task(REPO, 1, 1, limits(), now=T0)
    before = (task_dir(base, 1) / "task.json").read_bytes()
    with store.task_lock(REPO, 1) as locked:

        def sneaky(record):
            locked.update(to_design_pending)  # would be overwritten by the outer write
            return record

        def reads(record):
            locked.load()
            return record

        assert reason_of(lambda: locked.update(sneaky)) == "reentrant"
        assert reason_of(lambda: locked.update(reads)) == "reentrant"
        assert locked.update(to_design_pending).status is TaskStatus.DESIGN_PENDING  # and it recovers
    assert before != (task_dir(base, 1) / "task.json").read_bytes()
    assert len(store.load_task(REPO, 1).events) == 2


def test_after_an_uncertain_write_the_next_write_needs_a_reload(
    store: TaskStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    store.create_task(REPO, 1234, 12, limits(), now=T0)
    with store.task_lock(REPO, 1234) as locked:
        sync_failure(monkeypatch)
        with pytest.raises(TaskStoreError) as info:
            locked.update(to_design_pending)
        monkeypatch.undo()
        assert info.value.reason == "commit_uncertain" and info.value.uncertain
        # a blind retry inside the same lock is refused; the state is kept until the task is re-read
        assert reason_of(lambda: locked.update(to_design_pending)) == "reload_required"
        assert reason_of(lambda: locked.update(to_design_pending)) == "reload_required"
        assert locked.load().status is TaskStatus.DESIGN_PENDING  # the uncertain write did land
        locked.update(lambda r: tr.add_note(r, "after reload", now=later(5), actor="local"))
    assert len(store.load_task(REPO, 1234).events) == 3


def test_a_failed_reload_keeps_the_uncertain_state(store: TaskStore, base: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store.create_task(REPO, 1234, 12, limits(), now=T0)
    with store.task_lock(REPO, 1234) as locked:
        sync_failure(monkeypatch)
        with pytest.raises(TaskStoreError):
            locked.update(to_design_pending)
        monkeypatch.undo()
        (task_dir(base, 1234) / "task.json").write_bytes(b"{broken")
        assert reason_of(locked.load) == "bad_json"
        assert reason_of(lambda: locked.update(to_design_pending)) == "reload_required"


def test_the_constructor_reports_an_unsupported_platform_as_a_store_error(
    base: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unsupported() -> None:
        raise safe_fs.SafeFsError("unsupported_platform", "injected")

    monkeypatch.setattr(safe_fs, "check_supported", unsupported)
    with pytest.raises(TaskStoreError) as info:
        TaskStore(base)
    assert info.value.reason == "unsupported_platform"


def test_document_problems_stay_task_record_errors_and_file_problems_stay_store_errors(
    store: TaskStore, base: Path
) -> None:
    store.create_task(REPO, 1, 1, limits(), now=T0)
    with pytest.raises(tr.TaskRecordError):  # content of a change
        store.update_task(REPO, 1, lambda r: tr.transition(r, "done", now=later(1), actor="local"))
    os.chmod(task_dir(base, 1) / "task.json", 0o644)
    with pytest.raises(TaskStoreError):  # the file itself
        store.load_task(REPO, 1)
    for error in (TaskStoreError, tr.TaskRecordError):
        assert not issubclass(error, safe_fs.SafeFsError)


def sync_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(fd: int) -> None:
        raise safe_fs.SafeFsError("sync_failed", "injected")

    monkeypatch.setattr(safe_fs, "sync_dir", broken)


def test_a_failed_directory_sync_after_the_replace_is_commit_uncertain_and_is_not_a_plain_failure(
    store: TaskStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    store.create_task(REPO, 1234, 12, limits(), now=T0)
    sync_failure(monkeypatch)
    with pytest.raises(TaskStoreError) as info:
        store.update_task(REPO, 1234, to_design_pending)
    monkeypatch.undo()
    assert info.value.reason == "commit_uncertain" and info.value.uncertain is True
    # the new document IS in place, which is exactly why a blind retry is wrong: it would fail (or double up)
    assert store.load_task(REPO, 1234).status is TaskStatus.DESIGN_PENDING
    assert reason_of(lambda: store.update_task(REPO, 1234, to_design_pending)) == "bad_transition"


def test_a_failed_directory_sync_while_creating_is_create_uncertain(
    store: TaskStore, base: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sync_failure(monkeypatch)
    with pytest.raises(TaskStoreError) as info:
        store.create_task(REPO, 1234, 12, limits(), now=T0)
    monkeypatch.undo()
    assert info.value.reason == "create_uncertain" and info.value.uncertain is True
    assert list(base.rglob("task.json")) == []  # nothing is written below an unconfirmed directory
    assert store.create_task(REPO, 1234, 12, limits(), now=T0).task_id == 1234  # and a later create works


def test_ordinary_errors_are_not_uncertain() -> None:
    for reason in ("busy", "sync_failed", "os_error", "already_exists", "lock_order", "lock_released"):
        assert TaskStoreError(reason).uncertain is False
    for reason in ("commit_uncertain", "create_uncertain"):
        assert TaskStoreError(reason).uncertain is True


def test_the_new_task_directory_is_made_durable_before_task_json_is_written(
    store: TaskStore, base: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[tuple] = []
    real_sync, real_write = safe_fs.sync_dir, safe_fs.atomic_write

    def sync_spy(fd: int) -> None:
        events.append(("sync", os.fstat(fd).st_ino))
        real_sync(fd)

    def write_spy(*args, **kwargs) -> None:
        events.append(("write",))
        real_write(*args, **kwargs)

    monkeypatch.setattr(safe_fs, "sync_dir", sync_spy)
    monkeypatch.setattr(safe_fs, "atomic_write", write_spy)
    store.create_task(REPO, 1234, 12, limits(), now=T0)
    new_dir = os.stat(task_dir(base)).st_ino
    repo_dir = os.stat(task_dir(base).parent).st_ino
    write_at = events.index(("write",))
    assert events[write_at - 2 : write_at] == [("sync", new_dir), ("sync", repo_dir)]  # itself, then its parent
    assert events[write_at + 1 :] == [("sync", new_dir)]  # the file's own directory after the rename


def test_publish_then_task_is_allowed(store: TaskStore) -> None:
    store.create_task(REPO, 1, 1, limits(), now=T0)
    with store.publish_lock(REPO):
        with store.task_lock(REPO, 1) as locked:
            assert locked.load().task_id == 1


def test_task_then_publish_is_refused_before_any_lock_is_taken(store: TaskStore, base: Path) -> None:
    store.create_task(REPO, 1, 1, limits(), now=T0)
    with store.task_lock(REPO, 1):
        assert reason_of(lambda: store.publish_lock(REPO).__enter__()) == "lock_order"
    assert not (base / "tasks" / "seoyeonn05" / "career-radar" / ".locks" / "publish.lock").exists()


def test_two_task_locks_or_two_publish_locks_at_once_are_refused(store: TaskStore) -> None:
    store.create_task(REPO, 1, 1, limits(), now=T0)
    store.create_task(REPO, 2, 1, limits(), now=T0)
    with store.task_lock(REPO, 1):
        assert reason_of(lambda: store.task_lock(REPO, 2).__enter__()) == "lock_order"
    with store.publish_lock(REPO):
        assert reason_of(lambda: store.publish_lock(REPO).__enter__()) == "lock_order"


def test_lock_order_state_is_cleaned_up_after_errors(store: TaskStore) -> None:
    with pytest.raises(RuntimeError):
        with store.publish_lock(REPO):
            raise RuntimeError("inside")
    with store.publish_lock(REPO):
        pass
    with store.task_lock(REPO, 5):  # no stale "publish held" state: a task lock is fine again
        pass


def test_lock_files_are_never_deleted(store: TaskStore, base: Path) -> None:
    store.create_task(REPO, 1, 1, limits(), now=T0)
    with store.publish_lock(REPO):
        pass
    locks = base / "tasks" / "seoyeonn05" / "career-radar" / ".locks"
    assert sorted(p.name for p in locks.iterdir()) == ["1.lock", "publish.lock"]
    store.update_task(REPO, 1, to_design_pending)
    assert sorted(p.name for p in locks.iterdir()) == ["1.lock", "publish.lock"]


def test_the_publish_lock_creates_nothing_but_lock_infrastructure(store: TaskStore, base: Path) -> None:
    with store.publish_lock(REPO):
        pass
    assert store.list_tasks(REPO).tasks == ()


# --- isolation -----------------------------------------------------------------------------------------


def test_the_store_never_touches_the_watchers_files(tmp_path: Path) -> None:
    base = tmp_path / "home"
    base.mkdir(mode=0o700)
    os.chmod(base, 0o700)
    state = base / "bridge-state.json"
    lock = base / "watcher.lock"
    state.write_bytes(b'{"watcher": "state"}')
    lock.write_bytes(b"")
    before = {p: (p.read_bytes(), os.stat(p).st_mtime_ns) for p in (state, lock)}
    store = TaskStore(base)
    store.create_task(REPO, 1, 1, limits(), now=T0)
    store.update_task(REPO, 1, to_design_pending)
    store.list_tasks(REPO)
    with store.publish_lock(REPO):
        pass
    assert before == {p: (p.read_bytes(), os.stat(p).st_mtime_ns) for p in (state, lock)}
    assert sorted(p.name for p in base.iterdir()) == ["bridge-state.json", "tasks", "watcher.lock"]


def test_a_world_writable_base_is_refused(store: TaskStore, base: Path) -> None:
    os.chmod(base, 0o777)
    assert reason_of(lambda: store.create_task(REPO, 1, 1, limits(), now=T0)) == "bad_mode"
    assert list(base.iterdir()) == []


def test_the_default_base_is_below_the_home_directory(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    assert task_store.default_base() == tmp_path / ".career-radar"


def test_the_module_does_not_import_the_watcher_modules() -> None:
    tree = ast.parse(Path(task_store.__file__).read_text())
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = "." * node.level + (node.module or "")
            imported.add(base)
            imported.update(f"{base}.{alias.name}" for alias in node.names)  # `from . import state`
    for forbidden in ("state", "lock", "watcher", "logic", "subprocess", "urllib", "requests"):
        offending = {m for m in imported if forbidden in m.replace("-", "_").split(".") or m.endswith("." + forbidden)}
        assert not offending, (forbidden, offending)
