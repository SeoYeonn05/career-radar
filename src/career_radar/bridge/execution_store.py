"""Durable, process-safe Task Record v2 execution budget storage."""
from __future__ import annotations
import fcntl,hashlib,json,os,stat,tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from career_radar.bridge.execution_budget import AttemptKind,BudgetExceeded,CallKind,LimitsV2,UsageV2,record_call_result,reserve_attempt,reserve_call

class ExecutionStoreError(RuntimeError): pass
class DuplicateCallError(ExecutionStoreError): pass
@dataclass(frozen=True)
class CallReservation:
    call_id:str; call_kind:CallKind; usage:UsageV2
@dataclass(frozen=True)
class TaskExecutionSnapshot:
    task_id:str; limits:LimitsV2; usage:UsageV2
    pending_calls:tuple[tuple[str,CallKind],...]
    completed_calls:tuple[tuple[str,float|None],...]

def _key(task_id):
    if not isinstance(task_id,str) or not task_id.strip() or any(ord(c)<32 for c in task_id): raise ValueError("invalid task_id")
    return hashlib.sha256(task_id.encode()).hexdigest()
def _dt(v,name):
    if not isinstance(v,str): raise ExecutionStoreError(f"{name} must be ISO timestamp")
    try: x=datetime.fromisoformat(v)
    except ValueError as exc: raise ExecutionStoreError(f"{name} malformed") from exc
    if x.tzinfo is None or x.utcoffset() is None: raise ExecutionStoreError(f"{name} must be timezone-aware")
    return x
def _lj(x):
    return {"max_calls_total":x.max_calls_total,"max_calls_per_kind":dict(x.max_calls_per_kind),
    "max_design_review_rounds":x.max_design_review_rounds,"max_implementation_review_rounds":x.max_implementation_review_rounds,
    "max_repair_attempts":x.max_repair_attempts,"max_elapsed_seconds":x.max_elapsed_seconds,
    "max_call_budget_usd":x.max_call_budget_usd,"block_on_unknown_cost":x.block_on_unknown_cost,
    "estimated_cost_stop_usd":x.estimated_cost_stop_usd}
def _uj(x):
    return {"started_at":x.started_at.isoformat(),"deadline_at":x.deadline_at.isoformat(),
    "last_observed_at":x.last_observed_at.isoformat(),"calls_total":x.calls_total,"calls_by_kind":dict(x.calls_by_kind),
    "design_review_rounds_used":x.design_review_rounds_used,"implementation_review_rounds_used":x.implementation_review_rounds_used,
    "repair_attempts_used":x.repair_attempts_used,"estimated_cost_usd":x.estimated_cost_usd,"unknown_cost_calls":x.unknown_cost_calls}
def _parse_l(d):
    keys=set(_lj(LimitsV2(1,{k.value:1 for k in CallKind})))
    if not isinstance(d,dict) or set(d)!=keys: raise ExecutionStoreError("limits schema mismatch")
    try: return LimitsV2(**d)
    except (TypeError,ValueError) as exc: raise ExecutionStoreError("stored limits invalid") from exc
def _parse_u(d):
    keys=set(_uj(UsageV2(datetime.now().astimezone(),datetime.now().astimezone().replace(year=datetime.now().year+1))))
    if not isinstance(d,dict) or set(d)!=keys: raise ExecutionStoreError("usage schema mismatch")
    x=dict(d)
    for n in ("started_at","deadline_at","last_observed_at"): x[n]=_dt(x[n],n)
    try: return UsageV2(**x)
    except (TypeError,ValueError) as exc: raise ExecutionStoreError("stored usage invalid") from exc

class TaskExecutionStore:
    VERSION=1
    def __init__(self,root:Path): self.root=Path(root)
    @staticmethod
    def _call_id(v):
        if not isinstance(v,str) or not v.strip() or any(ord(c)<32 for c in v): raise ValueError("call_id must be non-empty single-line")
        return v
    def _prepare(self):
        self.root.mkdir(parents=True,exist_ok=True,mode=0o700); st=self.root.lstat()
        if not stat.S_ISDIR(st.st_mode) or st.st_uid!=os.getuid() or stat.S_IMODE(st.st_mode)&0o077:
            raise ExecutionStoreError("store directory must be private and owned by current user")
    def _path(self,task_id): return self.root/f"{_key(task_id)}.json"
    @staticmethod
    def _open(path,flags):
        try: fd=os.open(path,flags|getattr(os,"O_NOFOLLOW",0)|getattr(os,"O_CLOEXEC",0),0o600)
        except OSError as exc: raise ExecutionStoreError(f"cannot safely open {path.name}: {exc.strerror}") from exc
        st=os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid!=os.getuid() or stat.S_IMODE(st.st_mode)&0o077:
            os.close(fd); raise ExecutionStoreError("state files must be private regular files")
        return fd
    @contextmanager
    def _locked(self,task_id):
        self._prepare(); p=self._path(task_id); fd=self._open(p.with_suffix(".lock"),os.O_RDWR|os.O_CREAT)
        try: fcntl.flock(fd,fcntl.LOCK_EX); yield p
        except OSError as exc: raise ExecutionStoreError("could not lock execution store") from exc
        finally: os.close(fd)
    def _read(self,p,task_id):
        if not p.exists(): raise ExecutionStoreError("task execution state does not exist")
        fd=self._open(p,os.O_RDONLY)
        try:
            chunks=[]
            while True:
                b=os.read(fd,65536)
                if not b: break
                chunks.append(b)
            raw=b"".join(chunks)
        finally: os.close(fd)
        try: d=json.loads(raw)
        except (UnicodeDecodeError,json.JSONDecodeError) as exc: raise ExecutionStoreError("task state malformed") from exc
        if not isinstance(d,dict) or set(d)!={"version","task_id","limits","usage","pending_calls","completed_calls"} or d["version"]!=1 or d["task_id"]!=task_id:
            raise ExecutionStoreError("task state identity or schema mismatch")
        limits,usage=_parse_l(d["limits"]),_parse_u(d["usage"])
        pending,completed=d["pending_calls"],d["completed_calls"]
        if not isinstance(pending,dict) or not isinstance(completed,dict) or set(pending)&set(completed): raise ExecutionStoreError("call entries malformed")
        try:
            pending={self._call_id(k):CallKind(v) for k,v in pending.items()}
            completed={self._call_id(k):v for k,v in completed.items()}
            if any(v is not None and (isinstance(v,bool) or not isinstance(v,(int,float)) or v<0) for v in completed.values()): raise ValueError()
        except (TypeError,ValueError) as exc: raise ExecutionStoreError("call entries invalid") from exc
        if len(pending)+len(completed)!=usage.calls_total or sum(v is None for v in completed.values())!=usage.unknown_cost_calls:
            raise ExecutionStoreError("call entries disagree with usage counters")
        return limits,usage,pending,completed
    def _write(self,p,task_id,limits,usage,pending,completed):
        d={"version":1,"task_id":task_id,"limits":_lj(limits),"usage":_uj(usage),
           "pending_calls":{k:v.value for k,v in sorted(pending.items())},"completed_calls":dict(sorted(completed.items()))}
        raw=json.dumps(d,sort_keys=True,separators=(",",":"),ensure_ascii=False,allow_nan=False).encode()
        fd,name=tempfile.mkstemp(prefix=f".{p.stem}.",suffix=".tmp",dir=self.root); tmp=Path(name)
        try:
            os.fchmod(fd,0o600)
            with os.fdopen(fd,"wb") as f: f.write(raw); f.flush(); os.fsync(f.fileno())
            os.replace(tmp,p); dfd=os.open(self.root,os.O_RDONLY|getattr(os,"O_DIRECTORY",0))
            try: os.fsync(dfd)
            finally: os.close(dfd)
        except OSError as exc:
            try: tmp.unlink(missing_ok=True)
            except OSError: pass
            raise ExecutionStoreError("atomic state write failed") from exc
    @staticmethod
    def _snap(task_id,l,u,p,c): return TaskExecutionSnapshot(task_id,l,u,tuple(sorted(p.items())),tuple(sorted(c.items())))
    def create(self,task_id,limits,now):
        if now.tzinfo is None or now.utcoffset() is None: raise ValueError("now must be timezone-aware")
        with self._locked(task_id) as p:
            if p.exists(): raise ExecutionStoreError("task state already exists; reset refused")
            u=UsageV2.start(limits,now); self._write(p,task_id,limits,u,{},{}); return self._snap(task_id,limits,u,{}, {})
    def snapshot(self,task_id):
        with self._locked(task_id) as p: return self._snap(task_id,*self._read(p,task_id))
    def reserve_call(self,task_id,call_id,kind,now):
        call_id=self._call_id(call_id); kind=CallKind(kind)
        with self._locked(task_id) as p:
            l,u,pending,done=self._read(p,task_id)
            if call_id in pending or call_id in done: raise DuplicateCallError("call_id already reserved")
            next_u=reserve_call(l,u,kind,now); pending[call_id]=kind
            self._write(p,task_id,l,next_u,pending,done); return CallReservation(call_id,kind,next_u)
    def record_call_result(self,task_id,call_id,cost,now):
        call_id=self._call_id(call_id)
        with self._locked(task_id) as p:
            l,u,pending,done=self._read(p,task_id)
            if call_id in done:
                if done[call_id]!=cost: raise DuplicateCallError("conflicting duplicate call result")
                return self._snap(task_id,l,u,pending,done)
            if call_id not in pending: raise ExecutionStoreError("call result has no reservation")
            next_u=record_call_result(u,cost,now); del pending[call_id]; done[call_id]=cost
            self._write(p,task_id,l,next_u,pending,done); return self._snap(task_id,l,next_u,pending,done)
    def reserve_attempt(self,task_id,kind,now):
        with self._locked(task_id) as p:
            l,u,pending,done=self._read(p,task_id); next_u=reserve_attempt(l,u,kind,now)
            self._write(p,task_id,l,next_u,pending,done); return self._snap(task_id,l,next_u,pending,done)
