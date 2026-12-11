"""Pure workflow model for the collaboration bridge. No I/O, no clock reads, no git, no network.

Contents
- TaskStatus / TRANSITIONS / check_transition: the allowed life cycle of one task. Leaving
  needs_attention depends on the ORIGIN (where the task was when it entered): see
  _ATTENTION_EXITS_BY_ORIGIN; TRANSITIONS[needs_attention] is only the union (upper bound).
- AttentionReason: why a task is in ``needs_attention`` (one state, many reasons).
- parse_task_meta / render_task_meta: the versioned, strict metadata line of a task comment.
- Limits / Usage / check_limits / next_review_round / is_expired: hard limits as pure functions.

Two protocols are deliberately kept apart, with DIFFERENT first lines, so they cannot be confused:

* The existing review protocol (logic.py) is unchanged: first line ``[CR-CHATGPT-REVIEW]`` or
  ``[CR-CLAUDE-REVIEW]``, last line ``<!-- cr-bridge:reply-to=<id> -->``. The existing watcher
  looks only at the first line, so it never sees a task comment as a review comment.
* The task protocol has its own first-line markers ``[CR-CHATGPT-TASK v1]`` and
  ``[CR-CLAUDE-TASK v1]``. A task comment MUST carry this metadata line as line 2:

      <!-- cr-bridge:task v=1 task=<id|new> kind=<kind> round=<0-2> -->

  ``task=new`` is used only by the first request, because its id is the GitHub comment id it
  receives after posting. Every later comment names that id. ``kind`` describes the COMMENT
  (what the author submitted); ``TaskStatus`` describes the TASK. They are different vocabularies.
  A review-marker comment never carries task metadata: such a line is plain text there.

The metadata is data, not authentication: this module never checks who wrote a comment. Callers
must still use ``logic.is_trusted``, and the local approval step (not a comment) authorizes work.

Cost: every dollar value handled here is a client-side ESTIMATE. The hard limits are call counts and
elapsed time. A dollar threshold is available only as a stop signal on the estimate and does not
bound the real bill.
"""

import math
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from types import MappingProxyType

from career_radar.bridge.logic import normalize_body

# --- task status and transitions ------------------------------------------------------


class TaskStatus(StrEnum):
    REQUESTED = "requested"
    DESIGN_PENDING = "design_pending"
    DESIGN_SUBMITTED = "design_submitted"
    REVIEW_PENDING = "review_pending"
    REVISION_SUBMITTED = "revision_submitted"
    AWAITING_USER = "awaiting_user"
    APPROVED = "approved"
    IMPLEMENTING = "implementing"
    MANUAL_TEST_REQUIRED = "manual_test_required"
    READY_FOR_PR = "ready_for_pr"
    PR_OPEN = "pr_open"
    FINAL_REVIEW = "final_review"
    DONE = "done"
    NEEDS_ATTENTION = "needs_attention"
    REJECTED = "rejected"
    CANCELLED = "cancelled"
    EXPIRED = "expired"
    SUPERSEDED = "superseded"


class AttentionReason(StrEnum):
    """Why a task is in needs_attention. Required when entering it, forbidden otherwise."""

    BAD_METADATA = "bad_metadata"
    BUDGET_EXHAUSTED = "budget_exhausted"
    COST_UNKNOWN = "cost_unknown"
    SCOPE_VIOLATION = "scope_violation"
    CONTROL_PLANE_CHANGE = "control_plane_change"
    DIGEST_MISMATCH = "digest_mismatch"
    APPROVAL_STALE = "approval_stale"
    GIT_STATE_UNEXPECTED = "git_state_unexpected"
    CLAUDE_FAILED = "claude_failed"
    POST_UNCLEAR = "post_unclear"
    CRASH_DURING_IMPLEMENT = "crash_during_implement"
    PUSH_UNCLEAR = "push_unclear"
    PR_UNCLEAR = "pr_unclear"


S = TaskStatus

TERMINAL: frozenset[TaskStatus] = frozenset(
    {S.DONE, S.REJECTED, S.CANCELLED, S.EXPIRED, S.SUPERSEDED}
)

# Before any approval exists: a newer request may supersede the task, an idle task may expire.
_PRE_APPROVAL: frozenset[TaskStatus] = frozenset(
    {
        S.REQUESTED, S.DESIGN_PENDING, S.DESIGN_SUBMITTED, S.REVIEW_PENDING,
        S.REVISION_SUBMITTED, S.AWAITING_USER,
    }
)
# States that wait on a person or hold an approval/test record that can go stale. Not
# `implementing` (a crash there is needs_attention, never an expiry) and not pr_open/final_review.
_EXPIRABLE: frozenset[TaskStatus] = _PRE_APPROVAL | {S.APPROVED, S.MANUAL_TEST_REQUIRED, S.READY_FOR_PR}

_MAIN_PATH: dict[TaskStatus, frozenset[TaskStatus]] = {
    S.REQUESTED: frozenset({S.DESIGN_PENDING}),
    S.DESIGN_PENDING: frozenset({S.DESIGN_SUBMITTED}),
    # The review round is advisory: a task may go to the user without a ChatGPT review.
    S.DESIGN_SUBMITTED: frozenset({S.REVIEW_PENDING, S.AWAITING_USER}),
    S.REVIEW_PENDING: frozenset({S.REVISION_SUBMITTED, S.AWAITING_USER}),
    S.REVISION_SUBMITTED: frozenset({S.REVIEW_PENDING, S.AWAITING_USER}),
    S.AWAITING_USER: frozenset({S.APPROVED, S.REJECTED}),
    S.APPROVED: frozenset({S.IMPLEMENTING}),
    S.IMPLEMENTING: frozenset({S.MANUAL_TEST_REQUIRED}),
    S.MANUAL_TEST_REQUIRED: frozenset({S.READY_FOR_PR}),
    S.READY_FOR_PR: frozenset({S.PR_OPEN}),
    S.PR_OPEN: frozenset({S.FINAL_REVIEW}),
    S.FINAL_REVIEW: frozenset({S.DONE}),
}

# Where a task may go after needs_attention depends on its ORIGIN: the state it was in when it
# entered needs_attention (the ``from`` of the last status change; task_record.attention_origin
# computes it from the events, it is never stored). `approved`, `implementing`, `pr_open` and
# `final_review` can only go back to awaiting_user (a new approval) or be cancelled; an unclear
# implementation or publication is never re-run automatically. Nothing returns to `approved`.
_NO_DESIGN_YET: frozenset[TaskStatus] = frozenset({S.DESIGN_PENDING, S.CANCELLED, S.SUPERSEDED, S.EXPIRED})
# A design exists once it was submitted, so these origins may also go back to the user (never to approved).
_DESIGN_EXISTS: frozenset[TaskStatus] = _NO_DESIGN_YET | {S.AWAITING_USER}
_ATTENTION_EXITS_BY_ORIGIN: Mapping[TaskStatus, frozenset[TaskStatus]] = MappingProxyType(
    {
        S.REQUESTED: _NO_DESIGN_YET,
        S.DESIGN_PENDING: _NO_DESIGN_YET,
        S.DESIGN_SUBMITTED: _DESIGN_EXISTS,
        S.REVIEW_PENDING: _DESIGN_EXISTS,
        S.REVISION_SUBMITTED: _DESIGN_EXISTS,
        S.AWAITING_USER: frozenset(
            {S.DESIGN_PENDING, S.AWAITING_USER, S.CANCELLED, S.SUPERSEDED, S.EXPIRED}
        ),
        S.APPROVED: frozenset({S.AWAITING_USER, S.CANCELLED, S.EXPIRED}),
        S.IMPLEMENTING: frozenset({S.AWAITING_USER, S.CANCELLED}),
        S.MANUAL_TEST_REQUIRED: frozenset(
            {S.MANUAL_TEST_REQUIRED, S.AWAITING_USER, S.CANCELLED, S.EXPIRED}
        ),
        S.READY_FOR_PR: frozenset({S.READY_FOR_PR, S.AWAITING_USER, S.CANCELLED, S.EXPIRED}),
        S.PR_OPEN: frozenset({S.AWAITING_USER, S.CANCELLED}),
        S.FINAL_REVIEW: frozenset({S.AWAITING_USER, S.CANCELLED}),
    }
)
# TRANSITIONS[needs_attention] is only the upper bound: the union of every origin's exits.
_ATTENTION_EXITS_UPPER_BOUND: frozenset[TaskStatus] = frozenset().union(*_ATTENTION_EXITS_BY_ORIGIN.values())


def _build_transitions() -> Mapping[TaskStatus, frozenset[TaskStatus]]:
    table: dict[TaskStatus, frozenset[TaskStatus]] = {}
    for status in TaskStatus:
        if status in TERMINAL:
            table[status] = frozenset()
        elif status is S.NEEDS_ATTENTION:
            table[status] = _ATTENTION_EXITS_UPPER_BOUND
        else:
            extra = {S.NEEDS_ATTENTION, S.CANCELLED}
            if status in _PRE_APPROVAL:
                extra.add(S.SUPERSEDED)
            if status in _EXPIRABLE:
                extra.add(S.EXPIRED)
            table[status] = _MAIN_PATH.get(status, frozenset()) | extra
    return MappingProxyType(table)


TRANSITIONS: Mapping[TaskStatus, frozenset[TaskStatus]] = _build_transitions()


class InvalidTransition(ValueError):
    """The requested state change is not allowed (or names an unknown status or reason)."""


def is_terminal(status: TaskStatus | str) -> bool:
    """True for done/rejected/cancelled/expired/superseded. Raises ValueError for unknown names."""
    return TaskStatus(status) in TERMINAL


def check_transition(
    src: TaskStatus | str,
    dst: TaskStatus | str,
    reason: AttentionReason | str | None = None,
    attention_origin: TaskStatus | str | None = None,
) -> None:
    """Raise InvalidTransition unless src -> dst is allowed.

    Strings are accepted so values read from JSON can be checked directly. A reason is required
    when dst is needs_attention and forbidden for every other destination.

    When ``src`` is needs_attention, ``attention_origin`` (the state the task was in when it entered
    needs_attention) is REQUIRED: a missing or unknown origin is refused, never replaced by a
    default policy, and ``dst`` must be one of that origin's exits. For any other ``src`` an origin
    is refused too, so the argument cannot be mistaken for something that matters there.
    """
    try:
        source, target = TaskStatus(src), TaskStatus(dst)
        why = None if reason is None else AttentionReason(reason)
        origin = None if attention_origin is None else TaskStatus(attention_origin)
    except ValueError as exc:
        raise InvalidTransition(f"unknown status, reason or origin: {exc}") from exc
    if target is S.NEEDS_ATTENTION and why is None:
        raise InvalidTransition("needs_attention requires a reason")
    if target is not S.NEEDS_ATTENTION and why is not None:
        raise InvalidTransition("a reason is only valid when entering needs_attention")
    if target not in TRANSITIONS[source]:
        raise InvalidTransition(f"{source.value} -> {target.value} is not allowed")
    if source is S.NEEDS_ATTENTION:
        if origin is None:
            raise InvalidTransition("leaving needs_attention requires the attention origin")
        exits = _ATTENTION_EXITS_BY_ORIGIN.get(origin)
        if exits is None:
            raise InvalidTransition(f"{origin.value} is not a state a task can enter needs_attention from")
        if target not in exits:
            raise InvalidTransition(
                f"needs_attention (entered from {origin.value}) -> {target.value} is not allowed"
            )
    elif origin is not None:
        raise InvalidTransition("an attention origin is only valid when leaving needs_attention")


def can_transition(
    src: TaskStatus | str,
    dst: TaskStatus | str,
    reason: AttentionReason | str | None = None,
    attention_origin: TaskStatus | str | None = None,
) -> bool:
    try:
        check_transition(src, dst, reason, attention_origin)
    except InvalidTransition:
        return False
    return True


# --- task comment metadata ------------------------------------------------------------

META_VERSION = 1
MAX_REVIEW_ROUNDS = 2  # upper bound the metadata may express; a project limit may be lower
TASK_CHATGPT_MARKER = "[CR-CHATGPT-TASK v1]"
TASK_CLAUDE_MARKER = "[CR-CLAUDE-TASK v1]"
# A first line that starts like a task marker but is not exactly one of the two is an error, so a
# typo or a future version is never silently handled as something else.
_TASK_MARKER_PREFIXES = ("[CR-CHATGPT-TASK", "[CR-CLAUDE-TASK")
_META_PREFIX = "<!-- cr-bridge:task"
_META_RE = re.compile(
    r"<!-- cr-bridge:task v=([1-9][0-9]{0,2}) task=(new|[1-9][0-9]{0,14}) "
    r"kind=([a-z_]{1,32}) round=([0-9]) -->",
    re.ASCII,
)


class CommentKind(StrEnum):
    # Written by ChatGPT (first line [CR-CHATGPT-TASK v1]).
    REQUEST = "request"
    DESIGN_REVIEW = "design_review"
    FINAL_REVIEW = "final_review"
    # Written by Claude (first line [CR-CLAUDE-TASK v1]).
    DESIGN = "design"
    REVISION = "revision"
    DECISION = "decision"
    PR_OPEN = "pr_open"


_KINDS_BY_MARKER: dict[str, frozenset[CommentKind]] = {
    TASK_CHATGPT_MARKER: frozenset(
        {CommentKind.REQUEST, CommentKind.DESIGN_REVIEW, CommentKind.FINAL_REVIEW}
    ),
    TASK_CLAUDE_MARKER: frozenset(
        {CommentKind.DESIGN, CommentKind.REVISION, CommentKind.DECISION, CommentKind.PR_OPEN}
    ),
}
_ROUND_KINDS: frozenset[CommentKind] = frozenset({CommentKind.DESIGN_REVIEW, CommentKind.REVISION})


def task_marker_for(kind: CommentKind | str) -> str:
    """The first-line marker a comment of this kind must use. Raises ValueError for an unknown kind."""
    wanted = CommentKind(kind)
    for marker, kinds in _KINDS_BY_MARKER.items():
        if wanted in kinds:
            return marker
    raise ValueError(f"no marker for {wanted}")  # unreachable while every kind is listed above


class TaskMetaError(ValueError):
    """Line 2 claims to be task metadata but is not valid. ``reason`` is a stable code."""

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason


@dataclass(frozen=True)
class TaskMeta:
    kind: CommentKind
    task_id: int | None  # None only for the first request ("task=new")
    round: int
    version: int = META_VERSION


def _validate_fields(version: int, kind: CommentKind, task_id: int | None, round_: int) -> None:
    # bool is an int subclass: True == 1 would pass the comparisons below but render as "v=True".
    if isinstance(version, bool) or not isinstance(version, int) or version != META_VERSION:
        raise TaskMetaError("unsupported_version", repr(version))
    if kind is CommentKind.REQUEST:
        if task_id is not None:
            raise TaskMetaError("bad_task_id", "a request uses task=new")
    elif task_id is None or isinstance(task_id, bool) or not isinstance(task_id, int) or task_id < 1:
        raise TaskMetaError("bad_task_id", f"{kind.value} needs a positive task id")
    if isinstance(round_, bool) or not isinstance(round_, int):
        raise TaskMetaError("bad_round", f"round must be an integer, not {round_!r}")
    if kind in _ROUND_KINDS:
        if not 1 <= round_ <= MAX_REVIEW_ROUNDS:
            raise TaskMetaError("bad_round", f"{kind.value} needs round 1..{MAX_REVIEW_ROUNDS}")
    elif round_ != 0:
        raise TaskMetaError("bad_round", f"{kind.value} needs round 0")


def parse_task_meta(body: str) -> TaskMeta | None:
    """Parse the metadata line of a task comment.

    Returns None only when the comment is not a task comment: its first line is not a task marker
    (for example an ordinary ``[CR-CHATGPT-REVIEW]`` / ``[CR-CLAUDE-REVIEW]`` comment, which is
    handled by the existing protocol even if a later line looks like task metadata).

    A comment whose first line IS a task marker must have a valid metadata line as line 2. Raises
    TaskMetaError otherwise, never returns None: ``bad_marker`` (starts like a task marker but is not
    exactly ``[CR-CHATGPT-TASK v1]`` / ``[CR-CLAUDE-TASK v1]``), ``missing_metadata`` (no line 2, or
    line 2 is not the metadata line, including metadata that moved to another line), ``malformed``
    (wrong field order or spacing), ``unsupported_version``, ``unknown_kind``,
    ``kind_not_allowed_for_marker``, ``bad_task_id``, ``bad_round``.

    Input is normalized like logic.normalize_body (BOM, CRLF). The author's trust level is NOT
    checked here.
    """
    lines = normalize_body(body).split("\n")
    marker = lines[0]
    if marker not in _KINDS_BY_MARKER:
        if marker.startswith(_TASK_MARKER_PREFIXES):
            raise TaskMetaError("bad_marker", marker[:40])
        return None
    line = lines[1] if len(lines) > 1 else ""
    if not line.startswith(_META_PREFIX):
        raise TaskMetaError("missing_metadata", "line 2 of a task comment must be the metadata line")
    match = _META_RE.fullmatch(line)
    if match is None:
        raise TaskMetaError("malformed", "line 2 is not a valid task metadata line")
    version, task, kind_text, round_text = match.groups()
    try:
        kind = CommentKind(kind_text)
    except ValueError:
        raise TaskMetaError("unknown_kind", kind_text) from None
    if kind not in _KINDS_BY_MARKER[marker]:
        raise TaskMetaError("kind_not_allowed_for_marker", f"{kind.value} with {marker}")
    task_id = None if task == "new" else int(task)
    _validate_fields(int(version), kind, task_id, int(round_text))
    return TaskMeta(kind=kind, task_id=task_id, round=int(round_text), version=int(version))


def render_task_meta(meta: TaskMeta) -> str:
    """The exact metadata line for ``meta`` (to be placed on line 2). Raises TaskMetaError if invalid."""
    try:
        kind = CommentKind(meta.kind)
    except ValueError:
        raise TaskMetaError("unknown_kind", str(meta.kind)) from None
    _validate_fields(meta.version, kind, meta.task_id, meta.round)
    task = "new" if meta.task_id is None else str(meta.task_id)
    return f"<!-- cr-bridge:task v={meta.version} task={task} kind={kind.value} round={meta.round} -->"


# --- hard limits as pure functions ----------------------------------------------------


def _require_aware(value: datetime, name: str) -> None:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{name} must be timezone-aware")


def _require_count(value: object, name: str) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be an integer >= 0")


def _require_number(value: object, name: str) -> None:
    """A finite int or float. bool is refused although it is an int subclass."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number")
    # An int is always finite; math.isfinite(10**1000) would raise OverflowError, so only floats are checked.
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError(f"{name} must be a finite number")


def _frozen_counts(value: Mapping[str, int], name: str) -> Mapping[str, int]:
    """Validate a kind -> count mapping and return a read-only COPY, so the caller's own dict can
    no longer change a limit or a usage figure after the object was checked."""
    if not isinstance(value, Mapping):
        raise ValueError(f"{name} must be a mapping")
    copy: dict[str, int] = {}
    for kind, count in value.items():
        if not isinstance(kind, str) or not kind:
            raise ValueError(f"{name} keys must be non-empty strings, not {kind!r}")
        _require_count(count, f"{name}[{kind!r}]")
        copy[kind] = count
    return MappingProxyType(copy)


@dataclass(frozen=True)
class Limits:
    """Hard limits of one task. There are deliberately no defaults: the numbers are proposals that
    the user has not confirmed, so the caller (project configuration) must supply them."""

    max_calls_total: int
    max_calls_per_kind: Mapping[str, int]  # a kind that is missing here is limited to 0 calls
    max_elapsed_seconds: int
    max_review_rounds: int
    block_on_unknown_cost: bool
    # Stop signal on the client-side ESTIMATE only; None disables it. It does not bound real cost.
    estimated_cost_stop_usd: float | None = None

    def __post_init__(self) -> None:
        _require_count(self.max_calls_total, "max_calls_total")
        _require_count(self.max_elapsed_seconds, "max_elapsed_seconds")
        _require_count(self.max_review_rounds, "max_review_rounds")
        if self.max_review_rounds > MAX_REVIEW_ROUNDS:
            raise ValueError(f"max_review_rounds must be <= {MAX_REVIEW_ROUNDS}")
        object.__setattr__(
            self, "max_calls_per_kind", _frozen_counts(self.max_calls_per_kind, "max_calls_per_kind")
        )
        threshold = self.estimated_cost_stop_usd
        if threshold is not None:
            _require_number(threshold, "estimated_cost_stop_usd")
            if threshold <= 0:
                raise ValueError("estimated_cost_stop_usd must be a positive finite number or None")


@dataclass(frozen=True)
class Usage:
    """What a task has used so far. Costs are client-side estimates, never billing facts."""

    started_at: datetime
    calls_total: int = 0
    calls_by_kind: Mapping[str, int] = field(default_factory=dict)
    review_rounds_used: int = 0
    estimated_cost_usd: float = 0.0  # sum of the calls whose cost was reported
    unknown_cost_calls: int = 0  # calls that ended without a usable cost figure

    def __post_init__(self) -> None:
        _require_aware(self.started_at, "started_at")
        _require_count(self.calls_total, "calls_total")
        _require_count(self.review_rounds_used, "review_rounds_used")
        _require_count(self.unknown_cost_calls, "unknown_cost_calls")
        object.__setattr__(self, "calls_by_kind", _frozen_counts(self.calls_by_kind, "calls_by_kind"))
        _require_number(self.estimated_cost_usd, "estimated_cost_usd")
        if self.estimated_cost_usd < 0:
            raise ValueError("estimated_cost_usd must be a finite number >= 0")


class LimitReason(StrEnum):
    CALLS_TOTAL = "calls_total"
    CALLS_FOR_KIND = "calls_for_kind"
    ELAPSED_TIME = "elapsed_time"
    COST_UNKNOWN = "cost_unknown"
    ESTIMATED_COST = "estimated_cost"


@dataclass(frozen=True)
class LimitCheck:
    allowed: bool
    reasons: tuple[LimitReason, ...]
    elapsed_seconds: int
    calls_remaining: int


def _elapsed_seconds(since: datetime, now: datetime) -> int:
    _require_aware(since, "since")
    _require_aware(now, "now")
    seconds = (now - since).total_seconds()
    if seconds < 0:
        raise ValueError("now is earlier than the start time (clock went backwards)")
    return int(seconds)


def check_limits(limits: Limits, usage: Usage, call_kind: str, now: datetime) -> LimitCheck:
    """May ONE MORE call of ``call_kind`` start? Fail-closed and side-effect free.

    Every limit is reached at ``>=`` (a limit of 3 allows exactly 3 calls). The result lists all
    reasons that apply, not only the first. Raises ValueError for a naive ``now`` or a clock that
    went backwards; the caller must treat that as a stop, not as "allowed".
    """
    elapsed = _elapsed_seconds(usage.started_at, now)
    reasons: list[LimitReason] = []
    if usage.calls_total >= limits.max_calls_total:
        reasons.append(LimitReason.CALLS_TOTAL)
    if usage.calls_by_kind.get(call_kind, 0) >= limits.max_calls_per_kind.get(call_kind, 0):
        reasons.append(LimitReason.CALLS_FOR_KIND)
    if elapsed >= limits.max_elapsed_seconds:
        reasons.append(LimitReason.ELAPSED_TIME)
    if limits.block_on_unknown_cost and usage.unknown_cost_calls > 0:
        reasons.append(LimitReason.COST_UNKNOWN)
    threshold = limits.estimated_cost_stop_usd
    if threshold is not None and usage.estimated_cost_usd >= threshold:
        reasons.append(LimitReason.ESTIMATED_COST)
    return LimitCheck(
        allowed=not reasons,
        reasons=tuple(reasons),
        elapsed_seconds=elapsed,
        calls_remaining=max(0, limits.max_calls_total - usage.calls_total),
    )


def next_review_round(limits: Limits, rounds_used: int) -> int | None:
    """The number of the next review round (1-based), or None when the rounds are used up."""
    _require_count(rounds_used, "rounds_used")
    following = rounds_used + 1
    return following if following <= limits.max_review_rounds else None


def is_expired(since: datetime, now: datetime, ttl_seconds: int) -> bool:
    """True once ``ttl_seconds`` have passed since ``since`` (exactly at the boundary counts).

    Raises ValueError for naive datetimes, a negative ttl, or a clock that went backwards.
    """
    _require_count(ttl_seconds, "ttl_seconds")
    return _elapsed_seconds(since, now) >= ttl_seconds
