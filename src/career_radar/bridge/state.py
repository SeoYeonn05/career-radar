"""Watcher state (schema v2), stored outside the repository (default ~/.career-radar).

File layout:
    {"version": 2,
     "repos": {"owner/repo": {cursor, requests, issue_attempts, daily, issue_kinds}},
     "owner/repo#1": {...}}      <- legacy v1 entries, never modified or deleted here

The legacy entries are preserved verbatim; a one-time backup copy is made before
the first v2 write.
"""

import json
import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_STATE_PATH = Path.home() / ".career-radar" / "bridge-state.json"
STATE_VERSION = 2

PENDING, HANDLED, FAILED, SKIPPED, NEEDS_ATTENTION = (
    "pending", "handled", "failed", "skipped", "needs_attention",
)
STATUSES = (PENDING, HANDLED, FAILED, SKIPPED, NEEDS_ATTENTION)


class StateError(Exception):
    """The state file exists but cannot be trusted; the user must fix or remove it."""


@dataclass
class Request:
    issue: int
    created_at: str
    status: str = PENDING
    attempts: int = 0


@dataclass
class RepoState:
    # Last point up to which every page was scanned and candidates were saved as requests.
    cursor_created_at: str
    cursor_id: int
    requests: dict[int, Request] = field(default_factory=dict)  # also the global dedupe set
    issue_attempts: dict[int, int] = field(default_factory=dict)  # historical total per issue; not a request gate
    daily_date: str = ""  # KST date (YYYY-MM-DD) the daily counter belongs to
    daily_count: int = 0
    issue_kinds: dict[int, str] = field(default_factory=dict)  # "issue" or "pr"


def _read_all(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise StateError(f"cannot read state file {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise StateError(f"state file {path} must contain a JSON object")
    if int(data.get("version", 1)) > STATE_VERSION:
        raise StateError(f"state file {path} is from a newer version; refusing to touch it")
    return data


def _to_json(state: RepoState) -> dict:
    return {
        "cursor": {"created_at": state.cursor_created_at, "id": state.cursor_id},
        "requests": {
            str(rid): {"issue": r.issue, "created_at": r.created_at, "status": r.status, "attempts": r.attempts}
            for rid, r in sorted(state.requests.items())
        },
        "issue_attempts": {str(k): v for k, v in sorted(state.issue_attempts.items())},
        "daily": {"date": state.daily_date, "count": state.daily_count},
        "issue_kinds": {str(k): v for k, v in sorted(state.issue_kinds.items())},
    }


def _from_json(entry: dict) -> RepoState:
    requests = {}
    for rid, r in entry["requests"].items():
        if r["status"] not in STATUSES:
            raise ValueError(f"unknown status {r['status']!r}")
        attempts = int(r.get("attempts", 0))  # backward-compatible with existing v2 state files
        if attempts < 0:
            raise ValueError(f"negative attempt count for request {rid!r}")
        requests[int(rid)] = Request(int(r["issue"]), r["created_at"], r["status"], attempts)
    return RepoState(
        cursor_created_at=entry["cursor"]["created_at"],
        cursor_id=int(entry["cursor"]["id"]),
        requests=requests,
        issue_attempts={int(k): int(v) for k, v in entry["issue_attempts"].items()},
        daily_date=entry["daily"]["date"],
        daily_count=int(entry["daily"]["count"]),
        issue_kinds={int(k): v for k, v in entry["issue_kinds"].items()},
    )


def load_repo_state(path: Path, repo: str) -> RepoState | None:
    """Return the v2 state for a repo, or None if no baseline exists yet. Read-only."""
    entry = _read_all(path).get("repos", {}).get(repo)
    if entry is None:
        return None
    try:
        return _from_json(entry)
    except (KeyError, TypeError, ValueError) as exc:
        raise StateError(f"state entry for {repo} is malformed: {exc!r}") from exc


def save_repo_state(path: Path, repo: str, state: RepoState) -> None:
    """Atomically write one repo's state (temp file + fsync + replace).

    Cursor, requests and counters are in one JSON document, so they are always
    saved together or not at all.
    """
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    data = _read_all(path)
    if path.exists() and "version" not in data:
        backup = path.with_name(path.name + ".v1.bak")
        if not backup.exists():
            shutil.copy2(path, backup)
    data["version"] = STATE_VERSION
    data.setdefault("repos", {})[repo] = _to_json(state)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=2)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)


def read_legacy_entries(path: Path, repo: str) -> dict[int, tuple[set[int], set[int]]]:
    """Legacy v1 `repo#issue` entries as {issue: (handled_ids, failed_ids)}. Read-only."""
    legacy: dict[int, tuple[set[int], set[int]]] = {}
    prefix = f"{repo}#"
    for key, entry in _read_all(path).items():
        if not key.startswith(prefix):
            continue
        try:
            issue = int(key[len(prefix):])
            handled = {int(i) for i in entry.get("handled_ids", [])}
            failed = {int(i) for i in entry.get("failed_ids", [])}
        except (AttributeError, TypeError, ValueError) as exc:
            raise StateError(f"legacy state entry {key!r} is malformed: {exc!r}") from exc
        legacy[issue] = (handled, failed)
    return legacy
