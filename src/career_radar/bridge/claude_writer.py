"""Disabled-by-default host Claude write adapter. This is not OS isolation."""
from __future__ import annotations
import json,subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping
class ClaudeWriteError(RuntimeError): pass
@dataclass(frozen=True)
class WriteActivation:
    first_activation_approved:bool=False
    host_risk_accepted:bool=False
    task_approval_valid:bool=False
    workspace_verified:bool=False
    @property
    def enabled(self): return all((self.first_activation_approved,self.host_risk_accepted,self.task_approval_valid,self.workspace_verified))
_ENV=frozenset({"HOME","PATH","TMPDIR","LANG","LC_ALL","TERM"})
_PROTECTED=(".env",".env.*","secrets/**","data/**",".git/**",".github/**","config/profile.json")
def build_write_command(*,system_prompt:str,protected_paths:tuple[str,...]=())->list[str]:
    if not isinstance(system_prompt,str) or not system_prompt.strip(): raise ValueError("system_prompt must be non-empty")
    if any(not isinstance(p,str) or not p or p.startswith("/") or ".." in p.split("/") for p in protected_paths): raise ValueError("protected path must be safe relative pattern")
    deny=[]
    for p in (*_PROTECTED,*protected_paths):
        deny.extend((f"Read(./{p})",f"Edit(./{p})",f"Write(./{p})"))
    settings=json.dumps({"permissions":{"deny":deny}},separators=(",",":"))
    return ["claude","-p","--restricted","--tools=Read,Edit,Write","--allowedTools=Read,Edit,Write",
            "--permission-mode=dontAsk","--permission-prompts=none","--strict-mcp-config",
            "--disable-slash-commands","--no-session-persistence","--max-budget-usd=1",
            f"--settings={settings}",f"--append-system-prompt={system_prompt}"]
def invoke_claude_write(prompt:str,*,workspace:Path,activation:WriteActivation,environment:Mapping[str,str],
                        protected_paths:tuple[str,...]=(),timeout_seconds:int=300)->str:
    if not activation.enabled: raise ClaudeWriteError("write mode disabled: activation, host-risk, task approval, and workspace gates required")
    if not isinstance(prompt,str) or not prompt.strip(): raise ValueError("prompt must be non-empty")
    if isinstance(timeout_seconds,bool) or not isinstance(timeout_seconds,int) or not 1<=timeout_seconds<=2700: raise ValueError("timeout must be 1..2700")
    root=workspace.resolve(strict=True)
    if not root.is_dir(): raise ClaudeWriteError("workspace is not a directory")
    unexpected=set(environment)-_ENV
    if unexpected: raise ClaudeWriteError(f"forbidden environment names: {sorted(unexpected)}")
    if not environment.get("HOME") or not environment.get("PATH"): raise ClaudeWriteError("HOME and PATH are required")
    try: result=subprocess.run(build_write_command(system_prompt=prompt,protected_paths=protected_paths),cwd=root,env=dict(environment),
                               capture_output=True,text=True,timeout=timeout_seconds,check=False,shell=False)
    except (OSError,subprocess.TimeoutExpired) as exc: raise ClaudeWriteError(f"Claude CLI failed: {type(exc).__name__}") from exc
    if result.returncode: raise ClaudeWriteError(f"Claude CLI exited with status {result.returncode}")
    if not result.stdout.strip(): raise ClaudeWriteError("Claude CLI returned empty response")
    return result.stdout.strip()
