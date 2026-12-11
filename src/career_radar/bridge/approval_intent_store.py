"""Private local TTY approval-intent audit storage, never a digital signature."""
from __future__ import annotations
import fcntl,hashlib,json,os,stat,tempfile,re
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

class ApprovalIntentError(RuntimeError): pass
class ApprovalIntentExists(ApprovalIntentError): pass

@dataclass(frozen=True)
class ApprovalIntentRecord:
    task_id:str; scope_digest:str; nonce:str; execution_id:str
    approved_at:datetime; expires_at:datetime; actions:tuple[str,...]
    signer_status:str="pending_spike_3"; execution_permitted:bool=False
    def __post_init__(self):
        for name in ("task_id","scope_digest","nonce","execution_id"):
            value=getattr(self,name)
            if not isinstance(value,str) or not value.strip() or any(ord(c)<32 for c in value): raise ValueError(f"{name} must be non-empty")
        if not re.fullmatch(r"[0-9a-f]{64}",self.scope_digest): raise ValueError("scope_digest must be SHA-256")
        if len(self.nonce)<24: raise ValueError("nonce must contain at least 24 characters")
        for name in ("approved_at","expires_at"):
            value=getattr(self,name)
            if not isinstance(value,datetime) or value.tzinfo is None or value.utcoffset() is None: raise ValueError(f"{name} must be timezone-aware")
        if self.expires_at<=self.approved_at: raise ValueError("expires_at must follow approved_at")
        if not isinstance(self.actions,tuple) or not self.actions or any(not isinstance(x,str) or not x for x in self.actions): raise ValueError("actions must be a non-empty tuple")
        if self.signer_status!="pending_spike_3" or self.execution_permitted is not False: raise ValueError("approval intent cannot authorize execution")

class ApprovalIntentStore:
    def __init__(self,root:Path): self.root=Path(root)
    @staticmethod
    def _key(task_id):
        if not isinstance(task_id,str) or not task_id.strip(): raise ValueError("task_id must be non-empty")
        return hashlib.sha256(task_id.encode()).hexdigest()
    def _prepare(self):
        self.root.mkdir(parents=True,exist_ok=True,mode=0o700); st=self.root.lstat()
        if not stat.S_ISDIR(st.st_mode) or st.st_uid!=os.getuid() or stat.S_IMODE(st.st_mode)&0o077: raise ApprovalIntentError("approval intent directory must be private")
    def _path(self,task_id): return self.root/(self._key(task_id)+".json")
    @contextmanager
    def _lock(self,task_id):
        self._prepare(); p=self._path(task_id); lock=p.with_suffix(".lock")
        try: fd=os.open(lock,os.O_RDWR|os.O_CREAT|getattr(os,"O_NOFOLLOW",0)|getattr(os,"O_CLOEXEC",0),0o600)
        except OSError as exc: raise ApprovalIntentError("cannot safely open approval lock") from exc
        st=os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid!=os.getuid() or stat.S_IMODE(st.st_mode)&0o077:
            os.close(fd); raise ApprovalIntentError("approval lock permissions are unsafe")
        try: fcntl.flock(fd,fcntl.LOCK_EX); yield p
        except OSError as exc: raise ApprovalIntentError("could not lock approval intent") from exc
        finally: os.close(fd)
    @staticmethod
    def _payload(record):
        return {"task_id":record.task_id,"scope_digest":record.scope_digest,"nonce":record.nonce,"execution_id":record.execution_id,
          "approved_at":record.approved_at.isoformat(),"expires_at":record.expires_at.isoformat(),"actions":list(record.actions),
          "signer_status":record.signer_status,"execution_permitted":False}
    def save_once(self,record):
        with self._lock(record.task_id) as path:
            if path.exists(): raise ApprovalIntentExists("approval intent already exists for task; refusing overwrite")
            raw=json.dumps(self._payload(record),sort_keys=True,separators=(",",":"),ensure_ascii=False,allow_nan=False).encode()
            fd,name=tempfile.mkstemp(prefix=".approval-",suffix=".tmp",dir=self.root); tmp=Path(name)
            try:
                os.fchmod(fd,0o600)
                with os.fdopen(fd,"wb") as handle: handle.write(raw); handle.flush(); os.fsync(handle.fileno())
                os.replace(tmp,path); dfd=os.open(self.root,os.O_RDONLY|getattr(os,"O_DIRECTORY",0))
                try: os.fsync(dfd)
                finally: os.close(dfd)
            except OSError as exc:
                try: tmp.unlink(missing_ok=True)
                except OSError: pass
                raise ApprovalIntentError("atomic approval-intent write failed") from exc
            return path
    def load(self,task_id):
        with self._lock(task_id) as path:
            if not path.exists(): raise ApprovalIntentError("approval intent does not exist")
            try: fd=os.open(path,os.O_RDONLY|getattr(os,"O_NOFOLLOW",0)|getattr(os,"O_CLOEXEC",0))
            except OSError as exc: raise ApprovalIntentError("cannot safely open approval intent") from exc
            st=os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_uid!=os.getuid() or stat.S_IMODE(st.st_mode)&0o077:
                os.close(fd); raise ApprovalIntentError("approval intent permissions are unsafe")
            try:
                chunks=[]
                while True:
                    block=os.read(fd,65536)
                    if not block: break
                    chunks.append(block)
                data=json.loads(b"".join(chunks))
            except (OSError,UnicodeDecodeError,json.JSONDecodeError) as exc: raise ApprovalIntentError("approval intent is malformed") from exc
            finally: os.close(fd)
            expected={"task_id","scope_digest","nonce","execution_id","approved_at","expires_at","actions","signer_status","execution_permitted"}
            if not isinstance(data,dict) or set(data)!=expected or data.get("task_id")!=task_id or data.get("execution_permitted") is not False:
                raise ApprovalIntentError("approval intent identity or execution gate is invalid")
            try:
                record=ApprovalIntentRecord(data["task_id"],data["scope_digest"],data["nonce"],data["execution_id"],
                    datetime.fromisoformat(data["approved_at"]),datetime.fromisoformat(data["expires_at"]),
                    tuple(data["actions"]),data["signer_status"],data["execution_permitted"])
            except (KeyError,TypeError,ValueError) as exc: raise ApprovalIntentError("approval intent fields are invalid") from exc
            return record
