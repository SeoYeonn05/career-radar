"""Tests for bridge/tasks.py: workflow states, task metadata line, hard limits.

Pure functions only. No network, no git, no Claude, no clock: every time is passed in.
"""

import ast
import dataclasses
import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import MappingProxyType

import pytest

from career_radar.bridge import logic, tasks
from career_radar.bridge.logic import CHATGPT_MARKER, CLAUDE_MARKER, Comment
from career_radar.bridge.tasks import (
    MAX_REVIEW_ROUNDS,
    TASK_CHATGPT_MARKER,
    TASK_CLAUDE_MARKER,
    TERMINAL,
    TRANSITIONS,
    AttentionReason,
    CommentKind,
    InvalidTransition,
    LimitReason,
    Limits,
    TaskMeta,
    TaskMetaError,
    TaskStatus,
    Usage,
    can_transition,
    check_limits,
    check_transition,
    is_expired,
    is_terminal,
    next_review_round,
    parse_task_meta,
    render_task_meta,
    task_marker_for,
)

S = TaskStatus
FIXTURES = Path(__file__).parent / "fixtures"
META = json.loads((FIXTURES / "task_meta_cases.json").read_text("utf-8"))
PROTOCOL = json.loads((FIXTURES / "protocol_cases.json").read_text("utf-8"))
T0 = datetime(2026, 12, 11, 0, 0, tzinfo=UTC)
REASON = AttentionReason.SCOPE_VIOLATION

HAPPY_PATH = [
    S.REQUESTED, S.DESIGN_PENDING, S.DESIGN_SUBMITTED, S.REVIEW_PENDING, S.REVISION_SUBMITTED,
    S.AWAITING_USER, S.APPROVED, S.IMPLEMENTING, S.MANUAL_TEST_REQUIRED, S.READY_FOR_PR,
    S.PR_OPEN, S.FINAL_REVIEW, S.DONE,
]
ACTIVE = [s for s in TaskStatus if s not in TERMINAL and s is not S.NEEDS_ATTENTION]
PRE_APPROVAL = HAPPY_PATH[: HAPPY_PATH.index(S.AWAITING_USER) + 1]


# --- status transitions ---------------------------------------------------------------

def test_every_step_of_the_happy_path_is_allowed() -> None:
    for src, dst in zip(HAPPY_PATH, HAPPY_PATH[1:]):
        check_transition(src, dst)


def test_the_review_round_is_optional_and_can_repeat() -> None:
    check_transition(S.DESIGN_SUBMITTED, S.AWAITING_USER)
    check_transition(S.REVIEW_PENDING, S.AWAITING_USER)
    check_transition(S.REVISION_SUBMITTED, S.REVIEW_PENDING)


def test_the_table_has_an_entry_for_every_status() -> None:
    assert set(TRANSITIONS) == set(TaskStatus)


def test_the_table_cannot_be_modified() -> None:
    with pytest.raises(TypeError):
        TRANSITIONS[S.DONE] = frozenset({S.REQUESTED})  # type: ignore[index]


@pytest.mark.parametrize("status", sorted(TERMINAL))
def test_terminal_states_have_no_way_out(status: TaskStatus) -> None:
    assert TRANSITIONS[status] == frozenset()
    assert is_terminal(status)
    for dst in TaskStatus:
        reason = REASON if dst is S.NEEDS_ATTENTION else None
        assert not can_transition(status, dst, reason)


@pytest.mark.parametrize(
    ("src", "dst"),
    [
        (S.REQUESTED, S.APPROVED),
        (S.DESIGN_SUBMITTED, S.APPROVED),
        (S.REVIEW_PENDING, S.APPROVED),
        (S.AWAITING_USER, S.IMPLEMENTING),
        (S.APPROVED, S.MANUAL_TEST_REQUIRED),
        (S.APPROVED, S.AWAITING_USER),
        (S.IMPLEMENTING, S.APPROVED),
        (S.IMPLEMENTING, S.READY_FOR_PR),
        (S.IMPLEMENTING, S.PR_OPEN),
        (S.MANUAL_TEST_REQUIRED, S.PR_OPEN),
        (S.READY_FOR_PR, S.DONE),
        (S.PR_OPEN, S.READY_FOR_PR),
        (S.PR_OPEN, S.DONE),
        (S.DESIGN_SUBMITTED, S.REJECTED),
        (S.DONE, S.REQUESTED),
        (S.REJECTED, S.AWAITING_USER),
    ],
)
def test_steps_cannot_be_skipped_or_reversed(src: TaskStatus, dst: TaskStatus) -> None:
    with pytest.raises(InvalidTransition):
        check_transition(src, dst)
    assert not can_transition(src, dst)


def test_only_a_task_waiting_for_the_user_can_be_rejected() -> None:
    check_transition(S.AWAITING_USER, S.REJECTED)


@pytest.mark.parametrize("status", ACTIVE)
def test_every_active_state_can_be_cancelled_or_sent_to_attention(status: TaskStatus) -> None:
    check_transition(status, S.CANCELLED)
    check_transition(status, S.NEEDS_ATTENTION, REASON)


def test_needs_attention_requires_a_reason_and_other_states_forbid_one() -> None:
    with pytest.raises(InvalidTransition):
        check_transition(S.IMPLEMENTING, S.NEEDS_ATTENTION)
    with pytest.raises(InvalidTransition):
        check_transition(S.DESIGN_PENDING, S.DESIGN_SUBMITTED, REASON)
    with pytest.raises(InvalidTransition):
        check_transition(S.DESIGN_PENDING, S.CANCELLED, AttentionReason.BUDGET_EXHAUSTED)


_NO_DESIGN = {S.DESIGN_PENDING, S.CANCELLED, S.SUPERSEDED, S.EXPIRED}
# design v1.1 section 3: exits by the state the task was in when it entered needs_attention
ORIGIN_EXITS: dict[TaskStatus, set[TaskStatus]] = {
    S.REQUESTED: _NO_DESIGN,
    S.DESIGN_PENDING: _NO_DESIGN,
    S.DESIGN_SUBMITTED: _NO_DESIGN | {S.AWAITING_USER},
    S.REVIEW_PENDING: _NO_DESIGN | {S.AWAITING_USER},
    S.REVISION_SUBMITTED: _NO_DESIGN | {S.AWAITING_USER},
    S.AWAITING_USER: {S.DESIGN_PENDING, S.AWAITING_USER, S.CANCELLED, S.SUPERSEDED, S.EXPIRED},
    S.APPROVED: {S.AWAITING_USER, S.CANCELLED, S.EXPIRED},
    S.IMPLEMENTING: {S.AWAITING_USER, S.CANCELLED},
    S.MANUAL_TEST_REQUIRED: {S.MANUAL_TEST_REQUIRED, S.AWAITING_USER, S.CANCELLED, S.EXPIRED},
    S.READY_FOR_PR: {S.READY_FOR_PR, S.AWAITING_USER, S.CANCELLED, S.EXPIRED},
    S.PR_OPEN: {S.AWAITING_USER, S.CANCELLED},
    S.FINAL_REVIEW: {S.AWAITING_USER, S.CANCELLED},
}


@pytest.mark.parametrize(
    ("origin", "dst"), [(o, d) for o, exits in ORIGIN_EXITS.items() for d in sorted(exits)]
)
def test_needs_attention_exits_follow_the_origin_table(origin: TaskStatus, dst: TaskStatus) -> None:
    check_transition(S.NEEDS_ATTENTION, dst, None, origin)


@pytest.mark.parametrize(
    ("origin", "dst"),
    [(o, d) for o, exits in ORIGIN_EXITS.items() for d in S if d not in exits],
)
def test_needs_attention_refuses_every_exit_outside_the_origin_table(
    origin: TaskStatus, dst: TaskStatus
) -> None:
    reason = REASON if dst is S.NEEDS_ATTENTION else None
    assert not can_transition(S.NEEDS_ATTENTION, dst, reason, origin)


@pytest.mark.parametrize("origin", list(ORIGIN_EXITS))
def test_nothing_returns_to_approved_from_needs_attention(origin: TaskStatus) -> None:
    assert not can_transition(S.NEEDS_ATTENTION, S.APPROVED, None, origin)


def test_origins_without_a_design_never_skip_to_awaiting_user() -> None:
    for origin in (S.REQUESTED, S.DESIGN_PENDING):
        assert not can_transition(S.NEEDS_ATTENTION, S.AWAITING_USER, None, origin)
    assert can_transition(S.NEEDS_ATTENTION, S.DESIGN_PENDING, None, S.AWAITING_USER)


@pytest.mark.parametrize("origin", [S.DESIGN_SUBMITTED, S.REVIEW_PENDING, S.REVISION_SUBMITTED])
def test_origins_with_a_submitted_design_may_return_to_the_user_but_never_to_the_review_steps(
    origin: TaskStatus,
) -> None:
    for dst in (S.DESIGN_PENDING, S.AWAITING_USER, S.CANCELLED, S.SUPERSEDED, S.EXPIRED):
        check_transition(S.NEEDS_ATTENTION, dst, None, origin)
    for dst in (S.DESIGN_SUBMITTED, S.REVIEW_PENDING, S.REVISION_SUBMITTED, S.APPROVED, S.REQUESTED):
        assert not can_transition(S.NEEDS_ATTENTION, dst, None, origin)


def test_late_origins_cannot_return_to_ready_for_pr_or_expire() -> None:
    for origin in (S.PR_OPEN, S.FINAL_REVIEW):
        assert not can_transition(S.NEEDS_ATTENTION, S.READY_FOR_PR, None, origin)
    for origin in (S.IMPLEMENTING, S.PR_OPEN, S.FINAL_REVIEW):
        assert not can_transition(S.NEEDS_ATTENTION, S.EXPIRED, None, origin)
    assert not can_transition(S.NEEDS_ATTENTION, S.READY_FOR_PR, None, S.MANUAL_TEST_REQUIRED)


@pytest.mark.parametrize("origin", [None, "nope", S.NEEDS_ATTENTION, S.DONE, S.CANCELLED])
def test_leaving_needs_attention_requires_a_known_origin(origin: object) -> None:
    with pytest.raises(InvalidTransition):
        check_transition(S.NEEDS_ATTENTION, S.CANCELLED, None, origin)  # type: ignore[arg-type]
    assert not can_transition(S.NEEDS_ATTENTION, S.CANCELLED, None, origin)  # type: ignore[arg-type]


def test_an_origin_is_refused_when_not_leaving_needs_attention() -> None:
    with pytest.raises(InvalidTransition):
        check_transition(S.REQUESTED, S.DESIGN_PENDING, None, S.REQUESTED)


def test_the_transition_table_is_only_the_upper_bound_of_the_origin_table() -> None:
    assert set(TRANSITIONS[S.NEEDS_ATTENTION]) == set().union(*ORIGIN_EXITS.values())


def test_expiry_and_supersession_only_where_nothing_is_running() -> None:
    for status in (*PRE_APPROVAL, S.APPROVED, S.MANUAL_TEST_REQUIRED, S.READY_FOR_PR):
        check_transition(status, S.EXPIRED)
    for status in (S.IMPLEMENTING, S.PR_OPEN, S.FINAL_REVIEW):
        assert not can_transition(status, S.EXPIRED)
    for status in PRE_APPROVAL:
        check_transition(status, S.SUPERSEDED)
    for status in (S.APPROVED, S.IMPLEMENTING, S.READY_FOR_PR, S.PR_OPEN):
        assert not can_transition(status, S.SUPERSEDED)


def test_plain_strings_from_json_are_accepted_and_unknown_names_are_refused() -> None:
    check_transition("requested", "design_pending")
    check_transition("implementing", "needs_attention", "crash_during_implement")
    assert is_terminal("done") and not is_terminal("requested")
    with pytest.raises(InvalidTransition):
        check_transition("nope", "requested")
    with pytest.raises(InvalidTransition):
        check_transition("requested", "design_pending", "no_such_reason")
    with pytest.raises(ValueError):
        is_terminal("bogus")


def test_attention_reasons_are_stable_snake_case_codes() -> None:
    values = [reason.value for reason in AttentionReason]
    assert len(values) == len(set(values))
    assert all(re.fullmatch(r"[a-z]+(_[a-z]+)*", value) for value in values)


# --- task metadata line ---------------------------------------------------------------

@pytest.mark.parametrize("case", META["valid"], ids=lambda c: c["name"])
def test_valid_metadata_is_parsed_and_rendered_back_exactly(case: dict) -> None:
    meta = parse_task_meta(case["body"])
    assert meta == TaskMeta(kind=CommentKind(case["kind"]), task_id=case["task_id"], round=case["round"])
    line_two = logic.normalize_body(case["body"]).split("\n")[1]
    assert render_task_meta(meta) == line_two


def test_the_valid_cases_cover_every_comment_kind() -> None:
    assert {case["kind"] for case in META["valid"]} == {kind.value for kind in CommentKind}


@pytest.mark.parametrize("case", META["invalid"], ids=lambda c: c["name"])
def test_malformed_metadata_is_refused_with_a_stable_reason(case: dict) -> None:
    with pytest.raises(TaskMetaError) as info:
        parse_task_meta(case["body"])
    assert info.value.reason == case["reason"]


@pytest.mark.parametrize("case", META["none"], ids=lambda c: c["name"])
def test_comments_without_a_task_marker_are_not_task_comments(case: dict) -> None:
    assert parse_task_meta(case["body"]) is None


def test_the_invalid_cases_cover_the_new_protocol_reasons() -> None:
    reasons = {case["reason"] for case in META["invalid"]}
    assert {"missing_metadata", "bad_marker", "kind_not_allowed_for_marker", "malformed"} <= reasons


def test_the_largest_round_equals_the_documented_maximum() -> None:
    body = f"{TASK_CLAUDE_MARKER}\n<!-- cr-bridge:task v=1 task=5 kind=revision round={MAX_REVIEW_ROUNDS} -->"
    assert parse_task_meta(body).round == MAX_REVIEW_ROUNDS


@pytest.mark.parametrize(
    ("meta", "reason"),
    [
        (TaskMeta(CommentKind.REQUEST, 5, 0), "bad_task_id"),
        (TaskMeta(CommentKind.DESIGN, None, 0), "bad_task_id"),
        (TaskMeta(CommentKind.DESIGN, 0, 0), "bad_task_id"),
        (TaskMeta(CommentKind.DESIGN, True, 0), "bad_task_id"),
        (TaskMeta(CommentKind.DESIGN_REVIEW, 5, 0), "bad_round"),
        (TaskMeta(CommentKind.REVISION, 5, MAX_REVIEW_ROUNDS + 1), "bad_round"),
        (TaskMeta(CommentKind.DESIGN, 5, 1), "bad_round"),
        (TaskMeta(CommentKind.DESIGN, 5, 0, version=2), "unsupported_version"),
        (TaskMeta("bogus", 5, 0), "unknown_kind"),
    ],
)
def test_an_invalid_metadata_object_cannot_be_rendered(meta: TaskMeta, reason: str) -> None:
    with pytest.raises(TaskMetaError) as info:
        render_task_meta(meta)
    assert info.value.reason == reason


@pytest.mark.parametrize(
    ("meta", "reason"),
    [
        (TaskMeta(CommentKind.DESIGN, 5, 0, version=True), "unsupported_version"),  # True == 1
        (TaskMeta(CommentKind.DESIGN, 5, 0, version=1.0), "unsupported_version"),
        (TaskMeta(CommentKind.DESIGN, 5, False), "bad_round"),  # False == 0
        (TaskMeta(CommentKind.REQUEST, None, False), "bad_round"),
        (TaskMeta(CommentKind.DESIGN_REVIEW, 5, True), "bad_round"),  # True == 1
        (TaskMeta(CommentKind.REVISION, 5, True), "bad_round"),
        (TaskMeta(CommentKind.DESIGN, 5, 0.0), "bad_round"),
        (TaskMeta(CommentKind.DESIGN, 5, "0"), "bad_round"),
    ],
)
def test_a_bool_or_other_non_integer_version_or_round_cannot_be_rendered(meta: TaskMeta, reason: str) -> None:
    with pytest.raises(TaskMetaError) as info:
        render_task_meta(meta)
    assert info.value.reason == reason


def test_plain_integer_version_and_round_are_still_rendered_and_parse_back() -> None:
    meta = TaskMeta(CommentKind.REVISION, 5, 2, version=1)
    line = render_task_meta(meta)
    assert line == "<!-- cr-bridge:task v=1 task=5 kind=revision round=2 -->"
    assert parse_task_meta(f"{TASK_CLAUDE_MARKER}\n{line}") == meta
    assert render_task_meta(TaskMeta(CommentKind.REQUEST, None, 0)).endswith("round=0 -->")


def test_a_kind_given_as_a_string_is_rendered_like_the_enum() -> None:
    assert render_task_meta(TaskMeta("design", 5, 0)) == render_task_meta(TaskMeta(CommentKind.DESIGN, 5, 0))


# --- the new line does not disturb the existing review protocol -----------------------

def _comment(comment_id: int, body: str, association: str = "OWNER") -> Comment:
    return Comment(comment_id, 1, body, "owner", association, f"https://x/{comment_id}", "2026-12-10T00:00:00Z")


def test_existing_protocol_fixture_bodies_are_never_task_comments() -> None:
    for case in PROTOCOL["first_line"] + PROTOCOL["reply_to"]:
        assert parse_task_meta(case["body"]) is None, case["name"]


def test_the_old_review_markers_are_unchanged() -> None:
    assert CHATGPT_MARKER == "[CR-CHATGPT-REVIEW]"
    assert CLAUDE_MARKER == "[CR-CLAUDE-REVIEW]"
    assert TASK_CHATGPT_MARKER == "[CR-CHATGPT-TASK v1]"
    assert TASK_CLAUDE_MARKER == "[CR-CLAUDE-TASK v1]"
    assert len({CHATGPT_MARKER, CLAUDE_MARKER, TASK_CHATGPT_MARKER, TASK_CLAUDE_MARKER}) == 4


def test_every_comment_kind_has_the_marker_of_its_author() -> None:
    for kind in CommentKind:
        expected = TASK_CHATGPT_MARKER if kind in (
            CommentKind.REQUEST, CommentKind.DESIGN_REVIEW, CommentKind.FINAL_REVIEW
        ) else TASK_CLAUDE_MARKER
        assert task_marker_for(kind) == expected
        assert task_marker_for(kind.value) == expected


def test_task_comments_are_invisible_to_the_old_review_watcher() -> None:
    request_line = render_task_meta(TaskMeta(CommentKind.REQUEST, None, 0))
    design_line = render_task_meta(TaskMeta(CommentKind.DESIGN, 1, 0))
    request = _comment(1, f"{TASK_CHATGPT_MARKER}\n{request_line}\n\ntext")
    reply = _comment(2, f"{TASK_CLAUDE_MARKER}\n{design_line}\n\nanswer\n\n<!-- cr-bridge:reply-to=1 -->")
    assert parse_task_meta(request.body) is not None
    assert parse_task_meta(reply.body) is not None
    assert logic.first_line(request.body) == TASK_CHATGPT_MARKER
    assert not logic.is_request(request)
    assert not logic.is_claude_reply(reply)
    assert logic.answered_requests([request, reply]) == set()


def test_a_task_marker_with_broken_metadata_is_still_invisible_to_the_old_watcher() -> None:
    body = f"{TASK_CHATGPT_MARKER}\n\n{render_task_meta(TaskMeta(CommentKind.REQUEST, None, 0))}"
    assert not logic.is_request(_comment(1, body))
    with pytest.raises(TaskMetaError):
        parse_task_meta(body)


def test_a_review_comment_is_never_a_task_comment_even_with_a_metadata_line() -> None:
    line = render_task_meta(TaskMeta(CommentKind.REQUEST, None, 0))
    request = _comment(1, f"{CHATGPT_MARKER}\n{line}\n\ntext")
    reply = _comment(2, f"{CLAUDE_MARKER}\n{line}\n\nanswer\n\n<!-- cr-bridge:reply-to=1 -->")
    assert parse_task_meta(request.body) is None
    assert parse_task_meta(reply.body) is None
    assert logic.is_request(request)
    assert logic.is_claude_reply(reply)
    assert logic.answered_requests([request, reply]) == {(1, 1)}


def test_a_task_marker_whose_metadata_moved_is_an_error_not_none() -> None:
    line = render_task_meta(TaskMeta(CommentKind.REQUEST, None, 0))
    for body in (TASK_CHATGPT_MARKER, f"{TASK_CHATGPT_MARKER}\n\n{line}", f"{TASK_CHATGPT_MARKER}\ntext\n{line}"):
        with pytest.raises(TaskMetaError) as info:
            parse_task_meta(body)
        assert info.value.reason == "missing_metadata"


def test_a_metadata_line_is_never_mistaken_for_a_reply_to_marker() -> None:
    line = render_task_meta(TaskMeta(CommentKind.DESIGN, 1, 0))
    assert logic.reply_to_id(f"{TASK_CLAUDE_MARKER}\ntext\n{line}") is None
    assert logic.reply_to_id(f"{TASK_CLAUDE_MARKER}\n{line}") is None


def test_the_parser_judges_the_text_only_and_not_who_wrote_it() -> None:
    line = render_task_meta(TaskMeta(CommentKind.REQUEST, None, 0))
    outsider = _comment(3, f"{TASK_CHATGPT_MARKER}\n{line}\nhi", association="NONE")
    assert parse_task_meta(outsider.body) is not None


# --- hard limits ----------------------------------------------------------------------

def make_limits(**overrides: object) -> Limits:
    values: dict[str, object] = {
        "max_calls_total": 6,
        "max_calls_per_kind": {"design": 1, "revision": 2, "implement": 1},
        "max_elapsed_seconds": 3600,
        "max_review_rounds": 2,
        "block_on_unknown_cost": True,
        "estimated_cost_stop_usd": None,
    }
    values.update(overrides)
    return Limits(**values)  # type: ignore[arg-type]


def make_usage(**overrides: object) -> Usage:
    values: dict[str, object] = {"started_at": T0}
    values.update(overrides)
    return Usage(**values)  # type: ignore[arg-type]


def test_a_fresh_task_may_make_its_first_call() -> None:
    result = check_limits(make_limits(), make_usage(), "design", T0)
    assert result.allowed
    assert result.reasons == ()
    assert result.elapsed_seconds == 0
    assert result.calls_remaining == 6


def test_the_total_call_limit_is_reached_exactly_at_the_limit() -> None:
    assert check_limits(make_limits(), make_usage(calls_total=5), "design", T0).allowed
    blocked = check_limits(make_limits(), make_usage(calls_total=6), "design", T0)
    assert not blocked.allowed
    assert LimitReason.CALLS_TOTAL in blocked.reasons
    assert blocked.calls_remaining == 0


def test_a_call_kind_has_its_own_limit_and_unknown_kinds_are_blocked() -> None:
    usage = make_usage(calls_by_kind={"design": 1})
    assert LimitReason.CALLS_FOR_KIND in check_limits(make_limits(), usage, "design", T0).reasons
    assert check_limits(make_limits(), usage, "revision", T0).allowed
    unknown = check_limits(make_limits(), make_usage(), "something_else", T0)
    assert not unknown.allowed
    assert unknown.reasons == (LimitReason.CALLS_FOR_KIND,)


def test_elapsed_time_blocks_at_the_limit() -> None:
    assert check_limits(make_limits(), make_usage(), "design", T0 + timedelta(seconds=3599)).allowed
    result = check_limits(make_limits(), make_usage(), "design", T0 + timedelta(seconds=3600))
    assert result.reasons == (LimitReason.ELAPSED_TIME,)
    assert result.elapsed_seconds == 3600


def test_every_reason_that_applies_is_reported() -> None:
    usage = make_usage(calls_total=6, calls_by_kind={"design": 1}, unknown_cost_calls=1,
                       estimated_cost_usd=9.0)
    result = check_limits(make_limits(estimated_cost_stop_usd=5.0), usage, "design",
                          T0 + timedelta(hours=2))
    assert set(result.reasons) == set(LimitReason)


def test_unknown_cost_blocks_only_when_configured_to() -> None:
    usage = make_usage(unknown_cost_calls=1)
    blocked = check_limits(make_limits(), usage, "design", T0)
    assert blocked.reasons == (LimitReason.COST_UNKNOWN,)
    assert check_limits(make_limits(block_on_unknown_cost=False), usage, "design", T0).allowed


def test_an_estimated_cost_never_blocks_unless_a_threshold_is_configured() -> None:
    usage = make_usage(estimated_cost_usd=1000.0)
    assert check_limits(make_limits(), usage, "design", T0).allowed
    limits = make_limits(estimated_cost_stop_usd=5.0)
    assert check_limits(limits, make_usage(estimated_cost_usd=4.99), "design", T0).allowed
    assert check_limits(limits, make_usage(estimated_cost_usd=5.0), "design", T0).reasons == (
        LimitReason.ESTIMATED_COST,
    )


def test_the_check_result_makes_no_dollar_promise() -> None:
    names = {f.name for f in dataclasses.fields(tasks.LimitCheck)}
    assert names == {"allowed", "reasons", "elapsed_seconds", "calls_remaining"}


def test_limits_have_no_built_in_defaults_for_the_numbers() -> None:
    required = [f.name for f in dataclasses.fields(Limits) if f.default is dataclasses.MISSING]
    assert required == ["max_calls_total", "max_calls_per_kind", "max_elapsed_seconds",
                        "max_review_rounds", "block_on_unknown_cost"]
    with pytest.raises(TypeError):
        Limits()  # type: ignore[call-arg]


def test_a_naive_clock_or_a_clock_that_went_backwards_is_an_error_not_a_pass() -> None:
    with pytest.raises(ValueError):
        check_limits(make_limits(), make_usage(), "design", datetime(2026, 12, 11, 0, 5))
    with pytest.raises(ValueError):
        check_limits(make_limits(), make_usage(), "design", T0 - timedelta(seconds=1))
    with pytest.raises(ValueError):
        make_usage(started_at=datetime(2026, 12, 11))


@pytest.mark.parametrize(
    "overrides",
    [
        {"max_calls_total": -1},
        {"max_calls_total": True},
        {"max_calls_total": 1.5},
        {"max_elapsed_seconds": -5},
        {"max_review_rounds": -1},
        {"max_review_rounds": MAX_REVIEW_ROUNDS + 1},
        {"max_calls_per_kind": {"design": -1}},
        {"estimated_cost_stop_usd": 0.0},
        {"estimated_cost_stop_usd": -1.0},
        {"estimated_cost_stop_usd": float("nan")},
        {"estimated_cost_stop_usd": float("inf")},
    ],
)
def test_invalid_limits_are_refused(overrides: dict) -> None:
    with pytest.raises(ValueError):
        make_limits(**overrides)


@pytest.mark.parametrize(
    "overrides",
    [
        {"calls_total": -1},
        {"calls_total": True},
        {"review_rounds_used": -1},
        {"unknown_cost_calls": -1},
        {"calls_by_kind": {"design": -1}},
        {"estimated_cost_usd": -0.01},
        {"estimated_cost_usd": float("nan")},
        {"estimated_cost_usd": float("inf")},
    ],
)
def test_invalid_usage_is_refused(overrides: dict) -> None:
    with pytest.raises(ValueError):
        make_usage(**overrides)


def test_limits_keep_their_own_copy_of_the_callers_mapping() -> None:
    kinds = {"design": 1}
    limits = make_limits(max_calls_per_kind=kinds)
    kinds["design"] = 10
    kinds["extra"] = 3
    assert dict(limits.max_calls_per_kind) == {"design": 1}
    blocked = check_limits(limits, make_usage(calls_by_kind={"design": 1}), "design", T0)
    assert LimitReason.CALLS_FOR_KIND in blocked.reasons  # still limited to 1, not 10


def test_usage_keeps_its_own_copy_of_the_callers_mapping() -> None:
    counts = {"design": 0}
    usage = make_usage(calls_by_kind=counts)
    counts["design"] = 99
    counts["extra"] = 1
    assert dict(usage.calls_by_kind) == {"design": 0}
    assert check_limits(make_limits(), usage, "design", T0).allowed


def test_the_mappings_inside_limits_and_usage_are_read_only() -> None:
    limits, usage = make_limits(), make_usage(calls_by_kind={"design": 1})
    for mapping in (limits.max_calls_per_kind, usage.calls_by_kind):
        assert isinstance(mapping, MappingProxyType)
        with pytest.raises(TypeError):
            mapping["design"] = 5  # type: ignore[index]
        with pytest.raises(TypeError):
            del mapping["design"]  # type: ignore[attr-defined]
    assert limits.max_calls_per_kind["design"] == 1
    assert usage.calls_by_kind["design"] == 1


@pytest.mark.parametrize(
    "mapping", [{1: 1}, {"": 1}, {"design": True}, {"design": 1.5}, {"design": "1"}, ["design"], None],
)
def test_malformed_kind_mappings_are_refused_in_limits_and_usage(mapping: object) -> None:
    with pytest.raises(ValueError):
        make_limits(max_calls_per_kind=mapping)
    with pytest.raises(ValueError):
        make_usage(calls_by_kind=mapping)


@pytest.mark.parametrize("value", [True, False, "5", None])
def test_a_bool_or_non_number_is_not_a_cost_figure(value: object) -> None:
    with pytest.raises(ValueError):
        make_usage(estimated_cost_usd=value)
    if value is not None:  # None means "no threshold" for the limit
        with pytest.raises(ValueError):
            make_limits(estimated_cost_stop_usd=value)


@pytest.mark.parametrize("value", [0, 0.0, 3, 2.5])
def test_plain_numbers_are_still_accepted_as_a_usage_cost(value: float) -> None:
    assert make_usage(estimated_cost_usd=value).estimated_cost_usd == value


@pytest.mark.parametrize("value", [1, 5, 0.01, 5.0])
def test_plain_positive_numbers_are_still_accepted_as_a_threshold(value: float) -> None:
    assert make_limits(estimated_cost_stop_usd=value).estimated_cost_stop_usd == value


def test_a_huge_int_is_a_valid_cost_and_threshold_without_overflow() -> None:
    huge = 10**1000
    assert make_usage(estimated_cost_usd=huge).estimated_cost_usd == huge
    assert make_limits(estimated_cost_stop_usd=huge).estimated_cost_stop_usd == huge


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_nan_and_infinity_are_still_refused_as_cost_figures(value: float) -> None:
    with pytest.raises(ValueError):
        make_usage(estimated_cost_usd=value)
    with pytest.raises(ValueError):
        make_limits(estimated_cost_stop_usd=value)


def test_limits_and_usage_are_immutable() -> None:
    with pytest.raises(dataclasses.FrozenInstanceError):
        make_limits().max_calls_total = 99  # type: ignore[misc]
    with pytest.raises(dataclasses.FrozenInstanceError):
        make_usage().calls_total = 99  # type: ignore[misc]


def test_review_rounds_count_up_to_the_configured_limit() -> None:
    limits = make_limits(max_review_rounds=2)
    assert next_review_round(limits, 0) == 1
    assert next_review_round(limits, 1) == 2
    assert next_review_round(limits, 2) is None
    assert next_review_round(make_limits(max_review_rounds=1), 1) is None
    assert next_review_round(make_limits(max_review_rounds=0), 0) is None
    with pytest.raises(ValueError):
        next_review_round(limits, -1)


def test_expiry_is_reached_exactly_at_the_ttl() -> None:
    ttl = 72 * 3600
    assert not is_expired(T0, T0 + timedelta(seconds=ttl - 1), ttl)
    assert is_expired(T0, T0 + timedelta(seconds=ttl), ttl)
    assert is_expired(T0, T0, 0)
    with pytest.raises(ValueError):
        is_expired(T0, T0 - timedelta(seconds=1), ttl)
    with pytest.raises(ValueError):
        is_expired(T0, datetime(2026, 12, 12), ttl)
    with pytest.raises(ValueError):
        is_expired(T0, T0, -1)


# --- the module stays pure ------------------------------------------------------------

def test_tasks_module_does_no_io_and_never_reads_the_clock() -> None:
    source = Path(tasks.__file__).read_text("utf-8")
    imported: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    forbidden = {"os", "subprocess", "socket", "shutil", "pathlib", "urllib", "http", "tempfile",
                 "sqlite3", "json", "time", "logging", "requests"}
    assert not imported & forbidden
    for needle in ("datetime.now", "utcnow", "time.time", "monotonic"):
        assert needle not in source
