"""Append-only process-safe nonce ledger. Corruption and partial writes fail closed."""
from __future__ import annotations
import fcntl,json,os,stat,re
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

class NonceLedgerError(RuntimeError): pass
class NonceReuseError(NonceLedgerError): pass

@dataclass(frozen=True)
class NonceEntry:
    nonce:str; task_id:str; approval_digest:str; execution_id:str
    def __post_init__(self):
        for name in ("nonce","task_id","execution_id"):
            value=getattr(self,name)
            if not isinstance(value,str) or not value.strip() or any(ord(c)<32 for c in value):
                raise ValueError(f"{name} must be a non-empty single-line string")
        if len(self.nonce)<24:
            raise ValueError("nonce must contain at least 24 characters")
        if not isinstance(self.approval_digest,str) or not re.fullmatch(r"[0-9a-f]{64}",self.approval_digest):
            raise ValueError("approval_digest must be a SHA-256 digest")
    def as_dict(self): return {"nonce":self.nonce,"task_id":self.task_id,"approval_digest":self.approval_digest,"execution_id":self.execution_id}

class NonceLedger:
    def __init__(self,path:Path):
        self.path=Path(path); self.lock_path=self.path.with_name(self.path.name+".lock")
    def _directory(self):
        self.path.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
        info=self.path.parent.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid!=os.getuid() or stat.S_IMODE(info.st_mode)&0o077:
            raise NonceLedgerError("ledger directory must be private and owned by current user")
    def _open(self,path,flags,mode=0o600):
        try: fd=os.open(path,flags|getattr(os,"O_NOFOLLOW",0)|getattr(os,"O_CLOEXEC",0),mode)
        except OSError as exc: raise NonceLedgerError(f"cannot safely open {path.name}: {exc.strerror}") from exc
        info=os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid!=os.getuid() or stat.S_IMODE(info.st_mode)&0o077:
            os.close(fd); raise NonceLedgerError("ledger files must be private regular files owned by current user")
        return fd
    @contextmanager
    def _locked(self)->Iterator[None]:
        self._directory(); fd=self._open(self.lock_path,os.O_RDWR|os.O_CREAT)
        try:
            fcntl.flock(fd,fcntl.LOCK_EX); yield
        except OSError as exc: raise NonceLedgerError("could not lock nonce ledger") from exc
        finally: os.close(fd)
    def _read(self):
        if not self.path.exists(): return []
        fd=self._open(self.path,os.O_RDONLY)
        try:
            chunks=[]
            while True:
                b=os.read(fd,65536)
                if not b: break
                chunks.append(b)
            raw=b"".join(chunks)
        finally: os.close(fd)
        if raw and not raw.endswith(b"\n"): raise NonceLedgerError("nonce ledger has an incomplete final record")
        items=[]; seen=set()
        for number,line in enumerate(raw.splitlines(),1):
            try:
                obj=json.loads(line)
                if set(obj)!={"nonce","task_id","approval_digest","execution_id"}: raise ValueError()
                item=NonceEntry(**obj)
                if not all(isinstance(v,str) and v for v in obj.values()) or item.nonce in seen: raise ValueError()
            except (TypeError,ValueError,json.JSONDecodeError) as exc: raise NonceLedgerError(f"nonce ledger record {number} is malformed") from exc
            seen.add(item.nonce); items.append(item)
        return items
    def consume(self,entry:NonceEntry):
        if not all(isinstance(v,str) and v for v in entry.as_dict().values()): raise ValueError("nonce entry fields must be non-empty strings")
        with self._locked():
            if any(x.nonce==entry.nonce for x in self._read()): raise NonceReuseError("nonce has already been consumed")
            created=not self.path.exists()
            data=json.dumps(entry.as_dict(),sort_keys=True,separators=(",",":")).encode()+b"\n"
            fd=self._open(self.path,os.O_WRONLY|os.O_CREAT|os.O_APPEND)
            try:
                view=memoryview(data)
                while view:
                    n=os.write(fd,view)
                    if n<=0: raise NonceLedgerError("incomplete append; manual recovery required")
                    view=view[n:]
                os.fsync(fd)
            finally: os.close(fd)
            if created:
                dir_fd=os.open(self.path.parent,os.O_RDONLY|getattr(os,"O_DIRECTORY",0))
                try: os.fsync(dir_fd)
                finally: os.close(dir_fd)
    def entries(self):
        with self._locked(): return tuple(self._read())
