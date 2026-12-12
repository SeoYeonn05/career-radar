"""Pure document model of one collaboration task (schema v1). No I/O, no clock reads.

A task document holds the task status, its budget (``Limits`` and ``Usage`` from tasks.py), an
optional approval record and an append-only list of audit events. Everything that reads a document
is strict and fail-closed: a duplicate key, NaN, a bool where an int is expected, an unknown key,
a future schema version, a broken hash chain or a status that the events do not explain makes the
document unusable (``TaskRecordError``); nothing is repaired or guessed.

Event hash chain
- Each event is hashed as SHA-256 of its canonical JSON (``canonical_json``) without the ``hash``
  field but with ``prev_hash``. The first event chains to ``genesis_hash(repo, task_id)``, so an
  event list cannot be moved to another task.
- The chain protects only the events. The document's status, usage and approval are checked by
  REPLAYING the events (``verify_record``), which also re-checks every transition with
  tasks.check_transition.
- This detects accidental damage, truncation and careless edits. It does NOT stop someone who can
  write the file from recomputing the whole chain, and it is not a signature. PR-B checks internal
  consistency, not who actually authorized an approval; authenticity depends on the file-permission
  and authentication boundary tracked separately in Issue #15.

Approval and time rules (checked when a change is made AND again when a document is loaded)
- ``approved`` is entered only by ``approve()``: an ``approval_recorded`` event immediately followed
  by the transition, same second, same actor. ``transition()`` refuses ``approved``; a loaded
  document in which ``approved`` is not preceded by its own approval event, or in which an approval
  event is not followed by the transition, or reuses an earlier approval, is ``inconsistent``.
- The stored approval must carry the task's limits and an ``approved_at`` equal to the time of the
  approval event.
- Event times never go backwards (``clock_backwards``); equal seconds are allowed.

Leaving needs_attention and the approval epoch (design v1.1; both derived by replay, never stored)
- ORIGIN = the ``from`` of the last status change INTO needs_attention (``attention_origin``).
  ``transition()`` and ``verify_record()`` use that one rule and pass it to tasks.check_transition;
  a missing or unknown origin is refused (``bad_transition``), nothing falls back to a default.
- EPOCH (``approval_epoch``): none (never approved), open (approved, work may continue), paused
  (open, then needs_attention), closed (ended). Only a paused epoch returns to open, and only for a
  same-state return to manual_test_required / ready_for_pr. Going back to awaiting_user or reaching
  a terminal state closes it; a closed epoch needs a NEW approval. A post-approval active state with
  an epoch that is not open is ``inconsistent``. The epoch is defense in depth, not authentication.
- ``approval_problem()`` judges only the approval's integrity and age. ``execution_approval_problem()``
  judges whether a given action may start now (state, epoch, digests, scope snapshot) and never
  executes or authorizes anything on its own.

Costs are client-side estimates (see tasks.py). Comment text is never stored: events carry ids,
URLs and digests only.
"""

import hashlib
import json
import math
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from career_radar.bridge.tasks import (
    TERMINAL,
    AttentionReason,
    InvalidTransition,
    Limits,
    TaskStatus,
    Usage,
    can_transition,
    check_transition,
    is_expired,
)

SCHEMA_VERSION = 1
MAX_EVENTS = 500
MAX_FILE_BYTES = 1024 * 1024
MAX_SAFE_INT = 2**53 - 1
MAX_TASK_ID = 10**15 - 1  # same bound as the task id in a task comment (tasks.py)
MAX_COST_USD = 1e9
MAX_NOTE_CHARS = 200
MAX_PATTERNS = 100
MAX_PATTERN_CHARS = 256
LOCAL_APPROVER = "local-user"
ACTORS = frozenset({"local", "watcher", "chatgpt", "claude"})  # labels, not authentication

_GENESIS_PREFIX = "career-radar-task-v1"
_HASH_RE = re.compile(r"[0-9a-f]{64}", re.ASCII)
_DIGEST_RE = re.compile(r"sha256:[0-9a-f]{64}", re.ASCII)
_TS_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", re.ASCII)
_TS_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
_REPO_RE = re.compile(r"[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}", re.ASCII)
_KIND_RE = re.compile(r"[a-z][a-z0-9_]{0,31}", re.ASCII)
_APPROVER_RE = re.compile(r"[A-Za-z0-9_.@-]{1,64}", re.ASCII)
_URL_RE = re.compile(
    r"https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/(?:issues|pull)/[0-9]{1,15}"
    r"(?:#issuecomment-[0-9]{1,20})?",
    re.ASCII,
)
_MAX_URL_CHARS = 300

# Statuses that only exist after an approval; a document in one of them without approval is invalid.
_REQUIRES_APPROVAL: frozenset[TaskStatus] = frozenset(
    {
        TaskStatus.APPROVED, TaskStatus.IMPLEMENTING, TaskStatus.MANUAL_TEST_REQUIRED,
        TaskStatus.READY_FOR_PR, TaskStatus.PR_OPEN, TaskStatus.FINAL_REVIEW, TaskStatus.DONE,
    }
)


class TaskRecordError(ValueError):
    """A document or a requested change is not acceptable. ``reason`` is a stable code."""

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason


class EventType(StrEnum):
    CREATED = "created"
    STATUS_CHANGED = "status_changed"
    USAGE_RECORDED = "usage_recorded"
    APPROVAL_RECORDED = "approval_recorded"
    NOTE = "note"


# --- canonical JSON and hashing ---------------------------------------------------------------


def canonical_json(value: object) -> str:
    """The one serialization used for every hash and digest (ASCII only, sorted, no spaces)."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)


def sha256_digest(value: object) -> str:
    """``sha256:<hex>`` of the canonical JSON of ``value``."""
    return "sha256:" + hashlib.sha256(canonical_json(value).encode("ascii")).hexdigest()


def genesis_hash(repo: str, task_id: int) -> str:
    text = f"{_GENESIS_PREFIX}\n{repo.lower()}\n{task_id}"
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# --- small strict validators ------------------------------------------------------------------


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _int(value: object, name: str, *, minimum: int = 0, maximum: int = MAX_SAFE_INT) -> int:
    if not _is_int(value) or value < minimum or value > maximum:  # type: ignore[operator]
        raise TaskRecordError("bad_field", f"{name} must be an integer {minimum}..{maximum}")
    return value  # type: ignore[return-value]


def _number(value: object, name: str, *, maximum: float = float(MAX_SAFE_INT)) -> float | int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TaskRecordError("bad_field", f"{name} must be a number")
    if isinstance(value, float) and not math.isfinite(value):
        raise TaskRecordError("bad_field", f"{name} must be finite")
    if abs(value) > maximum:
        raise TaskRecordError("bad_field", f"{name} is out of range")
    return value


def _str(value: object, name: str, pattern: re.Pattern[str] | None = None, max_len: int = 200) -> str:
    if not isinstance(value, str) or not value or len(value) > max_len:
        raise TaskRecordError("bad_field", f"{name} must be a non-empty string")
    if pattern is not None and pattern.fullmatch(value) is None:
        raise TaskRecordError("bad_field", f"{name} has an invalid format")
    return value


def _keys(value: object, name: str, required: frozenset[str], optional: frozenset[str] = frozenset()) -> dict:
    if not isinstance(value, dict):
        raise TaskRecordError("bad_field", f"{name} must be an object")
    missing = required - value.keys()
    unknown = value.keys() - required - optional
    if missing:
        raise TaskRecordError("bad_keys", f"{name}: missing {sorted(missing)}")
    if unknown:
        raise TaskRecordError("bad_keys", f"{name}: unknown {sorted(str(k)[:40] for k in unknown)}")
    return value


def to_ts(moment: datetime) -> str:
    """UTC ``YYYY-MM-DDTHH:MM:SSZ``. A clock reading is floored to whole seconds."""
    if not isinstance(moment, datetime):
        raise TaskRecordError("bad_timestamp", "a datetime is required")
    if moment.tzinfo is None or moment.utcoffset() is None:
        raise TaskRecordError("bad_timestamp", "a timezone-aware datetime is required")
    try:
        text = moment.astimezone(UTC).strftime(_TS_FORMAT)
    except (OverflowError, ValueError) as exc:  # e.g. year 9999 in a negative offset leaves the UTC range
        raise TaskRecordError("bad_timestamp", "the time cannot be expressed in UTC") from exc
    if _TS_RE.fullmatch(text) is None:  # some platforms do not zero-pad years below 1000
        raise TaskRecordError("bad_timestamp", "the time cannot be written in the document format")
    return text


def parse_ts(text: object) -> datetime:
    if not isinstance(text, str) or _TS_RE.fullmatch(text) is None:
        raise TaskRecordError("bad_timestamp", repr(text)[:40])
    try:
        return datetime.strptime(text, _TS_FORMAT).replace(tzinfo=UTC)
    except ValueError as exc:
        raise TaskRecordError("bad_timestamp", repr(text)[:40]) from exc


def validate_repo(repo: object) -> str:
    """``owner/name`` in GitHub's character set, never ``.`` or ``..`` as a part."""
    if not isinstance(repo, str) or _REPO_RE.fullmatch(repo) is None:
        raise TaskRecordError("bad_repo", repr(repo)[:60])
    if any(part in (".", "..") for part in repo.split("/")):
        raise TaskRecordError("bad_repo", repr(repo)[:60])
    return repo


def repo_key(repo: str) -> tuple[str, str]:
    """Lower-case (owner, name): GitHub and the default macOS filesystem ignore case."""
    owner, name = validate_repo(repo).lower().split("/")
    return owner, name


def validate_task_id(task_id: object) -> int:
    return _int(task_id, "task_id", minimum=1, maximum=MAX_TASK_ID)


# --- limits and usage <-> JSON ----------------------------------------------------------------

_LIMIT_KEYS = frozenset(
    {"max_calls_total", "max_calls_per_kind", "max_elapsed_seconds", "max_review_rounds",
     "block_on_unknown_cost", "estimated_cost_stop_usd"}
)
_USAGE_KEYS = frozenset(
    {"started_at", "calls_total", "calls_by_kind", "review_rounds_used", "estimated_cost_usd",
     "unknown_cost_calls"}
)


def _counts(value: object, name: str) -> dict[str, int]:
    if not isinstance(value, dict):
        raise TaskRecordError("bad_field", f"{name} must be an object")
    return {_str(k, f"{name} key", _KIND_RE, 32): _int(v, f"{name}[{k!r}]") for k, v in value.items()}


def limits_to_dict(limits: Limits) -> dict[str, Any]:
    return {
        "max_calls_total": limits.max_calls_total,
        "max_calls_per_kind": dict(limits.max_calls_per_kind),  # a mappingproxy is not JSON
        "max_elapsed_seconds": limits.max_elapsed_seconds,
        "max_review_rounds": limits.max_review_rounds,
        "block_on_unknown_cost": limits.block_on_unknown_cost,
        "estimated_cost_stop_usd": limits.estimated_cost_stop_usd,
    }


def limits_from_dict(value: object) -> Limits:
    data = _keys(value, "limits", _LIMIT_KEYS)
    if not isinstance(data["block_on_unknown_cost"], bool):
        raise TaskRecordError("bad_field", "block_on_unknown_cost must be a boolean")
    stop = data["estimated_cost_stop_usd"]
    if stop is not None:
        stop = _number(stop, "estimated_cost_stop_usd")
    try:
        return Limits(
            max_calls_total=_int(data["max_calls_total"], "max_calls_total"),
            max_calls_per_kind=_counts(data["max_calls_per_kind"], "max_calls_per_kind"),
            max_elapsed_seconds=_int(data["max_elapsed_seconds"], "max_elapsed_seconds"),
            max_review_rounds=_int(data["max_review_rounds"], "max_review_rounds"),
            block_on_unknown_cost=data["block_on_unknown_cost"],
            estimated_cost_stop_usd=stop,
        )
    except TaskRecordError:
        raise
    except ValueError as exc:  # Limits re-checks its own rules
        raise TaskRecordError("bad_limits", str(exc)) from exc


def usage_to_dict(usage: Usage) -> dict[str, Any]:
    return {
        "started_at": to_ts(usage.started_at),
        "calls_total": usage.calls_total,
        "calls_by_kind": dict(usage.calls_by_kind),
        "review_rounds_used": usage.review_rounds_used,
        "estimated_cost_usd": usage.estimated_cost_usd,
        "unknown_cost_calls": usage.unknown_cost_calls,
    }


def usage_from_dict(value: object) -> Usage:
    data = _keys(value, "usage", _USAGE_KEYS)
    try:
        return Usage(
            started_at=parse_ts(data["started_at"]),
            calls_total=_int(data["calls_total"], "calls_total"),
            calls_by_kind=_counts(data["calls_by_kind"], "calls_by_kind"),
            review_rounds_used=_int(data["review_rounds_used"], "review_rounds_used"),
            estimated_cost_usd=_number(data["estimated_cost_usd"], "estimated_cost_usd", maximum=1e12),
            unknown_cost_calls=_int(data["unknown_cost_calls"], "unknown_cost_calls"),
        )
    except TaskRecordError:
        raise
    except ValueError as exc:
        raise TaskRecordError("bad_usage", str(exc)) from exc


# --- approval -------------------------------------------------------------------------------------

_APPROVAL_KEYS = frozenset(
    {"approved_at", "approved_by", "design_digest", "config_digest", "limits", "allow", "protected",
     "ttl_seconds"}
)


@dataclass(frozen=True)
class ApprovalRecord:
    """What the user approved. The snapshot (limits, scope patterns, digests) is what a later run
    must still match; changed configuration or design makes the approval stale, never silently
    applied."""

    approved_at: str
    approved_by: str
    design_digest: str
    config_digest: str
    limits: Limits
    allow: tuple[str, ...]
    protected: tuple[str, ...]
    ttl_seconds: int


def _patterns(value: object, name: str, *, allow_empty: bool) -> tuple[str, ...]:
    if isinstance(value, tuple):
        value = list(value)
    if not isinstance(value, list) or len(value) > MAX_PATTERNS or (not value and not allow_empty):
        raise TaskRecordError("bad_field", f"{name} must be a list of at most {MAX_PATTERNS} patterns")
    return tuple(_str(item, f"{name} item", None, MAX_PATTERN_CHARS) for item in value)


def new_approval(
    *,
    now: datetime,
    design_digest: str,
    config_digest: str,
    limits: Limits,
    allow: tuple[str, ...] | list[str],
    protected: tuple[str, ...] | list[str] = (),
    ttl_seconds: int | None,
    approved_by: str = LOCAL_APPROVER,
) -> ApprovalRecord:
    """An approval needs an explicit TTL. ``None`` (the configuration did not set one) stops the
    approval here with ``ttl_required``; there is no default lifetime."""
    if ttl_seconds is None:
        raise TaskRecordError("ttl_required", "approval_ttl_seconds is not configured; refusing to approve")
    if not isinstance(limits, Limits):
        raise TaskRecordError("bad_approval", "limits must be a Limits object")
    return ApprovalRecord(
        approved_at=to_ts(now),
        approved_by=_str(approved_by, "approved_by", _APPROVER_RE, 64),
        design_digest=_str(design_digest, "design_digest", _DIGEST_RE, 71),
        config_digest=_str(config_digest, "config_digest", _DIGEST_RE, 71),
        limits=limits,
        allow=_patterns(allow, "allow", allow_empty=False),
        protected=_patterns(protected, "protected", allow_empty=True),
        ttl_seconds=_int(ttl_seconds, "ttl_seconds", minimum=1),
    )


def approval_to_dict(approval: ApprovalRecord) -> dict[str, Any]:
    return {
        "approved_at": approval.approved_at,
        "approved_by": approval.approved_by,
        "design_digest": approval.design_digest,
        "config_digest": approval.config_digest,
        "limits": limits_to_dict(approval.limits),
        "allow": list(approval.allow),
        "protected": list(approval.protected),
        "ttl_seconds": approval.ttl_seconds,
    }


def approval_from_dict(value: object) -> ApprovalRecord:
    data = _keys(value, "approval", _APPROVAL_KEYS)
    parse_ts(data["approved_at"])
    return ApprovalRecord(
        approved_at=data["approved_at"],
        approved_by=_str(data["approved_by"], "approved_by", _APPROVER_RE, 64),
        design_digest=_str(data["design_digest"], "design_digest", _DIGEST_RE, 71),
        config_digest=_str(data["config_digest"], "config_digest", _DIGEST_RE, 71),
        limits=limits_from_dict(data["limits"]),
        allow=_patterns(data["allow"], "allow", allow_empty=False),
        protected=_patterns(data["protected"], "protected", allow_empty=True),
        ttl_seconds=_int(data["ttl_seconds"], "ttl_seconds", minimum=1),
    )


def approval_digest(approval: ApprovalRecord) -> str:
    return sha256_digest(approval_to_dict(approval))


# --- events ---------------------------------------------------------------------------------------

_EVENT_KEYS = frozenset(
    {"seq", "at", "type", "from", "to", "reason", "actor", "data", "prev_hash", "hash"}
)


@dataclass(frozen=True)
class TaskEvent:
    seq: int
    at: str
    type: str
    from_status: str | None
    to_status: str | None
    reason: str | None
    actor: str
    data: dict[str, Any]  # validated per type; treat as read-only
    prev_hash: str
    hash: str

    def body(self) -> dict[str, Any]:
        """The hashed part: everything except ``hash``."""
        return {
            "seq": self.seq, "at": self.at, "type": self.type, "from": self.from_status,
            "to": self.to_status, "reason": self.reason, "actor": self.actor,
            "data": dict(self.data), "prev_hash": self.prev_hash,
        }

    def to_dict(self) -> dict[str, Any]:
        return {**self.body(), "hash": self.hash}


def _event_hash(body: Mapping[str, Any]) -> str:
    return hashlib.sha256(canonical_json(body).encode("ascii")).hexdigest()


def _status_value(value: object, name: str) -> str | None:
    if value is None:
        return None
    try:
        return TaskStatus(value).value  # type: ignore[arg-type]
    except (ValueError, TypeError):
        raise TaskRecordError("bad_field", f"{name} is not a task status") from None


def validate_event_data(event_type: str, data: object) -> dict[str, Any]:
    """Return a checked copy of the per-type ``data`` object. Free text is not accepted except a
    short note written by our own code; comment bodies must never be passed in."""
    if not isinstance(data, dict):
        raise TaskRecordError("bad_event", "data must be an object")
    if event_type == EventType.CREATED:
        _keys(data, "created data", frozenset())
        return {}
    if event_type == EventType.STATUS_CHANGED:
        _keys(data, "status_changed data", frozenset(), frozenset({"comment_id", "comment_url", "digest"}))
        out: dict[str, Any] = {}
        if "comment_id" in data:
            out["comment_id"] = _int(data["comment_id"], "comment_id", minimum=1)
        if "comment_url" in data:
            out["comment_url"] = _str(data["comment_url"], "comment_url", _URL_RE, _MAX_URL_CHARS)
        if "digest" in data:
            out["digest"] = _str(data["digest"], "digest", _DIGEST_RE, 71)
        return out
    if event_type == EventType.USAGE_RECORDED:
        _keys(data, "usage_recorded data", frozenset({"kind", "cost_usd", "review_round"}))
        cost = data["cost_usd"]
        if cost is not None:
            cost = _number(cost, "cost_usd", maximum=MAX_COST_USD)
            if cost < 0:
                raise TaskRecordError("bad_field", "cost_usd must be >= 0")
        if not isinstance(data["review_round"], bool):
            raise TaskRecordError("bad_field", "review_round must be a boolean")
        return {"kind": _str(data["kind"], "kind", _KIND_RE, 32), "cost_usd": cost,
                "review_round": data["review_round"]}
    if event_type == EventType.APPROVAL_RECORDED:
        _keys(data, "approval_recorded data", frozenset({"approval_digest"}))
        return {"approval_digest": _str(data["approval_digest"], "approval_digest", _DIGEST_RE, 71)}
    if event_type == EventType.NOTE:
        _keys(data, "note data", frozenset({"text"}))
        text = _str(data["text"], "text", None, MAX_NOTE_CHARS)
        if not text.isprintable():
            raise TaskRecordError("bad_field", "note text must be printable")
        return {"text": text}
    raise TaskRecordError("bad_event", f"unknown event type {str(event_type)[:40]!r}")


def _event_from_dict(value: object) -> TaskEvent:
    data = _keys(value, "event", _EVENT_KEYS)
    try:
        event_type = EventType(data["type"]).value
    except (ValueError, TypeError):
        raise TaskRecordError("bad_event", "unknown event type") from None
    reason = data["reason"]
    if reason is not None:
        try:
            reason = AttentionReason(reason).value
        except (ValueError, TypeError):
            raise TaskRecordError("bad_field", "reason is not an attention reason") from None
    actor = data["actor"]
    if not isinstance(actor, str) or actor not in ACTORS:
        raise TaskRecordError("bad_field", "unknown actor")
    parse_ts(data["at"])
    return TaskEvent(
        seq=_int(data["seq"], "seq", minimum=1),
        at=data["at"],
        type=event_type,
        from_status=_status_value(data["from"], "from"),
        to_status=_status_value(data["to"], "to"),
        reason=reason,
        actor=actor,
        data=validate_event_data(event_type, data["data"]),
        prev_hash=_str(data["prev_hash"], "prev_hash", _HASH_RE, 64),
        hash=_str(data["hash"], "hash", _HASH_RE, 64),
    )


# --- the document -----------------------------------------------------------------------------------


@dataclass(frozen=True)
class TaskRecord:
    repo: str  # as written by the caller; directories use the lower-case form
    task_id: int
    issue: int
    created_at: str
    status: TaskStatus
    attention_reason: AttentionReason | None
    status_changed_at: str
    limits: Limits
    usage: Usage
    approval: ApprovalRecord | None
    events: tuple[TaskEvent, ...]


def _append(
    record: TaskRecord,
    *,
    now: datetime,
    event_type: EventType,
    actor: str,
    from_status: str | None = None,
    to_status: str | None = None,
    reason: str | None = None,
    data: Mapping[str, Any] | None = None,
    **changes: Any,
) -> TaskRecord:
    if len(record.events) >= MAX_EVENTS:
        raise TaskRecordError("too_many_events", f"a task holds at most {MAX_EVENTS} events")
    if not isinstance(actor, str) or actor not in ACTORS:  # an unhashable actor must not raise TypeError
        raise TaskRecordError("bad_field", "unknown actor")
    checked = validate_event_data(event_type.value, dict(data or {}))
    at = to_ts(now)
    # Time never runs backwards inside a task (equal seconds are fine). Fail closed instead of
    # writing an order that verify_record would refuse to load again.
    if record.events and parse_ts(at) < parse_ts(record.events[-1].at):
        raise TaskRecordError("clock_backwards", f"{at} is earlier than the last event ({record.events[-1].at})")
    prev = record.events[-1].hash if record.events else genesis_hash(record.repo, record.task_id)
    body = {
        "seq": len(record.events) + 1, "at": at, "type": event_type.value,
        "from": from_status, "to": to_status, "reason": reason, "actor": actor,
        "data": checked, "prev_hash": prev,
    }
    event = TaskEvent(
        seq=body["seq"], at=body["at"], type=body["type"], from_status=from_status, to_status=to_status,
        reason=reason, actor=actor, data=checked, prev_hash=prev, hash=_event_hash(body),
    )
    return replace(record, events=record.events + (event,), **changes)


def new_task(
    repo: str, task_id: int, issue: int, limits: Limits, *, now: datetime, actor: str = "local"
) -> TaskRecord:
    """A new task in ``requested`` with its ``created`` event. Limits are fixed for the task's life."""
    validate_repo(repo)
    validate_task_id(task_id)
    _int(issue, "issue", minimum=1)
    if not isinstance(limits, Limits):
        raise TaskRecordError("bad_field", "limits must be a Limits object")
    created = to_ts(now)
    base = TaskRecord(
        repo=repo, task_id=task_id, issue=issue, created_at=created, status=TaskStatus.REQUESTED,
        attention_reason=None, status_changed_at=created, limits=limits,
        usage=Usage(started_at=parse_ts(created)), approval=None, events=(),
    )
    return _append(
        base, now=now, event_type=EventType.CREATED, actor=actor, to_status=TaskStatus.REQUESTED.value
    )


def transition(
    record: TaskRecord,
    to: TaskStatus | str,
    *,
    now: datetime,
    actor: str,
    reason: AttentionReason | str | None = None,
    data: Mapping[str, Any] | None = None,
) -> TaskRecord:
    """Move to ``to`` if tasks.check_transition allows it; one ``status_changed`` event.

    ``approved`` can NOT be entered here: only ``approve()`` may do it, because it records the new
    approval first. This also stops an old approval from being reused after a task went back to
    awaiting_user."""
    return _transition(record, to, now=now, actor=actor, reason=reason, data=data, via_approve=False)


def _transition(
    record: TaskRecord,
    to: TaskStatus | str,
    *,
    now: datetime,
    actor: str,
    reason: AttentionReason | str | None = None,
    data: Mapping[str, Any] | None = None,
    via_approve: bool,
) -> TaskRecord:
    try:
        check_transition(record.status, to, reason, attention_origin(record))
        target = TaskStatus(to)
        why = None if reason is None else AttentionReason(reason)
    except (InvalidTransition, ValueError) as exc:
        raise TaskRecordError("bad_transition", str(exc)) from exc
    if target is TaskStatus.APPROVED and not via_approve:
        raise TaskRecordError("bad_transition", "approved is reached only through approve()")
    return _append(
        record, now=now, event_type=EventType.STATUS_CHANGED, actor=actor,
        from_status=record.status.value, to_status=target.value,
        reason=None if why is None else why.value, data=data,
        status=target, attention_reason=why, status_changed_at=to_ts(now),
    )


def record_usage(
    record: TaskRecord,
    *,
    kind: str,
    cost_usd: float | int | None,
    now: datetime,
    actor: str,
    review_round: bool = False,
) -> TaskRecord:
    """Count one call. ``cost_usd=None`` means the call ended without a usable cost figure."""
    data = validate_event_data(
        EventType.USAGE_RECORDED.value, {"kind": kind, "cost_usd": cost_usd, "review_round": review_round}
    )
    by_kind = dict(record.usage.calls_by_kind)
    by_kind[kind] = by_kind.get(kind, 0) + 1
    cost = record.usage.estimated_cost_usd
    unknown = record.usage.unknown_cost_calls
    if cost_usd is None:
        unknown += 1
    else:
        cost = cost + cost_usd
        if not math.isfinite(cost):
            raise TaskRecordError("bad_field", "estimated cost overflowed")
    try:
        usage = Usage(
            started_at=record.usage.started_at,
            calls_total=record.usage.calls_total + 1,
            calls_by_kind=by_kind,
            review_rounds_used=record.usage.review_rounds_used + (1 if review_round else 0),
            estimated_cost_usd=cost,
            unknown_cost_calls=unknown,
        )
    except ValueError as exc:
        raise TaskRecordError("bad_usage", str(exc)) from exc
    return _append(record, now=now, event_type=EventType.USAGE_RECORDED, actor=actor, data=data, usage=usage)


def add_note(record: TaskRecord, text: str, *, now: datetime, actor: str) -> TaskRecord:
    return _append(record, now=now, event_type=EventType.NOTE, actor=actor, data={"text": text})


def approve(
    record: TaskRecord, approval: ApprovalRecord, *, now: datetime, actor: str = "local"
) -> TaskRecord:
    """awaiting_user -> approved: records the approval, then the transition (two events)."""
    if record.status is not TaskStatus.AWAITING_USER:
        raise TaskRecordError("bad_state", "an approval is only recorded while awaiting_user")
    if not isinstance(approval, ApprovalRecord):
        raise TaskRecordError("bad_approval", "an ApprovalRecord from new_approval() is required")
    if limits_to_dict(approval.limits) != limits_to_dict(record.limits):
        raise TaskRecordError("bad_approval", "the approved limits differ from the task limits")
    if approval.approved_at != to_ts(now):
        raise TaskRecordError("bad_approval", "approved_at must be the time of the approval")
    digest = approval_digest(approval)
    used = {e.data["approval_digest"] for e in record.events if e.type == EventType.APPROVAL_RECORDED}
    if digest in used:
        raise TaskRecordError("bad_approval", "this approval was already used; a new approval is required")
    recorded = _append(
        record, now=now, event_type=EventType.APPROVAL_RECORDED, actor=actor,
        data={"approval_digest": digest}, approval=approval,
    )
    return _transition(recorded, TaskStatus.APPROVED, now=now, actor=actor, via_approve=True)


def approval_problem(
    record: TaskRecord, *, now: datetime, design_digest: str, config_digest: str
) -> AttentionReason | None:
    """None when the approval may still be acted on, else the reason to stop (needs_attention).

    digest_mismatch: the design or the effective configuration is not what was approved.
    approval_stale: no approval, it expired, or the clock makes its age unknowable. Fail-closed.
    """
    if not isinstance(now, datetime):  # a caller bug, not a clock problem: do not guess
        raise TaskRecordError("bad_timestamp", "now must be a datetime")
    approval = record.approval
    if approval is None:
        return AttentionReason.APPROVAL_STALE
    if approval.design_digest != design_digest or approval.config_digest != config_digest:
        return AttentionReason.DIGEST_MISMATCH
    try:
        expired = is_expired(parse_ts(approval.approved_at), now, approval.ttl_seconds)
    except ValueError:
        return AttentionReason.APPROVAL_STALE
    return AttentionReason.APPROVAL_STALE if expired else None


# --- origin and approval epoch (derived by replay, never stored) -------------------------------------

_ACTIVE: frozenset[TaskStatus] = frozenset(
    {
        TaskStatus.APPROVED, TaskStatus.IMPLEMENTING, TaskStatus.MANUAL_TEST_REQUIRED,
        TaskStatus.READY_FOR_PR, TaskStatus.PR_OPEN, TaskStatus.FINAL_REVIEW,
    }
)
_RESUMABLE: frozenset[TaskStatus] = frozenset({TaskStatus.MANUAL_TEST_REQUIRED, TaskStatus.READY_FOR_PR})


class ApprovalEpoch(StrEnum):
    NONE = "none"  # never approved; pre-approval needs_attention stays here
    OPEN = "open"  # approved and not interrupted
    PAUSED = "paused"  # was open, then entered needs_attention
    CLOSED = "closed"  # ended; only a new approval starts another epoch


def _attention_origin(events: Sequence[TaskEvent], status: TaskStatus) -> TaskStatus | None:
    """THE origin rule: the ``from`` of the last status change into needs_attention, or None when
    ``status`` is not needs_attention or no usable entering event exists (callers fail closed)."""
    if status is not TaskStatus.NEEDS_ATTENTION:
        return None
    for event in reversed(events):
        if event.type == EventType.STATUS_CHANGED and event.to_status == TaskStatus.NEEDS_ATTENTION.value:
            try:
                return TaskStatus(event.from_status)
            except ValueError:
                return None
    return None


def attention_origin(record: TaskRecord) -> TaskStatus | None:
    """Where the task was when it entered its current needs_attention (None otherwise)."""
    return _attention_origin(record.events, record.status)


def _epoch_after(
    epoch: ApprovalEpoch, src: TaskStatus, dst: TaskStatus, origin: TaskStatus | None
) -> ApprovalEpoch:
    if dst is TaskStatus.APPROVED:
        return ApprovalEpoch.OPEN
    if dst is TaskStatus.NEEDS_ATTENTION:
        return ApprovalEpoch.PAUSED if epoch is ApprovalEpoch.OPEN else epoch
    if (
        src is TaskStatus.NEEDS_ATTENTION and dst in _RESUMABLE and dst is origin
        and epoch is ApprovalEpoch.PAUSED
    ):
        return ApprovalEpoch.OPEN
    if dst is TaskStatus.AWAITING_USER or dst in TERMINAL:
        return ApprovalEpoch.CLOSED if epoch in (ApprovalEpoch.OPEN, ApprovalEpoch.PAUSED) else epoch
    return epoch


def _approves(events: Sequence[TaskEvent], index: int) -> bool:
    """True when the status change at ``index`` directly follows its own approval event (same time and actor)."""
    if index < 1:
        return False
    before, event = events[index - 1], events[index]
    return before.type == EventType.APPROVAL_RECORDED and before.at == event.at and before.actor == event.actor


def approval_epoch(record: TaskRecord) -> ApprovalEpoch:
    """The epoch the events produce. Fails closed: when the events are not a legal history of
    ``record.status`` (unknown status, wrong ``from``, illegal transition, ``approved`` without its own
    approval event, or a different final status) the answer is CLOSED. Hashes and usage are not
    checked here; that is verify_record's job."""
    events = record.events
    epoch = ApprovalEpoch.NONE
    status = TaskStatus.REQUESTED
    for index, event in enumerate(events):
        if event.type != EventType.STATUS_CHANGED or event.to_status is None:
            continue
        try:
            dst = TaskStatus(event.to_status)
        except ValueError:
            return ApprovalEpoch.CLOSED  # unreadable history: never open
        origin = _attention_origin(events[:index], status)
        if event.from_status != status.value or not can_transition(status, dst, event.reason, origin):
            return ApprovalEpoch.CLOSED
        if dst is TaskStatus.APPROVED and not _approves(events, index):
            return ApprovalEpoch.CLOSED
        epoch = _epoch_after(epoch, status, dst, origin)
        status = dst
    return epoch if status is record.status else ApprovalEpoch.CLOSED


# --- execution eligibility -----------------------------------------------------------------------------


class ExecutionDenial(StrEnum):
    SEPARATE_APPROVAL_REQUIRED = "separate_approval_required"  # this API does not judge/permit the action
    STATE_NOT_EXECUTABLE = "state_not_executable"
    NO_OPEN_EPOCH = "no_open_epoch"
    APPROVAL_STALE = "approval_stale"  # no approval, expired, or age unknowable
    DIGEST_MISMATCH = "digest_mismatch"  # design or configuration is not what was approved
    SCOPE_CHANGED = "scope_changed"  # allow/protected differ from the approved snapshot, or unreadable
    RECORD_UNVERIFIED = "record_unverified"  # event history and stored document do not agree


_ACTIONS: frozenset[str] = frozenset({"implement", "run_tests", "commit", "push", "open_pr"})


def _scope(value: object) -> tuple[str, ...] | None:
    """Same normalization as the config loader: sorted, de-duplicated. None when unusable."""
    if isinstance(value, str) or not isinstance(value, Sequence | set | frozenset):
        return None
    if not all(isinstance(item, str) for item in value):
        return None
    return tuple(sorted(set(value)))


def execution_approval_problem(
    record: TaskRecord,
    *,
    action: str,
    now: datetime,
    design_digest: str,
    config_digest: str,
    allow: Sequence[str] | None,
    protected: Sequence[str] | None,
) -> ExecutionDenial | None:
    """None only when ``action`` ("implement") may START now; otherwise the first failing check.

    Fixed order: action valid, action supported, record integrity, state, epoch, approval integrity/age,
    design digest, config digest, allow snapshot, protected snapshot. Record integrity is checked by
    verify_record(); only TaskRecordError is converted to RECORD_UNVERIFIED. ``config_digest``/
    ``allow``/``protected`` must come from the CURRENT config; pass None for allow/protected when
    it cannot be read (denied).
    Only ``implement`` can be eligible: every other known action returns SEPARATE_APPROVAL_REQUIRED,
    which means "this function does not permit it", not "ask the user again". It runs nothing.
    """
    if not isinstance(action, str) or action not in _ACTIONS:
        raise TaskRecordError("bad_action", "unknown action")
    if action != "implement":
        return ExecutionDenial.SEPARATE_APPROVAL_REQUIRED
    try:
        verify_record(record)
    except TaskRecordError:
        return ExecutionDenial.RECORD_UNVERIFIED
    if record.status is not TaskStatus.APPROVED:
        return ExecutionDenial.STATE_NOT_EXECUTABLE
    if approval_epoch(record) is not ApprovalEpoch.OPEN:
        return ExecutionDenial.NO_OPEN_EPOCH
    approval = record.approval
    if approval is None:
        return ExecutionDenial.APPROVAL_STALE
    # Integrity and age only: the digests are compared below, in the fixed order.
    if approval_problem(
        record, now=now, design_digest=approval.design_digest, config_digest=approval.config_digest
    ) is not None:
        return ExecutionDenial.APPROVAL_STALE
    if not isinstance(design_digest, str) or approval.design_digest != design_digest:
        return ExecutionDenial.DIGEST_MISMATCH
    if not isinstance(config_digest, str) or approval.config_digest != config_digest:
        return ExecutionDenial.DIGEST_MISMATCH
    current_allow, current_protected = _scope(allow), _scope(protected)
    if current_allow is None or current_allow != tuple(sorted(set(approval.allow))):
        return ExecutionDenial.SCOPE_CHANGED
    if current_protected is None or current_protected != tuple(sorted(set(approval.protected))):
        return ExecutionDenial.SCOPE_CHANGED
    return None


# --- verification -----------------------------------------------------------------------------------


def verify_record(record: TaskRecord) -> None:
    """Check the hash chain, then replay events against stored status, usage and approval.

    Raises TaskRecordError for every invalid or inconsistent record; never repairs anything.
    The parser/validator boundary intentionally normalizes malformed values to TaskRecordError.
    """
    events = record.events
    if not events:
        raise TaskRecordError("bad_chain", "a task has at least its created event")
    if len(events) > MAX_EVENTS:
        raise TaskRecordError("too_many_events", f"more than {MAX_EVENTS} events")
    prev = genesis_hash(record.repo, record.task_id)
    status = TaskStatus.REQUESTED
    reason: AttentionReason | None = None
    changed_at = record.created_at
    calls_total = rounds = unknown = 0
    by_kind: dict[str, int] = {}
    cost = 0.0
    approval_expected: str | None = None
    approval_event_at: str | None = None
    used_digests: set[str] = set()
    approving = False  # the previous event was an approval_recorded: only the approving transition may follow
    epoch = ApprovalEpoch.NONE
    previous_at: datetime | None = None
    for index, event in enumerate(events, start=1):
        if event.seq != index:
            raise TaskRecordError("bad_chain", f"event {index} has seq {event.seq}")
        if event.prev_hash != prev:
            raise TaskRecordError("bad_chain", f"event {index} does not follow event {index - 1}")
        if _event_hash(event.body()) != event.hash:
            raise TaskRecordError("bad_chain", f"event {index} hash does not match its content")
        prev = event.hash
        validate_event_data(event.type, event.data)
        moment = parse_ts(event.at)
        if previous_at is not None and moment < previous_at:  # equal timestamps are allowed
            raise TaskRecordError("clock_backwards", f"event {index} is earlier than event {index - 1}")
        previous_at = moment
        if index == 1:
            ok = (
                event.type == EventType.CREATED and event.from_status is None
                and event.to_status == TaskStatus.REQUESTED.value and event.reason is None
                and event.at == record.created_at
            )
            if not ok:
                raise TaskRecordError("bad_chain", "the first event must be the created event")
            continue
        if event.type == EventType.CREATED:
            raise TaskRecordError("bad_chain", "created may only be the first event")
        if approving and not (
            event.type == EventType.STATUS_CHANGED and event.to_status == TaskStatus.APPROVED.value
        ):
            raise TaskRecordError("inconsistent", f"event {index}: an approval must be followed by the approving transition")
        if event.type == EventType.STATUS_CHANGED:
            if event.from_status != status.value or event.to_status is None:
                raise TaskRecordError("bad_chain", f"event {index} does not start from the current status")
            origin = _attention_origin(events[: index - 1], status)
            try:
                check_transition(status, event.to_status, event.reason, origin)
            except InvalidTransition as exc:
                raise TaskRecordError("bad_transition", f"event {index}: {exc}") from exc
            if event.to_status == TaskStatus.APPROVED.value:
                # approve() writes approval_recorded and this transition together (same time, same actor);
                # anything else is a reused or missing approval.
                before = events[index - 2]
                if not (
                    approving and before.type == EventType.APPROVAL_RECORDED
                    and before.at == event.at and before.actor == event.actor
                ):
                    raise TaskRecordError("inconsistent", f"event {index}: approved without its own approval event")
                approving = False
            epoch = _epoch_after(epoch, status, TaskStatus(event.to_status), origin)
            if TaskStatus(event.to_status) in _ACTIVE and epoch is not ApprovalEpoch.OPEN:
                raise TaskRecordError(
                    "inconsistent", f"event {index}: {event.to_status} needs an open approval epoch"
                )
            status = TaskStatus(event.to_status)
            reason = None if event.reason is None else AttentionReason(event.reason)
            changed_at = event.at
            continue
        if event.from_status is not None or event.to_status is not None or event.reason is not None:
            raise TaskRecordError("bad_chain", f"event {index} must not carry a status change")
        if event.type == EventType.USAGE_RECORDED:
            calls_total += 1
            kind = event.data["kind"]
            by_kind[kind] = by_kind.get(kind, 0) + 1
            if event.data["cost_usd"] is None:
                unknown += 1
            else:
                cost = cost + event.data["cost_usd"]
                if not math.isfinite(cost):
                    raise TaskRecordError("bad_chain", "estimated cost overflowed")
            if event.data["review_round"]:
                rounds += 1
        elif event.type == EventType.APPROVAL_RECORDED:
            if status is not TaskStatus.AWAITING_USER:
                raise TaskRecordError("bad_chain", f"event {index}: approval outside awaiting_user")
            digest = event.data["approval_digest"]
            if digest in used_digests:
                raise TaskRecordError("inconsistent", f"event {index}: an approval record was used twice")
            used_digests.add(digest)
            approval_expected = digest
            approval_event_at = event.at
            approving = True
    if approving:
        raise TaskRecordError("inconsistent", "the last event is an approval without the approving transition")
    usage = record.usage
    checks = (
        (record.status == status, "status"),
        (record.attention_reason == reason, "attention_reason"),
        (record.status_changed_at == changed_at, "status_changed_at"),
        (usage.calls_total == calls_total, "calls_total"),
        (dict(usage.calls_by_kind) == by_kind, "calls_by_kind"),
        (usage.review_rounds_used == rounds, "review_rounds_used"),
        (usage.unknown_cost_calls == unknown, "unknown_cost_calls"),
        (usage.estimated_cost_usd == cost, "estimated_cost_usd"),
        (usage.started_at == parse_ts(record.created_at), "usage.started_at"),
    )
    for ok, name in checks:
        if not ok:
            raise TaskRecordError("inconsistent", f"{name} is not what the events produce")
    if record.approval is None:
        if approval_expected is not None:
            raise TaskRecordError("inconsistent", "an approval was recorded but the document has none")
    else:
        if approval_expected != approval_digest(record.approval):
            raise TaskRecordError("inconsistent", "the approval does not match the recorded approval event")
        if limits_to_dict(record.approval.limits) != limits_to_dict(record.limits):
            raise TaskRecordError("inconsistent", "the approval limits differ from the task limits")
        if record.approval.approved_at != approval_event_at:
            raise TaskRecordError("inconsistent", "approved_at differs from the approval event time")
    if status in _REQUIRES_APPROVAL and record.approval is None:
        raise TaskRecordError("inconsistent", f"{status.value} requires an approval")


def check_append_only(old: TaskRecord, new: TaskRecord) -> None:
    """``new`` may only add events: identity and limits stay, old events are unchanged."""
    same = (
        new.repo == old.repo and new.task_id == old.task_id and new.issue == old.issue
        and new.created_at == old.created_at
        and limits_to_dict(new.limits) == limits_to_dict(old.limits)
    )
    if not same:
        raise TaskRecordError("not_append_only", "the identity or the limits of a task cannot change")
    if len(new.events) < len(old.events) or new.events[: len(old.events)] != old.events:
        raise TaskRecordError("not_append_only", "existing events were changed or removed")


def same_document(first: TaskRecord, second: TaskRecord) -> bool:
    """True when both serialize to the same content (compares data, not object identity)."""
    return record_to_dict(first) == record_to_dict(second)


# --- document <-> bytes ------------------------------------------------------------------------------


def record_to_dict(record: TaskRecord) -> dict[str, Any]:
    return {
        "schema": SCHEMA_VERSION,
        "repo": record.repo,
        "task_id": record.task_id,
        "issue": record.issue,
        "created_at": record.created_at,
        "status": record.status.value,
        "attention_reason": None if record.attention_reason is None else record.attention_reason.value,
        "status_changed_at": record.status_changed_at,
        "budget": {
            "cost_is_estimate": True,  # a client-side estimate, never a billing fact
            "limits": limits_to_dict(record.limits),
            "usage": usage_to_dict(record.usage),
        },
        "approval": None if record.approval is None else approval_to_dict(record.approval),
        "events": [event.to_dict() for event in record.events],
    }


_TOP_KEYS = frozenset(
    {"schema", "repo", "task_id", "issue", "created_at", "status", "attention_reason",
     "status_changed_at", "budget", "approval", "events"}
)


def record_from_dict(value: object) -> TaskRecord:
    """Structural validation only; call verify_record for the chain and the replay."""
    if not isinstance(value, dict):
        raise TaskRecordError("bad_field", "the document must be an object")
    schema = value.get("schema")
    if not _is_int(schema):
        raise TaskRecordError("bad_schema", "schema must be an integer")
    if schema > SCHEMA_VERSION:
        raise TaskRecordError("future_schema", f"schema {schema} is newer than {SCHEMA_VERSION}")
    if schema != SCHEMA_VERSION:
        raise TaskRecordError("bad_schema", f"unsupported schema {schema}")
    data = _keys(value, "document", _TOP_KEYS)
    budget = _keys(data["budget"], "budget", frozenset({"cost_is_estimate", "limits", "usage"}))
    if budget["cost_is_estimate"] is not True:
        raise TaskRecordError("bad_field", "cost_is_estimate must be true")
    try:
        status = TaskStatus(data["status"])
        reason = None if data["attention_reason"] is None else AttentionReason(data["attention_reason"])
    except (ValueError, TypeError):
        raise TaskRecordError("bad_field", "unknown status or attention reason") from None
    events_raw = data["events"]
    if not isinstance(events_raw, list):
        raise TaskRecordError("bad_field", "events must be a list")
    if len(events_raw) > MAX_EVENTS:
        raise TaskRecordError("too_many_events", f"more than {MAX_EVENTS} events")
    parse_ts(data["created_at"])
    parse_ts(data["status_changed_at"])
    return TaskRecord(
        repo=validate_repo(data["repo"]),
        task_id=validate_task_id(data["task_id"]),
        issue=_int(data["issue"], "issue", minimum=1),
        created_at=data["created_at"],
        status=status,
        attention_reason=reason,
        status_changed_at=data["status_changed_at"],
        limits=limits_from_dict(budget["limits"]),
        usage=usage_from_dict(budget["usage"]),
        approval=None if data["approval"] is None else approval_from_dict(data["approval"]),
        events=tuple(_event_from_dict(item) for item in events_raw),
    )


def dumps(record: TaskRecord) -> bytes:
    """The file content: readable, sorted, ASCII, one trailing newline. Refuses oversize documents."""
    text = json.dumps(record_to_dict(record), sort_keys=True, indent=2, ensure_ascii=True, allow_nan=False)
    data = (text + "\n").encode("ascii")
    if len(data) > MAX_FILE_BYTES:
        raise TaskRecordError("too_large", f"the document would be {len(data)} bytes (limit {MAX_FILE_BYTES})")
    return data


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise TaskRecordError("duplicate_key", repr(key)[:40])
        result[key] = value
    return result


def _reject_constant(name: str) -> Any:
    raise TaskRecordError("bad_number", f"{name} is not allowed")


def _parse_int(text: str) -> int:
    try:
        number = int(text)
    except ValueError as exc:  # also raised for an absurdly long digit string
        raise TaskRecordError("bad_number", "unreadable integer") from exc
    if abs(number) > MAX_SAFE_INT:
        raise TaskRecordError("bad_number", "integer outside +-(2^53-1)")
    return number


def _parse_float(text: str) -> float:
    number = float(text)
    if not math.isfinite(number):
        raise TaskRecordError("bad_number", "float is not finite")
    return number


def parse_json_strict(data: bytes, *, max_bytes: int | None = None) -> object:
    """Bytes -> JSON value: UTF-8 only, no duplicate keys, no NaN/Infinity, ints within +-(2^53-1).

    ``max_bytes`` defaults to the current ``MAX_FILE_BYTES`` (read at call time, not at import)."""
    if not isinstance(data, (bytes, bytearray)):
        raise TaskRecordError("bad_json", "the document must be given as bytes")
    limit = MAX_FILE_BYTES if max_bytes is None else max_bytes
    if len(data) > limit:
        raise TaskRecordError("too_large", f"{len(data)} bytes (limit {limit})")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise TaskRecordError("bad_utf8", str(exc)[:60]) from exc
    try:
        return json.loads(
            text,
            object_pairs_hook=_no_duplicate_keys,
            parse_constant=_reject_constant,
            parse_int=_parse_int,
            parse_float=_parse_float,
        )
    except TaskRecordError:
        raise
    except (ValueError, RecursionError) as exc:
        raise TaskRecordError("bad_json", str(exc)[:60]) from exc


def loads(data: bytes) -> TaskRecord:
    """Bytes -> a verified TaskRecord, or TaskRecordError."""
    record = record_from_dict(parse_json_strict(data))
    verify_record(record)
    return record


Mutation = Callable[[TaskRecord], TaskRecord]
