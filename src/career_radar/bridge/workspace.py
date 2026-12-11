"""Read-only verification of the exact task-specific Git workspace."""
from __future__ import annotations
import os,re,subprocess
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit
_SHA=re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
_REPO=re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
class WorkspaceError(RuntimeError): pass
@dataclass(frozen=True)
class WorkspaceSpec:
    root:Path; repository:str; branch:str; base_sha:str
    def __post_init__(self):
        if not _REPO.fullmatch(self.repository): raise ValueError("repository must be owner/name")
        if not self.branch or self.branch.startswith("-") or any(c.isspace() for c in self.branch): raise ValueError("invalid branch")
        if not _SHA.fullmatch(self.base_sha): raise ValueError("base_sha must be a full Git object id")
        if not self.root.is_absolute(): raise ValueError("workspace root must be absolute")
@dataclass(frozen=True)
class WorkspaceReport:
    root:Path; repository:str; branch:str; head_sha:str; clean:bool

def _repo(remote:str)->str:
    remote=remote.strip()
    if remote.startswith("git@github.com:"): name=remote.removeprefix("git@github.com:")
    else:
        u=urlsplit(remote)
        if u.scheme not in {"https","ssh"} or u.hostname!="github.com" or u.username or u.password or u.query or u.fragment or u.port:
            raise WorkspaceError("origin is not a safe supported GitHub remote")
        name=u.path.lstrip("/")
    if name.endswith(".git"): name=name[:-4]
    if not _REPO.fullmatch(name): raise WorkspaceError("origin does not identify one GitHub repository")
    return name

def _git(root:Path,args:tuple[str,...],timeout:int)->str:
    try: r=subprocess.run(["git",*args],cwd=root,capture_output=True,text=True,timeout=timeout,check=False,shell=False)
    except (OSError,subprocess.TimeoutExpired) as exc: raise WorkspaceError(f"git unavailable or timed out: {args[0]}") from exc
    if r.returncode: raise WorkspaceError(f"git verification failed: {args[0]}")
    return r.stdout

def verify_workspace(spec:WorkspaceSpec,*,timeout_seconds:int=10)->WorkspaceReport:
    if isinstance(timeout_seconds,bool) or not isinstance(timeout_seconds,int) or not 1<=timeout_seconds<=60: raise ValueError("timeout_seconds must be 1..60")
    try:
        lexical=Path(os.path.abspath(spec.root))
        expected=spec.root.resolve(strict=True)
        if expected!=lexical:
            raise WorkspaceError("workspace root must use its canonical resolved path")
        if not expected.is_dir(): raise WorkspaceError("workspace root is not a directory")
    except OSError as exc: raise WorkspaceError("workspace root does not exist") from exc
    actual=Path(_git(expected,("rev-parse","--show-toplevel"),timeout_seconds).strip())
    try: actual=actual.resolve(strict=True)
    except OSError as exc: raise WorkspaceError("Git reported invalid worktree root") from exc
    if actual!=expected: raise WorkspaceError("workspace_mismatch: Git root differs from approved workspace")
    if _repo(_git(expected,("remote","get-url","origin"),timeout_seconds))!=spec.repository: raise WorkspaceError("workspace_mismatch: remote repository differs")
    branch=_git(expected,("branch","--show-current"),timeout_seconds).strip()
    if branch!=spec.branch: raise WorkspaceError("workspace_mismatch: branch differs")
    head=_git(expected,("rev-parse","HEAD"),timeout_seconds).strip()
    if not _SHA.fullmatch(head) or head!=spec.base_sha: raise WorkspaceError("workspace_mismatch: base SHA differs")
    if _git(expected,("status","--porcelain=v2","-z","--untracked-files=all","--ignored=traditional"),timeout_seconds): raise WorkspaceError("workspace_mismatch: worktree is dirty")
    return WorkspaceReport(expected,spec.repository,branch,head,True)
