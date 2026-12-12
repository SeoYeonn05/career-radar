import json
from datetime import UTC, datetime

import pytest

from career_radar.bridge import adapters, logic, watcher
from career_radar.bridge.state import PENDING, RepoState, Request


REPO = "SeoYeonn05/career-radar"
HEAD = "1" * 40
BASE = "2" * 40


def request_body(*, repo=REPO, number=22, head=HEAD, base=BASE):
    return (
        "[CR-CHATGPT-REVIEW]\n\nPlease independently review the linked PR.\n\n"
        "<!-- cr-pr-review-target:v1 -->\n"
        f"repo: {repo}\n"
        f"number: {number}\n"
        f"head_sha: {head}\n"
        f"base_sha: {base}\n"
        "<!-- /cr-pr-review-target -->"
    )


def test_parse_explicit_pinned_pr_target():
    target = logic.parse_pr_review_target(request_body(), expected_repo=REPO)

    assert target is not None
    assert target.repo == REPO
    assert target.number == 22
    assert target.expected_head_sha == HEAD
    assert target.expected_base_sha == BASE


@pytest.mark.parametrize(
    "body",
    [
        request_body(head="not-a-sha"),
        request_body(repo="other-owner/other-repo"),
        request_body() + "\n" + request_body(),
        "[CR-CHATGPT-REVIEW]\n\nPR #22",
    ],
)
def test_invalid_or_unpinned_pr_target_is_not_accepted(body):
    if "PR #22" in body and "<!-- cr-pr-review-target:v1 -->" not in body:
        assert logic.parse_pr_review_target(body, expected_repo=REPO) is None
    else:
        with pytest.raises(ValueError):
            logic.parse_pr_review_target(body, expected_repo=REPO)


def test_issue_hub_fetches_the_pinned_pr_snapshot_and_replies_to_the_issue():
    target = logic.Comment(
        id=501,
        issue_number=26,
        body=request_body(),
        author="repo-owner",
        association="OWNER",
        url="https://github.com/SeoYeonn05/career-radar/issues/26#issuecomment-501",
        created_at="2026-12-12T03:00:00Z",
    )
    state = RepoState(
        cursor_created_at="2026-12-12T02:00:00Z",
        cursor_id=500,
        requests={501: Request(issue=26, created_at=target.created_at, status=PENDING)},
        issue_kinds={26: "issue"},
    )
    fetched = []
    prompts = []
    posted = []

    def fetch_pr_context(number, *, expected_head_sha=None, expected_base_sha=None):
        fetched.append((number, expected_head_sha, expected_base_sha))
        return f"PR_METADATA head_sha={expected_head_sha} base_sha={expected_base_sha}\nUNIFIED_DIFF"

    services = watcher.Services(
        repo=REPO,
        fetch_page=lambda page: [],
        fetch_thread=lambda issue: [target],
        issue_kind=lambda issue: "issue",
        ask=lambda prompt: prompts.append(prompt) or "독립 검토 결과",
        post=lambda issue, body: posted.append((issue, body)) or "https://github.com/example/reply",
        save=lambda saved_state: None,
        now=lambda: datetime.now(UTC),
        fetch_pr_context=fetch_pr_context,
    )

    watcher.process_one(state, services)

    assert fetched == [(22, HEAD, BASE)]
    assert "PR_METADATA head_sha=" + HEAD in prompts[0]
    assert posted[0][0] == 26
    assert "CR-CLAUDE-REVIEW" in posted[0][1]
    assert state.requests[501].status == "handled"


def test_build_services_forwards_revision_pins_to_adapter(monkeypatch, tmp_path):
    captured = []

    def fake_fetch(repo, number, **kwargs):
        captured.append((repo, number, kwargs))
        return "pinned context"

    monkeypatch.setattr(adapters, "fetch_pr_review_context", fake_fetch)
    services = watcher.build_services(REPO, tmp_path / "state.json")

    result = services.fetch_pr_context(22, expected_head_sha=HEAD, expected_base_sha=BASE)

    assert result == "pinned context"
    assert captured == [(REPO, 22, {"expected_head_sha": HEAD, "expected_base_sha": BASE})]


def test_adapter_rejects_changed_head_before_fetching_diff(monkeypatch):
    metadata = {
        "number": 22,
        "head": {"sha": "3" * 40, "ref": "feature"},
        "base": {"sha": BASE, "ref": "main"},
        "title": "Example PR",
        "changed_files": 1,
        "additions": 2,
        "deletions": 0,
        "state": "open",
        "draft": True,
        "html_url": "https://github.com/SeoYeonn05/career-radar/pull/22",
    }
    calls = []

    def fake_run(argv, *, input_text, timeout, cwd=None):
        calls.append(argv)
        return json.dumps(metadata)

    monkeypatch.setattr(adapters, "_run", fake_run)
    with pytest.raises(adapters.AdapterError, match="HEAD mismatch"):
        adapters.fetch_pr_review_context(REPO, 22, expected_head_sha=HEAD, expected_base_sha=BASE)
    assert len(calls) == 1
