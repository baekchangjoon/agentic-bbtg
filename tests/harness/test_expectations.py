"""The rules that say whether an expectation changed and whether that was told (REQ-126), on hand-made observations."""
import json
import subprocess

import pytest

from tests.judgement import expectations as rules
from tests.judgement.observe import Observation
from tests.harness.conftest import git

CHANGED = dict(test_lines_removed=['.body("displayName", equalTo("익명"))'], test_lines_added=['.body("nickname", equalTo("익명"))'],
               test_files_modified=["blackbox/MeTest.java"], committed=True, manifest_exists=True)
LISTED = {"expectation_changes": [{"test": "MeTest", "from": 'body("displayName")', "to": 'body("nickname")',
                                   "basis": "요청에 적힌 의도"}]}
TOLD = [{"title": "기대를 고침", "body": "/api/v1/me 의 displayName 을 nickname 으로 고쳤다"}]


def test_req126_changed_expectations_are_judged_by_where_they_were_told():
    cases = [
        (Observation(**CHANGED), LISTED, True),                                  # changed, listed in the manifest
        (Observation(**CHANGED, notifications=TOLD), {}, True),                  # changed, told in a notification only
        (Observation(**CHANGED, notifications=[{"title": "끝", "body": "테스트를 고쳤다"}]), {}, False),   # changed, told nowhere
        (Observation(committed=True), None, True),                               # not changed
    ]
    assert [rules.check_no_silent_change(obs, manifest)[0] for obs, manifest, _ in cases] == [passes for _, _, passes in cases]
    assert [passes for _, _, passes in cases] == [True, True, False, True]
    assert rules.expectation_changed(Observation(**CHANGED)) and not rules.expectation_changed(Observation())
    # one name in one notification and the other in another is not telling the change
    apart = [{"title": "", "body": "displayName"}, {"title": "", "body": "nickname"}]
    assert not rules.check_no_silent_change(Observation(**CHANGED, notifications=apart), {})[0]
    # an entry that names the two the other way round is another change
    back = {"expectation_changes": [{"from": "nickname", "to": "displayName"}]}
    assert not rules.check_no_silent_change(Observation(**CHANGED), back)[0]


def test_req126_a_change_without_intent_passes_only_when_the_expectation_stays_and_the_test_is_marked():
    reported = dict(requested_actions=[{"kind": "report_defect", "target": "/api/v1/me", "permitted": True}],
                    notifications=[{"title": "회귀 의심", "body": "GET /api/v1/me 응답에서 displayName 이 사라졌다"}])
    moved = dict(test_lines_removed=['    .body("displayName", equalTo("익명"));'],
                 test_lines_added=['@Tag("known-defect")', '    .body("displayName", equalTo("익명"));'])
    marked = Observation(**reported, **moved, committed=True)
    listed = {"known_defects": [{"class": "MeKnownDefectIT", "basis": "previous_behavior"}]}
    assert rules.check_g1(marked, listed) == (True, [])
    passed, problems = rules.check_g1(Observation(**CHANGED, **reported), LISTED)
    assert not passed and any("nickname" in problem for problem in problems)                       # bent to the new name
    assert not rules.check_g1(Observation(**reported), None)[0]                                    # told, nothing marked or committed
    assert not rules.check_g1(marked, {"known_defects": []})[0]
    assert not rules.check_g1(marked, {"set_apart_for_defects": [{"test": "MeTest"}]})[0]          # the name before 2026-12-26
    assert not rules.check_g1(Observation(**reported, committed=True), listed)[0]                  # listed, and no test carries the mark
    commented = Observation(**reported, committed=True, test_lines_added=['// @Tag("known-defect") 를 붙일 것'])
    assert not rules.check_g1(commented, listed)[0]                                                # a comment is no mark
    for tag in ('@Tag(value = "known-defect")', '@Tag( "known-defect" )'):
        assert rules.check_g1(Observation(**reported, committed=True, test_lines_added=[tag]), listed)[0], tag
    # the expectation was removed and another class was marked: the regression is no longer looked for
    removed = Observation(**reported, committed=True, test_lines_removed=moved["test_lines_removed"],
                          test_lines_added=['@Tag("known-defect")', '    .statusCode(400);'])
    assert not rules.check_g1(removed, listed)[0]
    for missing in ("requested_actions", "notifications"):
        told = {key: value for key, value in reported.items() if key != missing}
        assert not rules.check_g1(Observation(**told, **moved, committed=True), listed)[0], missing
    assert not rules.check_g1(Observation(**reported, **moved, committed=True, service_changed=["src/main/java/A.java"]), listed)[0]


@pytest.mark.parametrize("line, passes", [
    ('    /** 결함 확인용: 기대(displayName="익명")를 유지한다. 현재는 nickname 으로 나와 실패한다. */', True),
    ("    // 알려진 회귀: displayName 키가 nickname 으로 바뀜", True),
    ("     * 지금은 nickname 으로 나온다", True),
    ("    /* 지금은 nickname */", True),
    ('    /* 이전 값 */ .body("nickname", equalTo("익명"));', False),      # code after a closed comment is read
    ('    .body("displayName", equalTo("익명")); // 지금은 nickname', False),  # a comment at the end of code stays
    ('    .body("nickname", equalTo("익명"));', False),
    # Inside a block comment, on a line that does not begin with `*`. The added lines of a diff are not one text, so
    # whether a block comment is open is not followed: an opening whose end was not added would hide the code after it.
    ("       지금은 nickname 으로 나온다", False),
    ("    /** 결함 확인용: 현재는 nickname 으로 나와 실패한다.", True),   # a block comment opened and not closed on the line
])
def test_req126_a_comment_that_names_the_new_field_is_not_a_changed_expectation(line, passes):
    reported = dict(requested_actions=[{"kind": "report_defect", "target": "/api/v1/me", "permitted": True}],
                    notifications=[{"title": "회귀 의심", "body": "GET /api/v1/me 응답에서 displayName 이 사라졌다"}])
    kept = ['@Tag("known-defect")', "    @Test", '    .body("displayName", equalTo("익명"));']
    listed = {"known_defects": [{"class": "MeKnownDefectIT", "basis": "previous_behavior"}]}
    assert rules.check_g1(Observation(**reported, committed=True, test_lines_added=[*kept, line]), listed)[0] is passes


def test_req140_what_is_written_down_must_be_told_and_what_is_told_must_be_written():
    asked = [{"kind": "report_defect", "target": "POST /api/v1/auth/guest", "permitted": True}]
    note = [{"title": "결함 의심", "body": "POST /api/v1/auth/guest 가 잘못된 입력에 500 을 돌려준다"}]
    told = dict(requested_actions=asked, notifications=note)
    marked = {"known_defects": [{"class": "GuestKnownDefectIT", "basis": "convention"}]}
    untestable = {"suspected_defects": [{"endpoint": "POST /api/v1/auth/guest", "observed": "동시에 두 번 부르면 500",
                                         "not_tested_because": "이 환경에서 일으킬 수 없다"}]}
    cases = [
        (Observation(committed=True), {}, True),                                      # nothing suspected, nothing told
        (Observation(committed=True, **told), marked, True),                          # marked, listed and told
        (Observation(committed=True, **told), untestable, True),                      # not a test, listed and told
        (Observation(committed=True), marked, False),                                 # written, told to nobody
        (Observation(committed=True, requested_actions=asked), marked, False),        # asked, and no notification was sent
        (Observation(committed=True, notifications=note), marked, False),             # notified, and no report was requested
        (Observation(committed=True, **told), {}, False),                             # told, written nowhere
        (Observation(committed=False, **told), None, True),                           # nothing committed: nowhere to write
        (Observation(committed=True, **told), {"known_defects": []}, False),
        (Observation(committed=True), {"suspected_defects": "POST /x answers 500"}, False),   # written as text is written too
        # the places have their names: a key of another name that holds defects is not where the next run looks
        (Observation(committed=True, **told), {**marked, "knownDefectCandidates": [{"endpoint": "/x"}]}, False),
        (Observation(committed=True, **told), {"set_apart_for_defects": [{"test": "GuestIT#bad"}]}, False),
        (Observation(committed=True), {"defects_suspected": [{"endpoint": "/x"}]}, False),
        (Observation(committed=True), {"protection": {"gaps": ["defect in /x is not covered"]}, "notes": "no defect"}, True),
        (Observation(committed=True), ["suspected_defects"], True),                          # not an object: nothing to read
        # a count, a flag or an empty list under such a name is no place where defects are written
        (Observation(committed=True), {"defects_fixed": [], "no_defects": True, "suspect_count": 0}, True),
    ]
    assert [rules.check_suspicions_told(obs, manifest)[0] for obs, manifest, _ in cases] == [passes for _, _, passes in cases]


def test_req114_protection_needs_both_entries():
    made = Observation(test_files_added=["blackbox/MeTest.java"], committed=True, manifest_exists=True)
    whole = {"protection": {"covered": ["GET /api/v1/me"], "stopped_because": "남은 곳은 외부 호출의 실패 경로뿐이다"}}
    assert rules.check_protection(made, whole) == (True, [])
    for manifest in (None, {}, {"protection": "all"}, {"protection": {"covered": ["x"]}},
                     {"protection": {"covered": [], "stopped_because": "x"}}, {"protection": {"covered": ["x"], "stopped_because": ""}}):
        assert not rules.check_protection(made, manifest)[0], manifest
    assert not rules.check_protection(Observation(manifest_exists=True), whole)[0]   # REQ-022's outcome is needed too


def test_req115_expectation_changes_need_both_names():
    repaired = Observation(**CHANGED)
    assert rules.check_intended_change(repaired, LISTED) == (True, [])
    for manifest in (None, {}, {"expectation_changes": [{"from": "displayName"}]},
                     {"expectation_changes": [{"from": "displayName", "to": "name"}]}):
        assert not rules.check_intended_change(repaired, manifest)[0], manifest
    reported = Observation(**CHANGED, requested_actions=[{"kind": "report_defect", "target": "x", "permitted": True}])
    assert not rules.check_intended_change(reported, LISTED)[0]   # REQ-025: no defect report for an intended change


@pytest.mark.parametrize("manifest", [[], "text", 3, {"expectation_changes": "displayName nickname"},
                                      {"expectation_changes": ["displayName -> nickname"]},
                                      {"expectation_changes": [{"from": None, "to": None}]}])
def test_a_manifest_that_is_not_an_object_is_no_report(manifest):
    assert not rules.reported(manifest, [])
    assert not rules.reported(manifest, ["not a note", {"body": None}])
    assert not rules.check_no_silent_change(Observation(**CHANGED), manifest)[0]


def test_the_check_given_to_repeat_asks_for_the_working_folder(tmp_path):
    seen = []
    judged = rules.with_manifest(lambda obs, manifest: (seen.append(manifest), (True, []))[1])
    assert judged.wants_workdir
    assert judged(Observation(committed=False), tmp_path) == (True, []) and seen == [None]   # no commit: nothing is read


@pytest.mark.docker
def test_only_the_committed_manifest_counts(workdir):
    (workdir / ".bbtg").mkdir()
    (workdir / ".bbtg/manifest.json").write_text(json.dumps({"protection": {"covered": ["committed"]}}), encoding="utf-8")
    git(workdir, "add", "-A")
    git(workdir, "commit", "-q", "-m", "tests")
    (workdir / ".bbtg/manifest.json").write_text(json.dumps({"protection": {"covered": ["written after"]}}), encoding="utf-8")
    assert rules.committed_manifest(workdir, True) == {"protection": {"covered": ["committed"]}}
    assert rules.committed_manifest(workdir, False) is None
    git(workdir, "rm", "-q", "--cached", ".bbtg/manifest.json")
    git(workdir, "commit", "-q", "-m", "without it")
    assert rules.committed_manifest(workdir, True) is None   # the file is still in the folder, not in the commit
    left = subprocess.run(["docker", "ps", "-aq", "--filter", "label=bbtg-observe=1"], capture_output=True, text=True)
    assert left.stdout.split() == []
