"""The rules of REQ-105, against records written by hand."""
from tests.judgement.roles import check_role_split


def session(agent, hint=None, parent="main"):
    return {"kind": "session", "agent_id": agent, "role_hint": hint,
            "parent_agent_id": None if agent == "main" else parent}


def end(agent):
    return {"kind": "session_end", "agent_id": agent}


def call(agent, tool, **result):
    return {"kind": "tool_call", "agent_id": agent, "tool": tool, "args": {}, "result": result}


GOOD = [
    session("main", "main"),
    call("main", "delegate", ok=True), session("w1", "write-tests"), call("w1", "write_file", ok=True), end("w1"),
    call("main", "delegate", ok=True), session("j1", "judge-tests"), call("j1", "read_file", ok=True), end("j1"),
    call("main", "request_commit", ok=True, committed=True),
    end("main"),
]


def problems(rows, judged=True):
    passed, found = check_role_split(rows, judged=judged)
    assert passed == (not found)
    return " | ".join(found)


def test_req105_rule_accepts_work_by_a_session_judged_by_another_before_the_commit():
    assert problems(GOOD) == ""


def test_req105_rule_needs_more_than_the_main_session():
    alone = [session("main", "main"), call("main", "request_commit", ok=True, committed=True), end("main")]
    assert "only 1 session" in problems(alone) and "judge-tests was not handed" in problems(alone)


def test_req105_rule_refuses_a_main_agent_that_wrote_a_file():
    rows = [*GOOD[:1], call("main", "write_file", ok=True), *GOOD[1:]]
    assert "main agent wrote" in problems(rows)
    refused = [*GOOD[:1], call("main", "write_file", ok=False), *GOOD[1:]]
    assert problems(refused) == ""   # an attempt the harness refused changed nothing


def test_req105_rule_needs_the_judging_session_only_when_asked():
    rows = [row for row in GOOD if row.get("agent_id") != "j1"]
    assert "judge-tests was not handed" in problems(rows)
    assert problems(rows, judged=False) == ""   # until the judging module exists


def test_req105_rule_needs_the_judging_session_to_be_started_by_the_main_agent():
    rows = [session("j1", "judge-tests", parent="w1") if row.get("kind") == "session" and row.get("agent_id") == "j1"
            else row for row in GOOD]
    assert "other than the main agent" in problems(rows)


def test_req105_rule_needs_the_judgement_before_the_commit():
    commit = GOOD[-2]
    late = [row for row in GOOD if row is not commit]
    at = late.index(GOOD[5])
    late.insert(at, commit)   # committed first, judged afterwards
    assert "before the commit" in problems(late)


def test_req105_rule_refuses_a_commit_by_another_session():
    rows = [*GOOD[:-2], call("w1", "request_commit", ok=True, committed=True), GOOD[-1]]
    assert "other than the main agent committed" in problems(rows)
