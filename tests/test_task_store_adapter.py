from datetime import UTC, datetime, timedelta

import pytest

from career_radar.bridge.approval_binding import ExecutionScopeV2
from career_radar.bridge.task_record import approve, new_approval, transition
from career_radar.bridge.task_store import TaskStore
from career_radar.bridge.task_store_adapter import (
    TaskBindingError,
    inspect_task_execution_binding,
)
from career_radar.bridge.tasks import Limits, TaskStatus


NOW = datetime(2026, 12, 12, 4, 0, tzinfo=UTC)
REPO = "SeoYeonn05/career-radar"
TASK_ID = 1500000000001
ISSUE_ID = 15
DESIGN = "a" * 64
CONFIG = "b" * 64
DIGEST = "c" * 64


def legacy_limits():
    return Limits(
        max_calls_total=9,
        max_calls_per_kind={
            "design": 3,
            "design_revision": 2,
            "implement": 1,
            "implementation_review": 2,
            "implementation_revision": 2,
            "repair": 3,
        },
        max_elapsed_seconds=2700,
        max_review_rounds=2,
        block_on_unknown_cost=True,
        estimated_cost_stop_usd=5.0,
    )


def scope(**changes):
    values = {
        "task_id": "15-1",
        "task_record_id": TASK_ID,
        "repository": REPO,
        "workspace": "/tmp/career-radar-task",
        "branch": "cr/task-15-1",
        "base_branch": "main",
        "base_sha": "d" * 40,
        "design_digest": DESIGN,
        "config_digest": CONFIG,
        "allow": ("src/**", "tests/**"),
        "protected": (".env",),
        "test_commands": (("python", "-m", "pytest", "-q"),),
        "container_image_digest": "sha256:" + DIGEST,
        "network_policy": "none",
        "claude_network_policy": "host_unrestricted",
        "mount_policy": ("workspace:ro",),
        "allowed_env_names": ("HOME", "PATH"),
        "allowed_actions": ("implement", "run_tests", "commit", "push", "open_pr"),
        "limits_digest": DIGEST,
        "policy_digest": "e" * 64,
    }
    values.update(changes)
    return ExecutionScopeV2(**values)


def approved_store(tmp_path):
    store = TaskStore(tmp_path / "task-store")
    limits = legacy_limits()
    store.create_task(REPO, TASK_ID, ISSUE_ID, limits, now=NOW)

    def approve_task(record):
        moment = NOW + timedelta(seconds=1)
        record = transition(record, TaskStatus.DESIGN_PENDING, now=moment, actor="local")
        moment += timedelta(seconds=1)
        record = transition(record, TaskStatus.DESIGN_SUBMITTED, now=moment, actor="local")
        moment += timedelta(seconds=1)
        record = transition(record, TaskStatus.AWAITING_USER, now=moment, actor="local")
        approval = new_approval(
            now=moment,
            design_digest="sha256:" + DESIGN,
            config_digest="sha256:" + CONFIG,
            limits=limits,
            allow=("src/**", "tests/**"),
            protected=(".env",),
            ttl_seconds=14400,
        )
        return approve(record, approval, now=moment)

    store.update_task(REPO, TASK_ID, approve_task)
    return store


def test_approved_task_record_is_verified_and_bound_but_never_executable(tmp_path):
    store = approved_store(tmp_path)
    first = inspect_task_execution_binding(store, record_id=TASK_ID, scope=scope(), now=NOW + timedelta(minutes=1))
    second = inspect_task_execution_binding(store, record_id=TASK_ID, scope=scope(), now=NOW + timedelta(minutes=1))

    assert first.task_status == "approved"
    assert first.approval_epoch == "open"
    assert first.approval_digest is not None
    assert first.implementation_denial is None
    assert first.execution_key.startswith("cr-exec-v2-")
    assert first.execution_key == second.execution_key
    assert first.schema_version == 1
    assert first.execution_permitted is False
    assert "task_record_v1_read_only" in first.blockers
    assert first.additional_actions == ("commit", "open_pr", "push", "run_tests")


def test_design_or_config_change_is_denied_and_changes_execution_key(tmp_path):
    store = approved_store(tmp_path)
    now = NOW + timedelta(minutes=1)
    approved = inspect_task_execution_binding(store, record_id=TASK_ID, scope=scope(), now=now)
    changed = inspect_task_execution_binding(
        store,
        record_id=TASK_ID,
        scope=scope(design_digest="f" * 64),
        now=now,
    )

    assert approved.implementation_denial is None
    assert changed.implementation_denial == "digest_mismatch"
    assert changed.execution_key != approved.execution_key
    assert changed.execution_permitted is False


def test_unapproved_legacy_task_fails_closed(tmp_path):
    store = TaskStore(tmp_path / "task-store")
    store.create_task(REPO, TASK_ID, ISSUE_ID, legacy_limits(), now=NOW)

    result = inspect_task_execution_binding(
        store,
        record_id=TASK_ID,
        scope=scope(),
        now=NOW + timedelta(seconds=1),
    )

    assert result.task_status == "requested"
    assert result.approval_epoch == "none"
    assert result.implementation_denial == "state_not_executable"
    assert result.execution_permitted is False


def test_different_task_record_id_cannot_be_substituted(tmp_path):
    store = approved_store(tmp_path)
    with pytest.raises(TaskBindingError, match="differs from"):
        inspect_task_execution_binding(
            store, record_id=TASK_ID + 1, scope=scope(), now=NOW + timedelta(minutes=1)
        )


def test_missing_task_and_invalid_record_id_are_rejected(tmp_path):
    store = TaskStore(tmp_path / "task-store")
    with pytest.raises(TaskBindingError, match="record_id"):
        inspect_task_execution_binding(store, record_id=True, scope=scope(), now=NOW)
    with pytest.raises(TaskBindingError, match="Task Store"):
        inspect_task_execution_binding(store, record_id=TASK_ID, scope=scope(), now=NOW)
