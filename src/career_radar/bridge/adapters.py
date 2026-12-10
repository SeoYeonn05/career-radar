"""External calls: GitHub CLI and Claude CLI. Always argv lists, never a shell."""

import json
import re
import subprocess
from pathlib import Path

from career_radar.bridge.logic import SYSTEM_PROMPT, Comment, parse_comments

GH_TIMEOUT_SECONDS = 30
CLAUDE_TIMEOUT_SECONDS = 300
CLAUDE_MAX_BUDGET_USD = "1"
_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")

# Read-only tools only. --restricted ignores settings files, so the project's
# deny rules are repeated here explicitly.
READ_ONLY_TOOLS = "Read,Glob,Grep"
DENY_RULES = [
    "Read(./.env)",
    "Read(./.env.*)",
    "Read(./secrets/**)",
    "Read(./config/profile.json)",
    "Read(./data/**)",
]


class AdapterError(Exception):
    """An external command failed, timed out, or returned unusable output."""


def _run(argv: list[str], *, input_text: str | None, timeout: int, cwd: Path | None = None) -> str:
    try:
        result = subprocess.run(
            argv,
            input=input_text,
            capture_output=True,
            text=True,
            timeout=timeout,
            cwd=cwd,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise AdapterError(f"{argv[0]} failed to run: {exc}") from exc
    if result.returncode != 0:
        # stderr may be long; keep only the tail and never echo the prompt.
        raise AdapterError(f"{argv[0]} exited {result.returncode}: {result.stderr.strip()[-300:]}")
    return result.stdout


def _check_target(repo: str, issue: int) -> None:
    if not _REPO_RE.fullmatch(repo) or issue < 1:
        raise ValueError(f"invalid repo/issue: {repo!r} #{issue}")


def fetch_comments(repo: str, issue: int) -> list[Comment]:
    """List all comments on an issue (read-only)."""
    _check_target(repo, issue)
    jq = (
        ".[] | {id, body, user: .user.login, author_association, html_url}"
    )
    out = _run(
        ["gh", "api", "--paginate", f"repos/{repo}/issues/{issue}/comments", "--jq", jq],
        input_text=None,
        timeout=GH_TIMEOUT_SECONDS,
    )
    try:
        return parse_comments(json.loads(line) for line in out.splitlines() if line.strip())
    except (json.JSONDecodeError, ValueError) as exc:
        raise AdapterError(f"unexpected gh output: {exc}") from exc


def post_comment(repo: str, issue: int, body: str) -> str:
    """Post a comment (body goes via stdin, not argv) and return its URL."""
    _check_target(repo, issue)
    out = _run(
        [
            "gh", "api", "-X", "POST", f"repos/{repo}/issues/{issue}/comments",
            "-F", "body=@-", "--jq", ".html_url",
        ],
        input_text=body,
        timeout=GH_TIMEOUT_SECONDS,
    )
    return out.strip()


def build_claude_command() -> list[str]:
    """Claude CLI argv: non-interactive, read-only tools, no permission bypass."""
    settings = json.dumps({"permissions": {"deny": DENY_RULES}})
    return [
        "claude",
        "-p",
        "--restricted",
        f"--tools={READ_ONLY_TOOLS}",
        f"--allowedTools={READ_ONLY_TOOLS}",
        "--permission-mode=dontAsk",
        "--permission-prompts=none",
        "--strict-mcp-config",
        "--disable-slash-commands",
        "--no-session-persistence",
        f"--max-budget-usd={CLAUDE_MAX_BUDGET_USD}",
        f"--settings={settings}",
        f"--append-system-prompt={SYSTEM_PROMPT}",
    ]


def ask_claude(prompt: str, project_root: Path) -> str:
    """Run Claude with the prompt on stdin from the project root; return its answer."""
    answer = _run(
        build_claude_command(),
        input_text=prompt,
        timeout=CLAUDE_TIMEOUT_SECONDS,
        cwd=project_root,
    ).strip()
    if not answer:
        raise AdapterError("claude returned an empty answer")
    return answer
