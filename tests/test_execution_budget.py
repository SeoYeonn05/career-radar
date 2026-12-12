from dataclasses import FrozenInstanceError
from datetime import UTC, datetime, timedelta
from types import MappingProxyType

import pytest

from career_radar.bridge.execution_budget import (
    AttemptKind, BudgetExceeded, BudgetReason, CallKind, LimitsV2, UsageV2,
    check_budget, record_call_result, reserve_attempt, reserve_call,
)

T0 = datetime(2026, 12, 11, 0, 0, tzinfo=UTC)


def limits(**overrides):
    values = {"max_calls_total": 9, "max_calls_per_kind": {k.value: 9 for k in CallKind}}
    values.update(overrides)
    return LimitsV2(**values)


def usage(policy=None, **overrides):
    policy = policy or limits()
    values = {"started_at": T0, "deadline_at": T0 + timedelta(seconds=policy.max_elapsed_seconds)}
    values.update(overrides)
    return UsageV2(**values)


def test_limits_digest_is_canonical_and_covers_all_effective_fields():
    first = limits(max_call_budget_usd=1)
    same = limits(max_call_budget_usd=1.0)
    changed = limits(max_call_budget_usd=0.9)
    assert first.digest() == same.digest()
    assert len(first.digest()) == 64
    assert first.digest() != changed.digest()
    assert first.payload()["schema"] == 2


def test_policy_defaults_and_immutable_mapping():
    source = {"design": 2}
    policy = limits(max_calls_per_kind=source)
    source["design"] = 99
    assert policy.max_design_review_rounds == 2
    assert policy.max_implementation_review_rounds == 2
    assert policy.max_repair_attempts == 3
    assert policy.max_elapsed_seconds == 2700
    assert policy.max_call_budget_usd == 1.0
    assert policy.estimated_cost_stop_usd == 5.0
    assert isinstance(policy.max_calls_per_kind, MappingProxyType)
    with pytest.raises(TypeError):
        policy.max_calls_per_kind["design"] = 3


def test_call_limits_and_immutable_reservation():
    policy = limits(max_calls_total=1, max_calls_per_kind={"design": 1})
    current = reserve_call(policy, usage(policy), CallKind.DESIGN, T0)
    assert current.calls_total == 1
    with pytest.raises(FrozenInstanceError):
        current.calls_total = 0
    with pytest.raises(BudgetExceeded) as exc:
        reserve_call(policy, current, CallKind.DESIGN, T0)
    assert set(exc.value.reasons) == {BudgetReason.CALLS_TOTAL, BudgetReason.CALLS_FOR_KIND}


def test_unlisted_call_kind_is_blocked():
    policy = limits(max_calls_per_kind={"design": 1})
    result = check_budget(policy, usage(policy), CallKind.IMPLEMENT, T0)
    assert not result.allowed
    assert result.reasons == (BudgetReason.CALLS_FOR_KIND,)


def test_usage_and_task_limits_are_validated():
    with pytest.raises(ValueError, match="sum of calls_by_kind"):
        usage(calls_total=2, calls_by_kind={"design": 1})
    policy = limits(max_calls_per_kind={"design": 1})
    invalid = usage(calls_total=2, calls_by_kind={"design": 2})
    with pytest.raises(ValueError, match="exceeds its task limit"):
        check_budget(policy, invalid, CallKind.DESIGN, T0)


def test_deadline_is_fixed_and_not_reset_on_resume():
    policy = limits()
    current = UsageV2.start(policy, T0)
    assert current.deadline_at == T0 + timedelta(minutes=45)
    assert check_budget(policy, current, CallKind.DESIGN, T0 + timedelta(minutes=44, seconds=59)).allowed
    assert check_budget(policy, current, CallKind.DESIGN, T0 + timedelta(minutes=45)).reasons == (BudgetReason.ELAPSED_TIME,)
    assert not check_budget(policy, current, CallKind.DESIGN, T0 + timedelta(minutes=50)).allowed


def test_bad_deadline_and_non_monotonic_clock_are_rejected():
    policy = limits()
    with pytest.raises(ValueError, match="deadline_at"):
        check_budget(policy, usage(policy, deadline_at=T0 + timedelta(hours=1)), CallKind.DESIGN, T0)
    with pytest.raises(ValueError, match="timezone-aware"):
        check_budget(policy, usage(policy), CallKind.DESIGN, datetime(2026, 12, 11))
    reserved = reserve_call(policy, usage(policy), CallKind.DESIGN, T0 + timedelta(minutes=10))
    with pytest.raises(ValueError, match="last_observed_at"):
        check_budget(policy, reserved, CallKind.DESIGN, T0 + timedelta(minutes=9))


def test_unknown_cost_blocks_and_estimate_is_a_stop_signal():
    policy = limits()
    unknown = record_call_result(usage(policy), None, T0)
    assert check_budget(policy, unknown, CallKind.DESIGN, T0).reasons == (BudgetReason.COST_UNKNOWN,)
    estimated = record_call_result(usage(policy), 4.99, T0)
    assert check_budget(policy, estimated, CallKind.DESIGN, T0).allowed
    estimated = record_call_result(estimated, 0.01, T0)
    assert check_budget(policy, estimated, CallKind.DESIGN, T0).reasons == (BudgetReason.ESTIMATED_COST,)


def test_review_rounds_are_independent():
    policy = limits()
    current = usage(policy)
    current = reserve_attempt(policy, current, AttemptKind.DESIGN_REVIEW, T0)
    current = reserve_attempt(policy, current, AttemptKind.DESIGN_REVIEW, T0)
    assert current.design_review_rounds_used == 2
    assert current.implementation_review_rounds_used == 0
    with pytest.raises(BudgetExceeded) as exc:
        reserve_attempt(policy, current, AttemptKind.DESIGN_REVIEW, T0)
    assert exc.value.reasons == (BudgetReason.DESIGN_REVIEW_ROUNDS,)
    current = reserve_attempt(policy, current, AttemptKind.IMPLEMENTATION_REVIEW, T0)
    assert current.implementation_review_rounds_used == 1


def test_repairs_are_limited_and_unknown_attempt_is_rejected():
    policy = limits()
    current = usage(policy)
    for _ in range(3):
        current = reserve_attempt(policy, current, AttemptKind.REPAIR, T0)
    with pytest.raises(BudgetExceeded) as exc:
        reserve_attempt(policy, current, AttemptKind.REPAIR, T0)
    assert exc.value.reasons == (BudgetReason.REPAIR_ATTEMPTS,)
    with pytest.raises(ValueError, match="unknown attempt"):
        reserve_attempt(policy, usage(policy), "mystery", T0)


@pytest.mark.parametrize("kwargs", [
    {"max_calls_total": 0}, {"max_calls_total": True},
    {"max_design_review_rounds": 3}, {"max_implementation_review_rounds": 3},
    {"max_repair_attempts": 4}, {"max_elapsed_seconds": 2701},
    {"max_call_budget_usd": 1.01}, {"estimated_cost_stop_usd": 5.01},
    {"block_on_unknown_cost": False}, {"max_calls_per_kind": {"shell": 1}},
])
def test_unsafe_policy_values_are_rejected(kwargs):
    with pytest.raises(ValueError):
        limits(**kwargs)


@pytest.mark.parametrize("cost", [-1, True, float("nan"), float("inf"), "1.0"])
def test_invalid_cost_results_are_rejected(cost):
    with pytest.raises(ValueError):
        record_call_result(usage(), cost, T0)
