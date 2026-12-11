from types import SimpleNamespace
from pathlib import Path
import pytest
from career_radar.bridge import claude_writer
from career_radar.bridge.claude_writer import *
def test_disabled_default_and_limited_argv(tmp_path):
 with pytest.raises(ClaudeWriteError,match="disabled"): invoke_claude_write("do",workspace=tmp_path,activation=WriteActivation(),environment={"HOME":"/tmp","PATH":"/bin"})
 argv=build_write_command(system_prompt="do",protected_paths=("src/core.py",))
 assert "--tools=Read,Edit,Write" in argv and "--dangerously-skip-permissions" not in argv
 assert "Write(./src/core.py)" in " ".join(argv)
def test_explicit_activation_and_environment_allowlist(tmp_path,monkeypatch):
 calls=[]
 monkeypatch.setattr(claude_writer.subprocess,"run",lambda argv,**kw:(calls.append((argv,kw)) or SimpleNamespace(returncode=0,stdout="done",stderr="")))
 permit=WriteActivation(True,True,True,True)
 with pytest.raises(ClaudeWriteError,match="forbidden"): invoke_claude_write("do",workspace=tmp_path,activation=permit,environment={"HOME":"/tmp","PATH":"/bin","GH_TOKEN":"x"})
 assert invoke_claude_write("do",workspace=tmp_path,activation=permit,environment={"HOME":"/tmp","PATH":"/bin"})=="done"
 assert calls[0][1]["shell"] is False and calls[0][1]["cwd"]==tmp_path.resolve()
