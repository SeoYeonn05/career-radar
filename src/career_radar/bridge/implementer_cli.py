"""Safe inspection CLI for the Issue #15 local implementer.

Planning and read-only validation are available. Actual execution remains fail-closed until
Task Record v2 lifecycle, action-specific eligibility, signer custody, container isolation,
and separate first activation approval.
"""
from __future__ import annotations

import argparse
import json
import secrets
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Sequence

from career_radar.bridge.approval_binding import ExecutionScopeV2
from career_radar.bridge.approval_intent_store import (
    ApprovalIntentError,
    ApprovalIntentRecord,
    ApprovalIntentStore,
)
from career_radar.bridge.execution_budget import LimitsV2
from career_radar.bridge.execution_store import ExecutionStoreError, TaskExecutionStore
from career_radar.bridge.local_approval import ApprovalPlan, ApprovalPromptError, request_local_approval
from career_radar.bridge.nonce_ledger import NonceEntry, NonceLedger, NonceLedgerError
from career_radar.bridge.workspace import WorkspaceError, WorkspaceSpec, verify_workspace
from career_radar.bridge.task_store import TaskStore
from career_radar.bridge.task_store_adapter import inspect_task_execution_binding


class CliError(RuntimeError):
    """The supplied plan or requested CLI operation is invalid or unavailable."""


@dataclass(frozen=True)
class TaskPlanDocument:
    task_id: str
    title: str
    scope: ExecutionScopeV2
    limits: LimitsV2
    expires_at: datetime
    risk_notice: str


def _single_line(value: object, name: str) -> str:
    if not isinstance(value, str) or not value.strip() or value.strip() != value or "\n" in value or "\r" in value:
        raise CliError(f"{name} must be a non-empty single line")
    return value


def load_plan(path: Path) -> TaskPlanDocument:
    try:
        target = path.resolve(strict=True)
        if not target.is_file() or target.stat().st_size > 256_000:
            raise CliError("plan must be a regular file no larger than 256 KB")
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CliError("could not read a valid UTF-8 JSON plan") from exc
    if not isinstance(data, dict) or set(data) != {"task_id", "title", "scope", "limits", "expires_at", "risk_notice"}:
        raise CliError("plan fields do not match the supported schema")
    task_id = _single_line(data["task_id"], "task_id")
    title = _single_line(data["title"], "title")
    risk_notice = _single_line(data["risk_notice"], "risk_notice")
    scope_data = data["scope"]
    if not isinstance(scope_data, dict):
        raise CliError("scope must be an object")
    expected_scope = set(ExecutionScopeV2.__dataclass_fields__)
    if set(scope_data) != expected_scope:
        raise CliError("scope fields do not match the approval-binding schema")
    values = dict(scope_data)
    for key in ("allow", "protected", "mount_policy", "allowed_env_names", "allowed_actions"):
        if not isinstance(values[key], list):
            raise CliError(f"scope.{key} must be an array")
        values[key] = tuple(values[key])
    if not isinstance(values["test_commands"], list):
        raise CliError("scope.test_commands must be an array")
    values["test_commands"] = tuple(
        tuple(command) if isinstance(command, list) else command for command in values["test_commands"]
    )
    if values["task_id"] != task_id:
        raise CliError("plan task_id and scope task_id differ")
    try:
        scope = ExecutionScopeV2(**values)
        if not {"implement", "run_tests"}.issubset(scope.allowed_actions):
            raise CliError("task approval must bind both implement and run_tests actions")
        limits = LimitsV2(**data["limits"])
        if scope.limits_digest != limits.digest():
            raise CliError("scope.limits_digest does not match the canonical LimitsV2 policy digest")
        expiry = datetime.fromisoformat(data["expires_at"])
    except (TypeError, ValueError) as exc:
        raise CliError("plan scope, limits, or expiry is invalid") from exc
    if expiry.tzinfo is None or expiry.utcoffset() is None:
        raise CliError("expires_at must be timezone-aware")
    return TaskPlanDocument(task_id, title, scope, limits, expiry, risk_notice)


def _plan_summary(plan: TaskPlanDocument) -> dict:
    return {
        "task_id": plan.task_id,
        "title": plan.title,
        "repository": plan.scope.repository,
        "workspace": plan.scope.workspace,
        "branch": plan.scope.branch,
        "base_branch": plan.scope.base_branch,
        "base_sha": plan.scope.base_sha,
        "scope_digest": plan.scope.digest(),
        "allow": list(plan.scope.allow),
        "protected": list(plan.scope.protected),
        "test_commands": [list(x) for x in plan.scope.test_commands],
        "container_image_digest": plan.scope.container_image_digest,
        "network_policy": plan.scope.network_policy,
        "claude_network_policy": plan.scope.claude_network_policy,
        "mount_policy": list(plan.scope.mount_policy),
        "allowed_env_names": list(plan.scope.allowed_env_names),
        "allowed_actions": list(plan.scope.allowed_actions),
        "limits_digest": plan.limits.digest(),
        "limits": {
            "max_calls_total": plan.limits.max_calls_total,
            "design_review_rounds": plan.limits.max_design_review_rounds,
            "implementation_review_rounds": plan.limits.max_implementation_review_rounds,
            "repair_attempts": plan.limits.max_repair_attempts,
            "max_elapsed_seconds": plan.limits.max_elapsed_seconds,
            "max_call_budget_usd": plan.limits.max_call_budget_usd,
            "estimated_cost_stop_usd": plan.limits.estimated_cost_stop_usd,
            "block_on_unknown_cost": plan.limits.block_on_unknown_cost,
        },
        "expires_at": plan.expires_at.isoformat(),
        "risk_notice": plan.risk_notice,
    }


def _task_binding(plan: TaskPlanDocument, store_dir: Path):
    """Read the current authoritative PR-B Task Record binding."""
    return inspect_task_execution_binding(
        TaskStore(store_dir),
        record_id=plan.scope.task_record_id,
        scope=plan.scope,
        now=datetime.now().astimezone(),
    )


def _require_open_approval(binding) -> None:
    if (
        binding.task_status != "approved"
        or binding.approval_epoch != "open"
        or binding.approval_digest is None
        or binding.implementation_denial is not None
    ):
        reason = binding.implementation_denial or "approval_epoch_not_open"
        raise CliError(f"Task Record approval is not currently eligible: {reason}")


def _task_binding_identity(binding) -> tuple:
    return (
        binding.repository.casefold(),
        binding.task_record_id,
        binding.issue,
        binding.task_status,
        binding.approval_epoch,
        binding.approval_digest,
        binding.scope_digest,
        binding.execution_key,
    )


def _workspace_identity(report) -> tuple:
    return (str(report.root), report.repository.casefold(), report.branch, report.head_sha)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="career-radar-implementer",
        description="Issue #15 safe task inspection and execution controls",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    inspect = sub.add_parser("inspect-plan", help="validate and display a task plan without executing it")
    inspect.add_argument("plan", type=Path)
    dry = sub.add_parser("dry-run", help="validate the plan and verify its exact clean workspace")
    dry.add_argument("plan", type=Path)
    budget = sub.add_parser("budget-status", help="show persisted task budget counters")
    budget.add_argument("task_id")
    budget.add_argument("--store", type=Path, required=True)
    workspace = sub.add_parser("workspace-check", help="read-only verification of task workspace identity")
    workspace.add_argument("--root", type=Path, required=True)
    workspace.add_argument("--repository", required=True)
    workspace.add_argument("--branch", required=True)
    workspace.add_argument("--base-sha", required=True)

    task_inspect = sub.add_parser("task-inspect", help="read-only inspection of the PR-B Task Store execution gate")
    task_inspect.add_argument("plan", type=Path)
    task_inspect.add_argument("--task-store", type=Path, required=True)
    approve = sub.add_parser("approve-intent", help="record a local TTY approval intent (does not enable execution)")
    approve.add_argument("plan", type=Path)
    approve.add_argument("--store-dir", type=Path, required=True)
    approve.add_argument("--task-store", type=Path, required=True)
    reconcile = sub.add_parser("reconcile-unknown", help="mark an orphaned call cost unknown; blocks further Claude calls")
    reconcile.add_argument("task_id")
    reconcile.add_argument("call_id")
    reconcile.add_argument("--store", type=Path, required=True)
    execute = sub.add_parser("execute", help="run an approved task (currently disabled by safety gates)")
    execute.add_argument("plan", type=Path)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "inspect-plan":
            plan = load_plan(args.plan)
            print(json.dumps({"valid": True, "execution_enabled": False, "plan": _plan_summary(plan)}, indent=2))
            return 0
        if args.command == "dry-run":
            plan = load_plan(args.plan)
            now = datetime.now().astimezone()
            if now >= plan.expires_at:
                raise CliError("plan approval window has expired")
            report = verify_workspace(
                WorkspaceSpec(Path(plan.scope.workspace), plan.scope.repository, plan.scope.branch, plan.scope.base_sha)
            )
            print(json.dumps({
                "dry_run": True,
                "workspace_verified": report.clean,
                "execution_enabled": False,
                "plan": _plan_summary(plan),
            }, indent=2))
            return 0
        if args.command == "budget-status":
            snapshot = TaskExecutionStore(args.store).snapshot(args.task_id)
            print(json.dumps({
                "task_id": snapshot.task_id,
                "calls_total": snapshot.usage.calls_total,
                "calls_by_kind": dict(snapshot.usage.calls_by_kind),
                "design_review_rounds_used": snapshot.usage.design_review_rounds_used,
                "implementation_review_rounds_used": snapshot.usage.implementation_review_rounds_used,
                "repair_attempts_used": snapshot.usage.repair_attempts_used,
                "estimated_cost_usd": snapshot.usage.estimated_cost_usd,
                "unknown_cost_calls": snapshot.usage.unknown_cost_calls,
                "started_at": snapshot.usage.started_at.isoformat(),
                "deadline_at": snapshot.usage.deadline_at.isoformat(),
                "pending_calls": [call for call, kind in snapshot.pending_calls],
            }, indent=2))
            return 0
        if args.command == "workspace-check":
            report = verify_workspace(WorkspaceSpec(args.root, args.repository, args.branch, args.base_sha))
            print(json.dumps({
                "verified": True,
                "root": str(report.root),
                "repository": report.repository,
                "branch": report.branch,
                "head_sha": report.head_sha,
                "clean": report.clean,
            }, indent=2))
            return 0
        if args.command == "task-inspect":
            plan = load_plan(args.plan)
            binding = inspect_task_execution_binding(
                TaskStore(args.task_store),
                record_id=plan.scope.task_record_id,
                scope=plan.scope,
                now=datetime.now().astimezone(),
            )
            print(json.dumps({
                "task_record": {
                    "repository": binding.repository,
                    "task_record_id": binding.task_record_id,
                    "issue": binding.issue,
                    "status": binding.task_status,
                    "approval_epoch": binding.approval_epoch,
                    "approval_digest": binding.approval_digest,
                    "schema_version": binding.schema_version,
                },
                "execution_key": binding.execution_key,
                "scope_digest": binding.scope_digest,
                "implementation_denial": binding.implementation_denial,
                "additional_actions_not_authorized_by_pr_b": list(binding.additional_actions),
                "execution_permitted": binding.execution_permitted,
                "blockers": list(binding.blockers),
            }, indent=2))
            return 0
        if args.command == "approve-intent":
            plan = load_plan(args.plan)
            now = datetime.now().astimezone()
            if now >= plan.expires_at:
                raise CliError("plan approval window has expired")

            pre_binding = _task_binding(plan, args.task_store)
            _require_open_approval(pre_binding)
            workspace_spec = WorkspaceSpec(
                Path(plan.scope.workspace), plan.scope.repository, plan.scope.branch, plan.scope.base_sha
            )
            pre_workspace = verify_workspace(workspace_spec)
            if not pre_workspace.clean:
                raise CliError("approved workspace is not clean")

            approval_plan = ApprovalPlan(
                task_id=plan.task_id, task_record_id=plan.scope.task_record_id,
                title=plan.title, repository=plan.scope.repository,
                branch=plan.scope.branch, base_sha=plan.scope.base_sha, scope_digest=plan.scope.digest(),
                expires_at=plan.expires_at, actions=plan.scope.allowed_actions,
                risk_notice="Claude host process has CLI authentication and unrestricted network; tool limits are not OS isolation.",
                design_digest=plan.scope.design_digest, allow_paths=plan.scope.allow,
                protected_paths=plan.scope.protected, test_commands=plan.scope.test_commands,
                container_image_digest=plan.scope.container_image_digest,
                test_network_policy=plan.scope.network_policy, claude_network_policy=plan.scope.claude_network_policy,
                mount_policy=plan.scope.mount_policy, allowed_env_names=plan.scope.allowed_env_names,
                limits_summary=(
                    f"calls <= {plan.limits.max_calls_total}",
                    f"design review {plan.limits.max_design_review_rounds}",
                    f"implementation review {plan.limits.max_implementation_review_rounds}",
                    f"repairs {plan.limits.max_repair_attempts}", f"{plan.limits.max_elapsed_seconds} seconds",
                    f"${plan.limits.max_call_budget_usd:g}/call",
                    f"${plan.limits.estimated_cost_stop_usd:g} estimated-cost stop",
                ),
                approval_epoch=pre_binding.approval_epoch,
                approval_digest=pre_binding.approval_digest,
            )
            intent = request_local_approval(approval_plan, stdin=sys.stdin, stdout=sys.stdout, now=now)
            if intent is None:
                print("approval cancelled")
                return 1

            # The user may leave the prompt open while the Workspace or Task Record changes.
            after_prompt = datetime.now().astimezone()
            if after_prompt >= plan.expires_at:
                raise CliError("plan approval window expired during the TTY prompt")
            post_workspace = verify_workspace(workspace_spec)
            if not post_workspace.clean or _workspace_identity(post_workspace) != _workspace_identity(pre_workspace):
                raise CliError("Workspace changed during TTY approval; no intent was recorded")
            post_binding = _task_binding(plan, args.task_store)
            _require_open_approval(post_binding)
            if _task_binding_identity(post_binding) != _task_binding_identity(pre_binding):
                raise CliError("Task Record approval changed during TTY approval; no intent was recorded")

            execution_id = secrets.token_urlsafe(24)
            NonceLedger(args.store_dir / "nonce-ledger.jsonl").consume(
                NonceEntry(intent.nonce, intent.task_id, intent.scope_digest, execution_id)
            )
            record = ApprovalIntentRecord(
                intent.task_id,
                intent.scope_digest,
                intent.nonce,
                execution_id,
                intent.approved_at,
                intent.expires_at,
                approval_plan.actions,
                task_record_id=pre_binding.task_record_id,
                approval_epoch=pre_binding.approval_epoch,
                approval_digest=pre_binding.approval_digest,
                execution_key=pre_binding.execution_key,
            )
            saved = ApprovalIntentStore(args.store_dir / "approval-intents").save_once(record)
            print(json.dumps({
                "approval_intent_recorded": True,
                "execution_permitted": False,
                "signer_status": "pending_spike_3",
                "task_record_id": pre_binding.task_record_id,
                "approval_epoch": pre_binding.approval_epoch,
                "approval_digest": pre_binding.approval_digest,
                "task_id": intent.task_id,
                "execution_id": execution_id,
                "record": str(saved),
            }, indent=2))
            return 0
        if args.command == "reconcile-unknown":
            if not getattr(sys.stdin, "isatty", lambda: False)() or not getattr(sys.stdout, "isatty", lambda: False)():
                raise CliError("reconciling an unknown-cost call requires an interactive TTY")
            phrase = f"MARK UNKNOWN {args.task_id} {args.call_id}"
            sys.stdout.write(
                "This records the interrupted call as UNKNOWN COST and permanently blocks further Claude calls "
                "for this task under the current budget policy.\\n"
                f"Type exactly {phrase} to continue: "
            )
            sys.stdout.flush()
            if sys.stdin.readline().rstrip("\\r\\n") != phrase:
                print("reconciliation cancelled")
                return 1
            snapshot = TaskExecutionStore(args.store).mark_call_unknown(
                args.task_id, args.call_id, datetime.now().astimezone()
            )
            print(json.dumps({
                "call_marked_unknown": True,
                "future_claude_calls_blocked": bool(snapshot.usage.unknown_cost_calls),
                "task_id": snapshot.task_id,
                "unknown_cost_calls": snapshot.usage.unknown_cost_calls,
                "pending_calls": [call for call, kind in snapshot.pending_calls],
            }, indent=2))
            return 0
        if args.command == "execute":
            raise CliError(
                "execution is disabled until Task Record v2 lifecycle and action-specific eligibility, signer/runtime verification, host-risk acceptance, "
                "and first write-mode activation"
            )
    except (
        CliError,
        ExecutionStoreError,
        ApprovalIntentError,
        NonceLedgerError,
        ApprovalPromptError,
        WorkspaceError,
        ValueError,
        OSError,
    ) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
