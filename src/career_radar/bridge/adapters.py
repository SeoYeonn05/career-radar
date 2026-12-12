"""External calls: GitHub CLI and Claude CLI. Always argv lists, never a shell."""

import json
import re
import subprocess
from pathlib import Path

from career_radar.bridge.logic import SYSTEM_PROMPT, Comment, parse_thread_comments

GH_TIMEOUT_SECONDS = 30
CLAUDE_TIMEOUT_SECONDS = 300
GH_DIFF_TIMEOUT_SECONDS = 90
MAX_PR_DIFF_CHARS = 300_000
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


def _ndjson(out: str) -> list[dict]:
    try:
        return [json.loads(line) for line in out.splitlines() if line.strip()]
    except json.JSONDecodeError as exc:
        raise AdapterError(f"unexpected gh output: {exc}") from exc


_COMMENT_JQ = ".[] | {id, body, user: .user.login, author_association, html_url, created_at}"


def fetch_repo_comments_page(repo: str, page: int) -> list[dict]:
    """One page (100, newest first) of repository-wide Issue and PR comments. Read-only."""
    _check_target(repo, 1)
    endpoint = f"repos/{repo}/issues/comments?sort=created&direction=desc&per_page=100&page={int(page)}"
    out = _run(["gh", "api", endpoint, "--jq", _COMMENT_JQ], input_text=None, timeout=GH_TIMEOUT_SECONDS)
    return _ndjson(out)


def fetch_issue_thread(repo: str, issue: int) -> list[Comment]:
    """All comments in ONE Issue or PR conversation (read-only). The body is not included."""
    _check_target(repo, issue)
    out = _run(
        ["gh", "api", "--paginate", f"repos/{repo}/issues/{issue}/comments", "--jq", _COMMENT_JQ],
        input_text=None,
        timeout=GH_TIMEOUT_SECONDS,
    )
    try:
        return parse_thread_comments(issue, _ndjson(out))
    except ValueError as exc:
        raise AdapterError(str(exc)) from exc


def fetch_issue_kind(repo: str, issue: int) -> str:
    """Return "pr" if the number is a pull request, otherwise "issue". Read-only."""
    _check_target(repo, issue)
    out = _run(
        ["gh", "api", f"repos/{repo}/issues/{issue}", "--jq", ".pull_request != null"],
        input_text=None,
        timeout=GH_TIMEOUT_SECONDS,
    ).strip()
    if out not in ("true", "false"):
        raise AdapterError(f"unexpected issue metadata: {out[:50]!r}")
    return "pr" if out == "true" else "issue"


def fetch_pr_review_context(
    repo: str,
    pr_number: int,
    *,
    expected_head_sha: str | None = None,
    expected_base_sha: str | None = None,
) -> str:
    """Fetch exact PR metadata, complete unified diff, and Actions runs for its HEAD.

    GitHub content is returned as review context, not executed or treated as instructions.
    A missing or oversized diff fails closed so Claude is never asked to review an unknown snapshot.
    """
    _check_target(repo, pr_number)
    metadata_out = _run(
        ["gh", "api", f"repos/{repo}/pulls/{pr_number}"],
        input_text=None,
        timeout=GH_TIMEOUT_SECONDS,
    )
    try:
        metadata = json.loads(metadata_out)
        head = metadata["head"]
        base = metadata["base"]
        head_sha = head["sha"]
        base_sha = base["sha"]
        head_ref = head["ref"]
        base_ref = base["ref"]
        title = metadata["title"]
        changed_files = metadata["changed_files"]
        additions = metadata["additions"]
        deletions = metadata["deletions"]
    except (json.JSONDecodeError, KeyError, TypeError) as exc:
        raise AdapterError(f"GitHub returned incomplete PR metadata for #{pr_number}") from exc
    if (
        metadata.get("number") != pr_number
        or not re.fullmatch(r"[0-9a-f]{40}", head_sha or "")
        or not re.fullmatch(r"[0-9a-f]{40}", base_sha or "")
    ):
        raise AdapterError(f"GitHub returned an unexpected PR identity, HEAD or base for #{pr_number}")
    if expected_head_sha is not None:
        if not re.fullmatch(r"[0-9a-f]{40}", expected_head_sha):
            raise AdapterError("expected PR HEAD must be a full lowercase 40-character Git SHA")
        if head_sha != expected_head_sha:
            raise AdapterError(
                f"PR #{pr_number} HEAD mismatch: request pinned {expected_head_sha}, GitHub now reports {head_sha}"
            )
    if expected_base_sha is not None:
        if not re.fullmatch(r"[0-9a-f]{40}", expected_base_sha):
            raise AdapterError("expected PR base must be a full lowercase 40-character Git SHA")
        if base_sha != expected_base_sha:
            raise AdapterError(
                f"PR #{pr_number} base mismatch: request pinned {expected_base_sha}, GitHub now reports {base_sha}"
            )

    diff = _run(
        [
            "gh", "api", "-H", "Accept: application/vnd.github.diff",
            f"repos/{repo}/pulls/{pr_number}",
        ],
        input_text=None,
        timeout=GH_DIFF_TIMEOUT_SECONDS,
    )
    if changed_files and not diff.strip():
        raise AdapterError(f"GitHub returned an empty diff for PR #{pr_number}")
    if len(diff) > MAX_PR_DIFF_CHARS:
        raise AdapterError(
            f"PR #{pr_number} diff is too large ({len(diff)} chars; limit {MAX_PR_DIFF_CHARS}); "
            "refusing a partial review"
        )

    try:
        runs_out = _run(
            [
                "gh", "api",
                f"repos/{repo}/actions/runs?head_sha={head_sha}&per_page=100",
            ],
            input_text=None,
            timeout=GH_TIMEOUT_SECONDS,
        )
        runs_payload = json.loads(runs_out)
        all_runs = runs_payload.get("workflow_runs", [])
        if not isinstance(all_runs, list):
            raise ValueError("workflow_runs is not a list")
        runs = [
            {
                "name": item.get("name"),
                "event": item.get("event"),
                "status": item.get("status"),
                "conclusion": item.get("conclusion"),
                "url": item.get("html_url"),
                "run_started_at": item.get("run_started_at"),
                "updated_at": item.get("updated_at"),
            }
            for item in all_runs
            if isinstance(item, dict) and item.get("head_sha") == head_sha
        ]
        actions = {"lookup": "ok", "head_sha": head_sha, "runs": runs[:20]}
    except (AdapterError, json.JSONDecodeError, ValueError, AttributeError) as exc:
        actions = {"lookup": "unavailable", "head_sha": head_sha, "reason": str(exc)}

    # Confirm after every read so metadata, diff, and Actions all describe one stable HEAD.
    confirm_out = _run(
        [
            "gh", "api", f"repos/{repo}/pulls/{pr_number}",
            "--jq", "{head: .head.sha, base: .base.sha}",
        ],
        input_text=None,
        timeout=GH_TIMEOUT_SECONDS,
    )
    try:
        confirmed = json.loads(confirm_out)
    except json.JSONDecodeError as exc:
        raise AdapterError(f"GitHub returned invalid PR revision metadata for #{pr_number}") from exc
    if confirmed != {"head": head_sha, "base": base_sha}:
        raise AdapterError(
            f"PR #{pr_number} base or HEAD changed while review context was being fetched; "
            "retry on the next poll"
        )

    summary = {
        "number": pr_number,
        "title": title,
        "state": metadata.get("state"),
        "draft": metadata.get("draft"),
        "base": base_ref,
        "base_sha": base_sha,
        "head": head_ref,
        "head_sha": head_sha,
        "changed_files": changed_files,
        "additions": additions,
        "deletions": deletions,
        "html_url": metadata.get("html_url"),
    }
    return (
        "PR_METADATA (GitHub API; exact current snapshot):\n"
        + json.dumps(summary, ensure_ascii=False, sort_keys=True)
        + "\n\nGITHUB_ACTIONS (runs filtered to the exact PR HEAD SHA):\n"
        + json.dumps(actions, ensure_ascii=False, sort_keys=True)
        + "\n\nUNIFIED_DIFF (complete; GitHub diff media type):\n"
        + diff
    )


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
