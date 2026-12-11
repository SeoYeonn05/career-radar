"""Relay Inbox: event validation, rendering/parsing, dedupe, the I/O layer and the workflow file."""

import json
import re
from pathlib import Path

import pytest

from career_radar.bridge import relay, relay_action

REPO = "SeoYeonn05/career-radar"
INBOX = 13
MARKER = "[CR-CLAUDE-REVIEW]"
ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = ROOT / ".github" / "workflows" / "relay-claude-comments.yml"


def make_event(body: str = f"{MARKER}\n\nhi", **over) -> dict:
    comment_id = over.pop("comment_id", 777)
    number = over.pop("number", 5)
    event = {
        "action": "created",
        "repository": {"full_name": REPO},
        "issue": {"number": number},
        "comment": {
            "id": comment_id,
            "body": body,
            "user": {"login": "SeoYeonn05", "type": "User"},
            "author_association": "OWNER",
            "created_at": "2026-12-11T01:02:03Z",
            "html_url": f"https://github.com/{REPO}/{'pull' if event['issue'].get('pull_request') is not None else 'issues'}/{number}#issuecomment-{comment_id}",
        },
    }
    for path, value in over.items():
        target = event
        *parents, leaf = path.split("__")
        for key in parents:
            target = target[key]
        if value is KeyError:
            target.pop(leaf, None)
        else:
            target[leaf] = value
    if "comment__html_url" not in over:
        route = "pull" if event["issue"].get("pull_request") is not None else "issues"
        event["comment"]["html_url"] = f"https://github.com/{REPO}/{route}/{number}#issuecomment-{comment_id}"
    return event


def source_of(event: dict) -> relay.SourceComment:
    decision = relay.decide(event, REPO, INBOX)
    assert decision.source is not None, decision.reason
    return decision.source


# --- decide ------------------------------------------------------------------------

def test_valid_event_is_accepted_with_original_comment_id():
    decision = relay.decide(make_event(), REPO, INBOX)
    assert decision.reason == "ok"
    assert decision.source.comment_id == 777 and decision.source.issue == 5


def test_valid_pr_comment_event_is_accepted_and_keeps_pull_url():
    event = make_event(issue__pull_request={"url": f"https://api.github.com/repos/{REPO}/pulls/5"})
    decision = relay.decide(event, REPO, INBOX)
    assert decision.reason == "ok"
    assert decision.source is not None
    assert decision.source.url == f"https://github.com/{REPO}/pull/5#issuecomment-777"
    rendered = relay.render_inbox_comment(decision.source)
    assert f"PR #5 | 댓글 ID 777" in rendered
    assert relay.parse_inbox_comment(rendered) is not None


@pytest.mark.parametrize(
    ("over", "reason"),
    [
        ({"action": "edited"}, "not-created"),
        ({"action": "deleted"}, "not-created"),
        ({"repository__full_name": "other/repo"}, "wrong-repository"),
        ({"number": INBOX, "comment_id": 5}, "inbox-issue"),
        ({"comment__user__type": "Bot"}, "not-a-user"),
        ({"comment__user__login": "evil bot"}, "not-a-user"),
        ({"comment__author_association": "NONE"}, "untrusted-author"),
        ({"comment__author_association": "CONTRIBUTOR"}, "untrusted-author"),
        ({"comment__author_association": KeyError}, "untrusted-author"),
        ({"comment__id": True}, "malformed-event"),
        ({"comment__id": "777"}, "malformed-event"),
        ({"issue__number": 0}, "malformed-event"),
        ({"comment__body": None}, "malformed-event"),
        ({"comment__created_at": "yesterday"}, "malformed-event"),
        ({"comment__html_url": f"https://github.com/{REPO}/pull/5#issuecomment-777"}, "malformed-url"),
        ({"comment__html_url": f"https://github.com/{REPO}/issues/6#issuecomment-777"}, "malformed-url"),
        ({"comment__html_url": KeyError}, "malformed-url"),
    ],
)
def test_ineligible_or_malformed_events_are_not_relayed(over, reason):
    event = make_event(**over)
    if "comment__id" in over:  # keep html_url consistent so the id check is what fails
        event["comment"]["html_url"] = f"https://github.com/{REPO}/issues/5#issuecomment-777"
    assert relay.decide(event, REPO, INBOX).reason == reason


@pytest.mark.parametrize("event", [None, [], "x", {}, {"action": "created"}, {"action": "created", "issue": {}}])
def test_non_dict_or_incomplete_events_fail_closed(event):
    assert relay.decide(event, REPO, INBOX).source is None


@pytest.mark.parametrize(
    ("body", "reason"),
    [
        ("[CR-CHATGPT-REVIEW]\n\nask", "chatgpt-request"),
        ("hello\n[CR-CLAUDE-REVIEW]", "no-marker"),
        ("[CR-CLAUDE-REVIEW] extra", "no-marker"),
        (" [CR-CLAUDE-REVIEW]", "no-marker"),
        ("[cr-claude-review]", "no-marker"),
        ("", "no-marker"),
        (f"{MARKER}\nkey ghp_{'a' * 30}", "secret-detected"),
    ],
)
def test_marker_and_secret_rules(body, reason):
    assert relay.decide(make_event(body), REPO, INBOX).reason == reason


def test_bom_and_crlf_are_normalized_before_the_marker_check():
    event = make_event("﻿" + MARKER + "\r\n\r\nbody\r\nmore")
    assert source_of(event).body == f"{MARKER}\n\nbody\nmore"


def test_unset_inbox_does_not_hide_a_valid_event():
    assert relay.decide(make_event(), REPO, None).source is not None


# --- render / parse -----------------------------------------------------------------------

def golden():
    return json.loads((ROOT / "tests" / "fixtures" / "relay_golden.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("case", golden(), ids=lambda c: c["name"])
def test_golden_files_match_render_and_round_trip(case):
    source = relay.SourceComment(**case["source"])
    assert relay.render_inbox_comment(source) == case["comment"]
    parsed = relay.parse_inbox_comment(case["comment"])
    assert parsed is not None and parsed.body == source.body
    assert (parsed.meta.repo, parsed.meta.issue, parsed.meta.comment_id) == (
        source.repo, source.issue, source.comment_id,
    )


def test_hostile_body_cannot_break_out_of_the_fence_or_forge_markers():
    source = relay.SourceComment(**next(c for c in golden() if c["name"] == "hostile")["source"])
    text = relay.render_inbox_comment(source)
    lines = text.split("\n")
    assert lines[0] == MARKER and lines[-1] == relay.END_MARKER
    assert lines[-2] == "``````"  # longest backtick run in the body is 5
    assert "-->" not in lines[1][:-4]  # metadata comment is closed only by its own terminator
    # the original reply-to marker is never the last non-empty line of the Inbox copy
    assert not lines[-1].startswith("<!-- cr-bridge:reply-to")


def test_metadata_line_has_no_raw_angle_brackets_or_ampersands():
    source = source_of(make_event())
    meta_line = relay.render_inbox_comment(source).split("\n")[1]
    inner = meta_line.removeprefix("<!-- cr-relay:v1 ").removesuffix(" -->")
    assert not set("<>&") & set(inner) and inner.isascii()


def test_long_bodies_are_truncated_visibly():
    source = source_of(make_event(MARKER + "\n" + "x" * 70_000))
    text = relay.render_inbox_comment(source)
    assert len(text) < 65_536
    parsed = relay.parse_inbox_comment(text)
    assert parsed.meta.truncated is True and len(parsed.body) == relay.MAX_BODY_CHARS
    assert "잘렸습니다" in text and source.url in text


def test_public_duplication_notice_is_always_present():
    assert relay.PUBLIC_NOTICE in relay.render_inbox_comment(source_of(make_event()))


def test_tampered_copies_do_not_parse():
    text = relay.render_inbox_comment(source_of(make_event()))
    assert relay.parse_inbox_comment(text) is not None
    for bad in (
        text.replace("hi", "HI"),  # body no longer matches its hash
        text.replace("\n" + relay.END_MARKER, ""),
        text.replace("cr-relay:v1", "cr-relay:v2"),
        "x" + text,
        text.replace('"issue":5', '"issue":6'),  # url no longer matches
        text.replace("OWNER", "NONE"),
        text.replace('"truncated":false', '"truncated":"no"'),
        "",
    ):
        assert relay.parse_inbox_comment(bad) is None
    assert relay.parse_inbox_comment(None) is None


# --- dedupe ---------------------------------------------------------------------------------

def bot_comment(text: str, login: str = relay.BOT_LOGIN, kind: str = "Bot") -> dict:
    return {"body": text, "user": {"login": login, "type": kind}}


def test_is_relayed_only_trusts_bot_authored_copies():
    source = source_of(make_event())
    text = relay.render_inbox_comment(source)
    assert relay.is_relayed([bot_comment(text)], source)
    assert not relay.is_relayed([], source)
    assert not relay.is_relayed([bot_comment(text, "SeoYeonn05", "User")], source)  # fake marker
    assert not relay.is_relayed([bot_comment(text, relay.BOT_LOGIN, "User")], source)
    other = source_of(make_event(comment_id=778))
    assert not relay.is_relayed([bot_comment(text)], other)
    assert not relay.is_relayed([bot_comment("garbage"), {"body": None, "user": None}, {}], source)


# --- I/O layer with an injected runner ----------------------------------------------------------

INBOX_ISSUE = {"number": INBOX, "state": "open", "body": f"text\n{relay.INBOX_ID_MARKER}\nmore"}


class FakeGh:
    def __init__(self, *, inbox_issue=None, comments=(), fail_on=None):
        self.inbox_issue = inbox_issue if inbox_issue is not None else INBOX_ISSUE
        self.comments = list(comments)
        self.fail_on = fail_on
        self.calls: list[tuple[list[str], str | None]] = []

    def __call__(self, argv, input_text):
        self.calls.append((list(argv), input_text))
        if self.fail_on and self.fail_on in " ".join(argv):
            raise relay_action.RelayError("boom")
        endpoint = argv[-1] if "--jq" not in argv else argv[argv.index("--jq") - 1]
        if "-X" in argv:
            self.comments.append(bot_comment(input_text))
            return f"https://github.com/{REPO}/issues/{INBOX}#issuecomment-1\n"
        if endpoint.endswith(f"/issues/{INBOX}"):
            return json.dumps(self.inbox_issue)
        return "\n".join(json.dumps(c) for c in self.comments)

    def posts(self):
        return [c for c in self.calls if "-X" in c[0]]


def run_relay(event, gh, inbox="13", **kw):
    return relay_action.relay(event, REPO, inbox, gh, **kw)


def test_relay_posts_once_and_a_rerun_does_not_double_post():
    gh = FakeGh()
    code, message = run_relay(make_event(), gh)
    assert code == 0 and "relayed comment 777" in message
    assert len(gh.posts()) == 1
    code, message = run_relay(make_event(), gh)
    assert code == 0 and message.startswith("already relayed") and len(gh.posts()) == 1


def test_comment_body_goes_to_stdin_never_into_argv():
    gh = FakeGh()
    run_relay(make_event(f"{MARKER}\n\n$(touch /tmp/x) `id` ; rm -rf /"), gh)
    argv, stdin = gh.posts()[0]
    assert "touch" not in " ".join(argv) and "$(touch /tmp/x)" in stdin
    assert all(isinstance(part, str) for part in argv)


def test_no_status_message_contains_comment_text():
    gh = FakeGh()
    _, message = run_relay(make_event(f"{MARKER}\n\nSECRET-TEXT"), gh)
    assert "SECRET-TEXT" not in message


@pytest.mark.parametrize("raw", [None, "", "  ", "abc", "0", "-1", "1.5", "１３", "13; rm"])
def test_missing_or_invalid_variable_fails_loudly_without_posting(raw):
    gh = FakeGh()
    code, message = run_relay(make_event(), gh, inbox=raw)
    assert code == relay_action.EXIT_CONFIG_ERROR and "RELAY_INBOX_ISSUE" in message
    assert gh.posts() == []


def test_ineligible_events_exit_zero_even_when_variable_is_missing():
    gh = FakeGh()
    code, _ = run_relay(make_event("not a review"), gh, inbox=None)
    assert code == 0 and gh.calls == []


def test_inbox_issue_itself_is_never_relayed():
    gh = FakeGh()
    code, message = run_relay(make_event(number=INBOX), gh)
    assert code == 0 and message == "skipped: inbox-issue" and gh.calls == []


@pytest.mark.parametrize(
    "inbox_issue",
    [
        {**INBOX_ISSUE, "state": "closed"},
        {**INBOX_ISSUE, "pull_request": {}},
        {**INBOX_ISSUE, "number": 99},
        {"number": INBOX, "state": "open", "body": "an ordinary issue"},          # right number, wrong issue
        {"number": INBOX, "state": "open", "body": None},
        {"number": INBOX, "state": "open"},
        {**INBOX_ISSUE, "body": "x " + relay.INBOX_ID_MARKER},                    # not a whole line
        {**INBOX_ISSUE, "body": "<!-- cr-relay-inbox:v2 -->"},
    ],
)
def test_bad_inbox_target_is_a_config_error(inbox_issue):
    gh = FakeGh(inbox_issue=inbox_issue)
    code, _ = run_relay(make_event(), gh)
    assert code == relay_action.EXIT_CONFIG_ERROR and gh.posts() == []


def test_identifier_line_is_found_with_crlf_and_bom():
    assert relay.is_inbox_issue({**INBOX_ISSUE, "body": "\ufeffa\r\n" + relay.INBOX_ID_MARKER + "\r\n"}, INBOX) is None


def test_a_wrongly_configured_number_never_receives_a_copy():
    gh = FakeGh(inbox_issue={"number": INBOX, "state": "open", "body": "some other issue"})
    code, message = run_relay(make_event(), gh)
    assert code == relay_action.EXIT_CONFIG_ERROR and "not the Relay Inbox" in message
    assert gh.posts() == [] and not any("comments" in " ".join(c[0]) for c in gh.calls)


def test_api_failure_fails_the_run_so_it_can_be_retried():
    for stage in ("-X", "/comments?"):
        gh = FakeGh(fail_on=stage)
        code, message = run_relay(make_event(), gh)
        assert code == relay_action.EXIT_API_ERROR and "re-run" in message


def test_dry_run_never_posts():
    gh = FakeGh()
    code, message = run_relay(make_event(), gh, dry_run=True)
    assert code == 0 and message.startswith("dry-run") and gh.posts() == []


def test_fake_marker_from_a_user_does_not_suppress_the_relay():
    event = make_event()
    fake = bot_comment(relay.render_inbox_comment(source_of(event)), "SeoYeonn05", "User")
    gh = FakeGh(comments=[fake])
    run_relay(event, gh)
    assert len(gh.posts()) == 1


def test_main_reads_the_event_file(tmp_path):
    path = tmp_path / "event.json"
    path.write_text(json.dumps(make_event()), encoding="utf-8")
    gh = FakeGh()
    assert relay_action.main(["--event-file", str(path), "--repo", REPO, "--inbox", "13"], gh) == 0
    assert len(gh.posts()) == 1
    path.write_text("{not json", encoding="utf-8")
    assert relay_action.main(["--event-file", str(path), "--repo", REPO, "--inbox", "13"], gh) == 2
    assert relay_action.main(["--event-file", str(tmp_path / "missing"), "--repo", REPO], gh) == 2


# --- workflow file (static checks; the real run only happens after merge to main) --------------------

def workflow_text() -> str:
    return WORKFLOW.read_text(encoding="utf-8")


def test_workflow_triggers_on_created_issue_and_pr_comments():
    text = workflow_text()
    assert re.search(r"^on:\n  issue_comment:\n    types: \[created\]\n", text, re.M)
    assert "pull_request_target" not in text and "workflow_run" not in text
    assert "github.event.issue.pull_request == null" not in text


def test_workflow_permissions_are_minimal():
    text = workflow_text()
    assert re.search(r"^permissions:\n  contents: read\n  issues: write\n(?!  )", text, re.M)
    assert text.count("permissions:") == 1
    assert not re.search(r"secrets\.(?!GITHUB_TOKEN)", text) and not re.search(r"\bPAT\b|_PAT\b", text)


def test_workflow_never_interpolates_comment_text_into_scripts():
    text = workflow_text()
    for expr in re.findall(r"\$\{\{(.*?)\}\}", text):
        assert "comment.body" not in expr or "contains(" in expr, expr
    run_blocks = re.findall(r"run: (?:\|\n(?:      .*\n?)+|.*)", text)
    assert run_blocks and not any("${{" in block for block in run_blocks)


def test_workflow_serializes_per_comment_without_cancelling():
    text = workflow_text()
    assert "group: relay-${{ github.event.comment.id }}" in text
    assert "cancel-in-progress: false" in text


def test_workflow_pins_actions_and_reads_the_variable():
    text = workflow_text()
    for ref in re.findall(r"uses: \S+@(\S+)", text):
        assert re.fullmatch(r"[0-9a-f]{40}", ref), ref
    assert "persist-credentials: false" in text
    assert "RELAY_INBOX_ISSUE: ${{ vars.RELAY_INBOX_ISSUE }}" in text
    assert re.search(r"\b13\b", text) is None  # the Inbox number is never hardcoded
    assert "GH_TOKEN: ${{ secrets.GITHUB_TOKEN }}" in text
    assert "timeout-minutes:" in text
