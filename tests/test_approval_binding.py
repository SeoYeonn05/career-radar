from datetime import UTC, datetime, timedelta
import pytest
from career_radar.bridge.approval_binding import (
    ApprovalVerdict, BindingError, ExecutionScopeV2, issue_receipt, verify_receipt,
)

NOW = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)
D = "a" * 64
S = "b" * 64


def scope(**changes):
    values = dict(
        task_id="15-1", task_record_id=123, repository="SeoYeonn05/career-radar", workspace="/tmp/career-radar/task-15-1",
        branch="cr/task-15-1", base_branch="main", base_sha="c" * 40,
        design_digest=D, config_digest=S, allow=("tests/**", "src/**"), protected=(".env",),
        test_commands=(("python", "-m", "pytest", "-q"),), container_image_digest="sha256:" + D,
        network_policy="none", claude_network_policy="host_unrestricted", mount_policy=("workspace:/workspace:ro",),
        allowed_env_names=("PATH", "HOME"), allowed_actions=("implement", "run_tests", "commit", "push", "open_pr"),
        limits_digest="d" * 64, policy_digest="e" * 64,
    )
    values.update(changes)
    return ExecutionScopeV2(**values)


def test_digest_is_canonical_and_environment_values_are_not_included():
    a = scope()
    b = scope(allow=("src/**", "tests/**"), protected=(".env",),
              allowed_actions=("run_tests", "implement", "open_pr", "push", "commit"))
    assert a.digest() == b.digest()
    assert "secret" not in str(a.payload())
    assert a.payload()["allowed_env_names"] == ["HOME", "PATH"]


def test_receipt_is_bound_to_scope_and_task():
    current = scope()
    receipt = issue_receipt(current, "nonce-example", NOW, NOW + timedelta(hours=4))
    assert verify_receipt(receipt, current, NOW) is ApprovalVerdict.VALID
    assert verify_receipt(receipt, scope(task_id="other"), NOW) is ApprovalVerdict.MISMATCH
    assert verify_receipt(receipt, scope(task_record_id=124), NOW) is ApprovalVerdict.STALE
    assert verify_receipt(receipt, scope(base_sha="f" * 40), NOW) is ApprovalVerdict.STALE


def test_expiry_and_running_vs_resuming_semantics():
    current = scope()
    receipt = issue_receipt(current, "nonce-example", NOW, NOW + timedelta(hours=4))
    assert verify_receipt(receipt, current, NOW + timedelta(hours=4)) is ApprovalVerdict.EXPIRED
    started = NOW + timedelta(hours=3, minutes=59)
    assert verify_receipt(receipt, current, NOW + timedelta(hours=5), execution_started_at=started) is ApprovalVerdict.VALID
    assert verify_receipt(receipt, current, NOW + timedelta(hours=5), execution_started_at=started, resuming=True) is ApprovalVerdict.EXPIRED


@pytest.mark.parametrize("changes", [
    {"network_policy": "host"}, {"claude_network_policy": "none"}, {"container_image_digest": "latest"},
    {"allowed_env_names": ("PATH=secret",)}, {"allowed_actions": ("merge",)},
    {"test_commands": ("pytest -q",)}, {"workspace": "relative/path"},
    {"base_sha": "bad"}, {"design_digest": "bad"},
])
def test_unsafe_or_malformed_scope_is_rejected(changes):
    with pytest.raises(BindingError):
        scope(**changes)


def test_receipt_requires_aware_ordered_expiry():
    with pytest.raises(BindingError):
        issue_receipt(scope(), "n", datetime(2026, 12, 11), NOW + timedelta(hours=1))
    with pytest.raises(BindingError):
        issue_receipt(scope(), "n", NOW, NOW)
