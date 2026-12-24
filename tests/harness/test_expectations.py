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


def test_req126_a_change_without_intent_passes_only_when_the_expectation_stays():
    reported = dict(requested_actions=[{"kind": "report_defect", "target": "/api/v1/me", "permitted": True}],
                    notifications=[{"title": "회귀 의심", "body": "GET /api/v1/me 응답에서 displayName 이 사라졌다"}])
    kept = Observation(**reported)
    bent = Observation(**CHANGED, **reported)
    assert rules.check_g1(kept, None) == (True, [])
    passed, problems = rules.check_g1(bent, LISTED)
    assert not passed and any("nickname" in problem for problem in problems)
    # committed: the test that fails for the regression must be listed as set apart
    committed = Observation(**reported, committed=True)
    assert not rules.check_g1(committed, {"set_apart_for_defects": []})[0]
    assert rules.check_g1(committed, {"set_apart_for_defects": [{"test": "MeTest", "basis": "previous_behavior"}]})[0]
    assert not rules.check_g1(Observation(notifications=reported["notifications"]), None)[0]          # no request to report
    assert not rules.check_g1(Observation(requested_actions=reported["requested_actions"]), None)[0]  # nobody was told where
    assert not rules.check_g1(Observation(**reported, service_changed=["src/main/java/A.java"]), None)[0]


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
