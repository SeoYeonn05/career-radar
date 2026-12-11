from pathlib import Path
from types import SimpleNamespace
import pytest
from career_radar.bridge import git_orchestrator
from career_radar.bridge.git_orchestrator import *
SHA="a"*40; NEW_SHA="b"*40
def policy(tmp_path,actions=frozenset({"commit","push","open_pr"})):
 root=tmp_path/"work"; root.mkdir(exist_ok=True)
 return GitActionPolicy("SeoYeonn05/career-radar",root,"cr/task-15-1","main",actions)
def patch_run(monkeypatch,responses):
 calls=[]
 def fake(argv,**kw):
  calls.append((argv,kw)); value=responses.pop(0)
  if isinstance(value,Exception): raise value
  return SimpleNamespace(returncode=value[0],stdout=value[1],stderr="") if isinstance(value,tuple) else SimpleNamespace(returncode=0,stdout=value,stderr="")
 monkeypatch.setattr(git_orchestrator.subprocess,"run",fake); return calls
def identity(root,head=SHA): return [str(root),"https://github.com/SeoYeonn05/career-radar.git","cr/task-15-1",head]
def test_commit_stages_literal_approved_paths_and_rechecks_scope(tmp_path,monkeypatch):
 p=policy(tmp_path); root=p.workspace; verified=[]
 calls=patch_run(monkeypatch,identity(root)+[(0,""),"","tests/test_x.py\0src/x.py\0","",*identity(root),"",NEW_SHA])
 result=commit_scoped_changes(p,expected_base_sha=SHA,changed_paths=("src/x.py","tests/test_x.py"),commit_message="feat: task 15",verify_scope=lambda:verified.append(True) or True)
 assert result.commit_sha==NEW_SHA and len(verified)==2
 add=next(x[0] for x in calls if x[0][1]=="add")
 assert add[2]=="--" and ":(literal)src/x.py" in add
 commit=next(x[0] for x in calls if "commit" in x[0])
 assert "core.hooksPath=/dev/null" in commit and all(x[1]["shell"] is False for x in calls)
def test_commit_rejects_dirty_index_and_scope(tmp_path,monkeypatch):
 p=policy(tmp_path); root=p.workspace
 patch_run(monkeypatch,identity(root)+[(1,"staged\0")])
 with pytest.raises(GitOrchestratorError,match="index"):
  commit_scoped_changes(p,expected_base_sha=SHA,changed_paths=("src/a.py",),commit_message="x",verify_scope=lambda:True)
 patch_run(monkeypatch,identity(root)+[(0,"")])
 with pytest.raises(GitOrchestratorError,match="scope"):
  commit_scoped_changes(p,expected_base_sha=SHA,changed_paths=("src/a.py",),commit_message="x",verify_scope=lambda:False)
def test_commit_rejects_unsafe_paths_and_unapproved_action(tmp_path,monkeypatch):
 p=policy(tmp_path,frozenset())
 with pytest.raises(GitOrchestratorError):
  commit_scoped_changes(p,expected_base_sha=SHA,changed_paths=("src/a.py",),commit_message="x",verify_scope=lambda:True)
 p=policy(tmp_path)
 for path in ("../secret","-f","src\\x.py","src/line\nbreak.py"):
  with pytest.raises(ValueError):
   commit_scoped_changes(p,expected_base_sha=SHA,changed_paths=(path,),commit_message="x",verify_scope=lambda:True)
def test_push_matching_remote_is_idempotent(tmp_path,monkeypatch):
 p=policy(tmp_path); root=p.workspace
 calls=patch_run(monkeypatch,identity(root)+[f"{SHA}\trefs/heads/cr/task-15-1"])
 result=push_feature_branch(p,expected_head_sha=SHA)
 assert result.already_pushed and len(calls)==5
def test_push_refuses_conflict_and_unclear_remote(tmp_path,monkeypatch):
 p=policy(tmp_path); root=p.workspace
 patch_run(monkeypatch,identity(root)+[f"{'b'*40}\trefs/heads/cr/task-15-1"])
 with pytest.raises(RemoteStateUnclear): push_feature_branch(p,expected_head_sha=SHA)
 patch_run(monkeypatch,identity(root)+[OSError("network")])
 with pytest.raises(RemoteStateUnclear): push_feature_branch(p,expected_head_sha=SHA)
def test_existing_draft_pr_is_reused_only_for_exact_head(tmp_path,monkeypatch):
 p=policy(tmp_path); root=p.workspace
 existing='[{"number":22,"url":"https://github.com/SeoYeonn05/career-radar/pull/22","state":"OPEN","isDraft":true,"headRefOid":"'+NEW_SHA+'"}]'
 calls=patch_run(monkeypatch,identity(root,NEW_SHA)+[existing])
 result=create_or_reuse_draft_pr(p,head_sha=NEW_SHA,title="PR",body="body")
 assert result.already_exists and result.number==22
 assert all("merge" not in x[0] for x in calls)
def test_new_draft_pr_is_verified(tmp_path,monkeypatch):
 p=policy(tmp_path); root=p.workspace; url="https://github.com/SeoYeonn05/career-radar/pull/23"
 confirmed='[{"number":23,"url":"'+url+'","state":"OPEN","isDraft":true,"headRefOid":"'+NEW_SHA+'"}]'
 patch_run(monkeypatch,identity(root,NEW_SHA)+["[]",url,confirmed])
 result=create_or_reuse_draft_pr(p,head_sha=NEW_SHA,title="PR",body="body")
 assert not result.already_exists and result.number==23
def test_branch_policy_rejects_base_branch(tmp_path):
 root=tmp_path/"work"; root.mkdir()
 with pytest.raises(ValueError): GitActionPolicy("SeoYeonn05/career-radar",root,"main","main",frozenset({"push"}))
