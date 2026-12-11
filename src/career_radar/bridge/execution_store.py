"""Durable, process-safe execution budget storage. An orphaned call blocks new calls."""
from __future__ import annotations
import fcntl,hashlib,json,math,os,stat,tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from career_radar.bridge.execution_budget import AttemptKind,BudgetExceeded,CallKind,LimitsV2,UsageV2,record_call_result,reserve_attempt,reserve_call

class ExecutionStoreError(RuntimeError): pass
class DuplicateCallError(ExecutionStoreError): pass

@dataclass(frozen=True)
class CallReservation:
    call_id:str
    call_kind:CallKind
    usage:UsageV2

@dataclass(frozen=True)
class TaskExecutionSnapshot:
    task_id:str
    limits:LimitsV2
    usage:UsageV2
    pending_calls:tuple[tuple[str,CallKind],...]
    completed_calls:tuple[tuple[str,float|None],...]

def _key(task_id):
    if not isinstance(task_id,str) or not task_id.strip() or any(ord(c)<32 for c in task_id): raise ValueError("invalid task_id")
    return hashlib.sha256(task_id.encode()).hexdigest()

def _dt(value,name):
    if not isinstance(value,str): raise ExecutionStoreError(f"{name} must be ISO timestamp")
    try: result=datetime.fromisoformat(value)
    except ValueError as exc: raise ExecutionStoreError(f"{name} malformed") from exc
    if result.tzinfo is None or result.utcoffset() is None: raise ExecutionStoreError(f"{name} must be timezone-aware")
    return result

def _limits_json(x):
    return {"max_calls_total":x.max_calls_total,"max_calls_per_kind":dict(x.max_calls_per_kind),
            "max_design_review_rounds":x.max_design_review_rounds,"max_implementation_review_rounds":x.max_implementation_review_rounds,
            "max_repair_attempts":x.max_repair_attempts,"max_elapsed_seconds":x.max_elapsed_seconds,
            "max_call_budget_usd":x.max_call_budget_usd,"block_on_unknown_cost":x.block_on_unknown_cost,
            "estimated_cost_stop_usd":x.estimated_cost_stop_usd}

def _usage_json(x):
    return {"started_at":x.started_at.isoformat(),"deadline_at":x.deadline_at.isoformat(),
            "last_observed_at":x.last_observed_at.isoformat(),"calls_total":x.calls_total,
            "calls_by_kind":dict(x.calls_by_kind),"design_review_rounds_used":x.design_review_rounds_used,
            "implementation_review_rounds_used":x.implementation_review_rounds_used,
            "repair_attempts_used":x.repair_attempts_used,"estimated_cost_usd":x.estimated_cost_usd,
            "unknown_cost_calls":x.unknown_cost_calls}

def _parse_limits(data):
    expected={"max_calls_total","max_calls_per_kind","max_design_review_rounds","max_implementation_review_rounds",
              "max_repair_attempts","max_elapsed_seconds","max_call_budget_usd","block_on_unknown_cost","estimated_cost_stop_usd"}
    if not isinstance(data,dict) or set(data)!=expected: raise ExecutionStoreError("limits schema mismatch")
    try: return LimitsV2(**data)
    except (TypeError,ValueError) as exc: raise ExecutionStoreError("stored limits invalid") from exc

def _parse_usage(data):
    expected={"started_at","deadline_at","last_observed_at","calls_total","calls_by_kind","design_review_rounds_used",
              "implementation_review_rounds_used","repair_attempts_used","estimated_cost_usd","unknown_cost_calls"}
    if not isinstance(data,dict) or set(data)!=expected: raise ExecutionStoreError("usage schema mismatch")
    raw=dict(data)
    for key in ("started_at","deadline_at","last_observed_at"): raw[key]=_dt(raw[key],key)
    try: return UsageV2(**raw)
    except (TypeError,ValueError) as exc: raise ExecutionStoreError("stored usage invalid") from exc

class TaskExecutionStore:
    VERSION=2
    def __init__(self,root:Path): self.root=Path(root)
    @staticmethod
    def _call_id(value):
        if not isinstance(value,str) or not value.strip() or any(ord(c)<32 for c in value): raise ValueError("call_id must be non-empty single-line")
        return value
    def _prepare(self):
        self.root.mkdir(parents=True,exist_ok=True,mode=0o700); st=self.root.lstat()
        if not stat.S_ISDIR(st.st_mode) or st.st_uid!=os.getuid() or stat.S_IMODE(st.st_mode)&0o077:
            raise ExecutionStoreError("execution store directory must be private and user-owned")
    def _path(self,task_id): return self.root/( _key(task_id)+".json")
    @staticmethod
    def _open(path,flags):
        try: fd=os.open(path,flags|getattr(os,"O_NOFOLLOW",0)|getattr(os,"O_CLOEXEC",0),0o600)
        except OSError as exc: raise ExecutionStoreError(f"cannot safely open {path.name}: {exc.strerror}") from exc
        st=os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid!=os.getuid() or stat.S_IMODE(st.st_mode)&0o077:
            os.close(fd); raise ExecutionStoreError("execution state files must be private regular files")
        return fd
    @contextmanager
    def _locked(self,task_id):
        self._prepare(); path=self._path(task_id); fd=self._open(path.with_suffix(".lock"),os.O_RDWR|os.O_CREAT)
        try: fcntl.flock(fd,fcntl.LOCK_EX); yield path
        except OSError as exc: raise ExecutionStoreError("could not lock execution store") from exc
        finally: os.close(fd)
    def _read(self,path,task_id):
        if not path.exists(): raise ExecutionStoreError("task execution state does not exist")
        fd=self._open(path,os.O_RDONLY)
        try:
            chunks=[]
            while True:
                block=os.read(fd,65536)
                if not block: break
                chunks.append(block)
            raw=b"".join(chunks)
        finally: os.close(fd)
        try: data=json.loads(raw)
        except (UnicodeDecodeError,json.JSONDecodeError) as exc: raise ExecutionStoreError("task execution state malformed") from exc
        expected={"version","task_id","limits","usage","pending_calls","completed_calls"}
        if not isinstance(data,dict) or set(data)!=expected or data["version"]!=self.VERSION or data["task_id"]!=task_id:
            raise ExecutionStoreError("task execution state identity or schema mismatch")
        limits,usage=_parse_limits(data["limits"]),_parse_usage(data["usage"])
        pending,completed=data["pending_calls"],data["completed_calls"]
        if not isinstance(pending,dict) or not isinstance(completed,dict) or set(pending)&set(completed):
            raise ExecutionStoreError("call entries malformed")
        try:
            pending_clean={self._call_id(k):CallKind(v) for k,v in pending.items()}
            completed_clean={}
            for call_id,item in completed.items():
                self._call_id(call_id)
                if not isinstance(item,dict) or set(item)!={"kind","estimated_cost_usd"}: raise ValueError("bad completed call")
                kind=CallKind(item["kind"]); cost=item["estimated_cost_usd"]
                if cost is not None and (isinstance(cost,bool) or not isinstance(cost,(int,float)) or not math.isfinite(cost) or cost<0): raise ValueError("bad call cost")
                completed_clean[call_id]=(kind,cost)
        except (TypeError,ValueError) as exc: raise ExecutionStoreError("call entries invalid") from exc
        if len(pending_clean)+len(completed_clean)!=usage.calls_total: raise ExecutionStoreError("call count differs from usage")
        if sum(cost is None for kind,cost in completed_clean.values())!=usage.unknown_cost_calls:
            raise ExecutionStoreError("unknown-cost count differs from completed calls")
        counts={}
        for kind in pending_clean.values(): counts[kind.value]=counts.get(kind.value,0)+1
        for kind,cost in completed_clean.values(): counts[kind.value]=counts.get(kind.value,0)+1
        if counts!=dict(usage.calls_by_kind): raise ExecutionStoreError("per-kind calls differ from usage counters")
        known_cost=sum(cost for kind,cost in completed_clean.values() if cost is not None)
        if not math.isclose(known_cost,usage.estimated_cost_usd,rel_tol=1e-10,abs_tol=1e-9):
            raise ExecutionStoreError("estimated cost differs from completed call results")
        return limits,usage,pending_clean,completed_clean
    def _write(self,path,task_id,limits,usage,pending,completed):
        data={"version":self.VERSION,"task_id":task_id,"limits":_limits_json(limits),"usage":_usage_json(usage),
              "pending_calls":{k:v.value for k,v in sorted(pending.items())},
              "completed_calls":{k:{"kind":kind.value,"estimated_cost_usd":cost} for k,(kind,cost) in sorted(completed.items())}}
        raw=json.dumps(data,sort_keys=True,separators=(",",":"),ensure_ascii=False,allow_nan=False).encode()
        fd,name=tempfile.mkstemp(prefix=f".{path.stem}.",suffix=".tmp",dir=self.root); tmp=Path(name)
        try:
            os.fchmod(fd,0o600)
            with os.fdopen(fd,"wb") as f: f.write(raw); f.flush(); os.fsync(f.fileno())
            os.replace(tmp,path); dfd=os.open(self.root,os.O_RDONLY|getattr(os,"O_DIRECTORY",0))
            try: os.fsync(dfd)
            finally: os.close(dfd)
        except OSError as exc:
            try: tmp.unlink(missing_ok=True)
            except OSError: pass
            raise ExecutionStoreError("atomic execution-state write failed") from exc
    @staticmethod
    def _snapshot(task_id,limits,usage,pending,completed):
        return TaskExecutionSnapshot(task_id,limits,usage,tuple(sorted(pending.items())),
                                     tuple(sorted((k,cost) for k,(kind,cost) in completed.items())))
    def create(self,task_id,limits,now):
        if now.tzinfo is None or now.utcoffset() is None: raise ValueError("now must be timezone-aware")
        with self._locked(task_id) as path:
            if path.exists(): raise ExecutionStoreError("task state already exists; refusing reset")
            usage=UsageV2.start(limits,now); self._write(path,task_id,limits,usage,{}, {})
            return self._snapshot(task_id,limits,usage,{}, {})
    def snapshot(self,task_id):
        with self._locked(task_id) as path: return self._snapshot(task_id,*self._read(path,task_id))
    def reserve_call(self,task_id,call_id,kind,now):
        call_id=self._call_id(call_id); kind=CallKind(kind)
        with self._locked(task_id) as path:
            limits,usage,pending,completed=self._read(path,task_id)
            if call_id in pending or call_id in completed: raise DuplicateCallError("call_id already reserved")
            if pending: raise ExecutionStoreError("an earlier call has no result; reconcile it as unknown before another call")
            next_usage=reserve_call(limits,usage,kind,now); pending[call_id]=kind
            self._write(path,task_id,limits,next_usage,pending,completed)
            return CallReservation(call_id,kind,next_usage)
    def record_call_result(self,task_id,call_id,cost,now):
        call_id=self._call_id(call_id)
        with self._locked(task_id) as path:
            limits,usage,pending,completed=self._read(path,task_id)
            if call_id in completed:
                if completed[call_id][1]!=cost: raise DuplicateCallError("conflicting call result")
                return self._snapshot(task_id,limits,usage,pending,completed)
            if call_id not in pending: raise ExecutionStoreError("call result has no reservation")
            next_usage=record_call_result(usage,cost,now); kind=pending.pop(call_id); completed[call_id]=(kind,cost)
            self._write(path,task_id,limits,next_usage,pending,completed)
            return self._snapshot(task_id,limits,next_usage,pending,completed)
    def mark_call_unknown(self,task_id,call_id,now):
        """Close an orphaned call after crash; unknown cost blocks further Claude calls."""
        return self.record_call_result(task_id,call_id,None,now)
    def reserve_attempt(self,task_id,kind,now):
        with self._locked(task_id) as path:
            limits,usage,pending,completed=self._read(path,task_id)
            if pending: raise ExecutionStoreError("cannot reserve another attempt while a call result is unresolved")
            next_usage=reserve_attempt(limits,usage,kind,now)
            self._write(path,task_id,limits,next_usage,pending,completed)
            return self._snapshot(task_id,limits,next_usage,pending,completed)
