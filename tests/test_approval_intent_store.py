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


def test_save_once_load_and_non_executable_gate(tmp_path):
    store = ApprovalIntentStore(tmp_path / "private")
    path = store.save_once(record())
    loaded = store.load("15-1")
    assert path.exists()
    assert loaded == record()
    assert loaded.execution_permitted is False
    assert loaded.signer_status == "pending_spike_3"
    assert path.stat().st_mode & 0o777 == 0o600


def test_duplicate_task_intent_cannot_be_overwritten(tmp_path):
    store = ApprovalIntentStore(tmp_path / "private")
    store.save_once(record())
    with pytest.raises(ApprovalIntentExists):
        store.save_once(record(nonce="x" * 32, execution_id="execution-2"))


def test_malformed_or_wrong_identity_intent_fails_closed(tmp_path):
    store = ApprovalIntentStore(tmp_path / "private")
    path = store.save_once(record())
    data = json.loads(path.read_text())
    data["execution_permitted"] = True
    path.write_text(json.dumps(data))
    path.chmod(0o600)
    with pytest.raises(ApprovalIntentError):
        store.load("15-1")
    with pytest.raises(ApprovalIntentError):
        store.load("15-2")


def test_signer_cannot_be_marked_ready_by_local_intent(tmp_path):
    with pytest.raises(ValueError):
        record(signer_status="signed", execution_permitted=True)
