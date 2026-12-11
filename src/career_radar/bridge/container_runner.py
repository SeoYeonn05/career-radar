"""Disabled-by-default network-isolated test container runner."""
from __future__ import annotations
import re,subprocess
from dataclasses import dataclass
from pathlib import Path
class ContainerRunnerError(RuntimeError): pass
@dataclass(frozen=True)
class ContainerTestConfig:
    runtime:str; image_ref:str; image_digest:str; approved_commands:tuple[tuple[str,...],...]
    runtime_verified:bool=False; timeout_seconds:int=2700; memory_limit:str="2g"; cpu_limit:str="2"
    def __post_init__(self):
        if self.runtime not in {"docker","podman"}: raise ValueError("runtime must be docker or podman")
        if not re.fullmatch(r"sha256:[0-9a-f]{64}",self.image_digest): raise ValueError("image digest must be pinned")
        if not self.image_ref or "@" in self.image_ref or any(c.isspace() for c in self.image_ref): raise ValueError("image_ref must not contain digest or whitespace")
        if not isinstance(self.approved_commands,tuple) or not self.approved_commands: raise ValueError("approved command list required")
        if any(not isinstance(c,tuple) or not c or any(not isinstance(a,str) or not a for a in c) for c in self.approved_commands): raise ValueError("commands must be argv tuples")
        if isinstance(self.timeout_seconds,bool) or not isinstance(self.timeout_seconds,int) or not 1<=self.timeout_seconds<=2700: raise ValueError("timeout must be 1..2700")
def _snapshot(path:Path)->Path:
    root=path.resolve(strict=True)
    if not root.is_dir(): raise ContainerRunnerError("snapshot must be a directory")
    if (root/".git").exists() or (root/".env").exists() or (root/"secrets").exists(): raise ContainerRunnerError("snapshot includes Git metadata or secrets")
    for p in root.rglob("*"):
        if p.is_symlink(): raise ContainerRunnerError("snapshot symlink is forbidden")
        if p.name==".git" or p.name=="secrets" or p.name==".env" or p.name.startswith(".env."): raise ContainerRunnerError("snapshot contains prohibited path")
    return root
def build_container_argv(config:ContainerTestConfig,snapshot:Path,command:tuple[str,...])->list[str]:
    if not config.runtime_verified: raise ContainerRunnerError("container isolation spike is not verified")
    if command not in config.approved_commands: raise ContainerRunnerError("command is not in approved argv allowlist")
    root=_snapshot(snapshot); image=f"{config.image_ref}@{config.image_digest}"
    return [config.runtime,"run","--rm","--network=none","--read-only","--tmpfs","/tmp:rw,noexec,nosuid,size=64m",
            "--mount",f"type=bind,src={root},dst=/workspace,readonly","--workdir","/workspace","--user","65534:65534",
            "--cap-drop=ALL","--security-opt=no-new-privileges","--pids-limit=128","--memory",config.memory_limit,
            "--cpus",config.cpu_limit,"--env","HOME=/tmp","--env","PATH=/usr/local/bin:/usr/bin:/bin",
            "--env","PYTHONDONTWRITEBYTECODE=1","--env","PIP_NO_INDEX=1",image,*command]
def run_container_tests(config:ContainerTestConfig,snapshot:Path,command:tuple[str,...]):
    argv=build_container_argv(config,snapshot,command)
    try: result=subprocess.run(argv,capture_output=True,text=True,timeout=config.timeout_seconds,check=False,shell=False)
    except (OSError,subprocess.TimeoutExpired) as exc: raise ContainerRunnerError(f"container test failed: {type(exc).__name__}") from exc
    if result.returncode: raise ContainerRunnerError(f"test command exited with status {result.returncode}")
    return result
