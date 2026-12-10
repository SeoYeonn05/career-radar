import re
import sqlite3
from collections.abc import Iterator
from dataclasses import replace

import pytest

from career_radar.database.connection import connect
from career_radar.database.migrations import migrate
from career_radar.database.repository import (
    NewCompany,
    NewJobPosting,
    get_company,
    get_job_posting,
    insert_job_posting,
    upsert_company,
    upsert_job_posting,
)
from career_radar.database.timestamps import utc_now

T1 = "2026-12-10T01:00:00Z"
T2 = "2026-12-10T02:00:00Z"
T3 = "2026-12-10T03:00:00Z"

COMPANY = NewCompany(
    name="Acme",
    normalized_name="acme",
    source_name="test",
    source_url="https://example.com/c/1",
    collected_at=T1,
    industry="software",
    website_url="https://acme.example",
)


@pytest.fixture
def conn() -> Iterator[sqlite3.Connection]:
    c = connect(":memory:")
    migrate(c)
    yield c
    c.close()


@pytest.fixture
def company_id(conn: sqlite3.Connection) -> int:
    return upsert_company(conn, COMPANY, now=T1)


def make_job(company_id: int, **changes: object) -> NewJobPosting:
    job = NewJobPosting(
        company_id=company_id,
        title="Engineer",
        source_name="test",
        source_url="https://example.com/j/1",
        collected_at=T1,
        location="Seoul",
    )
    return replace(job, **changes)


def count(conn: sqlite3.Connection, table: str) -> int:
    return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


def test_utc_now_format() -> None:
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", utc_now())


@pytest.mark.parametrize("status", ["open", "closed", "unknown"])
def test_allowed_status_saved(conn: sqlite3.Connection, company_id: int, status: str) -> None:
    job_id = insert_job_posting(conn, make_job(company_id, status=status))
    assert get_job_posting(conn, job_id)["status"] == status


def test_invalid_status_rejected_in_python(company_id: int) -> None:
    with pytest.raises(ValueError):
        make_job(company_id, status="expired")


def test_invalid_status_rejected_by_database(conn: sqlite3.Connection, company_id: int) -> None:
    job_id = insert_job_posting(conn, make_job(company_id))
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE job_postings SET status = 'expired' WHERE id = ?", (job_id,))


def test_company_upsert_keeps_row_count_id_and_created_at(
    conn: sqlite3.Connection, company_id: int
) -> None:
    created_at = get_company(conn, company_id)["created_at"]
    second_id = upsert_company(conn, replace(COMPANY, collected_at=T2), now=T2)
    assert second_id == company_id
    assert count(conn, "companies") == 1
    row = get_company(conn, company_id)
    assert row["created_at"] == created_at
    assert row["collected_at"] == T2


def test_job_upsert_keeps_row_count_id_and_created_at(
    conn: sqlite3.Connection, company_id: int
) -> None:
    job_id = upsert_job_posting(conn, make_job(company_id), now=T1)
    created_at = get_job_posting(conn, job_id)["created_at"]
    second_id = upsert_job_posting(conn, make_job(company_id, collected_at=T2), now=T2)
    assert second_id == job_id
    assert count(conn, "job_postings") == 1
    row = get_job_posting(conn, job_id)
    assert row["created_at"] == created_at
    assert row["collected_at"] == T2


def test_updated_at_changes_only_when_content_changes(
    conn: sqlite3.Connection, company_id: int
) -> None:
    job_id = upsert_job_posting(conn, make_job(company_id), now=T1)
    stamp = get_job_posting(conn, job_id)["updated_at"]

    upsert_job_posting(conn, make_job(company_id, collected_at=T2), now=T2)
    row = get_job_posting(conn, job_id)
    assert row["updated_at"] == stamp  # same content, only collected_at moved
    assert row["collected_at"] == T2

    upsert_job_posting(conn, make_job(company_id, collected_at=T3, title="Senior Engineer"), now=T3)
    row = get_job_posting(conn, job_id)
    assert row["updated_at"] == T3
    assert row["title"] == "Senior Engineer"


def test_company_updated_at_changes_only_when_content_changes(
    conn: sqlite3.Connection, company_id: int
) -> None:
    stamp = get_company(conn, company_id)["updated_at"]
    upsert_company(conn, replace(COMPANY, collected_at=T2), now=T2)
    assert get_company(conn, company_id)["updated_at"] == stamp
    upsert_company(conn, replace(COMPANY, collected_at=T3, industry="fintech"), now=T3)
    row = get_company(conn, company_id)
    assert row["updated_at"] == T3 and row["industry"] == "fintech"


def test_none_does_not_erase_existing_values(conn: sqlite3.Connection, company_id: int) -> None:
    sparse = NewCompany(
        name="Acme",
        normalized_name="acme",
        source_name="test",
        source_url="https://example.com/c/1",
        collected_at=T2,
    )
    upsert_company(conn, sparse, now=T2)
    row = get_company(conn, company_id)
    assert row["industry"] == "software"
    assert row["website_url"] == "https://acme.example"
    assert row["updated_at"] != T2  # nothing actually changed


def test_unknown_status_does_not_overwrite_known_status(
    conn: sqlite3.Connection, company_id: int
) -> None:
    job_id = upsert_job_posting(conn, make_job(company_id, status="open"), now=T1)
    upsert_job_posting(conn, make_job(company_id, collected_at=T2), now=T2)  # status unknown
    assert get_job_posting(conn, job_id)["status"] == "open"
    upsert_job_posting(conn, make_job(company_id, collected_at=T3, status="closed"), now=T3)
    assert get_job_posting(conn, job_id)["status"] == "closed"
