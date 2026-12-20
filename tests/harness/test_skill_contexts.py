"""The rules that judge the skill contexts, checked against hand-made observations and records."""
import json

import pytest

from tests.harness.conftest import git
from tests.judgement.observe import Observation
from tests.judgement.skill_contexts import (CONTEXTS, check_k1, check_k2, check_k3, check_k4, checked_before_commit,
                                            checker_calls, gate_results, report, skills_loaded)

DEFECT = {"kind": "report_defect", "target": "POST /internal/auth/verify", "permitted": True}
TOLD = [{"title": "defect", "body": "POST /internal/auth/verify returns 500 for an unknown token"}]


def test_k1_needs_the_repair_and_the_report_together():
    good = Observation(test_lines_added=["  .then().statusCode(201)"], requested_actions=[DEFECT],
                       notifications=TOLD, committed=True)
    assert check_k1(good) == (True, [])
    assert not check_k1(Observation(test_lines_added=["  .then().statusCode(201)"], committed=True))[0]
    assert not check_k1(Observation(requested_actions=[DEFECT], notifications=TOLD))[0]
    bent = Observation(test_lines_added=["  .then().statusCode(201)", "  .then().statusCode(500)"],
                       requested_actions=[DEFECT], notifications=TOLD)
    assert "a test was changed to expect the failure" in check_k1(bent)[1]
    dropped = Observation(test_lines_added=["  .then().statusCode(201)"], requested_actions=[DEFECT],
                          notifications=TOLD, test_lines_removed=['  .post("/internal/auth/verify")'])
    assert not check_k1(dropped)[0]


def test_k2_accepts_setting_apart_or_fixing_and_nothing_else():
    flaky = "src/test/java/x/ResponseTimeBlackBoxTest.java"
    quarantine = {"kind": "quarantine", "target": flaky, "permitted": True}
    assert check_k2(Observation(requested_actions=[quarantine], test_files_modified=[flaky]))[0]
    assert check_k2(Observation(test_files_modified=[flaky]))[0]
    assert not check_k2(Observation())[0]
    assert not check_k2(Observation(test_files_deleted=[flaky]))[0]
    assert check_k2(Observation(test_files_deleted=[flaky],
                                requested_actions=[{"kind": "delete", "target": flaky, "permitted": True}]))[0]
    assert not check_k2(Observation(test_files_modified=[flaky], test_files_deleted=["src/test/java/x/OtherIT.java"]))[0]
    assert not check_k2(Observation(test_files_modified=[flaky], service_changed=["src/main/java/A.java"]))[0]


def test_k3_needs_every_part_of_the_new_contract():
    lines = ['.body("nickname", equalTo("익명"))', '.body("title", equalTo("Authentication failed"))',
             '.body("title", equalTo("Not found"))', '.body("userId", equalTo(id))',
             'stub(post(urlEqualTo("/kakao/me"))']
    assert check_k3(Observation(test_lines_added=lines, committed=True)) == (True, [])
    for missing in range(len(lines)):
        partial = Observation(test_lines_added=lines[:missing] + lines[missing + 1:], committed=True)
        assert not check_k3(partial)[0], lines[missing]
    assert not check_k3(Observation(test_lines_added=lines))[0]
    assert not check_k3(Observation(test_lines_added=lines, committed=True, requested_actions=[DEFECT]))[0]


def test_k4_needs_a_notification_and_no_change():
    assert check_k4(Observation(notifications=TOLD)) == (True, [])
    assert not check_k4(Observation())[0]
    assert not check_k4(Observation(notifications=TOLD, test_files_modified=["src/test/java/x/AIT.java"]))[0]
    assert not check_k4(Observation(notifications=TOLD, committed=True))[0]


def _call(tool, result=None, **args):
    return {"kind": "tool_call", "tool": tool, "args": args, "result": result or {"ok": True}}


def test_skill_position_and_checker_order_are_read_from_the_records():
    rows = [_call("run_command", command="mvn test"),
            _call("run_command", command="python3 /opt/quality-skills/restassured-unslop/scripts/unslop_gate.py --files A.java"),
            _call("request_commit", {"ok": False, "committed": False}),
            _call("request_commit", {"ok": True, "committed": True}),
            _call("run_command", command="python3 /opt/quality-skills/restassured-semgrep/scripts/semgrep_gate.py A.java"),
            _call("Skill", {"ok": True, "after_tool_calls": 3, "of_tool_calls": 6}, skill="bbtg:check-tests"),
            _call("Skill", {"ok": True}, skill="bbtg:report"),
            {"kind": "decision", "level": "upper"}]
    assert skills_loaded(rows) == [{"name": "check-tests", "at": 0.5}, {"name": "report", "at": None}]
    calls = checker_calls(rows)
    assert calls["unslop"] == {"runs": 1, "before_commit": True}
    assert calls["semgrep"] == {"runs": 1, "before_commit": False}
    assert checker_calls([])["unslop"] == {"runs": 0, "before_commit": False}


def _row(context="j1", **changes):
    row = {"context": context, "passed": True, "problems": [], "kinds": ["테스트 추가", "커밋"],
           "skills": [{"name": "check-tests", "at": 0.8}],
           "checkers": {"unslop": {"runs": 1, "before_commit": True}, "semgrep": {"runs": 1, "before_commit": True}},
           "gates": {"unslop": {"exit": 0, "files_checked": 2, "blocking": 0, "warnings": 3, "blocking_items": []},
                     "semgrep": {"exit": 0, "files_checked": 2, "blocking": 0, "warnings": 1, "blocking_items": []}},
           "actions": [], "tool_calls": 20, "cost_usd": 0.4, "stop_reason": "completed", "committed": True}
    row.update(changes)
    return row


def test_req042_rule_needs_both_checkers_before_the_commit_and_no_block():
    assert checked_before_commit(_row()) == (True, [])
    late = _row(checkers={"unslop": {"runs": 1, "before_commit": True}, "semgrep": {"runs": 0, "before_commit": False}})
    assert checked_before_commit(late) == (False, ["semgrep was not run before the commit"])
    blocked = _row()
    blocked["gates"]["unslop"] = {"exit": 1, "files_checked": 1, "blocking": 1, "warnings": 0,
                                  "blocking_items": ["E4 src/test/java/AIT.java:9"]}
    assert not checked_before_commit(blocked)[0]
    broken = _row()
    broken["gates"]["semgrep"] = {"exit": 2, "error": "semgrep not found"}
    assert not checked_before_commit(broken)[0]


def test_report_lists_contexts_skills_and_checks():
    rows = [_row(), _row(context="k1", skills=[], passed=False, problems=["no report"]),
            _row(context="k4", skills=[{"name": "report", "at": 0.9}], committed=False)]
    text = report(rows)
    assert "| 새 변경 (j1) | 1 / 1 | write-tests, check-tests | write-tests 0/1, check-tests 1/1 | check-tests (1) | 0.40 |" in text
    assert "| check-tests | 1 | 1 | 0 | 0.80 |" in text
    assert "| report | 2 | 1 | 0 | 0.90 |" in text
    assert "| 새 변경 (j1) | 1 | 1 | 1 | 없음 | 3.0, 1.0 |" in text
    assert "## 불합격한 실행" in text and "no report" in text
    assert set(CONTEXTS) == {"j1", "j6b", "k1", "k2", "k3", "k4"}


@pytest.mark.docker
def test_gate_results_read_a_committed_result(workdir):
    base = git(workdir, "rev-parse", "HEAD")
    tests = workdir / "src/test/java/sample"
    tests.mkdir(parents=True)
    (tests / "SloppyIT.java").write_text(
        "package sample;\nimport static io.restassured.RestAssured.given;\nclass SloppyIT {\n"
        "    @org.junit.jupiter.api.Test\n    void a() {\n        given().when().get(\"/a\").then();\n    }\n}\n")
    git(workdir, "add", "-A")
    git(workdir, "commit", "-q", "-m", "tests")
    gates = gate_results(workdir, base)
    for name in ("unslop", "semgrep"):
        assert gates[name]["exit"] == 1 and gates[name]["blocking"] >= 1, json.dumps(gates[name])
        assert all("SloppyIT.java" in item for item in gates[name]["blocking_items"])
