"""Hard-disabled host Claude write adapter. This is not OS isolation."""
from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping


class ClaudeWriteError(RuntimeError):
    pass


@dataclass(frozen=True)
class WriteActivation:
    """Describes required future gates; these flags are not authorization proofs."""

    first_activation_approved: bool = False
    host_risk_accepted: bool = False
    task_approval_valid: bool = False
    workspace_verified: bool = False

    @property
    def enabled(self) -> bool:
        # No trusted activation/verifier pipeline is connected yet. Caller-supplied
        # booleans must never turn on a host process with write access.
        return False


_ENV = frozenset({"HOME", "PATH", "TMPDIR", "LANG", "LC_ALL", "TERM"})
_PROTECTED = (
    ".env",
    ".env.*",
    "secrets/**",
    "data/**",
    ".git/**",
    ".github/**",
    "config/profile.json",
)
_SYSTEM_PROMPT = (
    "You are the Career Radar implementation worker. Follow the supplied task request "
    "exactly. Work only inside the provided workspace. Do not access secrets, credentials, "
    "Git metadata, CI configuration, or protected paths. Do not run destructive commands, "
    "publish changes, commit, push, or open pull requests."
)


def build_write_command(
    *, system_prompt: str, protected_paths: tuple[str, ...] = ()
) -> list[str]:
    if not isinstance(system_prompt, str) or not system_prompt.strip():
        raise ValueError("system_prompt must be non-empty")
    if any(
        not isinstance(path, str)
        or not path
        or path.startswith("/")
        or ".." in path.split("/")
        for path in protected_paths
    ):
        raise ValueError("protected path must be safe relative pattern")
    deny = []
    for path in (*_PROTECTED, *protected_paths):
        deny.extend((f"Read(./{path})", f"Edit(./{path})", f"Write(./{path})"))
    settings = json.dumps({"permissions": {"deny": deny}}, separators=(",", ":"))
    return [
        "claude",
        "-p",
        "--restricted",
        "--tools=Read,Edit,Write",
        "--allowedTools=Read,Edit,Write",
        "--permission-mode=dontAsk",
        "--permission-prompts=none",
        "--strict-mcp-config",
        "--disable-slash-commands",
        "--no-session-persistence",
        "--max-budget-usd=1",
        f"--settings={settings}",
        f"--append-system-prompt={system_prompt}",
    ]


def _run_claude(
    prompt: str,
    *,
    argv: list[str],
    workspace: Path,
    environment: Mapping[str, str],
    timeout_seconds: int,
) -> str:
    """Send the task request as stdin, not as system-level instructions."""
    try:
        result = subprocess.run(
            argv,
            cwd=workspace,
            env=dict(environment),
            input=prompt,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            check=False,
            shell=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ClaudeWriteError(f"Claude CLI failed: {type(exc).__name__}") from exc
    if result.returncode:
        raise ClaudeWriteError(f"Claude CLI exited with status {result.returncode}")
    if not result.stdout.strip():
        raise ClaudeWriteError("Claude CLI returned empty response")
    return result.stdout.strip()


def invoke_claude_write(
    prompt: str,
    *,
    workspace: Path,
    activation: WriteActivation,
    environment: Mapping[str, str],
    protected_paths: tuple[str, ...] = (),
    timeout_seconds: int = 300,
) -> str:
    if not isinstance(activation, WriteActivation) or not activation.enabled:
        raise ClaudeWriteError(
            "write mode is hard-disabled until trusted task approval, workspace "
            "verification, host-risk acceptance, and first-activation controls are integrated"
        )
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError("prompt must be non-empty")
    if (
        isinstance(timeout_seconds, bool)
        or not isinstance(timeout_seconds, int)
        or not 1 <= timeout_seconds <= 2700
    ):
        raise ValueError("timeout must be 1..2700")
    root = workspace.resolve(strict=True)
    if not root.is_dir():
        raise ClaudeWriteError("workspace is not a directory")
    unexpected = set(environment) - _ENV
    if unexpected:
        raise ClaudeWriteError(f"forbidden environment names: {sorted(unexpected)}")
    if not environment.get("HOME") or not environment.get("PATH"):
        raise ClaudeWriteError("HOME and PATH are required")
    argv = build_write_command(
        system_prompt=_SYSTEM_PROMPT,
        protected_paths=protected_paths,
    )
    return _run_claude(
        prompt,
        argv=argv,
        workspace=root,
        environment=environment,
        timeout_seconds=timeout_seconds,
    )
