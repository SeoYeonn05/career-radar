"""Explicit local TTY approval prompts for a frozen task plan."""
from __future__ import annotations
import secrets
from dataclasses import dataclass
from datetime import datetime
import re
from typing import Callable,TextIO

class ApprovalPromptError(RuntimeError):
    """A local interactive approval cannot safely be requested."""

@dataclass(frozen=True)
class ApprovalPlan:
    task_id:str; task_record_id:int; title:str; repository:str; branch:str; base_sha:str; scope_digest:str
    expires_at:datetime; actions:tuple[str,...]; risk_notice:str; design_digest:str
    allow_paths:tuple[str,...]; protected_paths:tuple[str,...]; test_commands:tuple[tuple[str,...],...]
    container_image_digest:str; test_network_policy:str; claude_network_policy:str
    mount_policy:tuple[str,...]; allowed_env_names:tuple[str,...]; limits_summary:tuple[str,...]
    approval_epoch:str|None=None; approval_digest:str|None=None
    def __post_init__(self):
        if isinstance(self.task_record_id, bool) or not isinstance(self.task_record_id, int) or self.task_record_id < 1:
            raise ValueError("task_record_id must be a positive integer")
        for name in ("task_id","title","repository","branch","base_sha","scope_digest","risk_notice","design_digest",
                     "container_image_digest","test_network_policy","claude_network_policy"):
            value=getattr(self,name)
            if not isinstance(value,str) or not value.strip() or any(c in value for c in "\r\n"):
                raise ValueError(f"{name} must be a non-empty single-line string")
        if not isinstance(self.expires_at,datetime) or self.expires_at.tzinfo is None or self.expires_at.utcoffset() is None:
            raise ValueError("expires_at must be timezone-aware")
        for name in ("actions","allow_paths","protected_paths","mount_policy","allowed_env_names","limits_summary"):
            value=getattr(self,name)
            if not isinstance(value,tuple) or any(not isinstance(x,str) or not x or any(c in x for c in "\r\n") for x in value):
                raise ValueError(f"{name} must be a tuple of safe strings")
        if (self.approval_epoch is None) != (self.approval_digest is None):
            raise ValueError("approval_epoch and approval_digest must be supplied together")
        if self.approval_epoch is not None and (
            self.approval_epoch != "open"
            or not isinstance(self.approval_digest, str)
            or not re.fullmatch(r"sha256:[0-9a-f]{64}", self.approval_digest)
        ):
            raise ValueError("Task Record approval binding is invalid")
        if not self.actions or not isinstance(self.test_commands,tuple) or not self.test_commands:
            raise ValueError("actions and test_commands must not be empty")
        if any(not isinstance(cmd,tuple) or not cmd or any(not isinstance(arg,str) or not arg or any(c in arg for c in "\r\n") for arg in cmd) for cmd in self.test_commands):
            raise ValueError("test_commands must contain safe argv tuples")

@dataclass(frozen=True)
class LocalApprovalIntent:
    task_id:str; scope_digest:str; nonce:str; approved_at:datetime; expires_at:datetime

def request_local_approval(plan:ApprovalPlan,*,stdin:TextIO,stdout:TextIO,now:datetime,nonce_factory:Callable[[],str]|None=None):
    if not getattr(stdin,"isatty",lambda:False)() or not getattr(stdout,"isatty",lambda:False)():
        raise ApprovalPromptError("local approval requires an interactive TTY")
    if now.tzinfo is None or now.utcoffset() is None: raise ValueError("now must be timezone-aware")
    if now>=plan.expires_at: raise ApprovalPromptError("approval plan has expired")
    stdout.write("\nCAREER RADAR TASK APPROVAL\n")
    for label,value in (
        ("Task",f"{plan.task_id} | {plan.title}"),("Task Record ID",str(plan.task_record_id)),
        ("Task Record approval epoch",plan.approval_epoch or "(not bound)"),
        ("Task Record approval digest",plan.approval_digest or "(not bound)"),
        ("Repository",plan.repository),("Branch",plan.branch),
        ("Base SHA",plan.base_sha),("Design digest",plan.design_digest),("Scope digest",plan.scope_digest),
        ("Allowed paths",", ".join(plan.allow_paths) or "(none)"),
        ("Protected paths",", ".join(plan.protected_paths) or "(none)"),
        ("Container image",plan.container_image_digest),("Test network",plan.test_network_policy),
        ("Claude network",plan.claude_network_policy),("Mount policy",", ".join(plan.mount_policy)),
        ("Allowed environment names",", ".join(plan.allowed_env_names)),("Limits","; ".join(plan.limits_summary)),
        ("Actions",", ".join(plan.actions)),("Expires",plan.expires_at.isoformat()),("Risk",plan.risk_notice)):
        stdout.write(f"{label}: {value}\n")
    stdout.write("Test commands (argv):\n")
    for command in plan.test_commands: stdout.write(f"  - {command!r}\n")
    stdout.write(f"Type exactly APPROVE {plan.task_id} to authorize, anything else to cancel: ")
    stdout.flush()
    if stdin.readline().rstrip("\r\n")!=f"APPROVE {plan.task_id}": return None
    nonce=(nonce_factory or (lambda:secrets.token_urlsafe(32)))()
    if not isinstance(nonce,str) or len(nonce)<24 or any(c.isspace() for c in nonce):
        raise ApprovalPromptError("nonce generator returned an invalid nonce")
    return LocalApprovalIntent(plan.task_id,plan.scope_digest,nonce,now,plan.expires_at)

def request_write_mode_activation(*,stdin:TextIO,stdout:TextIO)->bool:
    if not getattr(stdin,"isatty",lambda:False)() or not getattr(stdout,"isatty",lambda:False)():
        raise ApprovalPromptError("write-mode activation requires an interactive TTY")
    stdout.write("Claude write mode runs on the host with CLI authentication and network access. Tool restrictions are not OS isolation. GitHub and SSH credentials must not be passed to Claude.\nType exactly ACCEPT HOST EXECUTION RISK to activate: ")
    stdout.flush()
    return stdin.readline().rstrip("\r\n")=="ACCEPT HOST EXECUTION RISK"
