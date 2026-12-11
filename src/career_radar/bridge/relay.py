"""Pure logic for the Relay Inbox: validate a Claude review comment event, render the
Inbox copy, parse it back, and detect an already-relayed event. No I/O here.

Flow: a trusted `[CR-CLAUDE-REVIEW]` comment on an Issue or PR is copied by GitHub Actions
into one dedicated Inbox issue. Tampermonkey watches only that issue.

Inbox comment layout (v1), identical for Python and the userscript (shared golden files):

    [CR-CLAUDE-REVIEW]
    <!-- cr-relay:v1 {one-line JSON, ASCII only, < > & escaped} -->
    <fixed human-readable summary, includes the public-duplication notice>
    ```text            <- fence is longer than any backtick run in the body
    <original comment body>
    ```
    <!-- cr-relay:end -->

Markers are routing labels, not authentication: every comment in this repository is posted by
the same account. The Inbox copy is trusted only because it is authored by github-actions[bot].
"""

import hashlib
import json
import re
from collections.abc import Iterable
from dataclasses import dataclass

from career_radar.bridge.logic import (
    CHATGPT_MARKER,
    CLAUDE_MARKER,
    TRUSTED_ASSOCIATIONS,
    find_secret,
    first_line,
    normalize_body,
)

RELAY_VERSION = "cr-relay:v1"
END_MARKER = "<!-- cr-relay:end -->"
BOT_LOGIN = "github-actions[bot]"
# GitHub allows 65,536 chars per comment; leave room for header, summary and fences.
MAX_BODY_CHARS = 60_000
PUBLIC_NOTICE = (
    "공개 저장소 알림: 원본 댓글 내용이 이 Issue에 그대로 복제되었습니다. "
    "이 Issue는 자동화 전용입니다."
)

_ISO_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")
_META_RE = re.compile(r"<!-- cr-relay:v1 (\{.*\}) -->")
_FENCE_OPEN_RE = re.compile(r"(`{3,})text")
_LOGIN_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})")
_REPO_RE = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")

# The Inbox issue body must contain this exact line; the number alone is not trusted.
INBOX_ID_MARKER = "<!-- cr-relay-inbox:v1 -->"

REASON_OK = "ok"


@dataclass(frozen=True)
class SourceComment:
    repo: str
    issue: int
    comment_id: int
    author: str
    association: str
    created_at: str
    url: str
    body: str  # normalized (no BOM, LF newlines), not truncated


@dataclass(frozen=True)
class Decision:
    """`source` is set only when reason == REASON_OK; any other reason means: do not relay."""

    source: SourceComment | None
    reason: str


@dataclass(frozen=True)
class RelayMeta:
    repo: str
    issue: int
    comment_id: int
    author: str
    association: str
    created_at: str
    url: str
    body_sha256: str
    truncated: bool


@dataclass(frozen=True)
class ParsedRelay:
    meta: RelayMeta
    body: str


def _skip(reason: str) -> Decision:
    return Decision(None, reason)


def _positive_int(value: object) -> int | None:
    # bool is an int subclass; True must not pass as id 1.
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        return None
    return value


def decide(event: object, repo: str, inbox_issue: int | None) -> Decision:
    """Fail closed: relay only a well-formed `issue_comment.created` of a plain Issue.

    `inbox_issue` may be None when the variable is unset; the Inbox exclusion is then
    skipped here and the caller must refuse to post.
    """
    if not isinstance(event, dict):
        return _skip("malformed-event")
    if event.get("action") != "created":
        return _skip("not-created")
    issue, comment, repository = event.get("issue"), event.get("comment"), event.get("repository")
    if not all(isinstance(x, dict) for x in (issue, comment, repository)):
        return _skip("malformed-event")
    if repository.get("full_name") != repo:
        return _skip("wrong-repository")
    pull_request = issue.get("pull_request")
    if pull_request is not None and not isinstance(pull_request, dict):
        return _skip("malformed-event")
    issue_number = _positive_int(issue.get("number"))
    comment_id = _positive_int(comment.get("id"))
    if issue_number is None or comment_id is None:
        return _skip("malformed-event")
    if inbox_issue is not None and issue_number == inbox_issue:
        return _skip("inbox-issue")
    user = comment.get("user")
    body = comment.get("body")
    url = comment.get("html_url")
    created_at = comment.get("created_at")
    association = comment.get("author_association")
    if not isinstance(user, dict) or not isinstance(body, str):
        return _skip("malformed-event")
    login = user.get("login")
    if user.get("type") != "User" or not isinstance(login, str) or not _LOGIN_RE.fullmatch(login):
        return _skip("not-a-user")
    if association not in TRUSTED_ASSOCIATIONS:
        return _skip("untrusted-author")
    marker = first_line(body)
    if marker == CHATGPT_MARKER:
        return _skip("chatgpt-request")
    if marker != CLAUDE_MARKER:
        return _skip("no-marker")
    route = "pull" if pull_request is not None else "issues"
    expected_url = f"https://github.com/{repo}/{route}/{issue_number}#issuecomment-{comment_id}"
    if url != expected_url:
        return _skip("malformed-url")
    if not isinstance(created_at, str) or not _ISO_RE.fullmatch(created_at):
        return _skip("malformed-event")
    clean = normalize_body(body)
    if find_secret(clean) is not None:
        return _skip("secret-detected")
    return Decision(
        SourceComment(repo, issue_number, comment_id, login, association, created_at, url, clean),
        REASON_OK,
    )


def is_inbox_issue(issue: object, number: int) -> str | None:
    """None if `issue` (an API record) is the dedicated, open Inbox issue; else the reason."""
    if not isinstance(issue, dict) or issue.get("number") != number:
        return f"issue #{number} was not found"
    if issue.get("pull_request") is not None:
        return f"#{number} is a pull request, not an issue"
    if issue.get("state") != "open":
        return f"inbox issue #{number} is not open"
    body = issue.get("body")
    if not isinstance(body, str) or INBOX_ID_MARKER not in normalize_body(body).split("\n"):
        return f"issue #{number} is not the Relay Inbox (identifier line {INBOX_ID_MARKER} is missing from its body)"
    return None


# --- rendering -------------------------------------------------------------------------------

def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _fence_for(text: str) -> str:
    longest = max((len(m) for m in re.findall(r"`+", text)), default=0)
    return "`" * max(3, longest + 1)


def _meta_json(meta: dict) -> str:
    raw = json.dumps(meta, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    # `<`, `>` and `&` can never appear raw, so `-->` cannot occur inside the comment.
    return raw.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")


def render_inbox_comment(source: SourceComment) -> str:
    body = source.body
    truncated = len(body) > MAX_BODY_CHARS
    if truncated:
        body = body[:MAX_BODY_CHARS]
    meta = {
        "author": source.author,
        "association": source.association,
        "body_sha256": _sha256(body),
        "comment_id": source.comment_id,
        "created_at": source.created_at,
        "issue": source.issue,
        "repo": source.repo,
        "truncated": truncated,
        "url": source.url,
    }
    fence = _fence_for(body)
    summary = (
        f"원본: {source.url} | 작성자: @{source.author} | 시각: {source.created_at} | "
        f"{'PR' if '/pull/' in source.url else 'Issue'} #{source.issue} | 댓글 ID {source.comment_id}"
    )
    if truncated:
        summary += f"\n본문이 {MAX_BODY_CHARS}자에서 잘렸습니다. 전체는 원본 링크를 확인하세요."
    return "\n".join(
        [
            CLAUDE_MARKER,
            f"<!-- {RELAY_VERSION} {_meta_json(meta)} -->",
            summary,
            PUBLIC_NOTICE,
            f"{fence}text",
            body,
            fence,
            END_MARKER,
        ]
    )


# --- parsing the Inbox copy (also the reference for the userscript) -------------------------------

def parse_inbox_comment(text: str) -> ParsedRelay | None:
    """Return the validated relay, or None for anything that is not exactly a v1 copy."""
    if not isinstance(text, str):
        return None
    lines = normalize_body(text).split("\n")
    if len(lines) < 7 or lines[0] != CLAUDE_MARKER or lines[-1] != END_MARKER:
        return None
    match = _META_RE.fullmatch(lines[1])
    if match is None:
        return None
    try:
        raw = json.loads(match.group(1))
    except ValueError:
        return None
    meta = _validate_meta(raw)
    if meta is None:
        return None
    open_idx = next((i for i in range(2, len(lines) - 1) if _FENCE_OPEN_RE.fullmatch(lines[i])), None)
    if open_idx is None:
        return None
    fence = lines[open_idx][:-4]
    if lines[-2] != fence or len(lines) - 2 <= open_idx:
        return None
    body = "\n".join(lines[open_idx + 1 : -2])
    if _sha256(body) != meta.body_sha256:
        return None
    return ParsedRelay(meta, body)


def _validate_meta(raw: object) -> RelayMeta | None:
    if not isinstance(raw, dict) or set(raw) != {
        "author", "association", "body_sha256", "comment_id", "created_at",
        "issue", "repo", "truncated", "url",
    }:
        return None
    repo, author, association = raw["repo"], raw["author"], raw["association"]
    issue, comment_id = _positive_int(raw["issue"]), _positive_int(raw["comment_id"])
    created_at, sha, url, truncated = raw["created_at"], raw["body_sha256"], raw["url"], raw["truncated"]
    if issue is None or comment_id is None or not isinstance(truncated, bool):
        return None
    if not (isinstance(repo, str) and _REPO_RE.fullmatch(repo)):
        return None
    if not (isinstance(author, str) and _LOGIN_RE.fullmatch(author)):
        return None
    if association not in TRUSTED_ASSOCIATIONS:
        return None
    if not (isinstance(created_at, str) and _ISO_RE.fullmatch(created_at)):
        return None
    if not (isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{64}", sha)):
        return None
    expected_issue_url = f"https://github.com/{repo}/issues/{issue}#issuecomment-{comment_id}"
    expected_pr_url = f"https://github.com/{repo}/pull/{issue}#issuecomment-{comment_id}"
    if url not in (expected_issue_url, expected_pr_url):
        return None
    return RelayMeta(repo, issue, comment_id, author, association, created_at, url, sha, truncated)


def is_relayed(inbox_comments: Iterable[dict], source: SourceComment) -> bool:
    """True if github-actions[bot] already posted a valid copy of this source comment.

    Only bot-authored comments count, so a user cannot suppress a relay by posting a fake marker.
    """
    for item in inbox_comments:
        user = item.get("user") if isinstance(item, dict) else None
        if not isinstance(user, dict) or user.get("login") != BOT_LOGIN or user.get("type") != "Bot":
            continue
        parsed = parse_inbox_comment(item.get("body") if isinstance(item.get("body"), str) else "")
        if parsed is None:
            continue
        meta = parsed.meta
        if (meta.repo, meta.issue, meta.comment_id) == (source.repo, source.issue, source.comment_id):
            return True
    return False
