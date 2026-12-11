"""Append-only per-task journal with idempotency and a tamper-evident hash chain.
Hash chaining detects edits but is not a digital signature.
"""
from __future__ import annotations
import fcntl,hashlib,json,os,stat
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from career_radar.bridge.logic import find_secret

_GENESIS="0"*64
_SECRET=("token","password","secret","credential","private_key","api_key")
class JournalError(RuntimeError): pass
class JournalConflict(JournalError): pass

@dataclass(frozen=True)
class JournalEvent:
    seq:int; task_id:str; execution_id:str; event_type:str; operation_key:str
    occurred_at:str; payload:dict; prev_hash:str; event_hash:str
    def as_dict(self):
        return {"seq":self.seq,"task_id":self.task_id,"execution_id":self.execution_id,"event_type":self.event_type,
                "operation_key":self.operation_key,"occurred_at":self.occurred_at,"payload":self.payload,
                "prev_hash":self.prev_hash,"event_hash":self.event_hash}

class ExecutionJournal:
    def __init__(self,path:Path,task_id:str):
        if not isinstance(task_id,str) or not task_id.strip(): raise ValueError("task_id must be non-empty")
        self.path=Path(path); self.task_id=task_id; self.lock_path=self.path.with_name(self.path.name+".lock")
    @staticmethod
    def _json(value):
        try: return json.dumps(value,sort_keys=True,separators=(",",":"),ensure_ascii=False,allow_nan=False).encode()
        except (TypeError,ValueError) as exc: raise JournalError("journal values must be finite JSON") from exc
    @staticmethod
    def _secrets(value,path="payload"):
        if isinstance(value,dict):
            for k,v in value.items():
                if not isinstance(k,str) or any(s in k.casefold() for s in _SECRET): raise JournalError(f"secret-like journal field: {path}.{k}")
                ExecutionJournal._secrets(v,f"{path}.{k}")
        elif isinstance(value,(list,tuple)):
            for i,v in enumerate(value): ExecutionJournal._secrets(v,f"{path}[{i}]")
        elif isinstance(value,str) and find_secret(value):
            raise JournalError(f"secret-like value in journal payload: {path}")
    @staticmethod
    def _open(path,flags):
        try: fd=os.open(path,flags|getattr(os,"O_NOFOLLOW",0)|getattr(os,"O_CLOEXEC",0),0o600)
        except OSError as exc: raise JournalError(f"cannot safely open {path.name}: {exc.strerror}") from exc
        st=os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid!=os.getuid() or stat.S_IMODE(st.st_mode)&0o077:
            os.close(fd); raise JournalError("journal files must be private regular files owned by current user")
        return fd
    @contextmanager
    def _locked(self):
        self.path.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
        st=self.path.parent.lstat()
        if not stat.S_ISDIR(st.st_mode) or st.st_uid!=os.getuid() or stat.S_IMODE(st.st_mode)&0o077: raise JournalError("journal directory must be private")
        fd=self._open(self.lock_path,os.O_RDWR|os.O_CREAT)
        try: fcntl.flock(fd,fcntl.LOCK_EX); yield
        except OSError as exc: raise JournalError("could not lock journal") from exc
        finally: os.close(fd)
    @staticmethod
    def _hash(item):
        body={k:v for k,v in item.items() if k!="event_hash"}
        return hashlib.sha256(ExecutionJournal._json(body)).hexdigest()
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
        if raw and not raw.endswith(b"\n"): raise JournalError("journal has an incomplete final event")
        events=[]; prev=_GENESIS; keys=set()
        for n,line in enumerate(raw.splitlines(),1):
            try:
                item=json.loads(line); event=JournalEvent(**item)
                stamp=datetime.fromisoformat(event.occurred_at)
                if stamp.tzinfo is None or stamp.utcoffset() is None: raise ValueError("naive timestamp")
                if event.task_id!=self.task_id or event.seq!=n or event.prev_hash!=prev or event.operation_key in keys: raise ValueError("bad sequence")
                if self._hash(item)!=event.event_hash: raise ValueError("bad digest")
            except (TypeError,ValueError,KeyError,json.JSONDecodeError) as exc: raise JournalError(f"journal event {n} is invalid") from exc
            events.append(event); prev=event.event_hash; keys.add(event.operation_key)
        return events
    def events(self):
        with self._locked(): return tuple(self._read())
    def append_once(self,*,execution_id,event_type,operation_key,occurred_at:datetime,payload=None):
        if not all(isinstance(v,str) and v.strip() for v in (execution_id,event_type,operation_key)): raise ValueError("event identifiers must be non-empty")
        if not isinstance(occurred_at,datetime) or occurred_at.tzinfo is None or occurred_at.utcoffset() is None: raise ValueError("occurred_at must be timezone-aware")
        data={} if payload is None else payload
        if not isinstance(data,dict): raise ValueError("payload must be a dictionary")
        self._secrets(data); self._json(data); stamp=occurred_at.isoformat()
        with self._locked():
            events=self._read()
            for old in events:
                if old.operation_key==operation_key:
                    if (old.execution_id,old.event_type,old.payload,old.occurred_at)==(execution_id,event_type,data,stamp): return old
                    raise JournalConflict("operation_key was already used for a different event")
            if events and occurred_at<datetime.fromisoformat(events[-1].occurred_at): raise JournalError("journal event time must be monotonic")
            body={"seq":len(events)+1,"task_id":self.task_id,"execution_id":execution_id,"event_type":event_type,
                  "operation_key":operation_key,"occurred_at":stamp,"payload":data,
                  "prev_hash":events[-1].event_hash if events else _GENESIS}
            obj=dict(body,event_hash=self._hash(body)); line=self._json(obj)+b"\n"
            fd=self._open(self.path,os.O_WRONLY|os.O_CREAT|os.O_APPEND)
            try:
                n=os.write(fd,line)
                if n!=len(line): raise JournalError("incomplete journal append; manual recovery required")
                os.fsync(fd)
            finally: os.close(fd)
            return JournalEvent(**obj)
