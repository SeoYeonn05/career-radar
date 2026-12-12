"""Pure execution-budget policy and usage accounting for Career Radar Task Record v2.

All timestamps and usage observations are supplied by the caller. The caller must persist
reservations atomically before starting external work. Dollar values are estimates, not bills.
"""
from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from enum import StrEnum
from types import MappingProxyType

MAX_DESIGN_REVIEW_ROUNDS = 2
MAX_IMPLEMENTATION_REVIEW_ROUNDS = 2
MAX_REPAIR_ATTEMPTS = 3
DEFAULT_MAX_ELAPSED_SECONDS = 2_700
DEFAULT_MAX_CALL_BUDGET_USD = 1.0
DEFAULT_ESTIMATED_COST_STOP_USD = 5.0


class CallKind(StrEnum):
    DESIGN = "design"
    DESIGN_REVISION = "design_revision"
    IMPLEMENT = "implement"
    IMPLEMENTATION_REVIEW = "implementation_review"
    IMPLEMENTATION_REVISION = "implementation_revision"
    REPAIR = "repair"


class AttemptKind(StrEnum):
    DESIGN_REVIEW = "design_review"
    IMPLEMENTATION_REVIEW = "implementation_review"
    REPAIR = "repair"


class BudgetReason(StrEnum):
    CALLS_TOTAL = "calls_total"
    CALLS_FOR_KIND = "calls_for_kind"
    ELAPSED_TIME = "elapsed_time"
    COST_UNKNOWN = "cost_unknown"
    ESTIMATED_COST = "estimated_cost"
    DESIGN_REVIEW_ROUNDS = "design_review_rounds"
    IMPLEMENTATION_REVIEW_ROUNDS = "implementation_review_rounds"
    REPAIR_ATTEMPTS = "repair_attempts"


class BudgetExceeded(RuntimeError):
    def __init__(self, reasons: tuple[BudgetReason, ...]) -> None:
        self.reasons = reasons
        super().__init__(", ".join(reason.value for reason in reasons))


def _count(value: object, name: str, *, positive: bool = False) -> None:
    floor = 1 if positive else 0
    if isinstance(value, bool) or not isinstance(value, int) or value < floor:
        raise ValueError(f"{name} must be an integer >= {floor}")


def _aware(value: datetime, name: str) -> None:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{name} must be a timezone-aware datetime")


def _cost(value: object, name: str, *, positive: bool) -> None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number")
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError(f"{name} must be a finite number")
    if value < 0 or (positive and value == 0):
        raise ValueError(f"{name} must be {'> 0' if positive else '>= 0'}")


def _counts(value: Mapping[str, int], name: str) -> Mapping[str, int]:
    if not isinstance(value, Mapping):
        raise ValueError(f"{name} must be a mapping")
    copied: dict[str, int] = {}
    for key, count in value.items():
        if not isinstance(key, str) or not key:
            raise ValueError(f"{name} keys must be non-empty strings")
        _count(count, f"{name}[{key!r}]")
        copied[key] = count
    return MappingProxyType(copied)


@dataclass(frozen=True)
class LimitsV2:
    max_calls_total: int
    max_calls_per_kind: Mapping[str, int]
    max_design_review_rounds: int = MAX_DESIGN_REVIEW_ROUNDS
    max_implementation_review_rounds: int = MAX_IMPLEMENTATION_REVIEW_ROUNDS
    max_repair_attempts: int = MAX_REPAIR_ATTEMPTS
    max_elapsed_seconds: int = DEFAULT_MAX_ELAPSED_SECONDS
    max_call_budget_usd: float = DEFAULT_MAX_CALL_BUDGET_USD
    block_on_unknown_cost: bool = True
    estimated_cost_stop_usd: float = DEFAULT_ESTIMATED_COST_STOP_USD

    def __post_init__(self) -> None:
        _count(self.max_calls_total, "max_calls_total", positive=True)
        per_kind = _counts(self.max_calls_per_kind, "max_calls_per_kind")
        unknown = set(per_kind) - {kind.value for kind in CallKind}
        if unknown:
            raise ValueError(f"unknown call kinds: {sorted(unknown)!r}")
        object.__setattr__(self, "max_calls_per_kind", per_kind)
        for name, value, ceiling in (
            ("max_design_review_rounds", self.max_design_review_rounds, MAX_DESIGN_REVIEW_ROUNDS),
            ("max_implementation_review_rounds", self.max_implementation_review_rounds, MAX_IMPLEMENTATION_REVIEW_ROUNDS),
            ("max_repair_attempts", self.max_repair_attempts, MAX_REPAIR_ATTEMPTS),
            ("max_elapsed_seconds", self.max_elapsed_seconds, DEFAULT_MAX_ELAPSED_SECONDS),
        ):
            _count(value, name, positive=True)
            if value > ceiling:
                raise ValueError(f"{name} exceeds the accepted policy ceiling")
        _cost(self.max_call_budget_usd, "max_call_budget_usd", positive=True)
        if self.max_call_budget_usd > DEFAULT_MAX_CALL_BUDGET_USD:
            raise ValueError("max_call_budget_usd exceeds the accepted per-call ceiling")
        if self.block_on_unknown_cost is not True:
            raise ValueError("block_on_unknown_cost must remain true")
        _cost(self.estimated_cost_stop_usd, "estimated_cost_stop_usd", positive=True)
        if self.estimated_cost_stop_usd > DEFAULT_ESTIMATED_COST_STOP_USD:
            raise ValueError("estimated_cost_stop_usd exceeds the accepted stop threshold")

    def payload(self) -> dict:
        """Return the complete effective policy in a stable, JSON-safe shape."""
        return {
            "schema": 2,
            "max_calls_total": self.max_calls_total,
            "max_calls_per_kind": dict(sorted(self.max_calls_per_kind.items())),
            "max_design_review_rounds": self.max_design_review_rounds,
            "max_implementation_review_rounds": self.max_implementation_review_rounds,
            "max_repair_attempts": self.max_repair_attempts,
            "max_elapsed_seconds": self.max_elapsed_seconds,
            "max_call_budget_usd": float(self.max_call_budget_usd),
            "block_on_unknown_cost": self.block_on_unknown_cost,
            "estimated_cost_stop_usd": float(self.estimated_cost_stop_usd),
        }

    def digest(self) -> str:
        """SHA-256 of the canonical effective policy, including all defaulted values."""
        encoded = json.dumps(
            self.payload(), sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False
        ).encode("ascii")
        return hashlib.sha256(encoded).hexdigest()


@dataclass(frozen=True)
class UsageV2:
    started_at: datetime
    deadline_at: datetime
    last_observed_at: datetime | None = None
    calls_total: int = 0
    calls_by_kind: Mapping[str, int] = field(default_factory=dict)
    design_review_rounds_used: int = 0
    implementation_review_rounds_used: int = 0
    repair_attempts_used: int = 0
    estimated_cost_usd: float = 0.0
    unknown_cost_calls: int = 0

    def __post_init__(self) -> None:
        _aware(self.started_at, "started_at")
        _aware(self.deadline_at, "deadline_at")
        if self.deadline_at <= self.started_at:
            raise ValueError("deadline_at must be later than started_at")
        observed = self.started_at if self.last_observed_at is None else self.last_observed_at
        _aware(observed, "last_observed_at")
        if observed < self.started_at:
            raise ValueError("last_observed_at must not be earlier than started_at")
        object.__setattr__(self, "last_observed_at", observed)
        _count(self.calls_total, "calls_total")
        calls = _counts(self.calls_by_kind, "calls_by_kind")
        unknown = set(calls) - {kind.value for kind in CallKind}
        if unknown:
            raise ValueError(f"unknown kinds in calls_by_kind: {sorted(unknown)!r}")
        if sum(calls.values()) != self.calls_total:
            raise ValueError("calls_total must equal the sum of calls_by_kind")
        object.__setattr__(self, "calls_by_kind", calls)
        for name in ("design_review_rounds_used", "implementation_review_rounds_used", "repair_attempts_used", "unknown_cost_calls"):
            _count(getattr(self, name), name)
        _cost(self.estimated_cost_usd, "estimated_cost_usd", positive=False)

    @classmethod
    def start(cls, limits: LimitsV2, now: datetime) -> "UsageV2":
        _aware(now, "now")
        return cls(now, now + timedelta(seconds=limits.max_elapsed_seconds), last_observed_at=now)


@dataclass(frozen=True)
class BudgetCheck:
    allowed: bool
    reasons: tuple[BudgetReason, ...]
    elapsed_seconds: int
    calls_remaining: int


def _validate_usage(limits: LimitsV2, usage: UsageV2) -> None:
    if usage.deadline_at != usage.started_at + timedelta(seconds=limits.max_elapsed_seconds):
        raise ValueError("deadline_at does not match started_at and max_elapsed_seconds")
    counters = (
        (usage.design_review_rounds_used, limits.max_design_review_rounds, "design_review_rounds_used"),
        (usage.implementation_review_rounds_used, limits.max_implementation_review_rounds, "implementation_review_rounds_used"),
        (usage.repair_attempts_used, limits.max_repair_attempts, "repair_attempts_used"),
    )
    for used, maximum, name in counters:
        if used > maximum:
            raise ValueError(f"{name} exceeds its task limit")
    for kind, used in usage.calls_by_kind.items():
        if used > limits.max_calls_per_kind.get(kind, 0):
            raise ValueError(f"calls_by_kind[{kind!r}] exceeds its task limit")


def check_budget(limits: LimitsV2, usage: UsageV2, call_kind: CallKind | str, now: datetime) -> BudgetCheck:
    _aware(now, "now")
    try:
        kind = CallKind(call_kind)
    except (TypeError, ValueError):
        kind = None
    _validate_usage(limits, usage)
    if now < usage.last_observed_at:
        raise ValueError("now must not be earlier than last_observed_at")
    reasons: list[BudgetReason] = []
    if usage.calls_total >= limits.max_calls_total:
        reasons.append(BudgetReason.CALLS_TOTAL)
    if kind is None or usage.calls_by_kind.get(kind.value, 0) >= limits.max_calls_per_kind.get(kind.value, 0):
        reasons.append(BudgetReason.CALLS_FOR_KIND)
    if now >= usage.deadline_at:
        reasons.append(BudgetReason.ELAPSED_TIME)
    if limits.block_on_unknown_cost and usage.unknown_cost_calls:
        reasons.append(BudgetReason.COST_UNKNOWN)
    if usage.estimated_cost_usd >= limits.estimated_cost_stop_usd:
        reasons.append(BudgetReason.ESTIMATED_COST)
    elapsed = int((now - usage.started_at).total_seconds())
    return BudgetCheck(not reasons, tuple(reasons), elapsed, max(0, limits.max_calls_total - usage.calls_total))


def reserve_call(limits: LimitsV2, usage: UsageV2, call_kind: CallKind | str, now: datetime) -> UsageV2:
    check = check_budget(limits, usage, call_kind, now)
    if not check.allowed:
        raise BudgetExceeded(check.reasons)
    kind = CallKind(call_kind)
    calls = dict(usage.calls_by_kind)
    calls[kind.value] = calls.get(kind.value, 0) + 1
    return replace(usage, calls_total=usage.calls_total + 1, calls_by_kind=calls, last_observed_at=now)


def record_call_result(usage: UsageV2, estimated_cost_usd: float | None, now: datetime) -> UsageV2:
    _aware(now, "now")
    if now < usage.last_observed_at:
        raise ValueError("now must not be earlier than last_observed_at")
    if estimated_cost_usd is None:
        return replace(usage, unknown_cost_calls=usage.unknown_cost_calls + 1, last_observed_at=now)
    _cost(estimated_cost_usd, "estimated_cost_usd", positive=False)
    return replace(usage, estimated_cost_usd=usage.estimated_cost_usd + estimated_cost_usd, last_observed_at=now)


def reserve_attempt(limits: LimitsV2, usage: UsageV2, attempt_kind: AttemptKind | str, now: datetime) -> UsageV2:
    _aware(now, "now")
    _validate_usage(limits, usage)
    if now < usage.last_observed_at:
        raise ValueError("now must not be earlier than last_observed_at")
    if now >= usage.deadline_at:
        raise BudgetExceeded((BudgetReason.ELAPSED_TIME,))
    try:
        kind = AttemptKind(attempt_kind)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"unknown attempt kind: {attempt_kind!r}") from exc
    spec = {
        AttemptKind.DESIGN_REVIEW: ("design_review_rounds_used", limits.max_design_review_rounds, BudgetReason.DESIGN_REVIEW_ROUNDS),
        AttemptKind.IMPLEMENTATION_REVIEW: ("implementation_review_rounds_used", limits.max_implementation_review_rounds, BudgetReason.IMPLEMENTATION_REVIEW_ROUNDS),
        AttemptKind.REPAIR: ("repair_attempts_used", limits.max_repair_attempts, BudgetReason.REPAIR_ATTEMPTS),
    }[kind]
    field_name, maximum, reason = spec
    used = getattr(usage, field_name)
    if used >= maximum:
        raise BudgetExceeded((reason,))
    return replace(usage, **{field_name: used + 1}, last_observed_at=now)
