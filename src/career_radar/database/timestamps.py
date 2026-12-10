"""UTC timestamp helper. Format matches the SQL defaults: 2026-12-10T09:30:00Z."""

from datetime import UTC, datetime


def utc_now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
