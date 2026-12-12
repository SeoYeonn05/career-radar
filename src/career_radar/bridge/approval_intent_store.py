"""Private append-only local TTY approval-intent history, never a digital signature."""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import stat
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Iterator


class ApprovalIntentError(RuntimeError):
    """The local approval-intent history cannot be trusted."""


class ApprovalIntentExists(ApprovalIntentError):
    """The nonce or execution ID has already been recorded for this task."""


@dataclass(frozen=True)
class ApprovalIntentRecord:
    task_id: str
    scope_digest: str
    nonce: str
    execution_id: str
    approved_at: datetime
    expires_at: datetime
    actions: tuple[str, ...]
    task_record_id: int | None = None
    approval_epoch: str | None = None
    approval_digest: str | None = None
    execution_key: str | None = None
    signer_status: str = "pending_spike_3"
    execution_permitted: bool = False

    def __post_init__(self) -> None:
        for name in ("task_id", "scope_digest", "nonce", "execution_id"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip() or any(ord(char) < 32 for char in value):
                raise ValueError(f"{name} must be non-empty")
        if not re.fullmatch(r"[0-9a-f]{64}", self.scope_digest):
            raise ValueError("scope_digest must be SHA-256")
        if len(self.nonce) < 24:
            raise ValueError("nonce must contain at least 24 characters")
        for name in ("approved_at", "expires_at"):
            value = getattr(self, name)
            if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
                raise ValueError(f"{name} must be timezone-aware")
        if self.expires_at <= self.approved_at:
            raise ValueError("expires_at must follow approved_at")
        if not isinstance(self.actions, tuple) or not self.actions or any(
            not isinstance(item, str) or not item for item in self.actions
        ):
            raise ValueError("actions must be a non-empty tuple")
        binding = (self.task_record_id, self.approval_epoch, self.approval_digest, self.execution_key)
        if all(value is None for value in binding):
            pass  # Legacy audit records remain readable; new CLI records always bind a Task Record.
        elif (
            isinstance(self.task_record_id, bool)
            or not isinstance(self.task_record_id, int)
            or self.task_record_id < 1
            or self.approval_epoch != "open"
            or not isinstance(self.approval_digest, str)
            or not re.fullmatch(r"sha256:[0-9a-f]{64}", self.approval_digest)
            or not isinstance(self.execution_key, str)
            or not re.fullmatch(r"cr-exec-v2-[0-9a-f]{64}", self.execution_key)
        ):
            raise ValueError("Task Record binding must contain an open epoch, approval digest and execution key")
        if self.signer_status != "pending_spike_3" or self.execution_permitted is not False:
            raise ValueError("approval intent cannot authorize execution")


class ApprovalIntentStore:
    """Per-task append-only history. A fresh approval can follow expiry with a new nonce."""

    _FIELDS = {
        "task_id", "scope_digest", "nonce", "execution_id", "approved_at", "expires_at",
        "actions", "task_record_id", "approval_epoch", "approval_digest", "execution_key",
        "signer_status", "execution_permitted",
    }
    _LEGACY_FIELDS = _FIELDS - {
        "task_record_id", "approval_epoch", "approval_digest", "execution_key",
    }

    def __init__(self, root: Path):
        self.root = Path(root)

    @staticmethod
    def _key(task_id: str) -> str:
        if not isinstance(task_id, str) or not task_id.strip():
            raise ValueError("task_id must be non-empty")
        return hashlib.sha256(task_id.encode()).hexdigest()

    def _prepare(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        info = self.root.lstat()
        if (
            not stat.S_ISDIR(info.st_mode)
            or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) & 0o077
        ):
            raise ApprovalIntentError("approval intent directory must be private and user-owned")

    def _path(self, task_id: str) -> Path:
        return self.root / f"{self._key(task_id)}.jsonl"

    @staticmethod
    def _open(path: Path, flags: int) -> int:
        try:
            fd = os.open(path, flags | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0), 0o600)
        except OSError as exc:
            raise ApprovalIntentError(f"cannot safely open {path.name}: {exc.strerror}") from exc
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) & 0o077
        ):
            os.close(fd)
            raise ApprovalIntentError("approval intent files must be private regular files")
        return fd

    @contextmanager
    def _lock(self, task_id: str) -> Iterator[Path]:
        self._prepare()
        path = self._path(task_id)
        lock_path = path.with_suffix(".lock")
        fd = self._open(lock_path, os.O_RDWR | os.O_CREAT)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield path
        except OSError as exc:
            raise ApprovalIntentError("could not lock approval intent history") from exc
        finally:
            os.close(fd)

    @staticmethod
    def _payload(record: ApprovalIntentRecord) -> dict:
        return {
            "task_id": record.task_id,
            "scope_digest": record.scope_digest,
            "nonce": record.nonce,
            "execution_id": record.execution_id,
            "approved_at": record.approved_at.isoformat(),
            "expires_at": record.expires_at.isoformat(),
            "actions": list(record.actions),
            "task_record_id": record.task_record_id,
            "approval_epoch": record.approval_epoch,
            "approval_digest": record.approval_digest,
            "execution_key": record.execution_key,
            "signer_status": record.signer_status,
            "execution_permitted": False,
        }

    @classmethod
    def _parse(cls, data: object, task_id: str, line_number: int) -> ApprovalIntentRecord:
        if (
            not isinstance(data, dict)
            or set(data) not in (cls._FIELDS, cls._LEGACY_FIELDS)
            or data.get("task_id") != task_id
            or data.get("execution_permitted") is not False
        ):
            raise ApprovalIntentError(f"approval intent record {line_number} has invalid identity or execution gate")
        try:
            return ApprovalIntentRecord(
                task_id=data["task_id"],
                scope_digest=data["scope_digest"],
                nonce=data["nonce"],
                execution_id=data["execution_id"],
                approved_at=datetime.fromisoformat(data["approved_at"]),
                expires_at=datetime.fromisoformat(data["expires_at"]),
                actions=tuple(data["actions"]),
                task_record_id=data.get("task_record_id"),
                approval_epoch=data.get("approval_epoch"),
                approval_digest=data.get("approval_digest"),
                execution_key=data.get("execution_key"),
                signer_status=data["signer_status"],
                execution_permitted=data["execution_permitted"],
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise ApprovalIntentError(f"approval intent record {line_number} is invalid") from exc

    def _read(self, path: Path, task_id: str) -> list[ApprovalIntentRecord]:
        if not path.exists():
            return []
        fd = self._open(path, os.O_RDONLY)
        try:
            chunks = []
            while True:
                block = os.read(fd, 65536)
                if not block:
                    break
                chunks.append(block)
            raw = b"".join(chunks)
        finally:
            os.close(fd)
        if raw and not raw.endswith(b"\n"):
            raise ApprovalIntentError("approval intent history has an incomplete final record")
        records: list[ApprovalIntentRecord] = []
        nonces: set[str] = set()
        execution_ids: set[str] = set()
        for number, line in enumerate(raw.splitlines(), 1):
            try:
                data = json.loads(line)
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ApprovalIntentError(f"approval intent record {number} is malformed") from exc
            record = self._parse(data, task_id, number)
            if record.nonce in nonces or record.execution_id in execution_ids:
                raise ApprovalIntentError(f"approval intent record {number} reuses a nonce or execution ID")
            nonces.add(record.nonce)
            execution_ids.add(record.execution_id)
            records.append(record)
        return records

    def records(self, task_id: str) -> tuple[ApprovalIntentRecord, ...]:
        with self._lock(task_id) as path:
            return tuple(self._read(path, task_id))

    def save_once(self, record: ApprovalIntentRecord) -> Path:
        with self._lock(record.task_id) as path:
            existing = self._read(path, record.task_id)
            if any(old.nonce == record.nonce or old.execution_id == record.execution_id for old in existing):
                raise ApprovalIntentExists("nonce or execution ID already exists for this task")
            payload = json.dumps(
                self._payload(record), sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
            ).encode("utf-8") + b"\n"
            created = not path.exists()
            fd = self._open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND)
            try:
                view = memoryview(payload)
                while view:
                    written = os.write(fd, view)
                    if written <= 0:
                        raise ApprovalIntentError("incomplete append; manual recovery required")
                    view = view[written:]
                os.fsync(fd)
            except OSError as exc:
                raise ApprovalIntentError("approval intent append failed; manual recovery required") from exc
            finally:
                os.close(fd)
            if created:
                dir_fd = os.open(self.root, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
                try:
                    os.fsync(dir_fd)
                finally:
                    os.close(dir_fd)
            return path

    def load(self, task_id: str) -> ApprovalIntentRecord:
        """Return the latest valid intent; use records() to inspect the full history."""
        with self._lock(task_id) as path:
            history = self._read(path, task_id)
            if not history:
                raise ApprovalIntentError("approval intent does not exist")
            return history[-1]
