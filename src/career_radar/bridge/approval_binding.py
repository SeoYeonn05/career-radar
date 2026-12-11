"""Canonical secret-free approval binding checks. Signing is intentionally separate."""
from __future__ import annotations
import hashlib, json, re
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from pathlib import PurePosixPath
from typing import Any

_SHA=re.compile(r"^[0-9a-f]{64}$")
_GIT_SHA=re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
_ENV=re.compile(r"^[A-Z_][A-Z0-9_]{0,127}$")
_ACTIONS=frozenset({"commit","push","open_pr","report_to_github"})

class BindingError(ValueError): pass
class ApprovalVerdict(StrEnum):
    VALID="valid"; STALE="stale"; EXPIRED="expired"; MISMATCH="mismatch"

def _aware(v: datetime, name: str) -> None:
    if not isinstance(v,datetime) or v.tzinfo is None or v.utcoffset() is None: raise BindingError(f"{name} must be timezone-aware")

def _text(v: str, name: str) -> str:
    if not isinstance(v,str) or not v or v.strip()!=v or any(ord(c)<32 for c in v): raise BindingError(f"{name} must be a non-empty single-line string")
    return v

def _unique(values: tuple[str,...], name: str) -> tuple[str,...]:
    if not isinstance(values,tuple): raise BindingError(f"{name} must be a tuple")
    checked=tuple(_text(v,name) for v in values)
    if len(set(checked))!=len(checked): raise BindingError(f"{name} must not contain duplicates")
    return tuple(sorted(checked))

@dataclass(frozen=True)
class ExecutionScopeV2:
    task_id:str; repository:str; workspace:str; branch:str; base_branch:str; base_sha:str
    design_digest:str; config_digest:str; allow:tuple[str,...]; protected:tuple[str,...]
    test_commands:tuple[tuple[str,...],...]; container_image_digest:str; network_policy:str
    mount_policy:tuple[str,...]; allowed_env_names:tuple[str,...]; allowed_actions:tuple[str,...]
    limits_digest:str; policy_digest:str
    def __post_init__(self):
        _text(self.task_id,"task_id")
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+",self.repository): raise BindingError("repository must be owner/name")
        _text(self.workspace,"workspace")
        if not self.workspace.startswith("/") or ".." in PurePosixPath(self.workspace).parts: raise BindingError("workspace must be absolute and normalized")
        _text(self.branch,"branch"); _text(self.base_branch,"base_branch")
        if not _GIT_SHA.fullmatch(self.base_sha): raise BindingError("base_sha must be a full Git object id")
        for name in ("design_digest","config_digest","limits_digest","policy_digest"):
            if not _SHA.fullmatch(getattr(self,name)): raise BindingError(f"{name} must be a lowercase SHA-256 digest")
        object.__setattr__(self,"allow",_unique(self.allow,"allow"))
        object.__setattr__(self,"protected",_unique(self.protected,"protected"))
        if not isinstance(self.test_commands,tuple) or not self.test_commands: raise BindingError("test_commands must be a non-empty tuple")
        cmds=[]
        for cmd in self.test_commands:
            if not isinstance(cmd,tuple) or not cmd: raise BindingError("each test command must be a non-empty argv tuple")
            cmds.append(tuple(_text(a,"test argv") for a in cmd))
        object.__setattr__(self,"test_commands",tuple(cmds))
        if not re.fullmatch(r"sha256:[0-9a-f]{64}",self.container_image_digest): raise BindingError("container image must be pinned by sha256")
        if self.network_policy!="none": raise BindingError("network policy must be none")
        object.__setattr__(self,"mount_policy",_unique(self.mount_policy,"mount_policy"))
        env=_unique(self.allowed_env_names,"allowed_env_names")
        if any(not _ENV.fullmatch(n) or "=" in n for n in env): raise BindingError("only environment variable names may be bound")
        object.__setattr__(self,"allowed_env_names",env)
        actions=_unique(self.allowed_actions,"allowed_actions")
        if set(actions)-_ACTIONS: raise BindingError("unsupported action in approval binding")
        object.__setattr__(self,"allowed_actions",actions)
    def payload(self)->dict[str,Any]:
        return {"task_id":self.task_id,"repository":self.repository,"workspace":self.workspace,"branch":self.branch,
        "base_branch":self.base_branch,"base_sha":self.base_sha,"design_digest":self.design_digest,"config_digest":self.config_digest,
        "allow":list(self.allow),"protected":list(self.protected),"test_commands":[list(x) for x in self.test_commands],
        "container_image_digest":self.container_image_digest,"network_policy":self.network_policy,"mount_policy":list(self.mount_policy),
        "allowed_env_names":list(self.allowed_env_names),"allowed_actions":list(self.allowed_actions),
        "limits_digest":self.limits_digest,"policy_digest":self.policy_digest}
    def digest(self)->str:
        raw=json.dumps(self.payload(),sort_keys=True,separators=(",",":"),ensure_ascii=False).encode()
        return hashlib.sha256(raw).hexdigest()

@dataclass(frozen=True)
class ApprovalReceiptV2:
    task_id:str; scope_digest:str; nonce:str; approved_at:datetime; expires_at:datetime
    def __post_init__(self):
        _text(self.task_id,"task_id")
        if not _SHA.fullmatch(self.scope_digest): raise BindingError("scope_digest must be SHA-256")
        _text(self.nonce,"nonce"); _aware(self.approved_at,"approved_at"); _aware(self.expires_at,"expires_at")
        if self.expires_at<=self.approved_at: raise BindingError("expires_at must be later than approved_at")

def issue_receipt(scope:ExecutionScopeV2,nonce:str,approved_at:datetime,expires_at:datetime)->ApprovalReceiptV2:
    return ApprovalReceiptV2(scope.task_id,scope.digest(),nonce,approved_at,expires_at)

def verify_receipt(receipt:ApprovalReceiptV2,current_scope:ExecutionScopeV2,now:datetime,*,execution_started_at:datetime|None=None,resuming:bool=False)->ApprovalVerdict:
    _aware(now,"now")
    if receipt.task_id!=current_scope.task_id: return ApprovalVerdict.MISMATCH
    if receipt.scope_digest!=current_scope.digest(): return ApprovalVerdict.STALE
    if now<receipt.approved_at: return ApprovalVerdict.MISMATCH
    if execution_started_at is None: return ApprovalVerdict.EXPIRED if now>=receipt.expires_at else ApprovalVerdict.VALID
    _aware(execution_started_at,"execution_started_at")
    if execution_started_at<receipt.approved_at or execution_started_at>=receipt.expires_at or now<execution_started_at: return ApprovalVerdict.MISMATCH
    if resuming and now>=receipt.expires_at: return ApprovalVerdict.EXPIRED
    return ApprovalVerdict.VALID
