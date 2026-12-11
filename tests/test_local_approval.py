from datetime import UTC,datetime,timedelta
from io import StringIO
import pytest
from career_radar.bridge.local_approval import *
NOW=datetime(2026,12,11,tzinfo=UTC)
class TTY(StringIO):
 def isatty(self): return True
def plan():
 return ApprovalPlan("15-1","Implementer","SeoYeonn05/career-radar","cr/15","a"*40,"b"*64,NOW+timedelta(hours=4),
 ("implement","run_tests","commit","push","open_pr"),"host Claude process is not OS isolation")
def test_exact_tty_approval_and_cancel():
 with pytest.raises(ApprovalPromptError): request_local_approval(plan(),stdin=StringIO("APPROVE 15-1\n"),stdout=TTY(),now=NOW)
 assert request_local_approval(plan(),stdin=TTY("no\n"),stdout=TTY(),now=NOW) is None
 x=request_local_approval(plan(),stdin=TTY("APPROVE 15-1\n"),stdout=TTY(),now=NOW,nonce_factory=lambda:"n"*32)
 assert x.task_id=="15-1" and x.scope_digest=="b"*64 and x.nonce=="n"*32
def test_expiry_and_separate_write_activation():
 with pytest.raises(ApprovalPromptError): request_local_approval(plan(),stdin=TTY("APPROVE 15-1\n"),stdout=TTY(),now=NOW+timedelta(hours=4))
 assert request_write_mode_activation(stdin=TTY("ACCEPT HOST EXECUTION RISK\n"),stdout=TTY())
 assert not request_write_mode_activation(stdin=TTY("yes\n"),stdout=TTY())
