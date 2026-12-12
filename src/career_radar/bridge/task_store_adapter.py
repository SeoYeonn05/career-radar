"""Read-only binding between PR-B Task Store records and Issue #15 execution state.

Schema-v1 Task Records remain read-only. This adapter derives an execution-store key from the
verified Task Record approval epoch and the independently approved v2 execution scope. It never
changes a Task Record, grants execution permission, or broadens PR-B's action eligibility API.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime

from career_radar.bridge.approval_binding import ExecutionScopeV2
from career_radar.bridge.task_record import (
    ApprovalEpoch,
    ExecutionDenial,
    TaskRecordError,
    approval_digest,
    approval_epoch,
    execution_approval_problem,
    verify_record,
)
from career_radar.bridge.task_store import TaskStore, TaskStoreError


class TaskBindingError(ValueError):
    """A verified Task Record cannot be safely bound to the requested execution scope."""


@dataclass(frozen=True)
class TaskExecutionBinding:
    """An inspection result and stable sidecar key, never an execution authorization."""

    repository: str
    task_record_id: int
    issue: int
    task_status: str
    approval_epoch: str
    approval_digest: str | None
    scope_digest: str
    execution_key: str
    implementation_denial: str | None
    additional_actions: tuple[str, ...]
    schema_version: int = 1
    execution_permitted: bool = False

    @property
    def blockers(self) -> tuple[str, ...]:
        items: list[str] = []
        if self.implementation_denial is not None:
            items.append(f"implement:{self.implementation_denial}")
        items.append("task_record_v1_read_only")
        if self.additional_actions:
            items.append("separate_action_eligibility_required:" + ",".join(self.additional_actions))
        items.append("signer_runtime_and_activation_gates_not_satisfied")
        return tuple(items)


def _aware(now: datetime) -> None:
    if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
        raise TaskBindingError("now must be timezone-aware")


def inspect_task_execution_binding(
    store: TaskStore,
    *,
    record_id: int,
    scope: ExecutionScopeV2,
    now: datetime,
) -> TaskExecutionBinding:
    """Load and verify one PR-B task, then derive an approval-epoch-scoped v2 sidecar key.

    The PR-B record is deliberately read-only here. A v1 record cannot supply the three distinct
    v2 round counters, so even an otherwise eligible implementation is not executable through
    this adapter. Its state and approval are still checked using PR-B's authoritative API.
    """
    _aware(now)
    if not isinstance(record_id, int) or isinstance(record_id, bool) or record_id < 1:
        raise TaskBindingError("record_id must be a positive integer")
    if not isinstance(scope, ExecutionScopeV2):
        raise TaskBindingError("scope must be an ExecutionScopeV2")
    if record_id != scope.task_record_id:
        raise TaskBindingError("record_id differs from the Task Record ID bound into the approved scope")
    if not isinstance(store, TaskStore):
        raise TaskBindingError("store must be a TaskStore")

    try:
        record = store.load_task(scope.repository, record_id)
        verify_record(record)
    except TaskStoreError as exc:
        raise TaskBindingError(f"Task Store lookup failed: {exc.reason}") from exc
    except TaskRecordError as exc:
        raise TaskBindingError(f"Task Record is not verifiable: {exc.reason}") from exc

    if record.repo.casefold() != scope.repository.casefold():
        raise TaskBindingError("Task Record repository differs from the approved execution scope")

    epoch = approval_epoch(record)
    approval_hash = approval_digest(record.approval) if record.approval is not None else None

    denial: ExecutionDenial | None
    try:
        denial = execution_approval_problem(
            record,
            action="implement",
            now=now,
            design_digest=f"sha256:{scope.design_digest}",
            config_digest=f"sha256:{scope.config_digest}",
            allow=scope.allow,
            protected=scope.protected,
        )
    except TaskRecordError as exc:
        raise TaskBindingError(f"PR-B execution eligibility check failed: {exc.reason}") from exc

    # PR-B currently permits only the initial "implement" eligibility check. These additional
    # actions must remain denied by a later action-specific policy; an allow-list alone is not
    # authorization to run tests or publish changes.
    additional_actions = tuple(
        action for action in scope.allowed_actions if action != "implement"
    )

    key_payload = {
        "schema": 2,
        "repository": record.repo.casefold(),
        "task_record_id": record.task_id,
        "issue": record.issue,
        "approval_digest": approval_hash,
        "approval_epoch": epoch.value,
        "execution_scope_digest": scope.digest(),
    }
    canonical = json.dumps(key_payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    key_digest = hashlib.sha256(canonical.encode("ascii")).hexdigest()

    return TaskExecutionBinding(
        repository=record.repo,
        task_record_id=record.task_id,
        issue=record.issue,
        task_status=record.status.value,
        approval_epoch=epoch.value,
        approval_digest=approval_hash,
        scope_digest=scope.digest(),
        execution_key=f"cr-exec-v2-{key_digest}",
        implementation_denial=None if denial is None else denial.value,
        additional_actions=additional_actions,
    )
