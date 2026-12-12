from datetime import UTC,datetime,timedelta
from io import StringIO
import pytest
from career_radar.bridge.local_approval import ApprovalPlan,ApprovalPromptError,request_local_approval,request_write_mode_activation
NOW=datetime(2026,12,11,tzinfo=UTC)
class TTY(StringIO):
    def isatty(self): return True
def plan():
    return ApprovalPlan(
        "15-1",123,"Implement budget model","SeoYeonn05/career-radar","cr/15-1","a"*40,"b"*64,
        NOW+timedelta(hours=4),("implement","run_tests","commit","push","open_pr"),
        "Claude runs on host; tool restrictions are not OS isolation.","c"*64,("src/**","tests/**"),
        (".env","secrets/**"),(("python","-m","pytest","-q"),),"sha256:"+"d"*64,
        "none","host_unrestricted",("workspace:readonly",),("HOME","PATH"),
        ("calls <= 9","design 2","implementation review 2","repairs 3","2700 sec","$1/call","$5 estimate stop"))
def test_approval_requires_tty_exact_phrase_and_displays_entire_scope():
    out=TTY()
    with pytest.raises(ApprovalPromptError,match="TTY"):
        request_local_approval(plan(),stdin=StringIO("APPROVE 15-1\n"),stdout=out,now=NOW)
    assert request_local_approval(plan(),stdin=TTY("wrong\n"),stdout=out,now=NOW) is None
    rendered=out.getvalue()
    for key in ("Task Record ID","Design digest","Allowed paths","Protected paths","Test commands","Container image","Test network","Claude network","Mount policy","Allowed environment names","Limits"):
        assert key in rendered
    got=request_local_approval(plan(),stdin=TTY("APPROVE 15-1\n"),stdout=TTY(),now=NOW,nonce_factory=lambda:"n"*32)
    assert got.task_id=="15-1" and got.scope_digest=="b"*64 and len(got.nonce)==32
def test_expiry_and_write_mode_activation_remain_separate():
    with pytest.raises(ApprovalPromptError,match="expired"):
        request_local_approval(plan(),stdin=TTY("APPROVE 15-1\n"),stdout=TTY(),now=NOW+timedelta(hours=4))
    assert request_write_mode_activation(stdin=TTY("ACCEPT HOST EXECUTION RISK\n"),stdout=TTY())
    assert not request_write_mode_activation(stdin=TTY("no\n"),stdout=TTY())
