from datetime import UTC,datetime,timedelta
import pytest
from career_radar.bridge.approval_binding import *
NOW=datetime(2026,12,11,12,0,tzinfo=UTC); D="a"*64
def scope(**kw):
 d=dict(task_id="15-1",repository="SeoYeonn05/career-radar",workspace="/tmp/task-15",branch="cr/15",base_branch="main",base_sha="c"*40,design_digest=D,config_digest="b"*64,allow=("tests/**","src/**"),protected=(".env",),test_commands=(("python","-m","pytest","-q"),),container_image_digest="sha256:"+D,network_policy="none",mount_policy=("workspace:/workspace:ro",),allowed_env_names=("PATH","HOME"),allowed_actions=("commit","push","open_pr"),limits_digest="d"*64,policy_digest="e"*64)
 d.update(kw); return ExecutionScopeV2(**d)
def test_digest_canonical_and_env_names_only():
 a=scope(); b=scope(allow=("src/**","tests/**"),allowed_actions=("open_pr","push","commit"))
 assert a.digest()==b.digest() and "secret" not in str(a.payload())
def test_receipt_binding_and_staleness():
 s=scope(); r=issue_receipt(s,"nonce",NOW,NOW+timedelta(hours=4))
 assert verify_receipt(r,s,NOW)==ApprovalVerdict.VALID
 assert verify_receipt(r,scope(task_id="other"),NOW)==ApprovalVerdict.MISMATCH
 assert verify_receipt(r,scope(base_sha="f"*40),NOW)==ApprovalVerdict.STALE
def test_ttl_running_vs_resume():
 s=scope(); r=issue_receipt(s,"nonce",NOW,NOW+timedelta(hours=4)); start=NOW+timedelta(hours=3,minutes=59)
 assert verify_receipt(r,s,NOW+timedelta(hours=5),execution_started_at=start)==ApprovalVerdict.VALID
 assert verify_receipt(r,s,NOW+timedelta(hours=5),execution_started_at=start,resuming=True)==ApprovalVerdict.EXPIRED
@pytest.mark.parametrize("kw",[{"network_policy":"host"},{"container_image_digest":"latest"},{"allowed_env_names":("PATH=secret",)},{"allowed_actions":("merge",)},{"workspace":"relative"},{"base_sha":"bad"},{"design_digest":"bad"},{"test_commands":("pytest",)}])
def test_unsafe_binding_values_rejected(kw):
 with pytest.raises(BindingError): scope(**kw)
