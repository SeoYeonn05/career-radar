"""Watch a whole repository for ChatGPT review requests and answer them with Claude Code.

Dry-run is the default and never writes state, runs Claude, or posts anything.

    # 1. See what exists; nothing is written.
    python -m career_radar.bridge.watcher --once
    # 2. Create the repository baseline (past requests are skipped unless listed).
    python -m career_radar.bridge.watcher --init-baseline [--include-past ID ...]
    # 3. Really answer new requests (Claude runs and replies are posted).
    python -m career_radar.bridge.watcher --execute
    # Debug one issue, read-only (never touches the operating state):
    python -m career_radar.bridge.watcher --issue 5
    # Allow more automatic runs on an issue that hit its limit:
    python -m career_radar.bridge.watcher --resume-issue 5
"""

import argparse
import copy
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from career_radar.bridge import adapters, logic
from career_radar.bridge.lock import AlreadyRunningError, single_instance
from career_radar.bridge.logic import Comment
from career_radar.bridge.scan import Cursor, ScanError, ScanResult, scan_repo
from career_radar.bridge.state import (
    DEFAULT_STATE_PATH,
    FAILED,
    HANDLED,
    NEEDS_ATTENTION,
    PENDING,
    SKIPPED,
    RepoState,
    Request,
    StateError,
    load_repo_state,
    read_legacy_entries,
    save_repo_state,
)

logger = logging.getLogger("career_radar.bridge")

PROJECT_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_REPO = "SeoYeonn05/career-radar"
MIN_INTERVAL_SECONDS = 5
KST = ZoneInfo("Asia/Seoul")
MAX_ISSUE_ATTEMPTS = 3  # Claude attempts per issue until --resume-issue
MAX_DAILY_ATTEMPTS = 20  # Claude attempts per KST day, whole repository
EMPTY_CURSOR = Cursor("1970-01-01T00:00:00Z", 0)


@dataclass
class Services:
    """Everything with side effects, injected so tests can stub it."""

    repo: str
    fetch_page: Callable[[int], list[dict]]
    fetch_thread: Callable[[int], list[Comment]]
    issue_kind: Callable[[int], str]
    ask: Callable[[str], str]
    post: Callable[[int, str], str]
    save: Callable[[RepoState], None]
    now: Callable[[], datetime]
    fetch_pr_context: Callable[..., str] | None = None


def build_services(repo: str, state_path: Path) -> Services:
    return Services(
        repo=repo,
        fetch_page=lambda page: adapters.fetch_repo_comments_page(repo, page),
        fetch_thread=lambda issue: adapters.fetch_issue_thread(repo, issue),
        issue_kind=lambda issue: adapters.fetch_issue_kind(repo, issue),
        ask=lambda prompt: adapters.ask_claude(prompt, PROJECT_ROOT),
        post=lambda issue, body: adapters.post_comment(repo, issue, body),
        save=lambda state: save_repo_state(state_path, repo, state),
        now=lambda: datetime.now(UTC),
        fetch_pr_context=lambda pr, **kwargs: adapters.fetch_pr_review_context(repo, pr, **kwargs),
    )


# --- baseline ---------------------------------------------------------------------

def preview_baseline(svc: Services) -> tuple[ScanResult, list[Comment]]:
    """Read the newest page and list request candidates already in it. Read-only."""
    result = scan_repo(svc.fetch_page, svc.repo, None)
    candidates = sorted((c for c in result.comments if logic.is_request(c)), key=logic.sort_key)
    return result, candidates


def create_baseline(
    svc: Services,
    legacy: dict[int, tuple[set[int], set[int]]],
    include_past: set[int],
) -> RepoState:
    """Create and save the first repository state.

    Past requests are skipped unless explicitly listed in `include_past`. Legacy
    handled/failed ids are carried over so they are never answered twice.
    """
    result, candidates = preview_baseline(svc)
    unknown = include_past - {c.id for c in candidates}
    if unknown:
        raise ValueError(f"--include-past ids are not request candidates in the newest page: {sorted(unknown)}")
    newest = result.newest or EMPTY_CURSOR
    state = RepoState(newest.created_at, newest.id)
    answered = logic.answered_requests(result.comments)
    for c in candidates:
        wanted = c.id in include_past and (c.issue_number, c.id) not in answered
        state.requests[c.id] = Request(c.issue_number, c.created_at, PENDING if wanted else SKIPPED)
    for issue, (handled, failed) in legacy.items():
        for ids, status in ((handled, HANDLED), (failed, FAILED)):
            for rid in ids:
                existing = state.requests.get(rid)
                if existing is None or rid not in include_past:
                    state.requests[rid] = Request(issue, existing.created_at if existing else "", status)
    svc.save(state)
    return state


# --- one poll -----------------------------------------------------------------------

def discover(state: RepoState, svc: Services) -> tuple[RepoState, list[Comment]]:
    """Scan the repository. Return an unsaved COPY with new pending requests and the new cursor.

    Raises on any page failure, so a partial scan never yields a state to save.
    """
    cursor = Cursor(state.cursor_created_at, state.cursor_id)
    result = scan_repo(svc.fetch_page, svc.repo, cursor)
    new = sorted(
        (c for c in result.comments if logic.is_request(c) and c.id not in state.requests),
        key=logic.sort_key,
    )
    draft = copy.deepcopy(state)
    for c in new:
        draft.requests[c.id] = Request(c.issue_number, c.created_at, PENDING)
    if result.newest and (result.newest.created_at, result.newest.id) > (cursor.created_at, cursor.id):
        draft.cursor_created_at, draft.cursor_id = result.newest.created_at, result.newest.id
    return draft, new


def poll(state: RepoState, svc: Services, execute: bool) -> RepoState:
    """Scan, save cursor + new pending requests together, then handle at most one request.

    Returns the state to keep. If the scan or its save fails, the exception
    propagates and the caller keeps the previous state.
    """
    draft, new = discover(state, svc)
    for c in new:
        logger.info("Found request %d on issue #%d (%s)", c.id, c.issue_number, c.url)
    if new or (draft.cursor_created_at, draft.cursor_id) != (state.cursor_created_at, state.cursor_id):
        svc.save(draft)  # one atomic write: cursor and pending requests together
    if execute:
        process_one(draft, svc)
    return draft


def _finish(state: RepoState, svc: Services, rid: int, status: str, why: str) -> None:
    state.requests[rid].status = status
    logger.info("Request %d -> %s (%s)", rid, status, why)
    try:
        svc.save(state)
    except OSError as exc:
        # The reply-to marker on GitHub keeps this from being answered twice.
        logger.error("Could not save state after request %d: %s", rid, exc)


def _reserve_attempt(state: RepoState, svc: Services, issue: int) -> str | None:
    """Count a Claude attempt and persist it BEFORE Claude runs. Returns a blocker or None."""
    today = svc.now().astimezone(KST).date().isoformat()
    if state.daily_date != today:
        state.daily_date, state.daily_count = today, 0
    if state.daily_count >= MAX_DAILY_ATTEMPTS:
        return "daily"
    if state.issue_attempts.get(issue, 0) >= MAX_ISSUE_ATTEMPTS:
        return "issue"
    state.daily_count += 1
    state.issue_attempts[issue] = state.issue_attempts.get(issue, 0) + 1
    try:
        svc.save(state)
    except OSError as exc:
        state.daily_count -= 1
        state.issue_attempts[issue] -= 1
        logger.error("Could not reserve the Claude attempt, not running Claude: %s", exc)
        return "save"
    return None


def process_one(state: RepoState, svc: Services) -> None:
    """Work through pending requests oldest first; run Claude for at most one."""
    pending = sorted(
        ((rid, r) for rid, r in state.requests.items() if r.status == PENDING),
        key=lambda item: (item[1].created_at, item[0]),
    )
    for rid, req in pending:
        if req.issue not in state.issue_kinds:
            try:
                state.issue_kinds[req.issue] = svc.issue_kind(req.issue)
            except adapters.AdapterError as exc:
                logger.error("Cannot classify #%d, retrying next poll: %s", req.issue, exc)
                return
        try:
            thread = svc.fetch_thread(req.issue)
        except adapters.AdapterError as exc:
            logger.error("Cannot read thread #%d, retrying next poll: %s", req.issue, exc)
            return
        target = next((c for c in thread if c.id == rid), None)
        if target is None or not logic.is_request(target):
            _finish(state, svc, rid, SKIPPED, "request edited or removed")
            continue
        if (req.issue, rid) in logic.answered_requests(thread):
            _finish(state, svc, rid, HANDLED, "reply already exists")
            continue
        pr_context = None
        if state.issue_kinds.get(req.issue) == "pr":
            if svc.fetch_pr_context is None:
                logger.error("Cannot review PR #%d: no PR-context adapter is configured; request stays pending", req.issue)
                return
            try:
                pr_context = svc.fetch_pr_context(req.issue)
            except adapters.AdapterError as exc:
                logger.error("Cannot fetch PR review context for #%d; request stays pending: %s", req.issue, exc)
                return
        else:
            try:
                review_target = logic.parse_pr_review_target(target.body, expected_repo=svc.repo)
            except ValueError as exc:
                logger.error("Invalid pinned PR target in request %d; request stays pending: %s", rid, exc)
                return
            if review_target is not None:
                if svc.fetch_pr_context is None:
                    logger.error(
                        "Cannot fetch linked PR #%d for Issue #%d: no PR-context adapter is configured; request stays pending",
                        review_target.number, req.issue,
                    )
                    return
                try:
                    pr_context = svc.fetch_pr_context(
                        review_target.number,
                        expected_head_sha=review_target.expected_head_sha,
                        expected_base_sha=review_target.expected_base_sha,
                    )
                except adapters.AdapterError as exc:
                    logger.error(
                        "Cannot fetch pinned PR #%d context for Issue #%d; request stays pending: %s",
                        review_target.number, req.issue, exc,
                    )
                    return
        blocker = _reserve_attempt(state, svc, req.issue)
        if blocker == "daily":
            logger.warning("Daily limit (%d) reached; requests stay pending", MAX_DAILY_ATTEMPTS)
            return
        if blocker == "issue":
            logger.warning(
                "Issue #%d reached %d attempts; request %d stays pending (use --resume-issue %d)",
                req.issue, MAX_ISSUE_ATTEMPTS, rid, req.issue,
            )
            continue
        if blocker == "save":
            return
        _answer(state, svc, rid, req, target, thread, pr_context=pr_context)
        return  # at most one Claude run per poll


def _answer(
    state: RepoState,
    svc: Services,
    rid: int,
    req: Request,
    target: Comment,
    thread: list[Comment],
    *,
    pr_context: str | None = None,
) -> None:
    kind = "PR" if state.issue_kinds.get(req.issue) == "pr" else "Issue"
    logger.info("Answering request %d on %s #%d (%s)", rid, kind, req.issue, target.url)
    try:
        answer = svc.ask(logic.build_prompt(target, thread, pr_context=pr_context))
        leak = logic.find_secret(answer)
        if leak:
            raise adapters.AdapterError(f"answer looks like it contains a credential ({leak})")
    except adapters.AdapterError as exc:
        _finish(state, svc, rid, FAILED, f"Claude step failed: {exc}")
        return
    try:
        url = svc.post(req.issue, logic.build_reply(rid, answer))
    except adapters.AdapterError as exc:
        # Outcome unknown: look for the reply before deciding; never retry blindly.
        try:
            posted = (req.issue, rid) in logic.answered_requests(svc.fetch_thread(req.issue))
        except adapters.AdapterError:
            posted = False
        if posted:
            _finish(state, svc, rid, HANDLED, "post reported an error but the reply exists")
        else:
            _finish(state, svc, rid, NEEDS_ATTENTION, f"post outcome unclear: {exc}")
        return
    _finish(state, svc, rid, HANDLED, f"reply posted {url}")


# --- commands -------------------------------------------------------------------------

def report_dry_run(state: RepoState | None, svc: Services, reported: set[int]) -> None:
    """Log what a real run would see. Writes nothing."""
    if state is None:
        result, candidates = preview_baseline(svc)
        answered = logic.answered_requests(result.comments)
        logger.info("No baseline for %s yet. Run --init-baseline to create one.", svc.repo)
        for c in candidates:
            note = "answered" if (c.issue_number, c.id) in answered else "unanswered"
            logger.info("  past request %d on issue #%d (%s): skipped by default; --include-past %d", c.id, c.issue_number, note, c.id)
        logger.info("%d past request(s) in the newest comments", len(candidates))
        return
    draft, new = discover(state, svc)
    for rid, req in sorted(draft.requests.items()):
        if req.status == PENDING and rid not in reported:
            reported.add(rid)
            origin = "new" if rid in {c.id for c in new} else "pending"
            logger.info("DRY-RUN: would answer %s request %d on issue #%d", origin, rid, req.issue)


def report_issue(svc: Services, issue: int) -> None:
    """Debug view of one Issue or PR thread. Read-only; ignores the operating state."""
    kind = "PR" if svc.issue_kind(issue) == "pr" else "Issue"
    thread = svc.fetch_thread(issue)
    answered = logic.answered_requests(thread)
    requests = [c for c in thread if logic.is_request(c)]
    for c in requests:
        note = "answered" if (issue, c.id) in answered else "UNANSWERED"
        logger.info("%s #%d request %d: %s (%s)", kind, issue, c.id, note, c.url)
    logger.info("%s #%d: %d comment(s), %d request(s)", kind, issue, len(thread), len(requests))


def run_loop(
    svc: Services, state_path: Path, interval: float, execute: bool, once: bool
) -> None:
    logger.info("Watching %s every %ss (%s)", svc.repo, interval, "EXECUTE" if execute else "dry-run")
    reported: set[int] = set()
    while True:
        try:
            state = load_repo_state(state_path, svc.repo)
            if state is None and execute:
                raise StateError("no baseline yet; run --init-baseline first")
            if execute:
                poll(state, svc, execute=True)
            else:
                report_dry_run(state, svc, reported)
        except (adapters.AdapterError, ScanError, ValueError, OSError) as exc:
            logger.error("Poll failed, state unchanged, will retry: %s", exc)
        if once:
            return
        time.sleep(interval)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    parser.add_argument("--repo", default=DEFAULT_REPO)
    parser.add_argument("--interval", type=float, default=30, help="seconds between polls (default 30)")
    parser.add_argument("--execute", action="store_true", help="run Claude and post replies (default: dry-run)")
    parser.add_argument("--dry-run", action="store_true", help="explicit form of the default (cannot be combined with --execute)")
    parser.add_argument("--once", action="store_true", help="poll once and exit")
    parser.add_argument("--state-file", type=Path, default=DEFAULT_STATE_PATH)
    parser.add_argument("--issue", type=int, help="read-only debug view of one issue")
    parser.add_argument("--init-baseline", action="store_true", help="create the repository baseline and exit")
    parser.add_argument("--include-past", type=int, nargs="+", default=[], metavar="ID",
                        help="with --init-baseline: past request comment ids to process")
    parser.add_argument("--resume-issue", type=int, help="reset the Claude attempt counter of an issue and exit")
    args = parser.parse_args(argv)
    if args.interval < MIN_INTERVAL_SECONDS:
        parser.error(f"--interval must be at least {MIN_INTERVAL_SECONDS} seconds")
    exclusive = [bool(args.issue), args.init_baseline, bool(args.resume_issue), args.execute]
    if args.dry_run and (args.execute or args.init_baseline or args.resume_issue):
        parser.error("--dry-run cannot be combined with --execute, --init-baseline or --resume-issue")
    if sum(exclusive) > 1:
        parser.error("--issue, --init-baseline, --resume-issue and --execute cannot be combined")
    if args.include_past and not args.init_baseline:
        parser.error("--include-past requires --init-baseline")

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    svc = build_services(args.repo, args.state_file)
    try:
        # Held for the whole run, before any GitHub or Claude call.
        with single_instance():
            return _dispatch(args, svc)
    except KeyboardInterrupt:
        logger.info("Stopped by user")
        return 130
    except AlreadyRunningError as exc:
        logger.error("%s", exc)
        return 3
    except (StateError, ValueError, adapters.AdapterError, ScanError, OSError) as exc:
        logger.error("%s", exc)
        return 2


def _dispatch(args: argparse.Namespace, svc: Services) -> int:
    if args.issue:
        report_issue(svc, args.issue)
    elif args.init_baseline:
        if load_repo_state(args.state_file, args.repo) is not None:
            raise StateError(f"baseline for {args.repo} already exists; refusing to overwrite it")
        legacy = read_legacy_entries(args.state_file, args.repo)
        state = create_baseline(svc, legacy, set(args.include_past))
        pending = sum(r.status == PENDING for r in state.requests.values())
        logger.info(
            "Baseline saved: cursor %s id %d, %d request(s) recorded, %d pending, %d legacy issue entries kept",
            state.cursor_created_at, state.cursor_id, len(state.requests), pending, len(legacy),
        )
    elif args.resume_issue:
        state = load_repo_state(args.state_file, args.repo)
        if state is None:
            raise StateError("no baseline yet; run --init-baseline first")
        state.issue_attempts[args.resume_issue] = 0
        svc.save(state)
        logger.info("Attempt counter for issue #%d reset to 0", args.resume_issue)
    else:
        run_loop(svc, args.state_file, args.interval, args.execute, args.once)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
