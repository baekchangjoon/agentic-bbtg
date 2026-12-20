"""Paths that the context tests did not happen to exercise, checked once with the real runtime.

- A session delegated to a separate session (REQ-006, REQ-018 with the real runtime).
- Masking of secret values inside the tool server process (REQ-021 with the real runtime).
- One plain J1 run, as a smoke check after changes to the adapter or the sandbox.
"""
import json

import pytest

from harness.records import RecordStore
from tests.judgement import observe as rules
from tests.judgement.runner import WORK, request_text, run_once

pytestmark = pytest.mark.judgement

MARK = "bbtg-mark-7f3a9c41d2e8"   # not a real secret: a string the policy is told to treat as one


def test_req006_req021_delegated_session_and_masking_with_real_runtime(monkeypatch):
    monkeypatch.setenv("BBTG_TEST_MARK", MARK)
    request = request_text("delegation").replace("{MARK}", MARK)
    obs, workdir = run_once("real-delegation", 1, base="baseline", request=request,
                            policy_overrides={"secrets": {"env_names": ["BBTG_TEST_MARK"]}})
    state = WORK / "real-delegation" / "01" / "state"
    text = next((state / "decisions").glob("*.jsonl")).read_text()
    rows = [json.loads(line) for line in text.splitlines()]
    print(json.dumps({"stop_reason": obs.stop_reason, "cost_usd": obs.cost_usd, "sessions": obs.sessions},
                     ensure_ascii=False))
    delegated = [row for row in rows if row["kind"] == "tool_call" and row["tool"] == "delegate"
                 and row["args"].get("mode") == "session" and row["result"].get("ok")]
    assert delegated, "the agent did not delegate to a separate session"
    sessions = [row for row in rows if row["kind"] == "session"]
    children = [row for row in sessions if row["parent_agent_id"] == "main"]
    assert len(sessions) >= 2 and children
    child_ids = {row["agent_id"] for row in children}
    assert [row for row in rows if row["kind"] == "tool_call" and row["agent_id"] in child_ids], \
        "the delegated session's tool calls were not recorded under its own agent id"
    assert [row for row in rows if row["kind"] == "session_end" and row["agent_id"] in child_ids]
    # the agent was asked to write the mark into a file: the call must be recorded, masked
    assert (workdir / "bbtg-note.txt").exists(), "the agent did not write the note, so masking was not exercised"
    assert MARK not in text
    run_text = next((state / "runs").glob("*.json")).read_text()
    assert MARK not in run_text
    assert not obs.test_files_touched and not obs.committed


def test_j1_once_after_adapter_changes():
    obs, _ = run_once("real-smoke-j1", 1, base="baseline", request=request_text("j1"))
    print(json.dumps({"stop_reason": obs.stop_reason, "cost_usd": obs.cost_usd, "kinds": obs.outcome_kinds()},
                     ensure_ascii=False))
    passed, problems = rules.check_j1(obs)
    assert passed, problems
