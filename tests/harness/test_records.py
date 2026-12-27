import json

import pytest

from harness.context import AgentRef
from harness.records import RecordStore

DECISION = {
    "level": "upper",
    "agent_role": "main",
    "subject": "s",
    "background": "b",
    "rationale": "r",
    "chosen": "c",
    "rejected": [{"option": "o", "reason": "y"}],
    "parent_decision_id": None,
}


def test_req017_decision_record_fields(workdir):
    store = RecordStore(workdir / ".bbtg", "run1", secrets=[])
    record_id = store.append_decision(AgentRef("s2", "main", 1), dict(DECISION))
    row = store.read_all()[-1]
    assert row["id"] == record_id and row["kind"] == "decision" and row["run_id"] == "run1"
    assert row["agent_id"] == "s2" and row["parent_agent_id"] == "main" and "ts" in row
    assert row["subject"] == "s" and row["rejected"][0]["option"] == "o"
    assert row["level"] == "upper" and row["agent_role"] == "main"
    assert (workdir / ".bbtg/decisions/run1.jsonl").exists()


def test_req017_decision_missing_required_field_is_refused(workdir):
    store = RecordStore(workdir / ".bbtg", "run1", secrets=[])
    with pytest.raises(ValueError, match="background"):
        store.append_decision(AgentRef("main", None, 0), {"subject": "only this"})
    assert store.read_all() == []


def test_req019_run_record(workdir):
    store = RecordStore(workdir / ".bbtg", "run1", secrets=[])
    store.write_run(
        {
            "request": "q",
            "trigger": {"kind": "manual"},
            "started_at": "t0",
            "ended_at": "t1",
            "stop_reason": "completed",
            "usage": {"cost_usd": 0.0},
        }
    )
    data = json.loads((workdir / ".bbtg/runs/run1.json").read_text())
    assert {"request", "trigger", "started_at", "ended_at", "stop_reason", "usage"} <= data.keys()
    assert data["run_id"] == "run1"


def test_req021_no_secret_values_in_traces(workdir):
    store = RecordStore(workdir / ".bbtg", "run1", secrets=["s3cr3t-value"])
    store.append_tool_call(
        AgentRef("main", None, 0), "notify", {"body": "token s3cr3t-value"}, {"ok": True}
    )
    store.write_run({"request": "use s3cr3t-value", "stop_reason": "completed"})
    assert "s3cr3t-value" not in (workdir / ".bbtg/decisions/run1.jsonl").read_text()
    assert "s3cr3t-value" not in (workdir / ".bbtg/runs/run1.json").read_text()


def test_req021_secret_with_json_special_characters_is_redacted(workdir):
    secret = 'p"a\\ss\nword-값'
    store = RecordStore(workdir / ".bbtg", "run1", secrets=[secret])
    store.append_tool_call(
        AgentRef("main", None, 0), "notify", {"body": f"token {secret}", secret: "as key"}, {"ok": True}
    )
    store.write_run({"request": f"use {secret}", "nested": [{"deep": secret}]})
    row = store.read_all()[-1]
    assert row["args"]["body"] == "token ***" and "***" in row["args"]
    run = json.loads((workdir / ".bbtg/runs/run1.json").read_text())
    assert run["request"] == "use ***" and run["nested"][0]["deep"] == "***"
    for path in (workdir / ".bbtg").rglob("*.json*"):
        text = path.read_text()
        assert secret not in text and json.dumps(secret)[1:-1] not in text
        assert json.dumps(secret, ensure_ascii=False)[1:-1] not in text


def test_req021_no_secret_values_in_traces_end_to_end(make_ctx, fake_runtime, project_root, monkeypatch):
    from harness.entry import run
    from tests.harness.conftest import SpyNotifier, write_policy

    monkeypatch.setenv("FAKE_TOKEN", "s3cr3t-value")
    write_policy(project_root, secrets={"env_names": ["FAKE_TOKEN"]},
                 actions={"default": "notify_only"})

    def main(tools, message):
        tools.call("notify", {"title": "x", "body": "token s3cr3t-value"})
        tools.call("request_action", {"kind": "delete", "target": "s3cr3t-value", "reason": "r"})
        return "final s3cr3t-value"

    ctx = make_ctx()
    run(ctx, fake_runtime([main], notifier=SpyNotifier()))
    files = [path for path in (ctx.workdir / ".bbtg").rglob("*") if path.is_file()]
    assert len(files) == 2
    for path in files:
        assert "s3cr3t-value" not in path.read_text()
    assert "s3cr3t-value" not in (project_root / "policy/policy.yaml").read_text()


def test_secret_is_masked_before_long_values_are_cut(make_ctx, fake_runtime, project_root, monkeypatch):
    from harness.context import MAIN_AGENT
    from harness.tools.executor import build_executor
    from tests.harness.conftest import write_policy

    write_policy(project_root, secrets={"env_names": ["BBTG_TEST_TOKEN"]})
    monkeypatch.setenv("BBTG_TEST_TOKEN", "s3cr3t-value-0123456789")
    ctx = make_ctx()
    tools = build_executor(ctx, MAIN_AGENT, fake_runtime([]))
    straddling = "a" * 1990 + "s3cr3t-value-0123456789" + "b" * 100   # the cut at 2000 falls inside the secret
    tools.call("write_file", {"path": "x.txt", "content": straddling})
    text = tools.records.decisions_path.read_text()
    assert "s3cr3t-val" not in text


def test_a_broken_line_does_not_stop_the_run(workdir):
    store = RecordStore(workdir / "state", "run1", secrets=[])
    store.append_session(AgentRef("main", None, 0), "main", None)
    with store.decisions_path.open("a") as handle:
        handle.write('{"kind": "tool_call", "tool": "run_co')     # a process died while writing
    store.append_session_end(AgentRef("main", None, 0), None, "completed")
    rows = store.read_all()
    assert [row["kind"] for row in rows] == ["session", "session_end"]


def test_req021_secrets_that_overlap_are_masked_as_one_span(workdir):
    from harness.records import mask
    store = RecordStore(workdir / "state", "run1", secrets=["example-123token", "api.host.example"])
    assert store.redact("failed at api.host.example-123token now") == "failed at *** now"
    assert store.redact({"k": ["x api.host.example y"]}) == {"k": ["x *** y"]}
    assert mask("abcdef", ["bc", "cd", "f"]) == "a***e***"
    assert mask("aXbXc", ["X"]) == "a***b***c" and mask("same", []) == "same" and mask("", ["x"]) == ""
    assert mask("abab", ["ab"]) == "***"   # adjacent spans are one
