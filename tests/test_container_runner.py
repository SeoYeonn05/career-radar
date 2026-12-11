from pathlib import Path
from types import SimpleNamespace
import pytest
from career_radar.bridge import container_runner
from career_radar.bridge.container_runner import *
D="sha256:"+"a"*64
CMD=("python","-m","pytest","-q","-p","no:cacheprovider")
def cfg(**kw):
 d={"runtime":"docker","image_ref":"ghcr.io/example/test","image_digest":D,"approved_commands":(CMD,)}
 d.update(kw); return ContainerTestConfig(**d)
def source(tmp):
 root=tmp/"source"; root.mkdir(); (root/"src").mkdir(); (root/"tests").mkdir()
 (root/"src"/"module.py").write_text("VALUE=1"); (root/"tests"/"test_x.py").write_text("def test_x(): assert True")
 return root
def snap(tmp): return create_test_snapshot(source(tmp),tmp/"snapshot",("src/module.py","tests/test_x.py"))
def test_runtime_disabled_until_mac_spike(tmp_path):
 with pytest.raises(ContainerRunnerError,match="spike"): build_container_argv(cfg(),snap(tmp_path),CMD)
def test_hardened_network_readonly_and_no_credential_mount(tmp_path):
 argv=build_container_argv(cfg(runtime_verified=True),snap(tmp_path),CMD)
 for flag in ("--pull=never","--network=none","--read-only","--cap-drop=ALL","--security-opt=no-new-privileges","--pids-limit=128"):
  assert flag in argv
 assert "--privileged" not in argv and "GH_TOKEN" not in " ".join(argv)
def test_only_exact_manifest_files_are_mounted(tmp_path):
 item=snap(tmp_path); assert verify_test_snapshot(item).is_dir()
 with pytest.raises(ContainerRunnerError,match="allowlist"): build_container_argv(cfg(runtime_verified=True),item,("bash","-c","id"))
 item.root.chmod(0o700); (item.root/"extra.txt").write_text("unexpected")
 with pytest.raises(ContainerRunnerError,match="contents differ"): build_container_argv(cfg(runtime_verified=True),item,CMD)
def test_credential_files_and_symlinks_are_refused(tmp_path):
 root=source(tmp_path); (root/".env").write_text("secret")
 with pytest.raises(ContainerRunnerError,match="prohibited"): create_test_snapshot(root,tmp_path/"bad",(".env",))
 target=tmp_path/"outside"; target.write_text("x"); (root/"link.py").symlink_to(target)
 with pytest.raises(ContainerRunnerError,match="regular files"): create_test_snapshot(root,tmp_path/"bad2",("link.py",))
def test_snapshot_content_is_readonly_and_digest_bound(tmp_path):
 item=snap(tmp_path); f=item.root/"src"/"module.py"; f.chmod(0o600); f.write_text("VALUE=2")
 with pytest.raises(ContainerRunnerError,match="read-only"): verify_test_snapshot(item)
def test_container_invocation_is_shell_free(tmp_path,monkeypatch):
 calls=[]
 monkeypatch.setattr(container_runner.subprocess,"run",lambda argv,**kw:(calls.append((argv,kw)) or SimpleNamespace(returncode=0,stdout="passed",stderr="")))
 assert run_container_tests(cfg(runtime_verified=True),snap(tmp_path),CMD).stdout=="passed"
 assert calls[0][1]["shell"] is False
