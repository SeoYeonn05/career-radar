"""Explicit local TTY approval. GitHub markers are never approval credentials."""
from __future__ import annotations
import secrets
from dataclasses import dataclass
from datetime import datetime
from typing import TextIO,Callable
class ApprovalPromptError(RuntimeError): pass
@dataclass(frozen=True)
class ApprovalPlan:
    task_id:str; title:str; repository:str; branch:str; base_sha:str; scope_digest:str
    expires_at:datetime; actions:tuple[str,...]; risk_notice:str
    def __post_init__(self):
        for name in ("task_id","title","repository","branch","base_sha","scope_digest","risk_notice"):
            v=getattr(self,name)
            if not isinstance(v,str) or not v.strip() or "\n" in v or "\r" in v: raise ValueError(f"{name} must be a single-line string")
        if self.expires_at.tzinfo is None or self.expires_at.utcoffset() is None: raise ValueError("expires_at must be timezone-aware")
        if not isinstance(self.actions,tuple) or not self.actions or any(not isinstance(x,str) or not x for x in self.actions): raise ValueError("actions must be a non-empty tuple")
@dataclass(frozen=True)
class LocalApprovalIntent:
    task_id:str; scope_digest:str; nonce:str; approved_at:datetime; expires_at:datetime

def request_local_approval(plan:ApprovalPlan,*,stdin:TextIO,stdout:TextIO,now:datetime,nonce_factory:Callable[[],str]|None=None):
    if not getattr(stdin,"isatty",lambda:False)() or not getattr(stdout,"isatty",lambda:False)(): raise ApprovalPromptError("local approval requires interactive TTY")
    if now.tzinfo is None or now.utcoffset() is None: raise ValueError("now must be timezone-aware")
    if now>=plan.expires_at: raise ApprovalPromptError("approval plan has expired")
    stdout.write("\nCAREER RADAR TASK APPROVAL\n")
    for label,value in (("Task",f"{plan.task_id} | {plan.title}"),("Repository",plan.repository),("Branch",plan.branch),
                        ("Base SHA",plan.base_sha),("Scope digest",plan.scope_digest),("Actions",", ".join(plan.actions)),
                        ("Expires",plan.expires_at.isoformat()),("Risk",plan.risk_notice)):
        stdout.write(f"{label}: {value}\n")
    stdout.write(f"Type exactly APPROVE {plan.task_id} to authorize, anything else to cancel: "); stdout.flush()
    if stdin.readline().rstrip("\r\n")!=f"APPROVE {plan.task_id}": return None
    nonce=(nonce_factory or (lambda:secrets.token_urlsafe(32)))()
    if not isinstance(nonce,str) or len(nonce)<24 or any(c.isspace() for c in nonce): raise ApprovalPromptError("nonce generator returned invalid value")
    return LocalApprovalIntent(plan.task_id,plan.scope_digest,nonce,now,plan.expires_at)

def request_write_mode_activation(*,stdin:TextIO,stdout:TextIO)->bool:
    if not getattr(stdin,"isatty",lambda:False)() or not getattr(stdout,"isatty",lambda:False)(): raise ApprovalPromptError("write-mode activation requires interactive TTY")
    stdout.write("Claude runs on the host with CLI authentication and network access; tool restrictions are not OS isolation.\nType exactly ACCEPT HOST EXECUTION RISK to activate: ")
    stdout.flush()
    return stdin.readline().rstrip("\r\n")=="ACCEPT HOST EXECUTION RISK"
