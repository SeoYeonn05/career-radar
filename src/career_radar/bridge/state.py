"""Watcher state, stored outside the repository (default ~/.career-radar)."""

import json
import os
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_STATE_PATH = Path.home() / ".career-radar" / "bridge-state.json"


class StateError(Exception):
    """The state file exists but cannot be trusted; the user must fix or remove it."""


@dataclass
class State:
    baseline_id: int
    handled_ids: set[int] = field(default_factory=set)  # replied to, or reply already existed
    failed_ids: set[int] = field(default_factory=set)  # Claude/post failed; not retried


def _key(repo: str, issue: int) -> str:
    return f"{repo}#{issue}"


def _read_all(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise StateError(f"cannot read state file {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise StateError(f"state file {path} must contain a JSON object")
    return data


def load_state(path: Path, repo: str, issue: int) -> State | None:
    """Return the saved state for this repo/issue, or None if it was never baselined."""
    entry = _read_all(path).get(_key(repo, issue))
    if entry is None:
        return None
    try:
        return State(
            baseline_id=int(entry["baseline_id"]),
            handled_ids={int(i) for i in entry.get("handled_ids", [])},
            failed_ids={int(i) for i in entry.get("failed_ids", [])},
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise StateError(f"state entry for {_key(repo, issue)} is malformed: {exc!r}") from exc


def save_state(path: Path, repo: str, issue: int, state: State) -> None:
    """Write atomically (temp file + replace) so a crash cannot truncate the state."""
    data = _read_all(path)
    data[_key(repo, issue)] = {
        "baseline_id": state.baseline_id,
        "handled_ids": sorted(state.handled_ids),
        "failed_ids": sorted(state.failed_ids),
    }
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    os.replace(tmp, path)
