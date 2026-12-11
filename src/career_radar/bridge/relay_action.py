"""GitHub Actions entry point for the Relay Inbox (I/O layer; logic lives in relay.py).

Reads the `issue_comment` event from a file, never from shell-interpolated text, and talks to
GitHub only through `gh api` with the workflow's GITHUB_TOKEN. The comment body is passed to
GitHub on stdin and is never executed or printed.

Exit codes: 0 = relayed, skipped, or already relayed; 1 = GitHub/API failure (the run fails so
the event can be re-run, nothing is dropped silently); 2 = configuration error (for example
RELAY_INBOX_ISSUE missing or invalid).

Usage: python -m career_radar.bridge.relay_action [--event-file F] [--repo R] [--inbox N] [--dry-run]
"""

import argparse
import json
import logging
import os
import subprocess
import sys
from collections.abc import Callable, Sequence
from pathlib import Path

from career_radar.bridge.relay import (
    SourceComment,
    decide,
    is_relayed,
    render_inbox_comment,
)

LOGGER = logging.getLogger("career_radar.relay")
GH_TIMEOUT_SECONDS = 60
EXIT_OK, EXIT_API_ERROR, EXIT_CONFIG_ERROR = 0, 1, 2

# (argv, stdin text or None) -> stdout
Runner = Callable[[Sequence[str], str | None], str]


class RelayError(Exception):
    """GitHub returned an error, timed out, or sent an unusable response."""


class ConfigError(Exception):
    """The repository is not configured for relaying."""


def run_gh(argv: Sequence[str], input_text: str | None) -> str:
    try:
        result = subprocess.run(
            list(argv), input=input_text, capture_output=True, text=True,
            timeout=GH_TIMEOUT_SECONDS, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RelayError(f"{argv[0]} failed to run: {exc}") from exc
    if result.returncode != 0:
        raise RelayError(f"{argv[0]} exited {result.returncode}: {result.stderr.strip()[-300:]}")
    return result.stdout


def parse_inbox_number(raw: str | None) -> int:
    """RELAY_INBOX_ISSUE must be a plain positive integer; anything else is a config error."""
    if raw is None or not raw.strip():
        raise ConfigError("RELAY_INBOX_ISSUE repository variable is not set")
    text = raw.strip()
    if not (text.isascii() and text.isdigit()) or int(text) < 1:
        raise ConfigError("RELAY_INBOX_ISSUE must be a positive issue number")
    return int(text)


def check_inbox_issue(repo: str, inbox: int, runner: Runner) -> None:
    out = runner(["gh", "api", f"repos/{repo}/issues/{inbox}"], None)
    try:
        issue = json.loads(out)
    except ValueError as exc:
        raise RelayError("inbox issue response is not JSON") from exc
    if not isinstance(issue, dict) or issue.get("number") != inbox:
        raise ConfigError(f"issue #{inbox} was not found")
    if issue.get("pull_request") is not None:
        raise ConfigError(f"#{inbox} is a pull request, not an issue")
    if issue.get("state") != "open":
        raise ConfigError(f"inbox issue #{inbox} is not open")


def list_inbox_comments(repo: str, inbox: int, since: str, runner: Runner) -> list[dict]:
    out = runner(
        ["gh", "api", "--paginate", f"repos/{repo}/issues/{inbox}/comments?per_page=100&since={since}",
         "--jq", ".[]"],
        None,
    )
    items: list[dict] = []
    for line in out.splitlines():
        if not line.strip():
            continue
        try:
            item = json.loads(line)
        except ValueError as exc:
            raise RelayError("inbox comment listing is not JSON") from exc
        if isinstance(item, dict):
            items.append(item)
    return items


def post_inbox_comment(repo: str, inbox: int, body: str, runner: Runner) -> str:
    out = runner(
        ["gh", "api", "-X", "POST", f"repos/{repo}/issues/{inbox}/comments",
         "-F", "body=@-", "--jq", ".html_url"],
        body,
    )
    return out.strip()


def relay(
    event: object, repo: str, inbox_raw: str | None, runner: Runner, *, dry_run: bool = False
) -> tuple[int, str]:
    """Return (exit code, one-line status). Never includes comment text."""
    try:
        inbox_for_filter = parse_inbox_number(inbox_raw)
    except ConfigError:
        inbox_for_filter = None
    decision = decide(event, repo, inbox_for_filter)
    if decision.source is None:
        return EXIT_OK, f"skipped: {decision.reason}"
    source: SourceComment = decision.source
    try:
        inbox = parse_inbox_number(inbox_raw)
        check_inbox_issue(repo, inbox, runner)
        if is_relayed(list_inbox_comments(repo, inbox, source.created_at, runner), source):
            return EXIT_OK, f"already relayed: comment {source.comment_id}"
        if dry_run:
            return EXIT_OK, f"dry-run: would relay comment {source.comment_id} to #{inbox}"
        url = post_inbox_comment(repo, inbox, render_inbox_comment(source), runner)
    except ConfigError as exc:
        return EXIT_CONFIG_ERROR, f"configuration error: {exc}"
    except RelayError as exc:
        return EXIT_API_ERROR, f"relay failed, re-run to retry: {exc}"
    return EXIT_OK, f"relayed comment {source.comment_id} to {url}"


def main(argv: Sequence[str] | None = None, runner: Runner = run_gh) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--event-file", default=os.environ.get("GITHUB_EVENT_PATH"))
    parser.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY"))
    parser.add_argument("--inbox", default=os.environ.get("RELAY_INBOX_ISSUE"))
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    if not args.event_file or not args.repo:
        LOGGER.error("::error::event file and repository are required")
        return EXIT_CONFIG_ERROR
    try:
        event = json.loads(Path(args.event_file).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        LOGGER.error("::error::cannot read event file: %s", exc)
        return EXIT_CONFIG_ERROR
    code, message = relay(event, args.repo, args.inbox, runner, dry_run=args.dry_run)
    if code == EXIT_OK:
        LOGGER.info(message)
    else:
        LOGGER.error("::error::%s", message)
    return code


if __name__ == "__main__":
    sys.exit(main())
