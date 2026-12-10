"""Poll a GitHub issue for ChatGPT review comments and answer them with Claude Code.

Dry-run is the default: it only reports what it detects. Claude is run and
comments are posted only with --execute.

    python -m career_radar.bridge.watcher                # dry-run, loops until Ctrl+C
    python -m career_radar.bridge.watcher --once         # one dry-run poll
    python -m career_radar.bridge.watcher --execute      # really answer
"""

import argparse
import logging
import time
from collections.abc import Callable
from pathlib import Path

from career_radar.bridge import adapters, logic
from career_radar.bridge.lock import AlreadyRunningError, single_instance
from career_radar.bridge.logic import Comment
from career_radar.bridge.state import DEFAULT_STATE_PATH, State, StateError, load_state, save_state

logger = logging.getLogger("career_radar.bridge")

PROJECT_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_REPO = "SeoYeonn05/career-radar"
DEFAULT_ISSUE = 1  # pilot scope
MIN_INTERVAL_SECONDS = 5


def process(
    comments: list[Comment],
    state: State | None,
    *,
    execute: bool,
    ask: Callable[[str], str],
    post: Callable[[str], str],
) -> State:
    """Decide and act on one snapshot of comments; return the updated state.

    The first call (state is None) only records a baseline: existing comments are
    never answered retroactively.
    """
    if state is None:
        baseline = max((c.id for c in comments), default=0)
        logger.info("Baseline set at comment id %d; existing comments are ignored", baseline)
        return State(baseline_id=baseline)

    answered = logic.replied_ids(comments)
    for comment in logic.find_pending(comments, state.baseline_id, state.handled_ids | state.failed_ids):
        if not execute:
            logger.info("DRY-RUN: would answer comment %d (%s)", comment.id, comment.url)
            continue
        _answer(comment, comments, state, ask, post)
    # A reply that was posted before the state was saved counts as handled.
    state.handled_ids |= answered & {c.id for c in comments}
    return state


def _answer(
    comment: Comment,
    comments: list[Comment],
    state: State,
    ask: Callable[[str], str],
    post: Callable[[str], str],
) -> None:
    logger.info("Answering comment %d (%s)", comment.id, comment.url)
    try:
        answer = ask(logic.build_prompt(comment, comments))
        leak = logic.find_secret(answer)
        if leak:
            raise adapters.AdapterError(f"answer looks like it contains a credential ({leak})")
        url = post(logic.build_reply(comment.id, answer))
    except adapters.AdapterError as exc:
        # Not retried automatically: a failed reply must not re-run Claude every poll.
        logger.error("Comment %d failed, not retrying: %s", comment.id, exc)
        state.failed_ids.add(comment.id)
        return
    logger.info("Posted reply: %s", url)
    state.handled_ids.add(comment.id)


def run(
    repo: str, issue: int, interval: float, execute: bool, once: bool, state_path: Path
) -> None:
    ask = lambda prompt: adapters.ask_claude(prompt, PROJECT_ROOT)  # noqa: E731
    post = lambda body: adapters.post_comment(repo, issue, body)  # noqa: E731
    logger.info("Watching %s#%d every %ss (%s)", repo, issue, interval, "EXECUTE" if execute else "dry-run")
    while True:
        try:
            comments = adapters.fetch_comments(repo, issue)
            before = load_state(state_path, repo, issue)
            after = process(comments, before, execute=execute, ask=ask, post=post)
            save_state(state_path, repo, issue, after)
        except adapters.AdapterError as exc:
            logger.error("Poll failed, will retry: %s", exc)
        if once:
            return
        time.sleep(interval)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    parser.add_argument("--repo", default=DEFAULT_REPO)
    parser.add_argument("--issue", type=int, default=DEFAULT_ISSUE)
    parser.add_argument("--interval", type=float, default=30, help="seconds between polls (default 30)")
    parser.add_argument("--execute", action="store_true", help="run Claude and post replies (default: dry-run)")
    parser.add_argument("--once", action="store_true", help="poll once and exit")
    parser.add_argument("--state-file", type=Path, default=DEFAULT_STATE_PATH)
    args = parser.parse_args(argv)
    if args.interval < MIN_INTERVAL_SECONDS:
        parser.error(f"--interval must be at least {MIN_INTERVAL_SECONDS} seconds")

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        # Held for the whole run, including --once, before any GitHub or Claude call.
        with single_instance(args.state_file):
            run(args.repo, args.issue, args.interval, args.execute, args.once, args.state_file)
    except KeyboardInterrupt:
        logger.info("Stopped by user")
        return 130
    except AlreadyRunningError as exc:
        logger.error("%s", exc)
        return 3
    except (StateError, ValueError) as exc:
        logger.error("%s", exc)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
