"""Orchestrator-only Git commit, push, and Draft PR helpers.

Claude and the test container must never call this module. Commands are fixed argv lists,
never shell strings. Push is fast-forward only and remote state is inspected before retry.
"""
from __future__ import annotations
import json
import re
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from career_radar.bridge.workspace import _repository_from_remote

_SHA=re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
_REPO=re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_BRANCH=re.compile(r"^cr/[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")

class GitOrchestratorError(RuntimeError): pass
class RemoteStateUnclear(GitOrchestratorError): pass

@dataclass(frozen=True)
class GitActionPolicy:
    repository:str
    workspace:Path
    task_branch:str
    base_branch:str
    allowed_actions:frozenset[str]
    def __post_init__(self):
        if not _REPO.fullmatch(self.repository): raise ValueError("repository must be owner/name")
        if not _BRANCH.fullmatch(self.task_branch): raise ValueError("task_branch must use cr/<task-id>")
        if not self.base_branch or self.base_branch.startswith("-") or any(c.isspace() for c in self.base_branch): raise ValueError("base_branch is invalid")
        if not isinstance(self.allowed_actions,frozenset) or self.allowed_actions-{"commit","push","open_pr","report_to_github"}: raise ValueError("unsupported action")
        if not self.workspace.is_absolute(): raise ValueError("workspace must be absolute")

@dataclass(frozen=True)
class CommitResult:
    commit_sha:str; branch:str; staged_paths:tuple[str,...]
@dataclass(frozen=True)
class PushResult:
    branch:str; head_sha:str; already_pushed:bool
@dataclass(frozen=True)
class DraftPrResult:
    number:int; url:str; head_sha:str; already_exists:bool

def _run(argv:list[str],*,cwd:Path,timeout:int=30,allow:tuple[int,...]=(0,)):
    try: result=subprocess.run(argv,cwd=cwd,capture_output=True,text=True,timeout=timeout,check=False,shell=False)
    except (OSError,subprocess.TimeoutExpired) as exc: raise GitOrchestratorError(f"orchestrator command failed or timed out: {argv[0]}") from exc
    if result.returncode not in allow: raise GitOrchestratorError(f"orchestrator command exited {result.returncode}: {argv[0]}")
    return result

def _out(argv:list[str],*,cwd:Path,timeout:int=30)->str:
    return _run(argv,cwd=cwd,timeout=timeout).stdout.strip()

def _check_workspace_identity(policy:GitActionPolicy,expected_head:str|None=None)->Path:
    try:
        root=policy.workspace.resolve(strict=True)
        if not root.is_dir(): raise GitOrchestratorError("workspace is not a directory")
        actual=Path(_out(["git","rev-parse","--show-toplevel"],cwd=root)).resolve(strict=True)
    except OSError as exc: raise GitOrchestratorError("workspace cannot be resolved") from exc
    if actual!=root: raise GitOrchestratorError("workspace root mismatch")
    remote=_out(["git","remote","get-url","origin"],cwd=root)
    try: repository=_repository_from_remote(remote)
    except ValueError as exc: raise GitOrchestratorError("origin remote is invalid") from exc
    if repository!=policy.repository: raise GitOrchestratorError("origin repository mismatch")
    if _out(["git","branch","--show-current"],cwd=root)!=policy.task_branch: raise GitOrchestratorError("task branch mismatch")
    if expected_head is not None and _out(["git","rev-parse","HEAD"],cwd=root)!=expected_head:
        raise GitOrchestratorError("HEAD changed since the approved operation")
    return root

def _safe_paths(paths:tuple[str,...])->tuple[str,...]:
    if not isinstance(paths,tuple) or not paths: raise ValueError("changed paths must be a non-empty tuple")
    checked=[]
    for value in paths:
        if not isinstance(value,str) or not value or value.startswith("/") or value.startswith("-") or "\\" in value or any(ord(c)<32 for c in value):
            raise ValueError("changed path must be a safe repository-relative path")
        if any(part in {"",".",".."} for part in value.split("/")): raise ValueError("changed path contains unsafe segment")
        checked.append(value)
    if len(set(checked))!=len(checked): raise ValueError("changed paths must be unique")
    return tuple(sorted(checked))

def commit_scoped_changes(policy:GitActionPolicy,*,expected_base_sha:str,changed_paths:tuple[str,...],
                          commit_message:str,verify_scope:Callable[[],bool])->CommitResult:
    """Commit only an explicit path set after two fresh scope checks."""
    if "commit" not in policy.allowed_actions: raise GitOrchestratorError("commit is outside approved actions")
    if not callable(verify_scope): raise ValueError("verify_scope callback is required")
    if not _SHA.fullmatch(expected_base_sha): raise ValueError("expected_base_sha must be a full Git object id")
    if not isinstance(commit_message,str) or not commit_message.strip() or "\n" in commit_message or "\r" in commit_message:
        raise ValueError("commit_message must be a single line")
    paths=_safe_paths(changed_paths); root=_check_workspace_identity(policy,expected_base_sha)
    staged_before=_run(["git","diff","--cached","--quiet"],cwd=root,allow=(0,1))
    if staged_before.returncode!=0: raise GitOrchestratorError("index is not clean before task commit")
    if verify_scope() is not True: raise GitOrchestratorError("fresh pre-stage scope verification failed")
    _out(["git","add","--",*[f":(literal){p}" for p in paths]],cwd=root)
    staged_raw=_out(["git","diff","--cached","--name-only","-z"],cwd=root)
    staged=tuple(sorted(x for x in staged_raw.split("\x00") if x))
    if staged!=paths: raise GitOrchestratorError("staged paths differ from approved changed-path set")
    if verify_scope() is not True: raise GitOrchestratorError("fresh post-stage scope verification failed")
    _out(["git","diff","--cached","--check"],cwd=root)
    _check_workspace_identity(policy,expected_base_sha)
    _out(["git","-c","core.hooksPath=/dev/null","-c","commit.gpgsign=false","commit","-m",commit_message],cwd=root)
    sha=_out(["git","rev-parse","HEAD"],cwd=root)
    if not _SHA.fullmatch(sha) or sha==expected_base_sha: raise GitOrchestratorError("invalid or unchanged commit SHA")
    return CommitResult(sha,policy.task_branch,staged)

def push_feature_branch(policy:GitActionPolicy,*,expected_head_sha:str)->PushResult:
    if "push" not in policy.allowed_actions: raise GitOrchestratorError("push is outside approved actions")
    if not _SHA.fullmatch(expected_head_sha): raise ValueError("expected_head_sha must be a full Git object id")
    root=_check_workspace_identity(policy,expected_head_sha); ref=f"refs/heads/{policy.task_branch}"
    try: remote=_out(["git","ls-remote","--heads","origin",ref],cwd=root)
    except GitOrchestratorError as exc: raise RemoteStateUnclear("remote state could not be read; do not retry") from exc
    if remote:
        fields=remote.split()
        if len(fields)!=2 or fields[1]!=ref or not _SHA.fullmatch(fields[0]): raise RemoteStateUnclear("remote branch response is malformed")
        if fields[0]!=expected_head_sha: raise RemoteStateUnclear("remote branch differs; refusing force-push or retry")
        return PushResult(policy.task_branch,expected_head_sha,True)
    _out(["git","push","--set-upstream","origin",f"HEAD:{ref}"],cwd=root,timeout=120)
    try: verified=_out(["git","ls-remote","--heads","origin",ref],cwd=root)
    except GitOrchestratorError as exc: raise RemoteStateUnclear("push returned but remote state is unknown; do not retry") from exc
    fields=verified.split()
    if len(fields)!=2 or fields[1]!=ref or fields[0]!=expected_head_sha:
        raise RemoteStateUnclear("push result could not be verified; do not retry automatically")
    return PushResult(policy.task_branch,expected_head_sha,False)

def create_or_reuse_draft_pr(policy:GitActionPolicy,*,head_sha:str,title:str,body:str)->DraftPrResult:
    if "open_pr" not in policy.allowed_actions: raise GitOrchestratorError("open_pr is outside approved actions")
    if not _SHA.fullmatch(head_sha): raise ValueError("head_sha must be a full Git object id")
    if not isinstance(title,str) or not title.strip() or "\n" in title or "\r" in title: raise ValueError("PR title must be a single line")
    if not isinstance(body,str) or not body.strip(): raise ValueError("PR body must be non-empty")
    root=_check_workspace_identity(policy,head_sha); repo=policy.repository; fields="number,url,state,isDraft,headRefOid"
    listed=_out(["gh","pr","list","--repo",repo,"--head",policy.task_branch,"--state","all","--json",fields],cwd=root)
    try:
        items=json.loads(listed)
        if not isinstance(items,list): raise ValueError("not a list")
    except (json.JSONDecodeError,ValueError) as exc: raise RemoteStateUnclear("could not classify existing PRs") from exc
    if items:
        if len(items)!=1: raise RemoteStateUnclear("multiple PRs exist for task branch")
        item=items[0]
        if item.get("state")!="OPEN" or item.get("headRefOid")!=head_sha or not item.get("isDraft"):
            raise RemoteStateUnclear("existing PR differs from expected head or draft state")
        return DraftPrResult(int(item["number"]),str(item["url"]),head_sha,True)
    url=_out(["gh","pr","create","--repo",repo,"--head",policy.task_branch,"--base",policy.base_branch,
              "--title",title,"--body",body,"--draft"],cwd=root,timeout=120)
    if not re.fullmatch(rf"https://github\.com/{re.escape(repo)}/pull/[1-9][0-9]*",url):
        raise RemoteStateUnclear("Draft PR creation returned an unrecognized URL")
    confirmed=_out(["gh","pr","list","--repo",repo,"--head",policy.task_branch,"--state","open","--json",fields],cwd=root)
    try: matches=json.loads(confirmed)
    except json.JSONDecodeError as exc: raise RemoteStateUnclear("Draft PR creation could not be verified") from exc
    if not isinstance(matches,list) or len(matches)!=1: raise RemoteStateUnclear("Draft PR creation result is ambiguous")
    item=matches[0]
    if item.get("headRefOid")!=head_sha or item.get("state")!="OPEN" or not item.get("isDraft") or item.get("url")!=url:
        raise RemoteStateUnclear("created PR does not match approved head")
    return DraftPrResult(int(item["number"]),url,head_sha,False)
