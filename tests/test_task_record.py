"""task_record: the pure task document (hash chain, replay checks, strict JSON, approvals)."""

import dataclasses
import hashlib
import json
from datetime import UTC, datetime, timedelta

import pytest

from career_radar.bridge import task_record as tr
from career_radar.bridge.tasks import AttentionReason, Limits, TaskStatus

REPO = "SeoYeonn05/career-radar"
T0 = datetime(2026, 12, 11, 1, 2, 3, tzinfo=UTC)
DIGEST_A = "sha256:" + "a" * 64
DIGEST_B = "sha256:" + "b" * 64


def later(seconds: int) -> datetime:
    return T0 + timedelta(seconds=seconds)


def make_limits(**over) -> Limits:
    values = {
        "max_calls_total": 5, "max_calls_per_kind": {"design": 2, "review": 2},
        "max_elapsed_seconds": 3600, "max_review_rounds": 2, "block_on_unknown_cost": True,
    }
    values.update(over)
    return Limits(**values)


def new(task_id: int = 1234, repo: str = REPO) -> tr.TaskRecord:
    return tr.new_task(repo, task_id, 12, make_limits(), now=T0)


def step(record: tr.TaskRecord, to: str, seconds: int, actor: str = "local", **kw) -> tr.TaskRecord:
    return tr.transition(record, to, now=later(seconds), actor=actor, **kw)


def awaiting_user() -> tr.TaskRecord:
    record = step(new(), "design_pending", 1, "watcher")
    record = step(record, "design_submitted", 2, "claude")
    return step(record, "awaiting_user", 3)


def make_approval(now_seconds: int = 4, **over) -> tr.ApprovalRecord:
    values = {
        "now": later(now_seconds), "design_digest": DIGEST_A, "config_digest": DIGEST_B,
        "limits": make_limits(), "allow": ["src/**"], "protected": [".github/**"], "ttl_seconds": 3600,
    }
    values.update(over)
    return tr.new_approval(**values)


def approved() -> tr.TaskRecord:
    return tr.approve(awaiting_user(), make_approval(), now=later(4))


def as_dict(record: tr.TaskRecord) -> dict:
    return tr.record_to_dict(record)


def reload(record: tr.TaskRecord, mutate) -> tr.TaskRecord:
    data = as_dict(record)
    mutate(data)
    return tr.loads(json.dumps(data).encode("ascii"))


def rechain(data: dict) -> None:
    """Recompute every hash, as someone who can write the file could."""
    prev = tr.genesis_hash(data["repo"], data["task_id"])
    for number, event in enumerate(data["events"], start=1):
        event["seq"] = number  # renumber too: a forger who removes or adds events would
        event["prev_hash"] = prev
        body = {k: v for k, v in event.items() if k != "hash"}
        event["hash"] = hashlib.sha256(tr.canonical_json(body).encode("ascii")).hexdigest()
        prev = event["hash"]


def reason_of(call) -> str:
    with pytest.raises(tr.TaskRecordError) as info:
        call()
    return info.value.reason


# --- creation, serialization, hashing -----------------------------------------------------------


def test_a_new_task_starts_requested_with_a_created_event() -> None:
    record = new()
    assert record.status is TaskStatus.REQUESTED and record.attention_reason is None
    assert [e.type for e in record.events] == ["created"]
    assert record.events[0].from_status is None and record.events[0].to_status == "requested"
    assert record.usage.started_at == T0 and record.created_at == "2026-12-11T01:02:03Z"
    tr.verify_record(record)


def test_the_first_event_chains_to_the_documented_genesis_string() -> None:
    expected = hashlib.sha256(f"career-radar-task-v1\n{REPO.lower()}\n1234".encode()).hexdigest()
    assert tr.genesis_hash(REPO, 1234) == expected
    assert tr.genesis_hash("SEOYEONN05/Career-Radar", 1234) == expected  # case-insensitive repo
    assert new().events[0].prev_hash == expected


def test_the_event_hash_uses_exactly_the_documented_serialization() -> None:
    event = step(new(), "design_pending", 1, "watcher").events[1]
    body = {
        "seq": 2, "at": "2026-12-11T01:02:04Z", "type": "status_changed", "from": "requested",
        "to": "design_pending", "reason": None, "actor": "watcher", "data": {}, "prev_hash": new().events[0].hash,
    }
    text = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
    assert event.hash == hashlib.sha256(text.encode("ascii")).hexdigest()


def test_dumps_and_loads_round_trip() -> None:
    record = approved()
    data = tr.dumps(record)
    assert data.endswith(b"\n") and data.isascii()
    assert as_dict(tr.loads(data)) == as_dict(record)
    assert tr.same_document(tr.loads(data), record)


def test_the_document_says_costs_are_estimates_and_stores_no_comment_text() -> None:
    data = as_dict(new())
    assert data["schema"] == 1 and data["budget"]["cost_is_estimate"] is True
    assert set(data) == {"schema", "repo", "task_id", "issue", "created_at", "status", "attention_reason",
                         "status_changed_at", "budget", "approval", "events"}


# --- transitions, usage, notes ------------------------------------------------------------------------


def test_transitions_use_the_existing_state_machine() -> None:
    record = awaiting_user()
    assert record.status is TaskStatus.AWAITING_USER and len(record.events) == 4
    assert reason_of(lambda: step(record, "implementing", 5)) == "bad_transition"
    assert reason_of(lambda: step(record, "done", 5)) == "bad_transition"
    assert reason_of(lambda: step(record, "nonsense", 5)) == "bad_transition"
    assert record.status is TaskStatus.AWAITING_USER  # the failed attempts changed nothing


def test_needs_attention_needs_a_reason_and_other_states_forbid_one() -> None:
    record = step(new(), "design_pending", 1, "watcher")
    assert reason_of(lambda: step(record, "needs_attention", 2)) == "bad_transition"
    assert reason_of(lambda: step(record, "design_submitted", 2, reason="claude_failed")) == "bad_transition"
    stuck = step(record, "needs_attention", 2, reason="claude_failed")
    assert stuck.status is TaskStatus.NEEDS_ATTENTION and stuck.attention_reason is AttentionReason.CLAUDE_FAILED
    tr.verify_record(stuck)
    again = step(stuck, "design_pending", 3)
    assert again.attention_reason is None
    tr.verify_record(again)


def test_status_changed_may_carry_ids_urls_and_digests_but_no_text() -> None:
    data = {"comment_id": 5, "comment_url": "https://github.com/o/r/issues/12#issuecomment-5", "digest": DIGEST_A}
    record = step(new(), "design_pending", 1, "watcher", data=data)
    assert record.events[1].data == data
    for bad in ({"text": "hello"}, {"comment_url": "http://evil.example/x"}, {"digest": "abc"}, {"comment_id": True}):
        assert reason_of(lambda bad=bad: step(new(), "design_pending", 1, data=bad)) in {"bad_keys", "bad_field"}


def test_usage_is_counted_and_replayed() -> None:
    record = step(new(), "design_pending", 1, "watcher")
    record = tr.record_usage(record, kind="design", cost_usd=0.25, now=later(2), actor="claude")
    record = tr.record_usage(record, kind="review", cost_usd=None, now=later(3), actor="chatgpt", review_round=True)
    record = tr.record_usage(record, kind="design", cost_usd=1, now=later(4), actor="claude")
    usage = record.usage
    assert (usage.calls_total, usage.unknown_cost_calls, usage.review_rounds_used) == (3, 1, 1)
    assert dict(usage.calls_by_kind) == {"design": 2, "review": 1} and usage.estimated_cost_usd == 1.25
    tr.verify_record(record)
    assert as_dict(tr.loads(tr.dumps(record))) == as_dict(record)


@pytest.mark.parametrize(
    "kwargs",
    [{"kind": "Design", "cost_usd": 1}, {"kind": "", "cost_usd": 1}, {"kind": "design", "cost_usd": -1},
     {"kind": "design", "cost_usd": True}, {"kind": "design", "cost_usd": float("nan")},
     {"kind": "design", "cost_usd": float("inf")}, {"kind": "design", "cost_usd": 10**10},
     {"kind": "design", "cost_usd": "1"}],
)
def test_bad_usage_input_is_refused(kwargs) -> None:
    assert reason_of(lambda: tr.record_usage(new(), now=later(1), actor="claude", **kwargs)) in {"bad_field", "bad_event"}


def test_notes_are_short_printable_text_only() -> None:
    record = tr.add_note(new(), "manual check done", now=later(1), actor="local")
    assert record.events[-1].data == {"text": "manual check done"}
    for bad in ("", "x" * 201, "line\nbreak", "tab\there"):
        assert reason_of(lambda bad=bad: tr.add_note(new(), bad, now=later(1), actor="local")) == "bad_field"


def test_unknown_actor_and_naive_time_are_refused() -> None:
    assert reason_of(lambda: tr.add_note(new(), "x", now=later(1), actor="root")) == "bad_field"
    assert reason_of(lambda: tr.add_note(new(), "x", now=datetime(2026, 12, 11), actor="local")) == "bad_timestamp"
    floored = tr.add_note(new(), "x", now=T0.replace(microsecond=999999), actor="local")
    assert floored.events[-1].at == "2026-12-11T01:02:03Z"


@pytest.mark.parametrize("repo", ["a", "a/b/c", "../x", "a/..", "./b", "a b/c", "", "a/", "/b", "ä/b", "a/b\n"])
def test_bad_repository_names_are_refused(repo: str) -> None:
    assert reason_of(lambda: tr.new_task(repo, 1, 1, make_limits(), now=T0)) == "bad_repo"


@pytest.mark.parametrize("task_id", [0, -1, True, 1.0, "5", 10**15, None])
def test_bad_task_ids_are_refused(task_id) -> None:
    assert reason_of(lambda: tr.new_task(REPO, task_id, 1, make_limits(), now=T0)) == "bad_field"


def test_repo_keys_are_lower_case() -> None:
    assert tr.repo_key("SeoYeonn05/Career-Radar") == ("seoyeonn05", "career-radar")


# --- tampering and consistency ------------------------------------------------------------------------


def test_changing_any_event_field_breaks_the_hash() -> None:
    record = approved()
    for index in range(len(record.events)):
        for field, value in (("at", "2030-01-01T00:00:00Z"), ("actor", "claude" if record.events[index].actor != "claude" else "local")):
            def mutate(data, index=index, field=field, value=value):
                data["events"][index][field] = value
            assert reason_of(lambda mutate=mutate: reload(record, mutate)) == "bad_chain"


def test_removing_reordering_or_truncating_events_is_detected() -> None:
    record = awaiting_user()
    assert reason_of(lambda: reload(record, lambda d: d["events"].pop(1))) == "bad_chain"
    assert reason_of(lambda: reload(record, lambda d: d["events"].reverse())) == "bad_chain"
    # dropping the LAST event keeps the chain valid, but the document's status is no longer explained
    assert reason_of(lambda: reload(record, lambda d: d["events"].pop())) == "inconsistent"


def test_events_cannot_be_moved_to_another_task() -> None:
    donor = awaiting_user()
    target = new(task_id=9999)

    def graft(data):
        data["events"] = as_dict(donor)["events"]
        data["status"] = "awaiting_user"

    assert reason_of(lambda: reload(target, graft)) == "bad_chain"


def test_a_repository_rename_in_the_document_breaks_the_chain() -> None:
    assert reason_of(lambda: reload(new(), lambda d: d.update(repo="other/repo"))) == "bad_chain"


def test_status_usage_and_approval_must_match_the_replayed_events() -> None:
    record = tr.record_usage(approved(), kind="design", cost_usd=0.5, now=later(5), actor="claude")

    def set_path(data, path, value):
        for key in path[:-1]:
            data = data[key]
        data[path[-1]] = value

    for path, value in (
        (("status",), "done"),
        (("status",), "design_pending"),
        (("attention_reason",), "claude_failed"),
        (("status_changed_at",), "2030-01-01T00:00:00Z"),
        (("budget", "usage", "calls_total"), 2),
        (("budget", "usage", "calls_by_kind"), {"design": 5}),
        (("budget", "usage", "estimated_cost_usd"), 0.4),
        (("budget", "usage", "unknown_cost_calls"), 1),
        (("budget", "usage", "review_rounds_used"), 1),
        (("budget", "usage", "started_at"), "2026-12-11T01:02:04Z"),
        (("approval",), None),
    ):
        assert reason_of(lambda path=path, value=value: reload(record, lambda d: set_path(d, path, value))) in {
            "inconsistent", "bad_field", "bad_transition"
        }, path


def test_a_state_that_needs_an_approval_is_invalid_without_one() -> None:
    def forge(data):
        data["approval"] = None
        data["events"] = [e for e in data["events"] if e["type"] != "approval_recorded"]
        rechain(data)

    assert reason_of(lambda: reload(approved(), forge)) == "inconsistent"


def test_an_illegal_transition_inside_the_events_is_found_on_load() -> None:
    def forge(data):
        data["events"][1]["to"] = "done"
        rechain(data)

    assert reason_of(lambda: reload(step(new(), "design_pending", 1), forge)) == "bad_transition"


def test_a_consistent_recomputed_chain_is_accepted_because_no_tamper_proofing_is_claimed() -> None:
    record = tr.add_note(new(), "original note", now=later(1), actor="local")

    def rewrite(data):
        data["events"][1]["data"]["text"] = "rewritten note"
        rechain(data)

    assert reload(record, rewrite).events[1].data["text"] == "rewritten note"


def test_check_append_only() -> None:
    old = awaiting_user()
    grown = tr.add_note(old, "more", now=later(9), actor="local")
    tr.check_append_only(old, grown)
    tr.check_append_only(old, old)
    assert reason_of(lambda: tr.check_append_only(grown, old)) == "not_append_only"
    edited = tr.add_note(tr.add_note(new(), "a", now=later(1), actor="local"), "b", now=later(2), actor="local")
    other = tr.add_note(tr.add_note(new(), "x", now=later(1), actor="local"), "b", now=later(2), actor="local")
    assert reason_of(lambda: tr.check_append_only(edited, other)) == "not_append_only"
    assert reason_of(lambda: tr.check_append_only(old, new(task_id=1))) == "not_append_only"


# --- strict JSON ------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "reason"),
    [
        (b'{"a":1,"a":2}', "duplicate_key"),
        (b'{"a":{"b":1,"b":1}}', "duplicate_key"),
        (b'{"a":NaN}', "bad_number"),
        (b'{"a":Infinity}', "bad_number"),
        (b'{"a":-Infinity}', "bad_number"),
        (b'{"a":1e999}', "bad_number"),
        (b'{"a":9007199254740992}', "bad_number"),
        (b'{"a":-9007199254740992}', "bad_number"),
        (b'{"a":1' + b"0" * 5000 + b"}", "bad_number"),
        (b'\xff\xfe{}', "bad_utf8"),
        (b'{"a":"\xc3"}', "bad_utf8"),
        (b"{", "bad_json"),
        (b"", "bad_json"),
        (b"[" * 100000, "bad_json"),
    ],
)
def test_the_json_parser_is_strict(raw: bytes, reason: str) -> None:
    assert reason_of(lambda: tr.parse_json_strict(raw)) == reason


def test_the_json_parser_accepts_the_largest_safe_integer() -> None:
    assert tr.parse_json_strict(b'{"a":9007199254740991,"b":-9007199254740991,"c":1.5}') == {
        "a": 2**53 - 1, "b": -(2**53 - 1), "c": 1.5,
    }


def test_the_size_limit_boundary() -> None:
    assert reason_of(lambda: tr.parse_json_strict(b" " * (tr.MAX_FILE_BYTES + 1))) == "too_large"
    assert reason_of(lambda: tr.loads(b" " * (tr.MAX_FILE_BYTES + 1))) == "too_large"
    assert reason_of(lambda: tr.parse_json_strict(b" " * tr.MAX_FILE_BYTES)) == "bad_json"  # size itself is fine


def test_dumps_refuses_a_document_over_the_size_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    record = new()
    size = len(tr.dumps(record))
    monkeypatch.setattr(tr, "MAX_FILE_BYTES", size)
    assert len(tr.dumps(record)) == size
    monkeypatch.setattr(tr, "MAX_FILE_BYTES", size - 1)
    assert reason_of(lambda: tr.dumps(record)) == "too_large"


@pytest.mark.parametrize("wrong", [True, False, 1.0, "1", None, [], {}])
def test_booleans_and_other_types_are_not_integers(wrong) -> None:
    record = approved()
    paths = [
        ("task_id",), ("issue",), ("events", 0, "seq"), ("budget", "limits", "max_calls_total"),
        ("budget", "limits", "max_review_rounds"), ("budget", "usage", "calls_total"),
        ("budget", "limits", "max_calls_per_kind", "design"), ("approval", "ttl_seconds"),
    ]
    for path in paths:
        def mutate(data, path=path):
            for key in path[:-1]:
                data = data[key]
            data[path[-1]] = wrong
        with pytest.raises(tr.TaskRecordError):
            reload(record, mutate)


def test_boolean_flags_must_be_booleans() -> None:
    for wrong in (1, 0, "true", None):
        with pytest.raises(tr.TaskRecordError):
            reload(new(), lambda d, wrong=wrong: d["budget"]["limits"].update(block_on_unknown_cost=wrong))
        with pytest.raises(tr.TaskRecordError):
            reload(new(), lambda d, wrong=wrong: d["budget"].update(cost_is_estimate=wrong))


def test_unknown_keys_are_refused_everywhere() -> None:
    mutations = [
        lambda d: d.update(extra=1),
        lambda d: d["budget"].update(extra=1),
        lambda d: d["budget"]["limits"].update(extra=1),
        lambda d: d["budget"]["usage"].update(extra=1),
        lambda d: d["events"][0].update(extra=1),
    ]
    for mutate in mutations:
        assert reason_of(lambda mutate=mutate: reload(new(), mutate)) == "bad_keys"
    assert reason_of(lambda: reload(approved(), lambda d: d["approval"].update(extra=1))) == "bad_keys"


def test_missing_keys_are_refused() -> None:
    assert reason_of(lambda: reload(new(), lambda d: d.pop("budget"))) == "bad_keys"
    assert reason_of(lambda: reload(new(), lambda d: d["events"][0].pop("hash"))) == "bad_keys"


@pytest.mark.parametrize("version", [2, 3, 99, 2**40])
def test_a_future_schema_is_refused_even_with_unknown_content(version: int) -> None:
    data = as_dict(new())
    data["schema"] = version
    data["brand_new_field"] = {"anything": True}
    assert reason_of(lambda: tr.loads(json.dumps(data).encode())) == "future_schema"


@pytest.mark.parametrize("schema", [0, -1, True, False, "1", None, 1.0])
def test_a_missing_or_malformed_schema_is_refused(schema) -> None:
    data = as_dict(new())
    data["schema"] = schema
    assert reason_of(lambda: tr.loads(json.dumps(data).encode())) == "bad_schema"
    del data["schema"]
    assert reason_of(lambda: tr.loads(json.dumps(data).encode())) == "bad_schema"


def test_a_non_object_document_is_refused() -> None:
    for raw in (b"[]", b'"x"', b"1", b"null"):
        assert reason_of(lambda raw=raw: tr.loads(raw)) == "bad_field"


@pytest.mark.parametrize("stamp", ["2026-12-11 01:02:03", "2026-12-11T01:02:03+00:00", "2026-13-11T01:02:03Z", "x", 5, None])
def test_timestamps_must_be_utc_z_strings(stamp) -> None:
    assert reason_of(lambda: reload(new(), lambda d: d.update(created_at=stamp))) == "bad_timestamp"


# --- the 500 event limit ----------------------------------------------------------------------------------


def test_a_task_holds_at_most_500_events() -> None:
    record = new()
    for number in range(tr.MAX_EVENTS - 1):
        record = tr.add_note(record, f"n{number}", now=later(number + 1), actor="local")
    assert len(record.events) == tr.MAX_EVENTS
    tr.verify_record(record)
    assert as_dict(tr.loads(tr.dumps(record))) == as_dict(record)
    assert reason_of(lambda: tr.add_note(record, "one too many", now=later(999), actor="local")) == "too_many_events"
    assert reason_of(lambda: step(record, "design_pending", 999)) == "too_many_events"
    assert len(record.events) == tr.MAX_EVENTS  # the refused change left the record alone

    def add_one(data):
        data["events"].append(dict(data["events"][-1], seq=501))
        rechain(data)

    assert reason_of(lambda: reload(record, add_one)) == "too_many_events"


# --- approvals ----------------------------------------------------------------------------------------------


def test_approve_records_the_approval_then_the_transition() -> None:
    record = approved()
    assert record.status is TaskStatus.APPROVED
    assert [e.type for e in record.events[-2:]] == ["approval_recorded", "status_changed"]
    assert record.events[-2].data == {"approval_digest": tr.approval_digest(record.approval)}
    assert record.approval.allow == ("src/**",) and record.approval.approved_by == "local-user"
    tr.verify_record(record)


def test_approve_refuses_the_wrong_state_limits_or_time() -> None:
    assert reason_of(lambda: tr.approve(new(), make_approval(), now=later(4))) == "bad_state"
    other_limits = make_approval(limits=make_limits(max_calls_total=99))
    assert reason_of(lambda: tr.approve(awaiting_user(), other_limits, now=later(4))) == "bad_approval"
    assert reason_of(lambda: tr.approve(awaiting_user(), make_approval(now_seconds=5), now=later(4))) == "bad_approval"


@pytest.mark.parametrize(
    "over",
    [{"design_digest": "abc"}, {"config_digest": "sha256:XYZ"}, {"allow": []}, {"allow": [""]}, {"allow": "src/**"},
     {"ttl_seconds": 0}, {"ttl_seconds": True}, {"approved_by": "bad name"}, {"limits": object()},
     {"allow": ["x"] * 101}],
)
def test_bad_approval_input_is_refused(over) -> None:
    with pytest.raises(tr.TaskRecordError):
        make_approval(**over)


def test_unusual_inputs_raise_task_record_errors_never_bare_type_or_overflow_errors() -> None:
    from datetime import timedelta, timezone

    far = datetime(9999, 12, 31, 23, 59, 59, tzinfo=timezone(timedelta(hours=-5)))  # beyond year 9999 in UTC
    assert reason_of(lambda: tr.to_ts(far)) == "bad_timestamp"
    assert reason_of(lambda: tr.to_ts("2026-12-11")) == "bad_timestamp"
    assert reason_of(lambda: tr.add_note(new(), "x", now=later(1), actor=[])) == "bad_field"
    assert reason_of(lambda: tr.add_note(new(), "x", now=later(1), actor={"a": 1})) == "bad_field"
    assert reason_of(lambda: tr.approve(awaiting_user(), object(), now=later(4))) == "bad_approval"
    assert reason_of(lambda: tr.approval_problem(approved(), now=None, design_digest=DIGEST_A, config_digest=DIGEST_B)) == "bad_timestamp"
    assert reason_of(lambda: tr.loads("a string, not bytes")) == "bad_json"
    assert reason_of(lambda: tr.parse_json_strict(None)) == "bad_json"


def test_the_json_size_limit_is_read_when_called_not_when_imported(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tr, "MAX_FILE_BYTES", 10)
    assert reason_of(lambda: tr.parse_json_strict(b" " * 11)) == "too_large"
    assert reason_of(lambda: tr.loads(b" " * 11)) == "too_large"
    assert tr.parse_json_strict(b'{"a":1}') == {"a": 1}
    assert reason_of(lambda: tr.parse_json_strict(b" " * 11, max_bytes=100)) == "bad_json"  # explicit limit wins


def test_an_expired_or_unknowable_approval_always_fails_closed() -> None:
    record = approved()  # approved at later(4), ttl 3600
    ok = dict(design_digest=DIGEST_A, config_digest=DIGEST_B)
    for moment in (later(4 + 3600), later(4 + 10**7), later(0), datetime(2026, 12, 11, 1, 2, 3)):
        assert tr.approval_problem(record, now=moment, **ok) is AttentionReason.APPROVAL_STALE
    for bad in ({"design_digest": "garbage"}, {"config_digest": ""}, {"design_digest": None}):
        assert tr.approval_problem(record, now=later(5), **{**ok, **bad}) is AttentionReason.DIGEST_MISMATCH


def raw_event(kind: str, frm: str | None, to: str | None, seconds: int, data: dict | None = None) -> dict:
    """An event as a forger would write it; rechain() fills in seq and the hashes."""
    return {"seq": 0, "at": tr.to_ts(later(seconds)), "type": kind, "from": frm, "to": to, "reason": None,
            "actor": "local", "data": data or {}, "prev_hash": "", "hash": ""}


def reentered() -> tr.TaskRecord:
    """Approved at second 4, then needs_attention and back to awaiting_user: it still holds the OLD approval."""
    return step(step(approved(), "needs_attention", 5, reason="approval_stale"), "awaiting_user", 6)


def refresh_approval_digest(data: dict) -> None:
    digest = tr.approval_digest(tr.approval_from_dict(data["approval"]))
    for event in data["events"]:
        if event["type"] == "approval_recorded":
            event["data"]["approval_digest"] = digest


def test_transition_cannot_enter_approved_by_itself() -> None:
    record = awaiting_user()
    for target in ("approved", TaskStatus.APPROVED):
        assert reason_of(lambda target=target: step(record, target, 4)) == "bad_transition"
    assert len(record.events) == 4 and record.approval is None  # nothing was recorded


def test_an_old_approval_cannot_bring_a_task_back_to_approved() -> None:
    record = reentered()
    assert record.status is TaskStatus.AWAITING_USER and record.approval is not None
    assert reason_of(lambda: step(record, "approved", 7)) == "bad_transition"
    # approve() wants a NEW approval: the stored one (stale approved_at) and an identical copy are both refused
    assert reason_of(lambda: tr.approve(record, record.approval, now=later(7))) == "bad_approval"
    assert reason_of(lambda: tr.approve(record, make_approval(now_seconds=4), now=later(4))) == "bad_approval"
    fresh = tr.approve(record, make_approval(now_seconds=7), now=later(7))
    assert fresh.status is TaskStatus.APPROVED and fresh.approval.approved_at == tr.to_ts(later(7))
    assert len(fresh.events) == len(record.events) + 2
    tr.verify_record(fresh)


def test_a_document_that_reuses_an_old_approval_is_refused_on_load() -> None:
    def forge(data):
        data["events"].append(raw_event("status_changed", "awaiting_user", "approved", 7))
        data["status"] = "approved"
        data["status_changed_at"] = tr.to_ts(later(7))
        rechain(data)

    assert reason_of(lambda: reload(reentered(), forge)) == "inconsistent"


def test_an_approval_event_must_be_followed_by_the_approving_transition() -> None:
    approval = make_approval(now_seconds=4)

    def forge(data, follow_up: bool):
        data["events"].append(
            raw_event("approval_recorded", None, None, 4, {"approval_digest": tr.approval_digest(approval)})
        )
        data["approval"] = tr.approval_to_dict(approval)
        if follow_up:
            data["events"].append(raw_event("note", None, None, 5, {"text": "something else"}))
        rechain(data)

    for follow_up in (False, True):
        assert reason_of(lambda follow_up=follow_up: reload(awaiting_user(), lambda d: forge(d, follow_up))) == "inconsistent"


def test_the_approval_limits_must_equal_the_task_limits() -> None:
    def forge(data):
        data["approval"]["limits"]["max_calls_total"] = 99
        refresh_approval_digest(data)
        rechain(data)

    with pytest.raises(tr.TaskRecordError) as info:
        reload(approved(), forge)
    assert info.value.reason == "inconsistent" and "limits" in str(info.value)
    tr.verify_record(approved())  # equal limits are fine


def test_approved_at_must_equal_the_time_of_the_approval_event() -> None:
    def forge(data):
        data["approval"]["approved_at"] = tr.to_ts(later(3))  # the approval event is at second 4
        refresh_approval_digest(data)
        rechain(data)

    with pytest.raises(tr.TaskRecordError) as info:
        reload(approved(), forge)
    assert info.value.reason == "inconsistent" and "approved_at" in str(info.value)
    assert approved().approval.approved_at == approved().events[-2].at


def test_new_events_cannot_go_back_in_time_but_may_share_a_second() -> None:
    record = approved()  # the last event is at second 4
    assert len(record.events) == 6
    for call in (
        lambda: tr.add_note(record, "x", now=later(3), actor="local"),
        lambda: step(record, "needs_attention", 3, reason="approval_stale"),
        lambda: tr.record_usage(record, kind="design", cost_usd=1, now=later(3), actor="claude"),
        lambda: tr.approve(awaiting_user(), make_approval(now_seconds=2), now=later(2)),  # last event: second 3
    ):
        assert reason_of(call) == "clock_backwards"
    assert len(record.events) == 6  # the refused changes left the record alone
    same = tr.add_note(record, "same second", now=later(4), actor="local")
    same = tr.add_note(same, "same second, with microseconds", now=later(4).replace(microsecond=500000), actor="local")
    tr.verify_record(same)
    assert [e.at for e in same.events][-3:] == [tr.to_ts(later(4))] * 3


def test_loading_refuses_events_that_go_back_in_time_and_accepts_equal_times() -> None:
    def backwards(data):
        data["events"][2]["at"] = tr.to_ts(T0)  # event 2 is at second 1, event 3 would be at second 0
        rechain(data)

    assert reason_of(lambda: reload(awaiting_user(), backwards)) == "clock_backwards"

    def all_equal(data):
        for event in data["events"]:
            event["at"] = data["created_at"]
        data["status_changed_at"] = data["created_at"]
        rechain(data)

    loaded = reload(awaiting_user(), all_equal)
    assert {event.at for event in loaded.events} == {loaded.created_at}


def test_an_approval_without_a_ttl_is_refused_with_a_dedicated_reason() -> None:
    assert reason_of(lambda: make_approval(ttl_seconds=None)) == "ttl_required"
    assert reason_of(lambda: tr.approve(awaiting_user(), make_approval(ttl_seconds=None), now=later(4))) == "ttl_required"
    assert awaiting_user().approval is None  # nothing was recorded


def test_the_approval_digest_changes_with_every_field() -> None:
    base = tr.approval_digest(make_approval())
    assert tr.approval_digest(make_approval()) == base
    for over in ({"design_digest": DIGEST_B}, {"config_digest": DIGEST_A}, {"allow": ["src/**", "x"]},
                 {"protected": []}, {"ttl_seconds": 60}, {"approved_by": "someone"}, {"now_seconds": 9},
                 {"limits": make_limits(max_calls_total=6)}):
        assert tr.approval_digest(make_approval(**over)) != base, over


def test_approval_problem_reports_mismatch_staleness_and_expiry() -> None:
    record = approved()  # approved at later(4), ttl 3600
    ok = dict(design_digest=DIGEST_A, config_digest=DIGEST_B)
    assert tr.approval_problem(record, now=later(5), **ok) is None
    assert tr.approval_problem(record, now=later(4 + 3599), **ok) is None
    assert tr.approval_problem(record, now=later(4 + 3600), **ok) is AttentionReason.APPROVAL_STALE
    assert tr.approval_problem(record, now=later(5), design_digest=DIGEST_B, config_digest=DIGEST_B) is AttentionReason.DIGEST_MISMATCH
    assert tr.approval_problem(record, now=later(5), design_digest=DIGEST_A, config_digest=DIGEST_A) is AttentionReason.DIGEST_MISMATCH
    assert tr.approval_problem(record, now=later(4 + 3600), design_digest=DIGEST_B, config_digest=DIGEST_B) is AttentionReason.DIGEST_MISMATCH
    assert tr.approval_problem(new(), now=later(5), **ok) is AttentionReason.APPROVAL_STALE
    assert tr.approval_problem(record, now=datetime(2026, 12, 11, 2), **ok) is AttentionReason.APPROVAL_STALE  # naive clock
    assert tr.approval_problem(record, now=later(1), **ok) is AttentionReason.APPROVAL_STALE  # clock before approval


def test_a_stale_approval_leads_to_needs_attention_through_the_state_machine() -> None:
    record = approved()
    why = tr.approval_problem(record, now=later(10), design_digest=DIGEST_B, config_digest=DIGEST_B)
    stopped = step(record, "needs_attention", 10, reason=why)
    assert stopped.attention_reason is AttentionReason.DIGEST_MISMATCH
    tr.verify_record(stopped)


# --- design v1.1: attention origin, approval epoch, execution eligibility (T1-T15) -----------------------
# Reason codes pinned here: an illegal transition (including a wrong needs_attention return, at
# creation AND on load) is "bad_transition"; an epoch/approval mismatch found on load is "inconsistent".

E = tr.ApprovalEpoch
D = tr.ExecutionDenial


def implementing() -> tr.TaskRecord:
    return step(approved(), "implementing", 5)


def manual_test() -> tr.TaskRecord:
    return step(implementing(), "manual_test_required", 6)


def ready_for_pr() -> tr.TaskRecord:
    return step(manual_test(), "ready_for_pr", 7)


def pr_open() -> tr.TaskRecord:
    return step(ready_for_pr(), "pr_open", 8)


def final_review() -> tr.TaskRecord:
    return step(pr_open(), "final_review", 9)


def attention(record: tr.TaskRecord, seconds: int = 20) -> tr.TaskRecord:
    return step(record, "needs_attention", seconds, reason="claude_failed")


def forge_exit(record: tr.TaskRecord, to: str, seconds: int = 30) -> tr.TaskRecord:
    """Append a needs_attention -> ``to`` event the way a forger would (hashes recomputed) and load it."""

    def forge(data):
        event = raw_event("status_changed", "needs_attention", to, seconds)
        data["events"].append(event)
        data["status"] = to
        data["attention_reason"] = None
        data["status_changed_at"] = event["at"]
        rechain(data)

    return reload(record, forge)


def execute(record: tr.TaskRecord, action: str = "implement", **over):
    args = dict(
        action=action, now=later(5), design_digest=DIGEST_A, config_digest=DIGEST_B,
        allow=["src/**"], protected=[".github/**"],
    )
    args.update(over)
    return tr.execution_approval_problem(record, **args)


def test_t1_a_wrong_return_from_needs_attention_is_refused_when_it_is_made() -> None:
    stuck = attention(implementing())
    for target in ("manual_test_required", "ready_for_pr", "approved", "implementing", "expired", "done"):
        assert reason_of(lambda target=target: step(stuck, target, 21)) == "bad_transition", target
    assert stuck.status is TaskStatus.NEEDS_ATTENTION and len(stuck.events) == 8  # nothing was appended


@pytest.mark.parametrize("to", ["manual_test_required", "ready_for_pr", "expired"])
def test_t2_a_forged_wrong_return_with_a_recomputed_chain_is_refused_on_load(to: str) -> None:
    assert reason_of(lambda: forge_exit(attention(implementing()), to)) == "bad_transition"


def test_t3_the_manual_test_cannot_be_skipped() -> None:
    record = approved()
    assert reason_of(lambda: step(record, "manual_test_required", 5)) == "bad_transition"
    assert reason_of(lambda: step(record, "ready_for_pr", 5)) == "bad_transition"
    assert reason_of(lambda: step(record, "awaiting_user", 5)) == "bad_transition"  # only via needs_attention

    def forge(data):
        event = raw_event("status_changed", "approved", "manual_test_required", 5)
        data["events"].append(event)
        data["status"], data["status_changed_at"] = "manual_test_required", event["at"]
        rechain(data)

    assert reason_of(lambda: reload(record, forge)) == "bad_transition"


def test_t4_an_interrupted_implementation_may_only_go_back_to_the_user_or_be_cancelled() -> None:
    stuck = attention(implementing())
    assert tr.attention_origin(stuck) is TaskStatus.IMPLEMENTING
    for target in ("awaiting_user", "cancelled"):
        tr.verify_record(step(stuck, target, 21))
    for target in ("manual_test_required", "ready_for_pr", "pr_open", "final_review", "design_pending"):
        assert reason_of(lambda target=target: step(stuck, target, 21)) == "bad_transition", target


@pytest.mark.parametrize("build", [pr_open, final_review])
def test_t5_and_t10_pr_open_and_final_review_return_only_to_the_user_or_cancel(build) -> None:
    stuck = attention(build())
    for target in ("awaiting_user", "cancelled"):
        tr.verify_record(step(stuck, target, 21))
    for target in ("ready_for_pr", "expired", "approved", "done"):
        assert reason_of(lambda target=target: step(stuck, target, 21)) == "bad_transition", target
    assert reason_of(lambda: forge_exit(stuck, "ready_for_pr")) == "bad_transition"
    unclear = step(build(), "needs_attention", 20, reason="pr_unclear")  # the reason the design names for T5
    assert reason_of(lambda: step(unclear, "ready_for_pr", 21)) == "bad_transition"
    tr.verify_record(step(unclear, "cancelled", 21))


@pytest.mark.parametrize("build, state", [(manual_test, "manual_test_required"), (ready_for_pr, "ready_for_pr")])
def test_t6_a_same_state_return_keeps_the_approval_epoch(build, state: str) -> None:
    record = build()
    assert tr.approval_epoch(record) is E.OPEN
    stuck = attention(record)
    assert tr.attention_origin(stuck) is TaskStatus(state) and tr.approval_epoch(stuck) is E.PAUSED
    back = step(stuck, state, 21)
    tr.verify_record(back)
    assert tr.approval_epoch(back) is E.OPEN and back.approval == record.approval  # the same approval


def test_t6_the_return_continues_along_the_normal_path() -> None:
    back = step(attention(manual_test()), "manual_test_required", 21)
    assert tr.approval_epoch(step(back, "ready_for_pr", 22)) is E.OPEN


def test_t7_a_forged_record_that_reuses_an_approval_digest_is_refused() -> None:
    old = reentered().approval

    def forge(data):
        digest = tr.approval_digest(old)
        data["events"].append(raw_event("approval_recorded", None, None, 7, {"approval_digest": digest}))
        data["events"].append(raw_event("status_changed", "awaiting_user", "approved", 7))
        data["status"], data["status_changed_at"] = "approved", tr.to_ts(later(7))
        rechain(data)

    assert reason_of(lambda: reload(reentered(), forge)) == "inconsistent"


def test_t8_only_implement_can_be_eligible_and_only_from_approved() -> None:
    states = {
        "requested": new(), "awaiting_user": awaiting_user(), "approved": approved(),
        "implementing": implementing(), "manual_test_required": manual_test(),
        "ready_for_pr": ready_for_pr(), "pr_open": pr_open(), "final_review": final_review(),
        "needs_attention": attention(approved()), "cancelled": step(attention(approved()), "cancelled", 21),
    }
    for name, record in states.items():
        expected = None if name == "approved" else D.STATE_NOT_EXECUTABLE
        assert execute(record) is expected, name
        for action in ("run_tests", "commit", "push", "open_pr"):
            assert execute(record, action) is D.SEPARATE_APPROVAL_REQUIRED, (name, action)
    for bad in ("deploy", "", "IMPLEMENT", None, 5, ["implement"]):
        assert reason_of(lambda bad=bad: execute(approved(), bad)) == "bad_action", bad  # type: ignore[arg-type]


def test_t9_approval_problem_keeps_its_integrity_only_meaning_after_a_re_entry() -> None:
    record = reentered()  # back in awaiting_user, still holding the old, valid approval
    ok = dict(design_digest=DIGEST_A, config_digest=DIGEST_B)
    assert tr.approval_problem(record, now=later(8), **ok) is None  # integrity and age only
    assert execute(record, now=later(8)) is D.STATE_NOT_EXECUTABLE  # execution is judged elsewhere


def test_t11_after_the_user_return_the_old_epoch_is_closed_and_a_new_approval_opens_a_new_one() -> None:
    record = reentered()
    assert tr.approval_epoch(record) is E.CLOSED
    assert reason_of(lambda: tr.approve(record, make_approval(now_seconds=4), now=later(4))) == "bad_approval"
    fresh = tr.approve(record, make_approval(now_seconds=7, design_digest=DIGEST_B), now=later(7))
    assert tr.approval_epoch(fresh) is E.OPEN
    tr.verify_record(fresh)


def test_t12_leaving_needs_attention_needs_a_known_origin() -> None:
    stuck = attention(implementing())
    no_entry = dataclasses.replace(stuck, events=stuck.events[:-1])  # status says needs_attention, no entering event
    assert tr.attention_origin(no_entry) is None
    assert reason_of(lambda: step(no_entry, "cancelled", 21)) == "bad_transition"
    assert tr.attention_origin(implementing()) is None  # not in needs_attention
    assert tr._attention_origin((), TaskStatus.NEEDS_ATTENTION) is None


def test_t12_the_origin_is_the_last_entry_not_an_earlier_segment() -> None:
    first = step(attention(manual_test()), "manual_test_required", 21)
    second = step(first, "needs_attention", 22, reason="claude_failed")
    assert tr.attention_origin(second) is TaskStatus.MANUAL_TEST_REQUIRED
    third = step(second, "awaiting_user", 23)
    stuck = step(third, "needs_attention", 24, reason="claude_failed")
    assert tr.attention_origin(stuck) is TaskStatus.AWAITING_USER  # not manual_test_required


def test_t13_pre_approval_origins_cannot_skip_the_design_step() -> None:
    for origin in (new(), step(new(), "design_pending", 1, "watcher")):
        stuck = step(origin, "needs_attention", 10, reason="claude_failed")
        assert reason_of(lambda stuck=stuck: step(stuck, "awaiting_user", 11)) == "bad_transition"
        assert reason_of(lambda stuck=stuck: forge_exit(stuck, "awaiting_user", 11)) == "bad_transition"
        tr.verify_record(step(stuck, "design_pending", 11))
    from_user = attention(awaiting_user(), 10)
    assert tr.attention_origin(from_user) is TaskStatus.AWAITING_USER
    for target in ("design_pending", "awaiting_user"):
        tr.verify_record(step(from_user, target, 11))


def test_t14_scope_and_config_changes_are_denied_and_order_or_duplicates_are_not_changes() -> None:
    record = approved()
    assert execute(record) is None
    assert execute(record, allow=["src/**", "tests/**"]) is D.SCOPE_CHANGED
    assert execute(record, allow=[]) is D.SCOPE_CHANGED
    assert execute(record, protected=[]) is D.SCOPE_CHANGED
    assert execute(record, protected=[".github/**", "config/**"]) is D.SCOPE_CHANGED
    assert execute(record, config_digest=DIGEST_A) is D.DIGEST_MISMATCH
    assert execute(record, design_digest=DIGEST_B) is D.DIGEST_MISMATCH
    assert execute(record, allow=["src/**", "src/**"], protected=[".github/**", ".github/**"]) is None
    assert execute(record, allow=("src/**",), protected={".github/**"}) is None
    # unreadable or unusable current scope is a denial, never a pass
    for bad in (None, "src/**", [1], 7):
        assert execute(record, allow=bad) is D.SCOPE_CHANGED, bad  # type: ignore[arg-type]
        assert execute(record, protected=bad) is D.SCOPE_CHANGED, bad  # type: ignore[arg-type]
    assert execute(record, config_digest=None) is D.DIGEST_MISMATCH  # type: ignore[arg-type]


def test_t14_the_checks_run_in_the_fixed_order() -> None:
    record = approved()
    everything_wrong = dict(design_digest=DIGEST_A, config_digest=DIGEST_A, allow=[], protected=[])
    assert execute(record, **everything_wrong) is D.DIGEST_MISMATCH  # digests before scope
    assert execute(record, now=later(4 + 3600), **everything_wrong) is D.APPROVAL_STALE  # age before digests
    no_approval = dataclasses.replace(record, approval=None)
    assert execute(no_approval) is D.RECORD_UNVERIFIED  # approval field no longer matches the verified event history
    closed = dataclasses.replace(record, events=reentered().events)  # status approved, events say closed
    assert execute(closed, now=later(4 + 3600), **everything_wrong) is D.RECORD_UNVERIFIED  # integrity before epoch
    assert execute(implementing(), now=later(4 + 3600), **everything_wrong) is D.STATE_NOT_EXECUTABLE  # state first
    assert execute(approved(), "push", now=later(4 + 3600), **everything_wrong) is D.SEPARATE_APPROVAL_REQUIRED


def test_t15_the_epoch_follows_the_replay_rules() -> None:
    assert tr.approval_epoch(new()) is E.NONE
    assert tr.approval_epoch(attention(new(), 10)) is E.NONE  # pre-approval attention is never "paused"
    assert tr.approval_epoch(attention(awaiting_user(), 10)) is E.NONE
    assert tr.approval_epoch(approved()) is E.OPEN
    assert tr.approval_epoch(implementing()) is E.OPEN
    stuck = attention(implementing())
    assert tr.approval_epoch(stuck) is E.PAUSED
    assert tr.approval_epoch(step(stuck, "awaiting_user", 21)) is E.CLOSED
    assert tr.approval_epoch(step(stuck, "cancelled", 21)) is E.CLOSED
    assert tr.approval_epoch(step(attention(approved()), "expired", 21)) is E.CLOSED
    assert tr.approval_epoch(final_review()) is E.OPEN
    assert tr.approval_epoch(step(final_review(), "done", 10)) is E.CLOSED
    closed_again = attention(reentered(), 10)
    assert tr.approval_epoch(closed_again) is E.CLOSED  # closed stays closed
    assert tr.approval_epoch(step(closed_again, "awaiting_user", 11)) is E.CLOSED
    # only a same-state return of manual_test_required / ready_for_pr resumes
    for build, state in ((manual_test, "manual_test_required"), (ready_for_pr, "ready_for_pr")):
        assert tr.approval_epoch(step(attention(build()), state, 21)) is E.OPEN


def test_t15_an_approved_task_returns_to_the_user_only_through_needs_attention_and_closes() -> None:
    stuck = attention(approved())
    assert tr.attention_origin(stuck) is TaskStatus.APPROVED
    assert reason_of(lambda: step(stuck, "approved", 21)) == "bad_transition"
    assert reason_of(lambda: step(stuck, "implementing", 21)) == "bad_transition"
    back = step(stuck, "awaiting_user", 21)
    assert execute(back) is D.STATE_NOT_EXECUTABLE and tr.approval_epoch(back) is E.CLOSED


# --- v1.1 completion: the three review-stage origins, full origin matrix, I4, unverified records ---------------


def design_submitted() -> tr.TaskRecord:
    return step(step(new(), "design_pending", 1, "watcher"), "design_submitted", 2, "claude")


def review_pending() -> tr.TaskRecord:
    return step(design_submitted(), "review_pending", 3)


def revision_submitted() -> tr.TaskRecord:
    return step(review_pending(), "revision_submitted", 4, "claude")


_NO_DESIGN = {"design_pending", "cancelled", "superseded", "expired"}
# An independent copy of the design v1.1 table (not imported from tasks.py): origin -> allowed exits.
ORIGIN_BUILDERS = {
    "requested": (new, _NO_DESIGN),
    "design_pending": (lambda: step(new(), "design_pending", 1, "watcher"), _NO_DESIGN),
    "design_submitted": (design_submitted, _NO_DESIGN | {"awaiting_user"}),
    "review_pending": (review_pending, _NO_DESIGN | {"awaiting_user"}),
    "revision_submitted": (revision_submitted, _NO_DESIGN | {"awaiting_user"}),
    "awaiting_user": (awaiting_user, _NO_DESIGN | {"awaiting_user"}),
    "approved": (approved, {"awaiting_user", "cancelled", "expired"}),
    "implementing": (implementing, {"awaiting_user", "cancelled"}),
    "manual_test_required": (manual_test, {"manual_test_required", "awaiting_user", "cancelled", "expired"}),
    "ready_for_pr": (ready_for_pr, {"ready_for_pr", "awaiting_user", "cancelled", "expired"}),
    "pr_open": (pr_open, {"awaiting_user", "cancelled"}),
    "final_review": (final_review, {"awaiting_user", "cancelled"}),
}
_EVERY_STATUS = [status.value for status in TaskStatus]
_MATRIX = [(origin, dst) for origin in ORIGIN_BUILDERS for dst in _EVERY_STATUS]


@pytest.mark.parametrize("origin", ["design_submitted", "review_pending", "revision_submitted"])
def test_review_stage_origins_may_return_to_the_user_and_the_origin_is_recorded(origin: str) -> None:
    build, _ = ORIGIN_BUILDERS[origin]
    stuck = attention(build(), 20)
    assert tr.attention_origin(stuck) is TaskStatus(origin) and tr.approval_epoch(stuck) is E.NONE
    for target in ("awaiting_user", "design_pending", "cancelled", "superseded", "expired"):
        back = step(stuck, target, 21)
        tr.verify_record(back)
        assert tr.loads(tr.dumps(back)) == back  # the event replay on load accepts it too
    for target in ("approved", "design_submitted", "review_pending", "revision_submitted", "implementing"):
        assert reason_of(lambda target=target: step(stuck, target, 21)) == "bad_transition", target
    # returning to the user from a review stage opens no epoch and approves nothing
    assert step(stuck, "awaiting_user", 21).approval is None


@pytest.mark.parametrize(("origin", "dst"), _MATRIX)
def test_every_origin_and_destination_follows_the_table_when_made_and_when_loaded(origin: str, dst: str) -> None:
    build, exits = ORIGIN_BUILDERS[origin]
    stuck = attention(build(), 20)
    assert tr.attention_origin(stuck) is TaskStatus(origin)
    extra = {"reason": "claude_failed"} if dst == "needs_attention" else {}
    if dst in exits:
        tr.verify_record(step(stuck, dst, 21, **extra))
        return
    assert reason_of(lambda: step(stuck, dst, 21, **extra)) == "bad_transition"
    if dst != "needs_attention":  # forge_exit appends a plain status change without a reason
        assert reason_of(lambda: forge_exit(stuck, dst, 21)) == "bad_transition"


def test_i4_an_active_state_without_an_open_epoch_is_refused_on_reload(monkeypatch: pytest.MonkeyPatch) -> None:
    # No legal event sequence ends in an active state with a non-open epoch (I1/I2 stop it first), so
    # I4 is the backstop for a bug in the epoch rule itself. Simulate that bug on otherwise valid raw events.
    document = tr.dumps(implementing())
    assert tr.loads(document).status is TaskStatus.IMPLEMENTING
    real = tr._epoch_after

    def broken(epoch, src, dst, origin):
        return E.CLOSED if dst is TaskStatus.APPROVED else real(epoch, src, dst, origin)

    monkeypatch.setattr(tr, "_epoch_after", broken)
    assert reason_of(lambda: tr.loads(document)) == "inconsistent"


@pytest.mark.parametrize("final", ["approved", "implementing", "manual_test_required", "ready_for_pr", "pr_open", "final_review"])
def test_i4_a_forged_active_status_on_a_pre_approval_history_is_refused(final: str) -> None:
    def forge(data):
        event = raw_event("status_changed", "awaiting_user", final, 30)
        data["events"].append(event)
        data["status"], data["status_changed_at"] = final, event["at"]
        rechain(data)

    # approved is a legal step from awaiting_user, so it fails on I1 (no approval event of its own)
    expected = "inconsistent" if final == "approved" else "bad_transition"
    assert reason_of(lambda: reload(awaiting_user(), forge)) == expected
    assert reason_of(lambda: reload(reentered(), forge)) == expected


def unverified(record: tr.TaskRecord, mutate) -> tr.TaskRecord:
    """A structurally valid record whose chain was recomputed but whose history was never replayed."""
    data = as_dict(record)
    mutate(data)
    rechain(data)
    return tr.record_from_dict(data)


def forged_approved(data: dict) -> None:
    event = raw_event("status_changed", "awaiting_user", "approved", 7)  # no approval event of its own
    data["events"].append(event)
    data["status"], data["status_changed_at"] = "approved", event["at"]


def wrong_from(data: dict) -> None:
    changed = [e for e in data["events"] if e["to"] == "approved"]
    assert changed
    for event in changed:
        event["from"] = "requested"


def illegal_return(data: dict) -> None:
    event = raw_event("status_changed", "needs_attention", "ready_for_pr", 30)
    data["events"].append(event)
    data["status"], data["status_changed_at"], data["attention_reason"] = "ready_for_pr", event["at"], None


@pytest.mark.parametrize(
    ("base", "mutate", "verify_reason"),
    [
        (reentered, forged_approved, "inconsistent"),
        (approved, wrong_from, None),
        (lambda: attention(pr_open()), illegal_return, "bad_transition"),
    ],
)
def test_an_unverified_record_never_yields_an_open_epoch_or_an_eligible_action(base, mutate, verify_reason) -> None:
    forged = unverified(base(), mutate)
    if verify_reason is not None:
        assert reason_of(lambda: tr.verify_record(forged)) == verify_reason
    assert tr.approval_epoch(forged) is E.CLOSED
    assert execute(forged) is not None  # never eligible, whatever the reason
    if forged.status is TaskStatus.APPROVED:
        assert execute(forged) is D.RECORD_UNVERIFIED  # integrity is checked before the derived epoch




def test_execution_rejects_a_snapshot_only_forgery_even_when_current_scope_matches() -> None:
    record = approved()
    assert execute(record) is None
    assert record.approval is not None
    forged_approval = dataclasses.replace(
        record.approval, allow=("tests/**",), protected=("config/**",)
    )
    forged = dataclasses.replace(record, approval=forged_approval)

    # The stored approval event still commits to the original snapshot. Matching the forged
    # snapshot against today's config must not turn the modified document into an eligible task.
    assert reason_of(lambda: tr.verify_record(forged)) == "inconsistent"
    assert execute(forged, allow=["tests/**"], protected=["config/**"]) is D.RECORD_UNVERIFIED


def test_execution_preserves_action_priority_before_record_integrity() -> None:
    record = approved()
    assert record.approval is not None
    forged = dataclasses.replace(
        record, approval=dataclasses.replace(record.approval, allow=("tests/**",))
    )
    assert execute(forged, action="run_tests", allow=["tests/**"]) is D.SEPARATE_APPROVAL_REQUIRED
    assert execute(forged, allow=["tests/**"]) is D.RECORD_UNVERIFIED
    assert reason_of(lambda: execute(forged, action="unknown")) == "bad_action"


def test_execution_does_not_hide_unexpected_non_record_exceptions(monkeypatch: pytest.MonkeyPatch) -> None:
    def unexpected(_record: tr.TaskRecord) -> None:
        raise ValueError("unexpected validator defect")

    monkeypatch.setattr(tr, "verify_record", unexpected)
    with pytest.raises(ValueError, match="unexpected validator defect"):
        execute(approved())


def test_an_unreadable_status_inside_the_events_is_never_open() -> None:
    # record_from_dict refuses an unknown status, so only a hand-built record can carry one
    record = approved()
    events = tuple(dataclasses.replace(e, to_status="bogus") if e.to_status == "approved" else e for e in record.events)
    assert events != record.events
    forged = dataclasses.replace(record, events=events)
    assert tr.approval_epoch(forged) is E.CLOSED and execute(forged) is D.RECORD_UNVERIFIED


def test_an_event_history_that_ends_elsewhere_than_the_stored_status_is_never_open() -> None:
    truncated = dataclasses.replace(approved(), events=approved().events[:1])
    assert tr.approval_epoch(truncated) is E.CLOSED and execute(truncated) is D.RECORD_UNVERIFIED
    other = dataclasses.replace(approved(), status=TaskStatus.IMPLEMENTING)
    assert tr.approval_epoch(other) is E.CLOSED  # events say approved, the document says implementing


def test_a_verified_record_keeps_the_same_epoch_as_before() -> None:
    for build, expected in ((approved, E.OPEN), (implementing, E.OPEN), (reentered, E.CLOSED), (new, E.NONE)):
        record = tr.loads(tr.dumps(build()))
        assert tr.approval_epoch(record) is expected


def test_protected_scope_changes_are_denied_and_normalization_is_not_a_change() -> None:
    record = tr.approve(
        awaiting_user(), make_approval(allow=["tests/**", "src/**"], protected=["config/**", ".github/**"]), now=later(4)
    )
    ok = dict(allow=["src/**", "tests/**"], protected=[".github/**", "config/**"])
    assert execute(record, **ok) is None
    # order, duplicates and the container type are not changes
    assert execute(record, allow=("tests/**", "src/**", "src/**"), protected={"config/**", ".github/**"}) is None
    assert execute(record, allow=frozenset({"src/**", "tests/**"}), protected=[".github/**", "config/**", ".github/**"]) is None
    # every real difference in the protected scope is a change
    for protected in (
        [], [".github/**"], ["config/**"], [".github/**", "config/**", "secrets/**"],
        [".github/**", "config/*"], [".GitHub/**", "config/**"], [".github/**", "config/** "],
    ):
        assert execute(record, allow=ok["allow"], protected=protected) is D.SCOPE_CHANGED, protected
    # allow and protected are separate: swapping them is a change
    assert execute(record, allow=ok["protected"], protected=ok["allow"]) is D.SCOPE_CHANGED
    # unusable current values are denials, and an unusable one is never rescued by a good other side
    for bad in (None, "config/**", [1], [None], 7, (x for x in [".github/**"])):
        assert execute(record, allow=ok["allow"], protected=bad) is D.SCOPE_CHANGED, bad  # type: ignore[arg-type]
