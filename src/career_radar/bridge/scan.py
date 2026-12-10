"""Repository-wide comment scan (pure; the page fetcher is injected).

GitHub lists repository comments newest first (`sort=created&direction=desc`).
We walk pages from the newest until we pass the cursor by a safety overlap.
Comment ids are *assumed* roughly monotonic with creation time (not guaranteed),
so the cursor is the (created_at, id) pair and the stop point is deliberately
older than the cursor; re-seen comments are harmless because requests are
deduplicated by comment id.

If new comments arrive between page fetches, items shift toward later pages:
that can only cause duplicates (removed by id), never a gap in a newest-first walk.
"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta

from career_radar.bridge.logic import Comment, parse_repo_comments

PER_PAGE = 100
OVERLAP = timedelta(minutes=5)
MAX_PAGES = 20


class ScanError(Exception):
    """A scan could not be completed; the cursor must not advance."""


@dataclass(frozen=True)
class Cursor:
    created_at: str
    id: int


@dataclass(frozen=True)
class ScanResult:
    comments: list[Comment]  # accepted plain-Issue comments, deduplicated by id
    newest: Cursor | None  # newest comment seen at all (including PR comments)
    rejected: int  # records not accepted as Issue comments (PR or unexpected URL)


def _parse_time(value: str) -> datetime:
    return datetime.fromisoformat(value)


def scan_repo(
    fetch_page: Callable[[int], list[dict]],
    repo: str,
    cursor: Cursor | None,
    max_pages: int = MAX_PAGES,
) -> ScanResult:
    """Scan newest-first until past `cursor - OVERLAP`. With no cursor, read one page.

    Any exception from `fetch_page` propagates, so a failed page never yields a
    partial result.
    """
    by_id: dict[int, Comment] = {}
    rejected = 0
    newest: Cursor | None = None
    limit = 1 if cursor is None else max_pages
    stop_before = _parse_time(cursor.created_at) - OVERLAP if cursor else None

    for page in range(1, limit + 1):
        raw = fetch_page(page)
        comments, bad = parse_repo_comments(repo, raw)
        rejected += bad
        for comment in comments:
            by_id[comment.id] = comment
        for item in raw:
            seen = Cursor(item["created_at"], int(item["id"]))
            if newest is None or (seen.created_at, seen.id) > (newest.created_at, newest.id):
                newest = seen
        if len(raw) < PER_PAGE:
            break
        if stop_before and _parse_time(raw[-1]["created_at"]) < stop_before:
            break
        if cursor is None:
            break  # baseline reads only the newest page by design
    else:
        raise ScanError(f"did not reach the cursor within {limit} pages; cursor not advanced")
    return ScanResult(list(by_id.values()), newest, rejected)
