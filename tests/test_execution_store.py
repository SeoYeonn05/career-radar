from datetime import UTC,datetime,timedelta
import json,pytest
from career_radar.bridge.execution_budget import AttemptKind,BudgetExceeded,CallKind,LimitsV2
from career_radar.bridge.execution_store import *
NOW=datetime(2026,12,11,tzinfo=UTC)
def limits(**kw):
 d={"max_calls_total":2,"max_calls_per_kind":{x.value:2 for x in CallKind}}; d.update(kw); return LimitsV2(**d)
def test_persistence_and_no_reset(tmp_path):
 s=TaskExecutionStore(tmp_path/"private"); x=s.create("15-1",limits(),NOW)
 assert x.usage.deadline_at==NOW+timedelta(minutes=45)
 s.reserve_call("15-1","c1",CallKind.DESIGN,NOW)
 assert TaskExecutionStore(tmp_path/"private").snapshot("15-1").pending_calls==(("c1",CallKind.DESIGN),)
 with pytest.raises(ExecutionStoreError): s.create("15-1",limits(),NOW)
def test_results_idempotent_and_conflicting_duplicate_fails(tmp_path):
 s=TaskExecutionStore(tmp_path/"private"); s.create("15-2",limits(),NOW); s.reserve_call("15-2","c",CallKind.DESIGN,NOW)
 a=s.record_call_result("15-2","c",0.25,NOW); b=s.record_call_result("15-2","c",0.25,NOW)
 assert a.usage.estimated_cost_usd==b.usage.estimated_cost_usd==0.25
 with pytest.raises(DuplicateCallError): s.record_call_result("15-2","c",0.5,NOW)
def test_unknown_cost_blocks_next_call(tmp_path):
 s=TaskExecutionStore(tmp_path/"private"); s.create("15-3",limits(),NOW); s.reserve_call("15-3","c1",CallKind.DESIGN,NOW)
 assert s.record_call_result("15-3","c1",None,NOW).usage.unknown_cost_calls==1
 with pytest.raises(BudgetExceeded): s.reserve_call("15-3","c2",CallKind.DESIGN,NOW)
def test_independent_attempt_counters_persist(tmp_path):
 s=TaskExecutionStore(tmp_path/"private"); s.create("15-4",limits(),NOW)
 s.reserve_attempt("15-4",AttemptKind.DESIGN_REVIEW,NOW)
 x=s.reserve_attempt("15-4",AttemptKind.IMPLEMENTATION_REVIEW,NOW)
 assert (x.usage.design_review_rounds_used,x.usage.implementation_review_rounds_used)==(1,1)
def test_corrupt_state_fails_closed(tmp_path):
 root=tmp_path/"private"; s=TaskExecutionStore(root); s.create("15-5",limits(),NOW)
 p=next(root.glob("*.json")); p.write_text("{broken"); p.chmod(0o600)
 with pytest.raises(ExecutionStoreError,match="malformed"): s.snapshot("15-5")
def test_total_call_limit_is_atomic_and_hard(tmp_path):
 s=TaskExecutionStore(tmp_path/"private"); s.create("15-6",limits(max_calls_total=1,max_calls_per_kind={CallKind.DESIGN.value:1}),NOW)
 s.reserve_call("15-6","a",CallKind.DESIGN,NOW)
 s.record_call_result("15-6","a",0.1,NOW)
 with pytest.raises(BudgetExceeded): s.reserve_call("15-6","b",CallKind.DESIGN,NOW)
def test_orphaned_pending_call_blocks_and_can_only_be_closed_unknown(tmp_path):
 s=TaskExecutionStore(tmp_path/"private"); s.create("15-7",limits(),NOW)
 s.reserve_call("15-7","orphan",CallKind.IMPLEMENT,NOW)
 with pytest.raises(ExecutionStoreError,match="no result"): s.reserve_call("15-7","retry",CallKind.IMPLEMENT,NOW)
 s.mark_call_unknown("15-7","orphan",NOW)
 with pytest.raises(BudgetExceeded): s.reserve_call("15-7","never-retry",CallKind.IMPLEMENT,NOW)
def test_call_kind_and_cost_integrity_are_checked(tmp_path):
 root=tmp_path/"private"; s=TaskExecutionStore(root); s.create("15-8",limits(),NOW)
 s.reserve_call("15-8","c",CallKind.DESIGN,NOW); s.record_call_result("15-8","c",0.25,NOW)
 p=next(root.glob("*.json")); d=json.loads(p.read_text()); d["usage"]["estimated_cost_usd"]=0.1
 p.write_text(json.dumps(d)); p.chmod(0o600)
 with pytest.raises(ExecutionStoreError,match="estimated cost"): s.snapshot("15-8")
