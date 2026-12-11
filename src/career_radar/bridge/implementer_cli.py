from __future__ import annotations
import argparse
import json
import sys
import secrets
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Sequence

from career_radar.bridge.execution_budget import LimitsV2
from career_radar.bridge.execution_store import ExecutionStoreError, TaskExecutionStore
from career_radar.bridge.workspace import WorkspaceSpec, verify_workspace
from career_radar.bridge.approval_binding import ExecutionScopeV2
from career_radar.bridge.approval_intent_store import ApprovalIntentError, ApprovalIntentRecord, ApprovalIntentStore
from career_radar.bridge.local_approval import ApprovalPlan, ApprovalPromptError, request_local_approval
from career_radar.bridge.nonce_ledger import NonceEntry, NonceLedger, NonceLedgerError
class CliError(RuntimeError): pass
@dataclass(frozen=True)
class TaskPlanDocument:
    task_id:str; title:str; scope:ExecutionScopeV2; limits:LimitsV2; expires_at:datetime; risk_notice:str

def _single_line(value,name):
    if not isinstance(value,str) or not value.strip() or value.strip()!=value or "\n" in value or "\r" in value:
        raise CliError(f"{name} must be a non-empty single line")
    return value

def load_plan(path:Path)->TaskPlanDocument:
    try:
        target=path.resolve(strict=True)
        if not target.is_file() or target.stat().st_size>256_000: raise CliError("plan must be a regular file no larger than 256 KB")
        data=json.loads(target.read_text(encoding="utf-8"))
    except (OSError,UnicodeDecodeError,json.JSONDecodeError) as exc: raise CliError("could not read valid UTF-8 JSON plan") from exc
    if not isinstance(data,dict) or set(data)!={"task_id","title","scope","limits","expires_at","risk_notice"}:
        raise CliError("plan fields do not match supported schema")
    task_id=_single_line(data["task_id"],"task_id"); title=_single_line(data["title"],"title")
    risk=_single_line(data["risk_notice"],"risk_notice"); raw=data["scope"]
    if not isinstance(raw,dict) or set(raw)!=set(ExecutionScopeV2.__dataclass_fields__): raise CliError("scope fields do not match approval-binding schema")
    values=dict(raw)
    for key in ("allow","protected","mount_policy","allowed_env_names","allowed_actions"):
        if not isinstance(values[key],list): raise CliError(f"scope.{key} must be an array")
        values[key]=tuple(values[key])
    if not isinstance(values["test_commands"],list): raise CliError("scope.test_commands must be an array")
    values["test_commands"]=tuple(tuple(x) if isinstance(x,list) else x for x in values["test_commands"])
    if values["task_id"]!=task_id: raise CliError("plan and scope task_id differ")
    try:
        scope=ExecutionScopeV2(**values); limits=LimitsV2(**data["limits"]); expiry=datetime.fromisoformat(data["expires_at"])
    except (TypeError,ValueError) as exc: raise CliError("plan scope, limits, or expiry is invalid") from exc
    if expiry.tzinfo is None or expiry.utcoffset() is None: raise CliError("expires_at must be timezone-aware")
    return TaskPlanDocument(task_id,title,scope,limits,expiry,risk)

def _plan_summary(plan:TaskPlanDocument)->dict:
    return {"task_id":plan.task_id,"title":plan.title,"repository":plan.scope.repository,"workspace":plan.scope.workspace,
    "branch":plan.scope.branch,"base_branch":plan.scope.base_branch,"base_sha":plan.scope.base_sha,
    "scope_digest":plan.scope.digest(),"allow":list(plan.scope.allow),"protected":list(plan.scope.protected),
    "test_commands":[list(x) for x in plan.scope.test_commands],"container_image_digest":plan.scope.container_image_digest,
    "network_policy":plan.scope.network_policy,"mount_policy":list(plan.scope.mount_policy),
    "allowed_env_names":list(plan.scope.allowed_env_names),"allowed_actions":list(plan.scope.allowed_actions),
    "limits":{"max_calls_total":plan.limits.max_calls_total,"design_review_rounds":plan.limits.max_design_review_rounds,
    "implementation_review_rounds":plan.limits.max_implementation_review_rounds,"repair_attempts":plan.limits.max_repair_attempts,
    "max_elapsed_seconds":plan.limits.max_elapsed_seconds,"max_call_budget_usd":plan.limits.max_call_budget_usd,
    "estimated_cost_stop_usd":plan.limits.estimated_cost_stop_usd,"block_on_unknown_cost":plan.limits.block_on_unknown_cost},
    "expires_at":plan.expires_at.isoformat(),"risk_notice":plan.risk_notice}

def build_parser():
    parser=argparse.ArgumentParser(prog="career-radar-implementer",description="Issue #15 safe task inspection and execution controls")
    sub=parser.add_subparsers(dest="command",required=True)
    x=sub.add_parser("inspect-plan",help="validate and display a task plan without executing"); x.add_argument("plan",type=Path)
    x=sub.add_parser("dry-run",help="validate plan and verify exact clean workspace"); x.add_argument("plan",type=Path)
    x=sub.add_parser("budget-status",help="show persisted task budget counters"); x.add_argument("task_id"); x.add_argument("--store",type=Path,required=True)
    x=sub.add_parser("workspace-check",help="read-only task workspace verification")
    x.add_argument("--root",type=Path,required=True); x.add_argument("--repository",required=True); x.add_argument("--branch",required=True); x.add_argument("--base-sha",required=True)
    x=sub.add_parser("execute",help="run an approved task (disabled by safety gates)"); x.add_argument("plan",type=Path)
    return parser

def main(argv:Sequence[str]|None=None)->int:
    args=build_parser().parse_args(argv)
    try:
        if args.command=="inspect-plan":
            plan=load_plan(args.plan); print(json.dumps({"valid":True,"execution_enabled":False,"plan":_plan_summary(plan)},indent=2)); return 0
        if args.command=="dry-run":
            plan=load_plan(args.plan); now=datetime.now().astimezone()
            if now>=plan.expires_at: raise CliError("plan approval window has expired")
            report=verify_workspace(WorkspaceSpec(Path(plan.scope.workspace),plan.scope.repository,plan.scope.branch,plan.scope.base_sha))
            print(json.dumps({"dry_run":True,"workspace_verified":report.clean,"execution_enabled":False,"plan":_plan_summary(plan)},indent=2)); return 0
        if args.command=="budget-status":
            s=TaskExecutionStore(args.store).snapshot(args.task_id)
            print(json.dumps({"task_id":s.task_id,"calls_total":s.usage.calls_total,"calls_by_kind":dict(s.usage.calls_by_kind),
            "design_review_rounds_used":s.usage.design_review_rounds_used,"implementation_review_rounds_used":s.usage.implementation_review_rounds_used,
            "repair_attempts_used":s.usage.repair_attempts_used,"estimated_cost_usd":s.usage.estimated_cost_usd,
            "unknown_cost_calls":s.usage.unknown_cost_calls,"started_at":s.usage.started_at.isoformat(),
            "deadline_at":s.usage.deadline_at.isoformat(),"pending_calls":[n for n,k in s.pending_calls]},indent=2)); return 0
        if args.command=="workspace-check":
            r=verify_workspace(WorkspaceSpec(args.root,args.repository,args.branch,args.base_sha))
            print(json.dumps({"verified":True,"root":str(r.root),"repository":r.repository,"branch":r.branch,"head_sha":r.head_sha,"clean":r.clean},indent=2)); return 0
        if args.command=="execute":
            raise CliError("execution disabled until PR-B integration, signer/runtime verification, host-risk acceptance, and first write-mode activation")
    except (CliError,ExecutionStoreError,ValueError,OSError) as exc:
        print(f"error: {exc}",file=sys.stderr); return 2
    return 2

if __name__=="__main__": raise SystemExit(main())
