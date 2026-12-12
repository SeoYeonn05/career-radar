from pathlib import Path
from types import SimpleNamespace

import pytest

from career_radar.bridge import claude_writer
from career_radar.bridge.claude_writer import (
    ClaudeWriteError,
    WriteActivation,
    _run_claude,
    build_write_command,
    invoke_claude_write,
)


def test_write_adapter_stays_disabled_even_when_caller_sets_all_flags(tmp_path, monkeypatch):
    called = []
    monkeypatch.setattr(
        claude_writer.subprocess,
        "run",
        lambda *args, **kwargs: called.append((args, kwargs)),
    )
    activation = WriteActivation(True, True, True, True)

    with pytest.raises(ClaudeWriteError, match="hard-disabled"):
        invoke_claude_write(
            "implement task",
            workspace=tmp_path,
            activation=activation,
            environment={"HOME": "/tmp", "PATH": "/bin"},
        )

    assert called == []


def test_write_adapter_rejects_forged_activation_object(tmp_path):
    with pytest.raises(ClaudeWriteError, match="hard-disabled"):
        invoke_claude_write(
            "implement task",
            workspace=tmp_path,
            activation=SimpleNamespace(enabled=True),
            environment={"HOME": "/tmp", "PATH": "/bin"},
        )


def test_build_command_uses_restricted_tools_and_protected_paths():
    argv = build_write_command(
        system_prompt="fixed safety instructions",
        protected_paths=("src/core.py",),
    )
    assert "--tools=Read,Edit,Write" in argv
    assert "--dangerously-skip-permissions" not in argv
    settings = next(item.split("=", 1)[1] for item in argv if item.startswith("--settings="))
    assert "Write(./src/core.py)" in settings


def test_task_prompt_is_sent_via_stdin_not_appended_to_system_prompt(tmp_path, monkeypatch):
    calls = []

    def fake_run(argv, **kwargs):
        calls.append((argv, kwargs))
        return SimpleNamespace(returncode=0, stdout="done", stderr="")

    monkeypatch.setattr(claude_writer.subprocess, "run", fake_run)
    result = _run_claude(
        "implement the approved task",
        argv=["claude", "-p", "--append-system-prompt=fixed rules"],
        workspace=tmp_path,
        environment={"HOME": "/tmp", "PATH": "/bin"},
        timeout_seconds=300,
    )

    assert result == "done"
    assert calls[0][1]["input"] == "implement the approved task"
    assert calls[0][1]["shell"] is False
    assert calls[0][1]["cwd"] == tmp_path


def test_environment_allowlist_and_timeout_validation(tmp_path):
    with pytest.raises(ClaudeWriteError, match="forbidden environment"):
        invoke_claude_write(
            "task",
            workspace=tmp_path,
            activation=WriteActivation(),
            environment={"HOME": "/tmp", "PATH": "/bin", "GH_TOKEN": "secret"},
        )
