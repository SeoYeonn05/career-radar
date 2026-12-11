from pathlib import Path
from types import SimpleNamespace
import pytest
from career_radar.bridge import container_runner
from career_radar.bridge.container_runner import *

D = "sha256:" + "a" * 64
CMD = ("python", "-m", "pytest", "-q", "-p", "no:cacheprovider")


def cfg(**kw):
    values = {"runtime": "docker", "image_ref": "ghcr.io/example/test", "image_digest": D,
              "approved_commands": (CMD,)}
    values.update(kw)
    return ContainerTestConfig(**values)


def snap(tmp_path):
    path = tmp_path / "snapshot"
    path.mkdir(exist_ok=True)
    (path / "test_x.py").write_text("def test_x(): assert True")
    return path


def test_requires_spike_and_prohibits_unknown_commands(tmp_path):
    with pytest.raises(ContainerRunnerError, match="spike"):
        build_container_argv(cfg(), snap(tmp_path), CMD)
    with pytest.raises(ContainerRunnerError, match="allowlist"):
        build_container_argv(cfg(runtime_verified=True), snap(tmp_path), ("bash", "-c", "id"))


def test_hardening_flags_and_secret_free_snapshot(tmp_path):
    path = snap(tmp_path)
    args = build_container_argv(cfg(runtime_verified=True), path, CMD)
    for flag in ("--network=none", "--read-only", "--cap-drop=ALL", "--security-opt=no-new-privileges"):
        assert flag in args
    assert "--privileged" not in args and "GH_TOKEN" not in " ".join(args)
    (path / ".env").write_text("secret")
    with pytest.raises(ContainerRunnerError, match="secrets"):
        build_container_argv(cfg(runtime_verified=True), path, CMD)


def test_symlinks_and_git_metadata_rejected(tmp_path):
    path = snap(tmp_path)
    (path / ".git").mkdir()
    with pytest.raises(ContainerRunnerError, match="Git metadata"):
        build_container_argv(cfg(runtime_verified=True), path, CMD)
    (path / ".git").rmdir()
    (path / "link").symlink_to(tmp_path)
    with pytest.raises(ContainerRunnerError, match="symlink"):
        build_container_argv(cfg(runtime_verified=True), path, CMD)


def test_runner_invocation_is_shell_free(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(container_runner.subprocess, "run",
                        lambda argv, **kw: (calls.append((argv, kw)) or
                            SimpleNamespace(returncode=0, stdout="24 passed", stderr="")))
    assert run_container_tests(cfg(runtime_verified=True), snap(tmp_path), CMD).stdout == "24 passed"
    assert calls[0][1]["shell"] is False
