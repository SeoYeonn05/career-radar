"""Task configuration from ``~/.career-radar/config.toml`` (standard-library ``tomllib``).

Format (version 1)::

    version = 1

    [defaults]                       # applies to every repository unless it overrides a key
    allow = ["src/**", "tests/**"]   # glob patterns (scope.py rules); required, not empty
    protected = [".github/**"]       # optional
    approval_ttl_seconds = 86400     # optional, NO default: how long an approval may be acted on
                                     # (without it settings are valid but no approval can be recorded)

    [defaults.limits]                # all required except estimated_cost_stop_usd
    max_calls_total = 8
    max_elapsed_seconds = 3600
    max_review_rounds = 2
    block_on_unknown_cost = true
    estimated_cost_stop_usd = 5.0    # optional stop signal on the client-side ESTIMATE
    [defaults.limits.max_calls_per_kind]
    design = 2

    [repos."owner/name"]             # same keys; a key set here replaces the default
    allow = ["src/**"]

Rules
- There are NO built-in budget numbers: the values above are examples only. A missing required
  value makes ``Config.settings_for`` raise; no settings are returned for a repository that cannot
  be run safely. ``approval_ttl_seconds`` is the one setting that may be absent (``None``): no
  lifetime is invented, and recording an approval without one fails with ``ttl_required``.
- Unknown keys are errors (a typo must not be silently ignored). There are no keys to switch on
  automatic implementation, tests, publishing or merging: none exists in this version, and a key
  such as ``auto_merge`` is rejected like any other unknown key.
- Merge: a repository entry replaces the same key of ``[defaults]``; ``limits`` is merged key by key,
  and ``max_calls_per_kind`` is replaced as a whole.
- The file must be owned by the user with mode 0600, at most 64 KiB; anything else is refused.
- ``config_digest`` hashes the EFFECTIVE settings by meaning (order of patterns, formatting,
  comments and where a value was written do not matter). An approval stores it; a changed digest
  means the approval is stale (see task_record.approval_problem).
"""

import math
import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from career_radar.bridge import safe_fs
from career_radar.bridge.scope import PathError, compile_glob
from career_radar.bridge.task_record import (
    MAX_PATTERN_CHARS,
    MAX_PATTERNS,
    MAX_SAFE_INT,
    TaskRecordError,
    limits_to_dict,
    repo_key,
    sha256_digest,
    validate_repo,
)
from career_radar.bridge.tasks import Limits

CONFIG_VERSION = 1
CONFIG_FILE = "config.toml"
MAX_CONFIG_BYTES = 64 * 1024
DIGEST_VERSION = 1

_SETTING_KEYS = frozenset({"allow", "protected", "approval_ttl_seconds", "limits"})
_LIMIT_KEYS = frozenset(
    {"max_calls_total", "max_calls_per_kind", "max_elapsed_seconds", "max_review_rounds",
     "block_on_unknown_cost", "estimated_cost_stop_usd"}
)
_REQUIRED_LIMIT_KEYS = _LIMIT_KEYS - {"estimated_cost_stop_usd"}
_KIND_RE = re.compile(r"[a-z][a-z0-9_]{0,31}", re.ASCII)


class ConfigError(ValueError):
    """The configuration is not acceptable. ``reason`` is a stable code."""

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason


@dataclass(frozen=True)
class PartialSettings:
    """What one table ([defaults] or one repository) sets; None / missing means "not set here"."""

    allow: tuple[str, ...] | None = None
    protected: tuple[str, ...] | None = None
    approval_ttl_seconds: int | None = None
    limits: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class RepoSettings:
    """Complete, validated settings of one repository."""

    repo: str
    limits: Limits
    allow: tuple[str, ...]
    protected: tuple[str, ...]
    approval_ttl_seconds: int | None  # None: not configured; task_record.new_approval then refuses


@dataclass(frozen=True)
class Config:
    defaults: PartialSettings
    repos: dict[str, PartialSettings]  # keys are "owner/name" in lower case

    @staticmethod
    def empty() -> "Config":
        return Config(PartialSettings(), {})

    def settings_for(self, repo: str) -> RepoSettings:
        """Effective settings of ``repo`` or ConfigError (``missing_required`` and friends)."""
        try:
            key = "/".join(repo_key(repo))
        except TaskRecordError as exc:
            raise ConfigError("bad_repo", str(exc)) from exc
        specific = self.repos.get(key, PartialSettings())
        defaults = self.defaults
        allow = specific.allow if specific.allow is not None else defaults.allow
        protected = specific.protected if specific.protected is not None else defaults.protected
        ttl = (
            specific.approval_ttl_seconds if specific.approval_ttl_seconds is not None
            else defaults.approval_ttl_seconds
        )
        merged = {**defaults.limits, **specific.limits}
        missing = [name for name in sorted(_REQUIRED_LIMIT_KEYS) if name not in merged]
        if not allow:
            missing.append("allow")
        # approval_ttl_seconds may stay None: it is not a limit and there is no default lifetime.
        # The approval step (task_record.new_approval) refuses to run without it.
        if missing:
            raise ConfigError("missing_required", f"{repo}: {', '.join(missing)}")
        try:
            limits = Limits(
                max_calls_total=merged["max_calls_total"],
                max_calls_per_kind=dict(merged["max_calls_per_kind"]),
                max_elapsed_seconds=merged["max_elapsed_seconds"],
                max_review_rounds=merged["max_review_rounds"],
                block_on_unknown_cost=merged["block_on_unknown_cost"],
                estimated_cost_stop_usd=merged.get("estimated_cost_stop_usd"),
            )
        except ValueError as exc:
            raise ConfigError("bad_limits", f"{repo}: {exc}") from exc
        return RepoSettings(
            repo=repo, limits=limits, allow=tuple(allow), protected=tuple(protected or ()),
            approval_ttl_seconds=ttl,
        )


# --- parsing ------------------------------------------------------------------------------------


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _int(value: object, where: str, *, minimum: int) -> int:
    if not _is_int(value) or value < minimum or value > MAX_SAFE_INT:  # type: ignore[operator]
        raise ConfigError("bad_value", f"{where} must be an integer >= {minimum}")
    return value  # type: ignore[return-value]


def _table(value: object, where: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ConfigError("bad_value", f"{where} must be a table")
    return value


def _only_keys(table: dict[str, Any], where: str, allowed: frozenset[str]) -> None:
    unknown = sorted(str(key)[:40] for key in table if key not in allowed)
    if unknown:
        raise ConfigError("unknown_key", f"{where}: {', '.join(unknown)}")


def _patterns(value: object, where: str) -> tuple[str, ...]:
    if not isinstance(value, list) or len(value) > MAX_PATTERNS:
        raise ConfigError("bad_value", f"{where} must be a list of at most {MAX_PATTERNS} patterns")
    for item in value:
        if not isinstance(item, str) or not item or len(item) > MAX_PATTERN_CHARS:
            raise ConfigError("bad_value", f"{where} must contain non-empty pattern strings")
        try:
            compile_glob(item)
        except PathError as exc:
            raise ConfigError("bad_pattern", f"{where}: {exc}") from exc
    return tuple(value)


def _limits_table(value: object, where: str) -> dict[str, Any]:
    table = _table(value, where)
    _only_keys(table, where, _LIMIT_KEYS)
    out: dict[str, Any] = {}
    for key in ("max_calls_total", "max_elapsed_seconds", "max_review_rounds"):
        if key in table:
            out[key] = _int(table[key], f"{where}.{key}", minimum=0)
    if "block_on_unknown_cost" in table:
        if not isinstance(table["block_on_unknown_cost"], bool):
            raise ConfigError("bad_value", f"{where}.block_on_unknown_cost must be true or false")
        out["block_on_unknown_cost"] = table["block_on_unknown_cost"]
    if "estimated_cost_stop_usd" in table:
        stop = table["estimated_cost_stop_usd"]
        if isinstance(stop, bool) or not isinstance(stop, (int, float)):
            raise ConfigError("bad_value", f"{where}.estimated_cost_stop_usd must be a number")
        if isinstance(stop, float) and not math.isfinite(stop):
            raise ConfigError("bad_value", f"{where}.estimated_cost_stop_usd must be finite")
        if not 0 < stop <= MAX_SAFE_INT:
            raise ConfigError("bad_value", f"{where}.estimated_cost_stop_usd must be positive")
        out["estimated_cost_stop_usd"] = stop
    if "max_calls_per_kind" in table:
        kinds = _table(table["max_calls_per_kind"], f"{where}.max_calls_per_kind")
        out["max_calls_per_kind"] = {
            _kind(name, where): _int(count, f"{where}.max_calls_per_kind.{name}", minimum=0)
            for name, count in kinds.items()
        }
    return out


def _kind(name: object, where: str) -> str:
    if not isinstance(name, str) or _KIND_RE.fullmatch(name) is None:
        raise ConfigError("bad_value", f"{where}.max_calls_per_kind has an invalid kind name")
    return name


def _settings_table(value: object, where: str) -> PartialSettings:
    table = _table(value, where)
    _only_keys(table, where, _SETTING_KEYS)
    ttl = table.get("approval_ttl_seconds")
    return PartialSettings(
        allow=_patterns(table["allow"], f"{where}.allow") if "allow" in table else None,
        protected=_patterns(table["protected"], f"{where}.protected") if "protected" in table else None,
        approval_ttl_seconds=None if ttl is None else _int(ttl, f"{where}.approval_ttl_seconds", minimum=1),
        limits=_limits_table(table["limits"], f"{where}.limits") if "limits" in table else {},
    )


def parse_config(data: object) -> Config:
    """Validate a parsed TOML document (pure). Raises ConfigError."""
    top = _table(data, "config")
    version = top.get("version")
    if not _is_int(version):
        raise ConfigError("bad_version", "version must be an integer")
    if version > CONFIG_VERSION:
        raise ConfigError("future_version", f"config version {version} is newer than {CONFIG_VERSION}")
    if version != CONFIG_VERSION:
        raise ConfigError("bad_version", f"unsupported config version {version}")
    _only_keys(top, "config", frozenset({"version", "defaults", "repos"}))
    defaults = _settings_table(top["defaults"], "defaults") if "defaults" in top else PartialSettings()
    repos: dict[str, PartialSettings] = {}
    for name, entry in _table(top.get("repos", {}), "repos").items():
        try:
            key = "/".join(repo_key(validate_repo(name)))
        except TaskRecordError as exc:
            raise ConfigError("bad_repo", str(exc)) from exc
        if key in repos:
            raise ConfigError("duplicate_repo", f"{name} appears twice (names are case-insensitive)")
        repos[key] = _settings_table(entry, f"repos.{name}")
    return Config(defaults, repos)


def load_config(base: Path | None = None, *, uid: int | None = None) -> Config:
    """Read ``<base>/config.toml`` (default ``~/.career-radar``). A missing file gives an empty
    configuration; an unsafe or invalid file raises ConfigError."""
    try:
        safe_fs.check_supported()
    except safe_fs.SafeFsError as exc:
        raise ConfigError(exc.reason, str(exc)) from exc
    base_path = Path(base) if base is not None else Path.home() / ".career-radar"
    try:
        base_fd = safe_fs.open_base(base_path, create=False, uid=uid)
    except safe_fs.SafeFsError as exc:
        if exc.reason == "not_found":
            return Config.empty()
        raise ConfigError(exc.reason, str(exc)) from exc
    try:
        try:
            raw = safe_fs.read_file(base_fd, CONFIG_FILE, max_bytes=MAX_CONFIG_BYTES, uid=uid)
        except safe_fs.SafeFsError as exc:
            raise ConfigError(exc.reason, str(exc)) from exc
    finally:
        os.close(base_fd)
    if raw is None:
        return Config.empty()
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ConfigError("bad_utf8", str(exc)[:60]) from exc
    try:
        parsed = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError("bad_toml", str(exc)[:80]) from exc
    except RecursionError as exc:  # absurdly deep nesting inside the 64 KiB limit
        raise ConfigError("bad_toml", "nesting is too deep") from exc
    return parse_config(parsed)


# --- digest -----------------------------------------------------------------------------------------


def config_digest(settings: RepoSettings) -> str:
    """``sha256:<hex>`` of the effective settings, independent of how the file was written."""
    limits = limits_to_dict(settings.limits)
    if limits["estimated_cost_stop_usd"] is not None:
        limits["estimated_cost_stop_usd"] = float(limits["estimated_cost_stop_usd"])  # 5 and 5.0 are one value
    payload = {
        "digest_version": DIGEST_VERSION,
        "repo": "/".join(repo_key(settings.repo)),
        "allow": sorted(set(settings.allow)),
        "protected": sorted(set(settings.protected)),
        "approval_ttl_seconds": settings.approval_ttl_seconds,
        "limits": limits,
    }
    return sha256_digest(payload)
