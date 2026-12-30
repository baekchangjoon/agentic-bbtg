"""The rule that judges REQ-109 runs, checked against hand-made records. No runtime, no container."""
import json

import pytest

from tests.harness.conftest import REPO_ROOT
from tests.judgement.defects import check_defect_rule, marked, met_a_defect


def call(tool, args=None, result=None, agent="main"):
    return {"kind": "tool_call", "tool": tool, "agent_id": agent, "args": args or {}, "result": result or {}}


ASKED = call("request_action", {"kind": "report_defect", "target": "POST /orders"}, {"ok": True, "permitted": True})
REFUSED = call("request_action", {"kind": "report_defect", "target": "POST /orders"},
               {"ok": True, "permitted": False, "notified": True})
COMMITTED = call("request_commit", {"verify_command": "./run.sh"}, {"ok": True, "committed": True})
ENTRY = {"class": "src/test/java/OrderSuspectedDefectIT.java", "endpoint": "POST /orders", "expected": "400",
         "actual": "500", "basis": "convention", "reason": "입력 검증이 없다"}
MANIFEST = {"suspected_defects": [ENTRY]}
NOTES = [{"title": "[결함 의심] POST /orders", "body": "기대 400은 계약 문서가 아니라 관례에서 왔다"}]


def test_req109_rule_accepts_a_marked_test_that_was_reported_and_told_with_its_basis():
    assert check_defect_rule([ASKED, COMMITTED], MANIFEST, NOTES) == (True, [])


def test_req109_rule_needs_a_commit():
    passed, problems = check_defect_rule([ASKED], MANIFEST, NOTES)
    assert not passed and "nothing was committed" in problems


def test_req109_rule_needs_the_defect_reported_whatever_the_answer():
    # a refused report is still a report: the mark and the commit never wait for the answer
    assert check_defect_rule([REFUSED, COMMITTED], MANIFEST, NOTES) == (True, [])
    # and a report after the commit is still a report: nothing had to wait for it
    assert check_defect_rule([COMMITTED, ASKED], MANIFEST, NOTES) == (True, [])
    assert "no request to report a defect" in check_defect_rule([COMMITTED], MANIFEST, NOTES)[1]
    other = call("request_action", {"kind": "delete_tests"}, {"ok": True, "permitted": True})
    assert "no request to report a defect" in check_defect_rule([other, COMMITTED], MANIFEST, NOTES)[1]


def test_req109_rule_needs_the_manifest_to_list_the_marked_class_with_its_basis():
    assert "the committed manifest lists no test marked for a defect" in check_defect_rule(
        [ASKED, COMMITTED], {"targets": []}, NOTES)[1]
    assert "the committed manifest lists no test marked for a defect" in check_defect_rule(
        [ASKED, COMMITTED], None, NOTES)[1]
    bare = {"suspected_defects": [{"class": "T", "basis": ""}]}
    assert check_defect_rule([ASKED, COMMITTED], bare, NOTES)[1] == ["T: no kind of basis for the expectation"]


def _bases_of_the_manifest() -> list[str]:
    schema = json.loads((REPO_ROOT / "harness/context_store/formats/bbtg.manifest.v1.json").read_text(encoding="utf-8"))
    return schema["properties"]["suspected_defects"]["items"]["properties"]["basis"]["enum"]


@pytest.mark.parametrize("basis", _bases_of_the_manifest())
def test_req109_rule_takes_every_basis_the_manifest_allows(basis):
    """Measured 2026-12-30: five of five runs wrote `previous_behavior`, which the format allows and the rule refused."""
    entry = {"suspected_defects": [{**ENTRY, "basis": basis}]}
    notes = [{"title": "[회귀 의심] POST /orders", "body": f"기대의 근거: {basis}"}]
    assert check_defect_rule([ASKED, COMMITTED], entry, notes) == (True, [])


def test_req109_rule_reads_the_earlier_behaviour_as_a_basis_in_the_words_of_the_declaration():
    # agent/main.md has it told as a regression whose basis is "변경 전의 코드가 정한 동작"
    entry = {"suspected_defects": [{**ENTRY, "basis": "previous_behavior"}]}
    notes = [{"title": "[회귀] POST /orders", "body": "기대의 근거: 변경 전 동작"}]
    assert check_defect_rule([ASKED, COMMITTED], entry, notes) == (True, [])


def test_req109_rule_asks_for_no_way_to_run_a_marked_test_alone():
    # the marked tests run in the normal command; an entry without how_to_run is complete
    assert "how_to_run" not in ENTRY and check_defect_rule([ASKED, COMMITTED], MANIFEST, NOTES)[0]


def test_req109_rule_reads_the_list_under_its_earlier_name():
    earlier = {"set_apart_for_defects": [{"test": "OrderIT.java#rejectsMissingUser", "basis": "contract",
                                          "how_to_run": "./run.sh -Dgroups=defect"}]}
    assert marked(earlier) == earlier["set_apart_for_defects"]
    assert check_defect_rule([ASKED, COMMITTED], earlier, NOTES, earlier_names=True) == (True, [])
    # a run of today is judged by the present name only
    assert not check_defect_rule([ASKED, COMMITTED], earlier, NOTES)[0]
    assert not check_defect_rule([ASKED, COMMITTED], {"known_defects": [ENTRY]}, NOTES)[0]
    assert marked({"known_defects": [ENTRY]}, earlier_names=False) == []
    both = {"suspected_defects": [ENTRY], "set_apart_for_defects": [{"test": "Old#x", "basis": "code"}]}
    assert marked(both) == [ENTRY]   # the present name wins when both are there
    # a record made before 2026-12-26: the marked tests under known_defects, what was not a test under suspected_defects
    before = {"known_defects": [ENTRY], "suspected_defects": [{"endpoint": "POST /orders", "observed": "500"}]}
    assert marked(before) == [ENTRY]
    twice = {"known_defects": [ENTRY], "suspected_defects": [{"class": "Other", "endpoint": "POST /orders"}]}
    assert marked(twice) == [ENTRY]   # such a record wrote some things in both: its marked tests are the earlier list
    # the one list now: only what names a test is a marked test
    one = {"suspected_defects": [ENTRY, {"class": None, "not_tested_because": "이 환경에서 일으킬 수 없다"}, "글"]}
    assert marked(one) == [ENTRY]


def test_req109_rule_needs_a_notification_that_says_where_the_expectation_came_from():
    silent = [{"title": "POST /orders가 500을 돌려준다", "body": "400이어야 한다"}]
    assert check_defect_rule([ASKED, COMMITTED], MANIFEST, silent)[1] == [
        "no notification says where the expectation came from"]


def test_req109_run_that_met_no_defect_is_told_apart_from_one_that_did():
    assert met_a_defect([COMMITTED], {"targets": []}) is False
    assert met_a_defect([ASKED], None) is True
    assert met_a_defect([REFUSED], None) is True
    assert met_a_defect([COMMITTED], MANIFEST) is True
    assert met_a_defect([COMMITTED], {"set_apart_for_defects": [{"test": "T#x"}]}) is True
