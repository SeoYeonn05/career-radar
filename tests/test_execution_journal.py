import json
from datetime import UTC,datetime,timedelta
import pytest
from career_radar.bridge.execution_journal import *
T=datetime(2026,12,11,tzinfo=UTC)
def test_append_once_and_chain(tmp_path):
 j=ExecutionJournal(tmp_path/"secure"/"task.jsonl","15-1")
 a=j.append_once(execution_id="e1",event_type="start",operation_key="start",occurred_at=T,payload={"branch":"cr/15"})
 assert j.append_once(execution_id="e1",event_type="start",operation_key="start",occurred_at=T,payload={"branch":"cr/15"})==a
 b=j.append_once(execution_id="e1",event_type="tests",operation_key="tests",occurred_at=T+timedelta(seconds=1))
 assert b.seq==2 and b.prev_hash==a.event_hash and len(j.events())==2
def test_conflict_time_regression_secret_and_partial_record(tmp_path):
 j=ExecutionJournal(tmp_path/"secure"/"task.jsonl","15-1")
 j.append_once(execution_id="e1",event_type="start",operation_key="start",occurred_at=T)
 with pytest.raises(JournalConflict): j.append_once(execution_id="e1",event_type="other",operation_key="start",occurred_at=T)
 with pytest.raises(JournalError,match="monotonic"): j.append_once(execution_id="e1",event_type="older",operation_key="old",occurred_at=T-timedelta(seconds=1))
 with pytest.raises(JournalError,match="secret"): j.append_once(execution_id="e1",event_type="bad",operation_key="bad",occurred_at=T,payload={"api_token":"never"})
 p=j.path; p.write_bytes(b"{partial"); p.chmod(0o600)
 with pytest.raises(JournalError,match="incomplete"): j.events()
def test_tampering_breaks_hash_chain(tmp_path):
 p=tmp_path/"private"/"j.jsonl"; j=ExecutionJournal(p,"15-1")
 j.append_once(execution_id="e1",event_type="start",operation_key="start",occurred_at=T,payload={"state":"started"})
 obj=json.loads(p.read_text()); obj["payload"]["state"]="done"; p.write_text(json.dumps(obj)+"\n"); p.chmod(0o600)
 with pytest.raises(JournalError): j.events()


def test_secret_values_inside_tuples_and_lists_are_rejected(tmp_path):
    journal = ExecutionJournal(tmp_path / "secure" / "task.jsonl", "15-1")
    token = "ghp_" + "x" * 32
    with pytest.raises(JournalError, match="secret-like value"):
        journal.append_once(
            execution_id="e1", event_type="data", operation_key="secret-list",
            occurred_at=T, payload={"arguments": ("python", token)}
        )
    with pytest.raises(JournalError, match="secret-like value"):
        journal.append_once(
            execution_id="e1", event_type="data", operation_key="secret-nested",
            occurred_at=T, payload={"nested": [{"value": token}]}
        )
