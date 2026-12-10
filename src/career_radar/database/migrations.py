"""Versioned, forward-only schema migrations tracked in `schema_version`.

To add a migration, append `(next_version, (statement, ...))` to `MIGRATIONS`.
Never edit an applied migration; write a new one.

Timestamps are UTC ISO 8601 text ending in "Z", e.g. 2026-12-10T09:30:00Z.
"""

import logging
import sqlite3

logger = logging.getLogger(__name__)

Migration = tuple[int, tuple[str, ...]]

_UTC_NOW = "(strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))"

MIGRATIONS: tuple[Migration, ...] = (
    (
        1,
        (
            f"""
            CREATE TABLE companies (
                id              INTEGER PRIMARY KEY,
                name            TEXT NOT NULL,
                normalized_name TEXT NOT NULL,
                industry        TEXT,
                company_size    TEXT,
                description     TEXT,
                website_url     TEXT,
                careers_url     TEXT,
                source_name     TEXT NOT NULL,
                source_url      TEXT NOT NULL,
                collected_at    TEXT NOT NULL,
                created_at      TEXT NOT NULL DEFAULT {_UTC_NOW},
                updated_at      TEXT NOT NULL DEFAULT {_UTC_NOW},
                -- Same-name companies and affiliates are legitimate, so name is not
                -- unique. A company record is identified by where it was collected.
                UNIQUE (source_name, source_url)
            )
            """,
            "CREATE INDEX idx_companies_normalized_name ON companies (normalized_name)",
            f"""
            CREATE TABLE job_postings (
                id                       INTEGER PRIMARY KEY,
                company_id               INTEGER NOT NULL
                                         REFERENCES companies (id) ON DELETE RESTRICT,
                title                    TEXT NOT NULL,
                job_category             TEXT,
                employment_type          TEXT,
                description              TEXT,
                qualifications           TEXT,
                preferred_qualifications TEXT,
                location                 TEXT,
                posted_at                TEXT,
                deadline_at              TEXT,
                status                   TEXT NOT NULL DEFAULT 'unknown'
                                         CHECK (status IN ('open', 'closed', 'unknown')),
                source_name              TEXT NOT NULL,
                source_url               TEXT NOT NULL,
                collected_at             TEXT NOT NULL,
                created_at               TEXT NOT NULL DEFAULT {_UTC_NOW},
                updated_at               TEXT NOT NULL DEFAULT {_UTC_NOW},
                UNIQUE (source_name, source_url)
            )
            """,
            "CREATE INDEX idx_job_postings_company_id ON job_postings (company_id)",
        ),
    ),
)


def current_version(conn: sqlite3.Connection) -> int:
    """Return the highest applied migration version (0 for a fresh database)."""
    conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_version ("
        " version    INTEGER PRIMARY KEY,"
        f" applied_at TEXT NOT NULL DEFAULT {_UTC_NOW})"
    )
    return conn.execute("SELECT COALESCE(MAX(version), 0) FROM schema_version").fetchone()[0]


def migrate(
    conn: sqlite3.Connection, migrations: tuple[Migration, ...] = MIGRATIONS
) -> int:
    """Apply pending migrations in order and return the resulting version.

    Each migration runs in its own transaction together with its
    `schema_version` row. SQLite DDL is transactional, so a failure rolls back
    both the schema changes and the version bump, then re-raises.
    """
    applied = current_version(conn)
    for version, statements in sorted(migrations):
        if version <= applied:
            continue
        conn.execute("BEGIN IMMEDIATE")
        try:
            for statement in statements:
                conn.execute(statement)
            conn.execute("INSERT INTO schema_version (version) VALUES (?)", (version,))
            conn.execute("COMMIT")
        except sqlite3.Error:
            conn.execute("ROLLBACK")
            logger.exception("Migration %d failed and was rolled back", version)
            raise
        logger.info("Applied migration %d", version)
        applied = version
    return applied
