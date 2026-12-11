from pathlib import Path
from types import SimpleNamespace
import pytest
from career_radar.bridge import workspace
from career_radar.bridge.workspace import *
SHA="a"*40
def test_wrong_worktree_path_is_rejected_before_other_git_calls(tmp_path,monkeypatch):
 root=tmp_path/"career-radar-pr-b"; root.mkdir(); wrong=tmp_path/"career-radar-pr16-test"; wrong.mkdir()
 spec=WorkspaceSpec(root,"SeoYeonn05/career-radar","feat/pr-b",SHA); calls=[]
 monkeypatch.setattr(workspace.subprocess,"run",lambda argv,**kw:(calls.append(argv) or SimpleNamespace(returncode=0,stdout=str(wrong)+"\n",stderr="")))
 with pytest.raises(WorkspaceError,match="workspace_mismatch"): verify_workspace(spec)
 assert len(calls)==1
def test_fixed_git_commands_shell_free_and_clean_success(tmp_path,monkeypatch):
 root=tmp_path/"work"; root.mkdir(); spec=WorkspaceSpec(root,"SeoYeonn05/career-radar","feat/pr-b",SHA)
 answers=iter([str(root),"https://github.com/SeoYeonn05/career-radar.git","feat/pr-b",SHA,""]); calls=[]
 monkeypatch.setattr(workspace.subprocess,"run",lambda argv,**kw:(calls.append((argv,kw)) or SimpleNamespace(returncode=0,stdout=next(answers),stderr="")))
 assert verify_workspace(spec).clean is True
 assert all(not c[1]["shell"] for c in calls)
 assert "--ignored=traditional" in calls[-1][0]
def test_bad_remote_branch_sha_and_dirty_tree_fail(tmp_path,monkeypatch):
 root=tmp_path/"work"; root.mkdir(); spec=WorkspaceSpec(root,"SeoYeonn05/career-radar","expected",SHA)
 answers=iter([str(root),"https://github.com/SeoYeonn05/career-radar.git","wrong"])
 monkeypatch.setattr(workspace.subprocess,"run",lambda *a,**k:SimpleNamespace(returncode=0,stdout=next(answers),stderr=""))
 with pytest.raises(WorkspaceError,match="branch"): verify_workspace(spec)
@pytest.mark.parametrize("remote",["https://user:token@github.com/SeoYeonn05/career-radar.git","https://gitlab.com/x/y.git","https://github.com/x/y.git?token=x"])
def test_unsafe_remote_is_rejected(remote):
 with pytest.raises(WorkspaceError): workspace._repo(remote)


def test_symlink_workspace_root_is_rejected(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real, target_is_directory=True)
    spec = WorkspaceSpec(link, "SeoYeonn05/career-radar", "feat/pr-b", SHA)
    with pytest.raises(WorkspaceError, match="canonical"):
        verify_workspace(spec)
