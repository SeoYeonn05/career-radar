from datetime import UTC, datetime, timedelta
import json
import pytest

from career_radar.bridge.approval_intent_store import (
    ApprovalIntentError, ApprovalIntentExists, ApprovalIntentRecord, ApprovalIntentStore,
)

NOW = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)


def record(**changes):
    values = {
        "task_id": "15-1",
        "scope_digest": "a" * 64,
        "nonce": "n" * 32,
        "execution_id": "execution-1",
        "approved_at": NOW,
        "expires_at": NOW + timedelta(hours=4),
        "actions": ("implement", "run_tests", "commit", "push", "open_pr"),
    }
    values.update(changes)
    return ApprovalIntentRecord(**values)


def test_save_and_load_latest_non_executable_intent(tmp_path):
    store = ApprovalIntentStore(tmp_path / "private")
    path = store.save_once(record())
    loaded = store.load("15-1")
    assert path.exists()
    assert path.suffix == ".jsonl"
    assert loaded == record()
    assert loaded.execution_permitted is False
    assert loaded.signer_status == "pending_spike_3"
    assert path.stat().st_mode & 0o777 == 0o600


def test_same_task_can_receive_fresh_approval_without_overwriting_history(tmp_path):
    store = ApprovalIntentStore(tmp_path / "private")
    first = record()
    second = record(
        nonce="x" * 32,
        execution_id="execution-2",
        approved_at=NOW + timedelta(hours=5),
        expires_at=NOW + timedelta(hours=9),
    )
    store.save_once(first)
    store.save_once(second)
    assert store.load("15-1") == second
    assert store.records("15-1") == (first, second)
    history = store._path("15-1").read_text(encoding="utf-8")
    assert "execution-1" in history
    assert "execution-2" in history


def test_duplicate_nonce_or_execution_id_is_rejected(tmp_path):
    store = ApprovalIntentStore(tmp_path / "private")
    store.save_once(record())
    with pytest.raises(ApprovalIntentExists):
        store.save_once(record(execution_id="execution-2"))
    with pytest.raises(ApprovalIntentExists):
        store.save_once(record(nonce="x" * 32))


def test_malformed_or_wrong_identity_intent_fails_closed(tmp_path):
    store = ApprovalIntentStore(tmp_path / "private")
    path = store.save_once(record())
    data = json.loads(path.read_text().splitlines()[-1])
    data["execution_permitted"] = True
    path.write_text(json.dumps(data) + "\n")
    path.chmod(0o600)
    with pytest.raises(ApprovalIntentError):
        store.load("15-1")
    with pytest.raises(ApprovalIntentError):
        store.load("15-2")


def test_incomplete_tail_fails_closed(tmp_path):
    store = ApprovalIntentStore(tmp_path / "private")
    path = store.save_once(record())
    with path.open("ab") as handle:
        handle.write(b'{"partial"')
    path.chmod(0o600)
    with pytest.raises(ApprovalIntentError, match="incomplete"):
        store.records("15-1")


def test_task_record_binding_is_persisted_and_legacy_records_remain_readable(tmp_path):
    store = ApprovalIntentStore(tmp_path / "private")
    bound = record(task_record_id=123, approval_epoch="open",
                   approval_digest="sha256:" + "b" * 64,
                   execution_key="cr-exec-v2-" + "c" * 64)
    path = store.save_once(bound)
    assert store.load("15-1") == bound
    legacy_data = json.loads(path.read_text(encoding="utf-8").splitlines()[0])
    for key in ("task_record_id", "approval_epoch", "approval_digest", "execution_key"):
        legacy_data.pop(key)
    path.write_text(json.dumps(legacy_data) + "\n", encoding="utf-8")
    path.chmod(0o600)
    legacy = store.load("15-1")
    assert legacy.task_record_id is None
    assert legacy.approval_digest is None


def test_incomplete_task_record_binding_is_rejected():
    with pytest.raises(ValueError, match="Task Record binding"):
        record(task_record_id=123)


def test_signer_cannot_be_marked_ready_by_local_intent(tmp_path):
    with pytest.raises(ValueError):
        record(signer_status="signed", execution_permitted=True)
