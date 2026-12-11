"""Disabled-by-default container test runner using exact, read-only file snapshots."""
from __future__ import annotations
import hashlib,json,os,re,stat,subprocess
from dataclasses import dataclass
from pathlib import Path,PurePosixPath

class ContainerRunnerError(RuntimeError): pass

@dataclass(frozen=True)
class TestSnapshot:
    __test__ = False  # pytest must not mistake this data record for a test class.

    root:Path
    files:tuple[str,...]
    manifest_digest:str

@dataclass(frozen=True)
class ContainerTestConfig:
    runtime:str
    image_ref:str
    image_digest:str
    approved_commands:tuple[tuple[str,...],...]
    runtime_verified:bool=False
    timeout_seconds:int=2700
    memory_limit:str="2g"
    cpu_limit:str="2"
    def __post_init__(self):
        if self.runtime not in {"docker","podman"}: raise ValueError("runtime must be docker or podman")
        if not re.fullmatch(r"sha256:[0-9a-f]{64}",self.image_digest): raise ValueError("image_digest must be pinned")
        if not self.image_ref or "@" in self.image_ref or any(c.isspace() for c in self.image_ref): raise ValueError("image_ref is invalid")
        if not isinstance(self.approved_commands,tuple) or not self.approved_commands: raise ValueError("approved_commands are required")
        if any(not isinstance(c,tuple) or not c or any(not isinstance(a,str) or not a for a in c) for c in self.approved_commands): raise ValueError("commands must be argv tuples")
        if isinstance(self.timeout_seconds,bool) or not isinstance(self.timeout_seconds,int) or not 1<=self.timeout_seconds<=2700: raise ValueError("timeout must be 1..2700")
        if not re.fullmatch(r"[1-9][0-9]*[kKmMgG]",self.memory_limit): raise ValueError("memory_limit is invalid")
        if not re.fullmatch(r"[1-9][0-9]*(?:\.[0-9]+)?",self.cpu_limit): raise ValueError("cpu_limit is invalid")

_FORBIDDEN={".git",".ssh",".aws",".azure",".config",".gnupg","secrets","data","credentials",".env",".netrc",".npmrc",".pypirc","id_rsa","id_ed25519","known_hosts"}

def _relative(value:str)->PurePosixPath:
    if not isinstance(value,str) or not value or value.startswith("/") or "\\" in value or any(ord(c)<32 for c in value):
        raise ContainerRunnerError("snapshot paths must be safe relative POSIX paths")
    path=PurePosixPath(value)
    if any(p in {"",".",".."} for p in path.parts): raise ContainerRunnerError("snapshot path traversal")
    for part in path.parts:
        n=part.casefold()
        if n in _FORBIDDEN or n.startswith(".env.") or n.endswith((".pem",".key",".p12",".pfx")):
            raise ContainerRunnerError("snapshot manifest contains a prohibited credential or data path")
    return path

def _read_source(root:Path,rel:PurePosixPath)->bytes:
    current=root
    for part in rel.parts[:-1]:
        current=current/part
        try: mode=current.lstat().st_mode
        except OSError as exc: raise ContainerRunnerError("snapshot source parent is unavailable") from exc
        if not stat.S_ISDIR(mode) or stat.S_ISLNK(mode): raise ContainerRunnerError("snapshot source parent is not a real directory")
    target=current/rel.name
    try:
        before=target.lstat()
        if not stat.S_ISREG(before.st_mode) or stat.S_ISLNK(before.st_mode) or before.st_mode&0o111:
            raise ContainerRunnerError("snapshot sources must be non-executable regular files")
        fd=os.open(target,os.O_RDONLY|getattr(os,"O_NOFOLLOW",0)|getattr(os,"O_CLOEXEC",0))
    except OSError as exc: raise ContainerRunnerError("cannot safely open approved snapshot source") from exc
    try:
        after=os.fstat(fd)
        if not stat.S_ISREG(after.st_mode) or (before.st_dev,before.st_ino)!=(after.st_dev,after.st_ino):
            raise ContainerRunnerError("snapshot source changed while opening")
        chunks=[]
        while True:
            b=os.read(fd,1024*1024)
            if not b: break
            chunks.append(b)
        return b"".join(chunks)
    finally: os.close(fd)

def _digest(entries):
    data=[{"path":p,"sha256":hashlib.sha256(b).hexdigest(),"size":len(b)} for p,b in sorted(entries)]
    return hashlib.sha256(json.dumps(data,sort_keys=True,separators=(",",":"),ensure_ascii=False).encode()).hexdigest()

def create_test_snapshot(source_root:Path,destination:Path,approved_files:tuple[str,...])->TestSnapshot:
    if not isinstance(approved_files,tuple) or not approved_files: raise ValueError("approved_files must be a non-empty tuple")
    paths=tuple(sorted(_relative(p).as_posix() for p in approved_files))
    if len(paths)!=len(approved_files): raise ValueError("approved_files must be unique")
    source_input=Path(source_root)
    try:
        if stat.S_ISLNK(source_input.lstat().st_mode): raise ContainerRunnerError("source workspace root must not be a symlink")
        root=source_input.resolve(strict=True)
        if not root.is_dir(): raise ContainerRunnerError("source workspace root is not a directory")
        destination=Path(destination)
        destination.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
        parent=destination.parent.resolve(strict=True); dest=parent/destination.name
        if dest==root or root in dest.parents: raise ContainerRunnerError("snapshot destination must be outside source workspace")
        dest.mkdir(mode=0o700,exist_ok=False)
    except OSError as exc: raise ContainerRunnerError("could not prepare snapshot directories") from exc
    copied=[]
    try:
        for name in paths:
            rel=PurePosixPath(name); data=_read_source(root,rel); target=dest.joinpath(*rel.parts)
            target.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
            fd=os.open(target,os.O_WRONLY|os.O_CREAT|os.O_EXCL|getattr(os,"O_NOFOLLOW",0)|getattr(os,"O_CLOEXEC",0),0o600)
            try:
                view=memoryview(data)
                while view:
                    n=os.write(fd,view)
                    if n<=0: raise ContainerRunnerError("incomplete test snapshot write")
                    view=view[n:]
                os.fsync(fd)
            finally: os.close(fd)
            copied.append((name,data))
        for p in sorted((x for x in dest.rglob("*") if x.is_dir()),key=lambda x:len(x.parts),reverse=True): p.chmod(0o500)
        for p in dest.rglob("*"):
            if p.is_file(): p.chmod(0o400)
        dest.chmod(0o500)
        return TestSnapshot(dest,paths,_digest(copied))
    except Exception:
        try:
            for p in sorted(dest.rglob("*"),key=lambda x:len(x.parts),reverse=True):
                if not p.is_symlink(): p.chmod(0o700 if p.is_dir() else 0o600)
            dest.chmod(0o700)
            import shutil
            shutil.rmtree(dest)
        except OSError: pass
        raise

def verify_test_snapshot(snapshot:TestSnapshot)->Path:
    if not isinstance(snapshot,TestSnapshot): raise ContainerRunnerError("only a manifest-built TestSnapshot may be mounted")
    try:
        if stat.S_ISLNK(snapshot.root.lstat().st_mode): raise ContainerRunnerError("snapshot root cannot be a symlink")
        root=snapshot.root.resolve(strict=True)
        if not root.is_dir() or "," in str(root): raise ContainerRunnerError("snapshot root is invalid for bind mount")
        expected=tuple(sorted(_relative(p).as_posix() for p in snapshot.files))
        if expected!=snapshot.files or not expected: raise ContainerRunnerError("snapshot manifest is not canonical")
        actual=[]
        for p in root.rglob("*"):
            if p.is_symlink(): raise ContainerRunnerError("snapshot must not contain symlinks")
            if p.is_file(): actual.append(p.relative_to(root).as_posix())
            elif not p.is_dir(): raise ContainerRunnerError("snapshot contains a special filesystem object")
        if tuple(sorted(actual))!=expected: raise ContainerRunnerError("snapshot contents differ from approved manifest")
        entries=[]
        for name in expected:
            p=root.joinpath(*PurePosixPath(name).parts)
            if p.stat().st_mode&0o222: raise ContainerRunnerError("snapshot files must be read-only")
            entries.append((name,p.read_bytes()))
        for p in (root,*(x for x in root.rglob("*") if x.is_dir())):
            if p.stat().st_mode&0o222: raise ContainerRunnerError("snapshot directories must be read-only")
        if _digest(entries)!=snapshot.manifest_digest: raise ContainerRunnerError("snapshot digest mismatch")
        return root
    except OSError as exc: raise ContainerRunnerError("snapshot could not be safely inspected") from exc

def build_container_argv(config:ContainerTestConfig,snapshot:TestSnapshot,command:tuple[str,...])->list[str]:
    if not config.runtime_verified: raise ContainerRunnerError("container runtime isolation spike is not verified")
    if command not in config.approved_commands: raise ContainerRunnerError("test command is not in approved argv allowlist")
    root=verify_test_snapshot(snapshot); image=f"{config.image_ref}@{config.image_digest}"
    return [config.runtime,"run","--rm","--pull=never","--network=none","--read-only","--tmpfs","/tmp:rw,noexec,nosuid,size=64m",
            "--mount",f"type=bind,src={root},dst=/workspace,readonly","--workdir","/workspace","--user","65534:65534",
            "--cap-drop=ALL","--security-opt=no-new-privileges","--pids-limit=128","--memory",config.memory_limit,
            "--cpus",config.cpu_limit,"--env","HOME=/tmp","--env","PATH=/usr/local/bin:/usr/bin:/bin",
            "--env","PYTHONDONTWRITEBYTECODE=1","--env","PIP_NO_INDEX=1",image,*command]

def run_container_tests(config:ContainerTestConfig,snapshot:TestSnapshot,command:tuple[str,...]):
    argv=build_container_argv(config,snapshot,command)
    try: result=subprocess.run(argv,capture_output=True,text=True,timeout=config.timeout_seconds,check=False,shell=False)
    except (OSError,subprocess.TimeoutExpired) as exc: raise ContainerRunnerError(f"container test failed: {type(exc).__name__}") from exc
    if result.returncode: raise ContainerRunnerError(f"test command exited with status {result.returncode}")
    return result
