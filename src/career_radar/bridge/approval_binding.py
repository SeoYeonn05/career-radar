"""Canonical, secret-free approval binding checks for Issue #15.

This module does not authenticate a human approval or implement signing. It proves only that
a locally issued receipt still refers to the exact execution scope and time window.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from pathlib import PurePosixPath
from typing import Any

_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_GIT_SHA = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
_ENV_NAME = re.compile(r"^[A-Z_][A-Z0-9_]{0,127}$")
_ACTIONS = frozenset({"implement", "run_tests", "commit", "push", "open_pr", "report_to_github"})


class BindingError(ValueError):
    """An approval binding is malformed or contains an unsupported capability."""


class ApprovalVerdict(StrEnum):
    VALID = "valid"
    STALE = "stale"
    EXPIRED = "expired"
    MISMATCH = "mismatch"


def _aware(value: datetime, name: str) -> None:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise BindingError(f"{name} must be timezone-aware")


def _text(value: str, name: str) -> str:
    if not isinstance(value, str) or not value or value.strip() != value or any(ord(c) < 32 for c in value):
        raise BindingError(f"{name} must be a non-empty single-line string")
    return value


def _ordered_unique(values: tuple[str, ...], name: str) -> tuple[str, ...]:
    if not isinstance(values, tuple):
        raise BindingError(f"{name} must be a tuple")
    checked = tuple(_text(value, name) for value in values)
    if len(set(checked)) != len(checked):
        raise BindingError(f"{name} must not contain duplicates")
    return tuple(sorted(checked))


@dataclass(frozen=True)
class ExecutionScopeV2:
    task_id: str
    task_record_id: int
    repository: str
    workspace: str
    branch: str
    base_branch: str
    base_sha: str
    design_digest: str
    config_digest: str
    allow: tuple[str, ...]
    protected: tuple[str, ...]
    test_commands: tuple[tuple[str, ...], ...]
    container_image_digest: str
    network_policy: str
    claude_network_policy: str
    mount_policy: tuple[str, ...]
    allowed_env_names: tuple[str, ...]
    allowed_actions: tuple[str, ...]
    limits_digest: str
    policy_digest: str

    def __post_init__(self) -> None:
        _text(self.task_id, "task_id")
        if isinstance(self.task_record_id, bool) or not isinstance(self.task_record_id, int) or self.task_record_id < 1:
            raise BindingError("task_record_id must be a positive integer")
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", self.repository):
            raise BindingError("repository must be owner/name")
        _text(self.workspace, "workspace")
        if not self.workspace.startswith("/") or ".." in PurePosixPath(self.workspace).parts:
            raise BindingError("workspace must be an absolute normalized path")
        _text(self.branch, "branch")
        _text(self.base_branch, "base_branch")
        if not _GIT_SHA.fullmatch(self.base_sha):
            raise BindingError("base_sha must be a full Git object id")
        for name in ("design_digest", "config_digest", "limits_digest", "policy_digest"):
            if not _SHA256.fullmatch(getattr(self, name)):
                raise BindingError(f"{name} must be a lowercase SHA-256 digest")
        object.__setattr__(self, "allow", _ordered_unique(self.allow, "allow"))
        object.__setattr__(self, "protected", _ordered_unique(self.protected, "protected"))
        if not isinstance(self.test_commands, tuple) or not self.test_commands:
            raise BindingError("test_commands must be a non-empty tuple of argv tuples")
        commands: list[tuple[str, ...]] = []
        for command in self.test_commands:
            if not isinstance(command, tuple) or not command:
                raise BindingError("each test command must be a non-empty argv tuple")
            commands.append(tuple(_text(arg, "test command argument") for arg in command))
        object.__setattr__(self, "test_commands", tuple(commands))
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", self.container_image_digest):
            raise BindingError("container_image_digest must be pinned by sha256 digest")
        if self.network_policy != "none":
            raise BindingError("test network_policy must be none")
        if self.claude_network_policy != "host_unrestricted":
            raise BindingError("Claude host process network policy must explicitly be host_unrestricted")
        object.__setattr__(self, "mount_policy", _ordered_unique(self.mount_policy, "mount_policy"))
        env_names = _ordered_unique(self.allowed_env_names, "allowed_env_names")
        if any(not _ENV_NAME.fullmatch(name) for name in env_names):
            raise BindingError("allowed_env_names must contain variable names only")
        if any("=" in name for name in env_names):
            raise BindingError("environment variable values must never be bound")
        object.__setattr__(self, "allowed_env_names", env_names)
        actions = _ordered_unique(self.allowed_actions, "allowed_actions")
        unknown_actions = set(actions) - _ACTIONS
        if unknown_actions:
            raise BindingError(f"unsupported actions: {sorted(unknown_actions)!r}")
        object.__setattr__(self, "allowed_actions", actions)

    def payload(self) -> dict[str, Any]:
        """Return canonicalizable scope data; contains env names, never env values."""
        return {
            "task_id": self.task_id,
            "task_record_id": self.task_record_id,
            "repository": self.repository,
            "workspace": self.workspace,
            "branch": self.branch,
            "base_branch": self.base_branch,
            "base_sha": self.base_sha,
            "design_digest": self.design_digest,
            "config_digest": self.config_digest,
            "allow": list(self.allow),
            "protected": list(self.protected),
            "test_commands": [list(command) for command in self.test_commands],
            "container_image_digest": self.container_image_digest,
            "network_policy": self.network_policy,
            "claude_network_policy": self.claude_network_policy,
            "mount_policy": list(self.mount_policy),
            "allowed_env_names": list(self.allowed_env_names),
            "allowed_actions": list(self.allowed_actions),
            "limits_digest": self.limits_digest,
            "policy_digest": self.policy_digest,
        }

    def digest(self) -> str:
        encoded = json.dumps(self.payload(), sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()


@dataclass(frozen=True)
class ApprovalReceiptV2:
    task_id: str
    scope_digest: str
    nonce: str
    approved_at: datetime
    expires_at: datetime

    def __post_init__(self) -> None:
        _text(self.task_id, "task_id")
        if not _SHA256.fullmatch(self.scope_digest):
            raise BindingError("scope_digest must be a lowercase SHA-256 digest")
        _text(self.nonce, "nonce")
        _aware(self.approved_at, "approved_at")
        _aware(self.expires_at, "expires_at")
        if self.expires_at <= self.approved_at:
            raise BindingError("expires_at must be later than approved_at")


def issue_receipt(scope: ExecutionScopeV2, nonce: str, approved_at: datetime, expires_at: datetime) -> ApprovalReceiptV2:
    """Create a receipt after a separate TTY-confirmation step has succeeded."""
    return ApprovalReceiptV2(scope.task_id, scope.digest(), nonce, approved_at, expires_at)


def verify_receipt(
    receipt: ApprovalReceiptV2,
    current_scope: ExecutionScopeV2,
    now: datetime,
    *,
    execution_started_at: datetime | None = None,
    resuming: bool = False,
) -> ApprovalVerdict:
    """Verify immutable binding, expiry, and the start/resume TTL rules.

    An already-running process may finish after receipt expiry within its fixed execution
    deadline. A process restart after receipt expiry requires a new receipt.
    """
    _aware(now, "now")
    if receipt.task_id != current_scope.task_id:
        return ApprovalVerdict.MISMATCH
    if receipt.scope_digest != current_scope.digest():
        return ApprovalVerdict.STALE
    if now < receipt.approved_at:
        return ApprovalVerdict.MISMATCH
    if execution_started_at is None:
        return ApprovalVerdict.EXPIRED if now >= receipt.expires_at else ApprovalVerdict.VALID
    _aware(execution_started_at, "execution_started_at")
    if execution_started_at < receipt.approved_at or execution_started_at >= receipt.expires_at:
        return ApprovalVerdict.MISMATCH
    if now < execution_started_at:
        return ApprovalVerdict.MISMATCH
    if resuming and now >= receipt.expires_at:
        return ApprovalVerdict.EXPIRED
    return ApprovalVerdict.VALID
