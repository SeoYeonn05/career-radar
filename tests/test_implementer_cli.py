from datetime import UTC, datetime, timedelta
from pathlib import Path
import json

from career_radar.bridge import implementer_cli
from career_radar.bridge.execution_budget import LimitsV2
from career_radar.bridge.implementer_cli import CliError, load_plan, main

D = "a" * 64


def document():
    data = {
        "task_id": "15-1",
        "title": "Implement task-scoped runner",
        "scope": {
            "task_id": "15-1",
            "task_record_id": 123,
            "repository": "SeoYeonn05/career-radar",
            "workspace": "/tmp/work",
            "branch": "cr/task-15-1",
            "base_branch": "main",
            "base_sha": "b" * 40,
            "design_digest": D,
            "config_digest": "b" * 64,
            "allow": ["src/**", "tests/**"],
            "protected": [".env"],
            "test_commands": [["python", "-m", "pytest", "-q"]],
            "container_image_digest": "sha256:" + D,
            "network_policy": "none",
            "claude_network_policy": "host_unrestricted",
            "mount_policy": ["workspace:ro"],
            "allowed_env_names": ["HOME", "PATH"],
            "allowed_actions": ["implement", "run_tests", "commit", "push", "open_pr"],
            "limits_digest": "c" * 64,
            "policy_digest": "d" * 64,
        },
        "limits": {
            "max_calls_total": 9,
            "max_calls_per_kind": {
                "design": 3, "design_revision": 2, "implement": 1,
                "implementation_review": 2, "implementation_revision": 2, "repair": 3,
            },
        },
        "expires_at": (datetime.now().astimezone() + timedelta(days=1)).isoformat(),
        "risk_notice": "host Claude is not OS isolated",
    }
    data["scope"]["limits_digest"] = LimitsV2(**data["limits"]).digest()
    return data


def test_load_plan_and_summary_exclude_env_values(tmp_path):
    path = tmp_path / "plan.json"
    path.write_text(json.dumps(document()), encoding="utf-8")
    plan = load_plan(path)
    summary = implementer_cli._plan_summary(plan)
    assert summary["scope_digest"] == plan.scope.digest()
    assert summary["limits"]["max_elapsed_seconds"] == 2700
    assert "secret" not in json.dumps(summary).casefold()


def test_load_plan_rejects_changed_limits_without_a_matching_digest(tmp_path):
    data = document()
    data["limits"]["max_calls_total"] -= 1
    path = tmp_path / "tampered-plan.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    try:
        load_plan(path)
    except CliError as exc:
        assert "limits_digest" in str(exc)
    else:
        raise AssertionError("changed LimitsV2 values accepted under an old limits_digest")


def test_plan_rejects_unknown_and_secret_like_fields(tmp_path):
    data = document()
    data["token"] = "x"
    path = tmp_path / "bad.json"
    path.write_text(json.dumps(data))
    try:
        load_plan(path)
    except CliError:
        pass
    else:
        raise AssertionError("unknown top-level key accepted")
    data = document()
    data["scope"]["api_key"] = "x"
    path.write_text(json.dumps(data))
    try:
        load_plan(path)
    except CliError:
        pass
    else:
        raise AssertionError("unknown scope key accepted")


def test_inspect_plan_is_read_only_and_execute_stays_disabled(tmp_path, capsys):
    path = tmp_path / "plan.json"
    path.write_text(json.dumps(document()), encoding="utf-8")
    assert main(["inspect-plan", str(path)]) == 0
    assert json.loads(capsys.readouterr().out)["execution_enabled"] is False
    assert main(["execute", str(path)]) == 2
    assert "disabled" in capsys.readouterr().err


def test_tty_approval_records_non_executable_intent_with_task_record_binding(tmp_path, monkeypatch):
    from io import StringIO
    from types import SimpleNamespace
    from career_radar.bridge.approval_intent_store import ApprovalIntentStore
    from career_radar.bridge.task_store_adapter import TaskExecutionBinding

    class TTY(StringIO):
        def isatty(self):
            return True

    monkeypatch.setattr(implementer_cli.sys, "stdin", TTY("APPROVE 15-1\n"))
    monkeypatch.setattr(implementer_cli.sys, "stdout", TTY())
    workspace_checks = []
    def verify_workspace_twice(spec):
        workspace_checks.append(spec)
        return SimpleNamespace(clean=True, root=Path("/tmp/work"),
            repository="SeoYeonn05/career-radar", branch="cr/task-15-1", head_sha="b" * 40)
    monkeypatch.setattr(implementer_cli, "verify_workspace", verify_workspace_twice)
    binding = TaskExecutionBinding(repository="SeoYeonn05/career-radar", task_record_id=123, issue=15,
        task_status="approved", approval_epoch="open", approval_digest="sha256:" + "e" * 64,
        scope_digest="f" * 64, execution_key="cr-exec-v2-" + "a" * 64,
        implementation_denial=None, additional_actions=("run_tests",))
    monkeypatch.setattr(implementer_cli, "TaskStore", lambda root: object())
    monkeypatch.setattr(implementer_cli, "inspect_task_execution_binding", lambda store, **kwargs: binding)
    path = tmp_path / "plan.json"
    path.write_text(json.dumps(document()), encoding="utf-8")
    store = tmp_path / "approval-store"
    assert main(["approve-intent", str(path), "--store-dir", str(store),
                 "--task-store", str(tmp_path / "tasks")]) == 0
    record = ApprovalIntentStore(store / "approval-intents").load("15-1")
    assert record.execution_permitted is False
    assert record.signer_status == "pending_spike_3"
    assert record.task_record_id == 123
    assert record.approval_epoch == "open"
    assert record.approval_digest == "sha256:" + "e" * 64
    assert record.execution_key == "cr-exec-v2-" + "a" * 64
    assert len(workspace_checks) == 2
    assert (store / "nonce-ledger.jsonl").exists()


def test_tty_approval_aborts_when_task_record_changes_during_prompt(tmp_path, monkeypatch, capsys):
    from io import StringIO
    from types import SimpleNamespace
    from career_radar.bridge.task_store_adapter import TaskExecutionBinding

    class TTY(StringIO):
        def isatty(self):
            return True

    monkeypatch.setattr(implementer_cli.sys, "stdin", TTY("APPROVE 15-1\n"))
    monkeypatch.setattr(implementer_cli.sys, "stdout", TTY())
    monkeypatch.setattr(implementer_cli, "verify_workspace", lambda spec: SimpleNamespace(
        clean=True, root=Path("/tmp/work"), repository="SeoYeonn05/career-radar",
        branch="cr/task-15-1", head_sha="b" * 40))
    first = TaskExecutionBinding(repository="SeoYeonn05/career-radar", task_record_id=123, issue=15,
        task_status="approved", approval_epoch="open", approval_digest="sha256:" + "e" * 64,
        scope_digest="f" * 64, execution_key="cr-exec-v2-" + "a" * 64,
        implementation_denial=None, additional_actions=("run_tests",))
    second = TaskExecutionBinding(repository="SeoYeonn05/career-radar", task_record_id=123, issue=15,
        task_status="approved", approval_epoch="open", approval_digest="sha256:" + "9" * 64,
        scope_digest="f" * 64, execution_key="cr-exec-v2-" + "8" * 64,
        implementation_denial=None, additional_actions=("run_tests",))
    bindings = iter((first, second))
    monkeypatch.setattr(implementer_cli, "TaskStore", lambda root: object())
    monkeypatch.setattr(implementer_cli, "inspect_task_execution_binding", lambda store, **kwargs: next(bindings))
    path = tmp_path / "plan.json"
    path.write_text(json.dumps(document()), encoding="utf-8")
    store = tmp_path / "approval-store"
    assert main(["approve-intent", str(path), "--store-dir", str(store),
                 "--task-store", str(tmp_path / "tasks")]) == 2
    assert "changed during TTY approval" in capsys.readouterr().err
    assert not (store / "nonce-ledger.jsonl").exists()


def test_dry_run_checks_workspace(tmp_path, monkeypatch, capsys):
    path = tmp_path / "plan.json"
    path.write_text(json.dumps(document()), encoding="utf-8")
    monkeypatch.setattr(implementer_cli, "verify_workspace", lambda spec: type("R", (), {"clean": True})())
    assert main(["dry-run", str(path)]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["dry_run"] and data["workspace_verified"] and not data["execution_enabled"]


def test_reconcile_unknown_requires_tty_and_blocks_next_call(tmp_path, monkeypatch, capsys):
    from datetime import datetime
    from io import StringIO
    from career_radar.bridge.execution_budget import CallKind, LimitsV2
    from career_radar.bridge.execution_store import TaskExecutionStore

    class TTY(StringIO):
        def isatty(self):
            return True

    store = tmp_path / "budget-store"
    policy = LimitsV2(
        max_calls_total=3,
        max_calls_per_kind={kind.value: 3 for kind in CallKind},
    )
    TaskExecutionStore(store).create("15-9", policy, datetime.now().astimezone())
    TaskExecutionStore(store).reserve_call("15-9", "interrupted", CallKind.IMPLEMENT, datetime.now().astimezone())

    monkeypatch.setattr(implementer_cli.sys, "stdin", StringIO("MARK UNKNOWN 15-9 interrupted\\n"))
    monkeypatch.setattr(implementer_cli.sys, "stdout", TTY())
    assert main(["reconcile-unknown", "15-9", "interrupted", "--store", str(store)]) == 2

    monkeypatch.setattr(implementer_cli.sys, "stdin", TTY("MARK UNKNOWN 15-9 interrupted\\n"))
    output = TTY()
    monkeypatch.setattr(implementer_cli.sys, "stdout", output)
    assert main(["reconcile-unknown", "15-9", "interrupted", "--store", str(store)]) == 0
    rendered = output.getvalue()
    result = json.loads(rendered[rendered.index("{"):])
    assert result["call_marked_unknown"] is True
    assert result["future_claude_calls_blocked"] is True



def test_task_inspect_cli_reports_read_only_pr_b_gate(tmp_path, monkeypatch, capsys):
    from career_radar.bridge.task_store_adapter import TaskExecutionBinding

    path = tmp_path / "plan.json"
    path.write_text(json.dumps(document()), encoding="utf-8")
    store = object()
    monkeypatch.setattr(implementer_cli, "TaskStore", lambda root: store)
    monkeypatch.setattr(
        implementer_cli,
        "inspect_task_execution_binding",
        lambda received_store, **kwargs: TaskExecutionBinding(
            repository="SeoYeonn05/career-radar",
            task_record_id=123,
            issue=15,
            task_status="approved",
            approval_epoch="open",
            approval_digest="sha256:" + "a" * 64,
            scope_digest="b" * 64,
            execution_key="cr-exec-v2-" + "c" * 64,
            implementation_denial=None,
            additional_actions=("run_tests", "commit"),
        ),
    )

    result = main([
        "task-inspect",
        str(path),
        "--task-store",
        str(tmp_path / "tasks"),
    ])

    assert result == 0
    output = json.loads(capsys.readouterr().out)
    assert output["task_record"]["approval_epoch"] == "open"
    assert output["execution_permitted"] is False
    assert output["additional_actions_not_authorized_by_pr_b"] == ["run_tests", "commit"]
