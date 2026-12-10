import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest

from career_radar.database.connection import DEFAULT_DB_PATH, PROJECT_ROOT, connect
from career_radar.database.migrations import MIGRATIONS, current_version, migrate
from career_radar.database.repository import (
    NewCompany,
    NewJobPosting,
    get_company,
    get_job_posting,
    insert_company,
    insert_job_posting,
)

NOW = "2026-12-10T00:00:00Z"


@pytest.fixture
def conn() -> Iterator[sqlite3.Connection]:
    c = connect(":memory:")
    migrate(c)
    yield c
    c.close()


def make_company(url: str = "https://example.com/c/1", name: str = "Acme") -> NewCompany:
    return NewCompany(
        name=name, normalized_name=name.lower(), source_name="test", source_url=url, collected_at=NOW
    )


def make_job(company_id: int, url: str = "https://example.com/j/1") -> NewJobPosting:
    return NewJobPosting(
        company_id=company_id, title="Engineer", source_name="test", source_url=url, collected_at=NOW
    )


def test_connect_to_file_creates_directory(tmp_path: Path) -> None:
    db = tmp_path / "nested" / "dir" / "test.db"
    c = connect(db)
    try:
        assert db.exists()
        assert c.execute("SELECT 1").fetchone()[0] == 1
    finally:
        c.close()


def test_memory_database_supported() -> None:
    c = connect(":memory:")
    try:
        assert c.execute("SELECT 1").fetchone()[0] == 1
    finally:
        c.close()


def test_default_path_is_project_root_independent_of_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    assert DEFAULT_DB_PATH == PROJECT_ROOT / "data" / "career_radar.db"
    assert (PROJECT_ROOT / "pyproject.toml").exists()


def test_foreign_keys_enabled_and_rows_are_named(conn: sqlite3.Connection) -> None:
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert conn.execute("SELECT 1 AS one").fetchone()["one"] == 1


def test_initial_migration_creates_schema(conn: sqlite3.Connection) -> None:
    assert current_version(conn) == len(MIGRATIONS)
    tables = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"schema_version", "companies", "job_postings"} <= tables


def test_migrate_twice_applies_once(conn: sqlite3.Connection) -> None:
    assert migrate(conn) == len(MIGRATIONS)
    assert conn.execute("SELECT COUNT(*) FROM schema_version").fetchone()[0] == len(MIGRATIONS)


def test_company_round_trip(conn: sqlite3.Connection) -> None:
    company_id = insert_company(conn, make_company())
    row = get_company(conn, company_id)
    assert row["name"] == "Acme"
    assert row["source_url"] == "https://example.com/c/1"
    assert row["collected_at"] == NOW
    assert row["created_at"].endswith("Z") and row["updated_at"].endswith("Z")


def test_same_name_companies_from_different_sources_allowed(conn: sqlite3.Connection) -> None:
    insert_company(conn, make_company(url="https://example.com/c/1"))
    insert_company(conn, make_company(url="https://example.com/c/2"))


def test_duplicate_company_source_rejected(conn: sqlite3.Connection) -> None:
    insert_company(conn, make_company())
    with pytest.raises(sqlite3.IntegrityError):
        insert_company(conn, make_company())


def test_job_posting_round_trip(conn: sqlite3.Connection) -> None:
    company_id = insert_company(conn, make_company())
    job_id = insert_job_posting(conn, make_job(company_id))
    row = get_job_posting(conn, job_id)
    assert row["company_id"] == company_id
    assert row["title"] == "Engineer"
    assert row["status"] == "unknown"


def test_job_with_missing_company_rejected(conn: sqlite3.Connection) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        insert_job_posting(conn, make_job(company_id=999))


def test_duplicate_job_source_rejected(conn: sqlite3.Connection) -> None:
    company_id = insert_company(conn, make_company())
    insert_job_posting(conn, make_job(company_id))
    with pytest.raises(sqlite3.IntegrityError):
        insert_job_posting(conn, make_job(company_id))


def test_company_with_postings_cannot_be_deleted(conn: sqlite3.Connection) -> None:
    company_id = insert_company(conn, make_company())
    insert_job_posting(conn, make_job(company_id))
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("DELETE FROM companies WHERE id = ?", (company_id,))
    assert get_company(conn, company_id) is not None


def test_failed_migration_rolls_back() -> None:
    c = connect(":memory:")
    try:
        migrate(c)
        bad = MIGRATIONS + ((2, ("CREATE TABLE partial (id INTEGER)", "NOT VALID SQL")),)
        with pytest.raises(sqlite3.Error):
            migrate(c, bad)
        assert current_version(c) == 1
        tables = {r["name"] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert "partial" not in tables
        assert not c.in_transaction
    finally:
        c.close()
