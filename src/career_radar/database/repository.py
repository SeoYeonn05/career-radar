"""Minimal reads and writes for companies and job postings.

Only raw collected facts are stored here. Duplicate inserts raise
`sqlite3.IntegrityError`; callers decide whether to skip or update.
"""

import sqlite3
from dataclasses import asdict, dataclass, fields

from career_radar.database.timestamps import utc_now

JOB_STATUSES = ("open", "closed", "unknown")


@dataclass(frozen=True)
class NewCompany:
    name: str
    normalized_name: str
    source_name: str
    source_url: str
    collected_at: str  # UTC ISO 8601
    industry: str | None = None
    company_size: str | None = None
    description: str | None = None
    website_url: str | None = None
    careers_url: str | None = None


@dataclass(frozen=True)
class NewJobPosting:
    company_id: int
    title: str
    source_name: str
    source_url: str
    collected_at: str  # UTC ISO 8601
    job_category: str | None = None
    employment_type: str | None = None
    description: str | None = None
    qualifications: str | None = None
    preferred_qualifications: str | None = None
    location: str | None = None
    posted_at: str | None = None
    deadline_at: str | None = None
    # Set "closed" only when the source confirms it; a passed deadline is not proof.
    status: str = "unknown"

    def __post_init__(self) -> None:
        if self.status not in JOB_STATUSES:
            raise ValueError(f"status must be one of {JOB_STATUSES}, got {self.status!r}")


# Columns that identify a record; never updated by an upsert.
_KEY_COLUMNS = ("source_name", "source_url")


def _merged(column: str) -> str:
    """SQL for the value a column takes on conflict: new data wins unless it is empty."""
    if column == "status":
        return "CASE WHEN excluded.status = 'unknown' THEN status ELSE excluded.status END"
    return f"COALESCE(excluded.{column}, {column})"


def _upsert(
    conn: sqlite3.Connection, table: str, record: NewCompany | NewJobPosting, now: str | None
) -> int:
    """Insert, or update the row with the same (source_name, source_url).

    Keeps id and created_at, always refreshes collected_at, never overwrites a
    stored value with None (or status 'unknown'), and bumps updated_at only if a
    value actually changed. Column names come from the dataclasses; values are
    bound parameters.
    """
    columns = [f.name for f in fields(record)]
    mergeable = [c for c in columns if c not in _KEY_COLUMNS and c != "collected_at"]
    changed = " OR ".join(f"{c} IS NOT {_merged(c)}" for c in mergeable)
    assignments = [f"{c} = {_merged(c)}" for c in mergeable]
    assignments.append("collected_at = excluded.collected_at")
    assignments.append(f"updated_at = CASE WHEN {changed} THEN :now ELSE updated_at END")
    sql = (
        f"INSERT INTO {table} ({', '.join(columns)}) "
        f"VALUES ({', '.join(':' + c for c in columns)}) "
        f"ON CONFLICT ({', '.join(_KEY_COLUMNS)}) DO UPDATE SET {', '.join(assignments)} "
        "RETURNING id"
    )
    return conn.execute(sql, {**asdict(record), "now": now or utc_now()}).fetchone()[0]


def upsert_company(conn: sqlite3.Connection, company: NewCompany, now: str | None = None) -> int:
    """Return the company id. `now` overrides the updated_at time (for tests)."""
    return _upsert(conn, "companies", company, now)


def upsert_job_posting(
    conn: sqlite3.Connection, posting: NewJobPosting, now: str | None = None
) -> int:
    """Return the posting id. `now` overrides the updated_at time (for tests)."""
    return _upsert(conn, "job_postings", posting, now)


def _insert(conn: sqlite3.Connection, table: str, record: NewCompany | NewJobPosting) -> int:
    # Table and column names come from this module's dataclasses, never from input;
    # all values are bound parameters.
    columns = [f.name for f in fields(record)]
    sql = (
        f"INSERT INTO {table} ({', '.join(columns)}) "
        f"VALUES ({', '.join(':' + c for c in columns)})"
    )
    cursor = conn.execute(sql, asdict(record))
    return cursor.lastrowid


def insert_company(conn: sqlite3.Connection, company: NewCompany) -> int:
    return _insert(conn, "companies", company)


def insert_job_posting(conn: sqlite3.Connection, posting: NewJobPosting) -> int:
    return _insert(conn, "job_postings", posting)


def get_company(conn: sqlite3.Connection, company_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM companies WHERE id = ?", (company_id,)).fetchone()


def get_job_posting(conn: sqlite3.Connection, posting_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM job_postings WHERE id = ?", (posting_id,)).fetchone()
