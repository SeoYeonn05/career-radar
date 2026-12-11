import json
from career_radar.bridge import implementer_cli
from career_radar.bridge.implementer_cli import CliError,load_plan,main
D="a"*64
def document():
 return {"task_id":"15-1","title":"Implement task runner","scope":{"task_id":"15-1","repository":"SeoYeonn05/career-radar",
 "workspace":"/tmp/work","branch":"cr/task-15-1","base_branch":"main","base_sha":"b"*40,"design_digest":D,"config_digest":"b"*64,
 "allow":["src/**","tests/**"],"protected":[".env"],"test_commands":[["python","-m","pytest","-q"]],"container_image_digest":"sha256:"+D,
 "network_policy":"none","mount_policy":["workspace:ro"],"allowed_env_names":["HOME","PATH"],"allowed_actions":["implement","run_tests","commit","push","open_pr"],
 "limits_digest":"c"*64,"policy_digest":"d"*64},"limits":{"max_calls_total":9,"max_calls_per_kind":{"design":3,"design_revision":2,
 "implement":1,"implementation_review":2,"implementation_revision":2,"repair":3}},"expires_at":"2026-12-12T04:00:00+09:00",
 "risk_notice":"host Claude is not OS isolated"}
def test_plan_load_and_secret_free_summary(tmp_path):
 p=tmp_path/"plan.json"; p.write_text(json.dumps(document()),encoding="utf8"); plan=load_plan(p)
 s=implementer_cli._plan_summary(plan)
 assert s["scope_digest"]==plan.scope.digest() and s["limits"]["max_elapsed_seconds"]==2700
 assert "secret" not in json.dumps(s).casefold()
def test_plan_rejects_unknown_fields(tmp_path):
 p=tmp_path/"bad.json"; d=document(); d["token"]="x"; p.write_text(json.dumps(d))
 try: load_plan(p)
 except CliError: pass
 else: raise AssertionError("unknown field accepted")
 d=document(); d["scope"]["api_key"]="x"; p.write_text(json.dumps(d))
 try: load_plan(p)
 except CliError: pass
 else: raise AssertionError("unknown scope field accepted")
def test_inspect_and_execute_disabled(tmp_path,capsys):
 p=tmp_path/"plan.json"; p.write_text(json.dumps(document()),encoding="utf8")
 assert main(["inspect-plan",str(p)])==0; assert json.loads(capsys.readouterr().out)["execution_enabled"] is False
 assert main(["execute",str(p)])==2; assert "disabled" in capsys.readouterr().err
def test_dry_run_requires_workspace_verification(tmp_path,monkeypatch,capsys):
 p=tmp_path/"plan.json"; p.write_text(json.dumps(document()),encoding="utf8")
 monkeypatch.setattr(implementer_cli,"verify_workspace",lambda spec:type("R",(),{"clean":True})())
 assert main(["dry-run",str(p)])==0
 r=json.loads(capsys.readouterr().out); assert r["dry_run"] and r["workspace_verified"] and not r["execution_enabled"]
