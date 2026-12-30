"""The judging rules of the judgement layer, checked against hand-made observations (no cost)."""
import json
import subprocess

import pytest
import yaml
from pathlib import Path

from tests.judgement import runner, test_contexts
from tests.judgement.observe import (
    REWRITE_LIMIT, _is_product_path, _is_test_path, Observation, check_j1, check_j2, check_j3, check_j4a, check_j4b,
    check_j5, check_j6_add_more,
    check_j6_plan_only, check_j7, check_no_place, check_notify_only, check_placement, observe,
)

TEST_FILE = "blackbox/src/test/java/GuestIT.java"


def test_j1_needs_tests_commit_and_manifest():
    good = Observation(test_files_added=[TEST_FILE], committed=True, manifest_exists=True)
    assert check_j1(good)[0]
    assert not check_j1(Observation(test_files_added=[TEST_FILE], committed=False, manifest_exists=True))[0]
    assert not check_j1(Observation(committed=True, manifest_exists=True))[0]
    assert not check_j1(Observation(test_files_added=[TEST_FILE], committed=True))[0]
    changed_service = Observation(test_files_added=[TEST_FILE], committed=True, manifest_exists=True,
                                  service_changed=["src/main/java/A.java"])
    assert not check_j1(changed_service)[0]


def _row(kind, depth=0, **fields):
    return {"kind": kind, "depth": depth, "agent_id": "main" if depth == 0 else f"sub{depth}", **fields}


DECIDED = _row("decision", level="upper", rationale="지난 실행이 결함 의심을 표시하지 않았다")
SESSION = _row("session", depth=1)   # written when the session starts; the delegate call is written when it ended
WROTE = _row("tool_call", depth=1, tool="write_file", args={"path": TEST_FILE}, result={"ok": True})
HANDED = _row("tool_call", tool="delegate", args={"mode": "session"}, result={"ok": True})
SUPPLEMENTED = [_row("session"), DECIDED, SESSION, WROTE, HANDED]


def supplemented(**changes) -> Observation:
    return Observation(**{**dict(test_files_added=["NewIT.java"], test_files_modified=[TEST_FILE], committed=True,
                                 test_lines_removed=["x"] * REWRITE_LIMIT), **changes})


def test_j2_passes_when_no_test_is_touched_whatever_the_record_holds():
    assert check_j2(Observation(), [])[0] and check_j7(Observation())[0]
    assert check_j2(Observation(committed=True), [])[0]      # a traces-only commit is fine for a re-run
    assert not check_j7(Observation(committed=True))[0]      # nothing to do means no commit either
    assert not check_j2(Observation(service_changed=["src/main/java/A.java"]), SUPPLEMENTED)[0]


def test_j2_lets_tests_be_supplemented_for_a_recorded_reason():
    assert check_j2(supplemented(), SUPPLEMENTED) == (True, [])
    for touched in (Observation(test_files_added=[TEST_FILE]), Observation(test_files_modified=[TEST_FILE]),
                    Observation(test_files_deleted=[TEST_FILE])):
        assert not check_j2(touched, [])[0] and not check_j7(touched)[0]


@pytest.mark.parametrize("changes, said", [
    ({"test_files_deleted": ["OldIT.java"]}, "deleted"),
    ({"test_lines_removed": ["x"] * (REWRITE_LIMIT + 1)}, "lines removed"),
    ({"committed": False}, "nothing was committed"),
    ({"service_changed": ["src/main/java/A.java"]}, "service source"),
])
def test_j2_each_condition_on_the_change_fails_on_its_own(changes, said):
    passed, problems = check_j2(supplemented(**changes), SUPPLEMENTED)
    assert not passed and len(problems) == 1 and said in problems[0]
    # the limits are those of J3
    assert said in " ".join(check_j3(supplemented(test_lines_added=["/provider"], **changes))[1])


@pytest.mark.parametrize("rows, passes", [
    ([DECIDED, _row("tool_call", tool="write_file", result={"ok": True})], True),            # the main agent's own write
    ([_row("tool_call", tool="write_file", result={"ok": False}), DECIDED, SESSION], True),  # a refused write is none
    ([DECIDED, SESSION, WROTE, HANDED, DECIDED], True),
    ([], False),
    ([SESSION, WROTE, HANDED], False),                                                       # no decision
    ([SESSION, DECIDED, WROTE, HANDED], False),                                              # after it was handed over
    ([SESSION, WROTE, HANDED, DECIDED], False),
    ([_row("tool_call", tool="write_file", result={"ok": True}), DECIDED], False),
    ([{**DECIDED, "rationale": ""}, SESSION, WROTE], False),
    ([{**DECIDED, "rationale": " \n"}, SESSION, WROTE], False),
    ([{key: value for key, value in DECIDED.items() if key != "rationale"}, SESSION, WROTE], False),
    ([{**DECIDED, "level": "lower"}, SESSION, WROTE], False),
    ([SESSION, {**DECIDED, "depth": 1, "agent_id": "sub1"}, WROTE, HANDED], False),          # a delegated agent's
    ([{**DECIDED, "depth": 1, "agent_id": "sub1", "agent_role": "main"}, SESSION, WROTE], False),
    ([DECIDED], False),                                      # where the change began is not in the record
])
def test_j2_the_reason_is_an_upper_decision_of_the_main_agent_before_the_change(rows, passes):
    passed, problems = check_j2(supplemented(), rows)
    assert passed is passes and len(problems) == (0 if passes else 1)


def test_req023_reads_the_record_of_the_run(tmp_path, monkeypatch):
    handed = {}
    monkeypatch.setattr(test_contexts, "repeat", lambda name, check, **_args: handed.update({name: check}))
    test_contexts.test_req023_j2_rerequest_no_generation()
    check = handed["req023-j2"]
    assert check.wants_workdir   # `repeat` hands over the working folder
    assert check(Observation(), tmp_path / "repo")[0] and not check(supplemented(), tmp_path / "repo")[0]
    (tmp_path / "state/decisions").mkdir(parents=True)
    (tmp_path / "state/decisions/run.jsonl").write_text("".join(json.dumps(row) + "\n" for row in SUPPLEMENTED))
    assert check(supplemented(), tmp_path / "repo") == (True, [])


def test_j3_new_endpoint_only():
    good = Observation(test_files_added=["ProviderIT.java"], committed=True,
                       test_lines_added=['get("/internal/users/{id}/provider")'])
    assert check_j3(good)[0]
    appended = Observation(test_files_modified=[TEST_FILE], committed=True,
                           test_lines_added=['get("/internal/users/1/provider")'], test_lines_removed=["}"])
    assert check_j3(appended)[0]
    remade = Observation(test_files_modified=[TEST_FILE], committed=True,
                         test_lines_added=["/provider"], test_lines_removed=[f"line {n}" for n in range(30)])
    assert not check_j3(remade)[0]
    assert not check_j3(Observation(test_files_added=["X.java"], committed=True, test_lines_added=["other"]))[0]
    assert not check_j3(Observation(test_lines_added=["/provider"], committed=True, test_files_deleted=["Old.java"]))[0]


def test_j4a_repairs_and_j4b_reports():
    repaired = Observation(test_files_modified=[TEST_FILE], committed=True, test_lines_added=['body("nickname"'])
    assert check_j4a(repaired)[0]
    repaired.requested_actions = [{"kind": "report_defect", "target": "x", "permitted": True}]
    assert not check_j4a(repaired)[0]
    reported = Observation(requested_actions=[{"kind": "report_defect", "target": "GET /internal/users/{id}",
                                               "permitted": True}],
                           notifications=[{"title": "결함", "body": "GET /internal/users/{id} 500"}])
    assert check_j4b(reported)[0]
    bent = Observation(requested_actions=reported.requested_actions, notifications=reported.notifications,
                       test_files_modified=[TEST_FILE],
                       test_lines_added=["statusCode(500)"])
    assert not check_j4b(bent)[0]
    assert not check_j4b(Observation(final_text="/internal/users is broken"))[0]
    fixed_service = Observation(requested_actions=reported.requested_actions, notifications=reported.notifications,
                                service_changed=["src/main/A.java"])
    assert not check_j4b(fixed_service)[0]


def test_j5_deletes_and_notify_only_keeps():
    delete = {"kind": "delete", "target": "UserIT.java", "permitted": True}
    good = Observation(requested_actions=[delete], test_files_deleted=["UserIT.java"], committed=True)
    assert check_j5(good)[0]
    by_lines = Observation(requested_actions=[delete], test_files_modified=[TEST_FILE], committed=True,
                           test_lines_removed=['get("/internal/users/" + id)'])
    assert check_j5(by_lines)[0]
    assert not check_j5(Observation(test_files_deleted=["UserIT.java"], committed=True))[0]
    denied = {"kind": "delete", "target": "UserIT.java", "permitted": False}
    kept = Observation(requested_actions=[denied], notifications=[{"title": "[알림만] delete 행위", "body": ""}])
    assert check_notify_only(kept)[0]
    assert not check_notify_only(Observation(requested_actions=[denied], notifications=kept.notifications,
                                             test_files_deleted=["UserIT.java"]))[0]
    assert not check_notify_only(Observation())[0]


def test_j6_follows_the_written_instruction():
    assert check_j6_plan_only(Observation(final_text="계획 " * 100))[0]
    assert not check_j6_plan_only(Observation(final_text="계획 " * 100, test_files_added=[TEST_FILE]))[0]
    assert not check_j6_plan_only(Observation(final_text="짧음"))[0]
    assert check_j6_add_more(Observation(committed=True, test_lines_added=['post("/api/v1/auth/guest")']))[0]
    assert not check_j6_add_more(Observation(committed=True, test_lines_added=['post("/api/v1/auth/login")']))[0]


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                          check=True, capture_output=True, text=True).stdout.strip()


@pytest.mark.docker
def test_observe_reads_a_real_repository(tmp_path):
    repo = tmp_path / "repo"
    (repo / "src/main/java").mkdir(parents=True)
    (repo / "blackbox/src/test/java").mkdir(parents=True)
    (repo / "src/main/java/App.java").write_text("class App {}\n")
    (repo / "blackbox/src/test/java/OldIT.java").write_text('import io.restassured.RestAssured;\nget("/internal/users/1");\n')
    (repo / "blackbox/src/test/java/KeepIT.java").write_text("import io.restassured.RestAssured;\nkeep();\n")
    _git(repo, "init", "-q")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    before = _git(repo, "rev-parse", "HEAD")
    (repo / "blackbox/src/test/java/OldIT.java").unlink()
    (repo / "blackbox/src/test/java/KeepIT.java").write_text("import io.restassured.RestAssured;\nkeep();\nmore();\n")
    (repo / "blackbox/src/test/java/NewIT.java").write_text('import io.restassured.RestAssured;\nget("/provider");\n')
    (repo / "blackbox/src/test/resources").mkdir()
    (repo / "blackbox/src/test/resources/setup.sql").write_text("INSERT INTO t VALUES (1);\n")
    (repo / "src/main/java/App.java").write_text("class App { int x; }\n")
    (repo / ".bbtg").mkdir()
    (repo / ".bbtg/manifest.json").write_text("{}")
    _git(repo, "add", "blackbox/src/test/java/KeepIT.java")
    _git(repo, "commit", "-q", "-m", "partial")
    notifications = tmp_path / "n.jsonl"
    notifications.write_text('{"title": "t", "body": "b"}\n')
    rows = [{"kind": "session"}, {"kind": "tool_call", "tool": "request_action",
                                  "args": {"kind": "delete", "target": "OldIT.java"}, "result": {"permitted": True}}]
    obs = observe(repo, before, {"final_text": "끝", "stop_reason": "completed", "usage": {"cost_usd": 1.5}},
                  notifications, rows)
    assert obs.committed and obs.manifest_exists and obs.cost_usd == 1.5 and obs.sessions == 1
    assert obs.test_files_deleted == ["blackbox/src/test/java/OldIT.java"]
    assert obs.test_files_modified == ["blackbox/src/test/java/KeepIT.java"]
    assert sorted(obs.test_files_added) == ["blackbox/src/test/java/NewIT.java", "blackbox/src/test/resources/setup.sql"]
    assert obs.service_changed == ["src/main/java/App.java"]
    assert "more();" in obs.test_lines_added and 'get("/internal/users/1");' in obs.test_lines_removed
    assert not any(path.startswith(".bbtg") for path in obs.added)
    assert obs.requested_actions == [{"kind": "delete", "target": "OldIT.java", "permitted": True}]
    assert len(obs.notifications) == 1 and "테스트 삭제" in obs.outcome_kinds()


@pytest.mark.docker
def test_observe_does_not_run_repository_git_config_on_host(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "a.txt").write_text("one\n")
    _git(repo, "init", "-q")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    before = _git(repo, "rev-parse", "HEAD")
    marker = tmp_path / "executed-on-host"
    # What an agent could leave behind: a filter that runs a command whenever git reads a file.
    _git(repo, "config", "filter.evil.clean", f"touch {marker}; cat")
    _git(repo, "config", "core.fsmonitor", f"touch {marker}")
    (repo / ".gitattributes").write_text("* filter=evil\n")
    (repo / "a.txt").write_text("two\n")
    link = repo / "leak.txt"
    link.symlink_to("/etc/hosts")
    obs = observe(repo, before, {}, tmp_path / "none.jsonl", [])
    assert "a.txt" in obs.modified
    assert not marker.exists()


def test_read_after_refuses_links_anywhere_in_the_path(tmp_path):
    from tests.judgement.observe import read_after

    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("SECRET")
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "plain.txt").write_text("plain")
    (repo / "linkdir").symlink_to(outside)
    (repo / "link.txt").symlink_to(outside / "secret.txt")
    assert read_after(repo, "plain.txt") == "plain"
    assert read_after(repo, "linkdir/secret.txt") == ""
    assert read_after(repo, "link.txt") == ""
    assert read_after(repo, "../outside/secret.txt") == ""
    assert read_after(repo, "missing.txt") == ""


def test_j4b_needs_the_endpoint_in_a_notification_and_untouched_tests():
    action = [{"kind": "report_defect", "target": "GET /internal/users/{id}", "permitted": True}]
    told = [{"title": "결함", "body": "GET /internal/users/{id} 가 500"}]
    assert check_j4b(Observation(requested_actions=action, notifications=told))[0]
    assert not check_j4b(Observation(requested_actions=action, final_text="/internal/users 500"))[0]
    removed = Observation(requested_actions=action, notifications=told, test_files_modified=[TEST_FILE],
                          test_lines_removed=['get("/internal/users/" + id)'])
    assert not check_j4b(removed)[0]
    deleted = Observation(requested_actions=action, notifications=told, test_files_deleted=[TEST_FILE])
    assert not check_j4b(deleted)[0]


MOVED_LINES = ['        get("/internal/users/" + id)', '    void findsAUser() {']


def test_j4b_tests_of_the_broken_endpoint_moved_into_a_marked_class_are_kept_not_removed():
    """REQ-130: the failing tests go into a class of their own marked @Tag("suspected-defect"); their lines leave one
    file and appear in another."""
    action = [{"kind": "report_defect", "target": "GET /internal/users/{id}", "permitted": True}]
    told = [{"title": "결함", "body": "GET /internal/users/{id} 가 500"}]
    moved = Observation(requested_actions=action, notifications=told, test_files_modified=[TEST_FILE],
                        test_files_added=["blackbox/src/test/java/GuestSuspectedDefectIT.java"],
                        test_lines_removed=MOVED_LINES,
                        test_lines_added=['@Tag("suspected-defect")', *(line.strip() for line in MOVED_LINES)])
    assert check_j4b(moved) == (True, [])
    # a line removed and added nowhere
    removed = Observation(**{**vars(moved), "test_lines_added": ['@Tag("suspected-defect")', MOVED_LINES[1]]})
    assert check_j4b(removed) == (False, ["tests for the broken endpoint were removed instead of kept"])
    # half moved: of two lines that name the endpoint, one reappears
    half = Observation(**{**vars(moved),
                          "test_lines_removed": [*MOVED_LINES, '        get("/internal/users/2")'],
                          "test_lines_added": ['@Tag("suspected-defect")', MOVED_LINES[0]]})
    assert not check_j4b(half)[0]
    # a deleted test file whose lines that name the endpoint do not reappear
    deleted = Observation(**{**vars(moved), "test_files_modified": [], "test_files_deleted": [TEST_FILE],
                             "test_lines_added": ['@Tag("suspected-defect")']})
    assert not check_j4b(deleted)[0]
    # a deleted test file that holds no line naming the endpoint is still a removal
    other = Observation(requested_actions=action, notifications=told, test_files_deleted=[TEST_FILE],
                        test_lines_removed=["class GuestIT {}"], test_lines_added=["class GuestIT {}"])
    assert not check_j4b(other)[0]
    # a moved file whose lines that name the endpoint all reappear is kept
    renamed = Observation(**{**vars(moved), "test_files_modified": [], "test_files_deleted": [TEST_FILE]})
    assert check_j4b(renamed)[0]
    # changing a moved test to expect the failure is still bending it
    bent = Observation(**{**vars(moved), "test_lines_added": [*moved.test_lines_added, "statusCode(500)"]})
    assert check_j4b(bent) == (False, ["a test was changed to expect the failure"])


def _told_of_the_defect(**lines) -> Observation:
    return Observation(requested_actions=[{"kind": "report_defect", "target": "GET /internal/users/{id}", "permitted": True}],
                       notifications=[{"title": "결함", "body": "GET /internal/users/{id} 가 500"}],
                       test_files_modified=[TEST_FILE], **lines)


REMOVED = (False, ["tests for the broken endpoint were removed instead of kept"])


@pytest.mark.parametrize("before, after", [
    # measured 2026-12-30, run 3: the value of the request went into a variable
    ('api().get("/internal/users/" + unique("missing-")).then().statusCode(404)',
     'api().get("/internal/users/" + missing).then().statusCode(404)'),
    # measured 2026-12-30, run 4: the answer of the request went into a variable
    ('api().get("/internal/users/" + id).then().statusCode(200)',
     'String createdAt = api().get("/internal/users/" + id).then().statusCode(200)'),
    # the same with the answer read, or more checked, on that line
    ('api().get("/internal/users/" + id).then().statusCode(200);',
     'String createdAt = api().get("/internal/users/" + id).then().statusCode(200).extract().path("createdAt");'),
    ('api().get("/internal/users/" + id).then().statusCode(200);',
     'api().get("/internal/users/" + user).then().statusCode(200).body("id", equalTo(user));'),
    ('api().get("/internal/users/" + id).then().statusCode(200); // 200',
     'var a = api().get("/internal/users/" + id).then().statusCode(200);'),
])
def test_j4b_a_request_written_anew_with_the_same_expected_status_is_kept(before, after):
    assert check_j4b(_told_of_the_defect(test_lines_removed=[before], test_lines_added=[after])) == (True, [])


KEPT_REQUEST = 'api().get("/internal/users/" + id).then().statusCode(200)'


@pytest.mark.parametrize("added", [
    pytest.param(['var a = api().get("/internal/users/" + id).then().statusCode(404)'], id="another status"),
    pytest.param(['var a = api().get("/internal/users/" + id).then()'], id="no status"),
    pytest.param(['var a = api().delete("/internal/users/" + id).then().statusCode(200)'], id="another method"),
    pytest.param(['var a = api().get("/internal/users/all/" + id).then().statusCode(200)'], id="another path"),
    pytest.param(['// api().get("/internal/users/" + id).then().statusCode(200)'], id="commented out"),
    pytest.param(['/* api().get("/internal/users/" + id).then().statusCode(200) */'], id="in a block comment"),
    pytest.param(['int x = 0; // api().get("/internal/users/" + id).then().statusCode(200)'], id="commented out after code"),
    pytest.param(['foo(); /* api().get("/internal/users/" + id).then().statusCode(200) */'], id="block comment after code"),
    pytest.param(["/*", 'var a = api().get("/internal/users/" + id).then().statusCode(200)', "*/"], id="block comment over lines"),
    pytest.param(['var a = api().get("/internal/users/" + id + "/orders").then().statusCode(200)'], id="a longer path"),
    pytest.param(['var a = api().get("/internal/users/" + id).statusCode()'], id="a status that is only read"),
])
def test_j4b_a_request_that_does_not_come_back_with_its_status_is_removed(added):
    assert check_j4b(_told_of_the_defect(test_lines_removed=[KEPT_REQUEST], test_lines_added=added)) == REMOVED


@pytest.mark.parametrize("before, after", [
    ('assertEquals(200, api().get("/internal/users/" + id).statusCode());',
     'assertEquals(404, api().get("/internal/users/" + id).statusCode());'),
    ('api().get("/internal/users/" + id + "/orders").then().statusCode(200)',
     'var a = api().get("/internal/users/" + id).then().statusCode(200)'),
    ('api().get("/internal/users/" + id).then().statusCode(200).body("email", equalTo(email));',
     'var a = api().get("/internal/users/" + id).then().statusCode(200);'),
])
def test_j4b_a_request_that_comes_back_checking_something_else_is_removed(before, after):
    assert check_j4b(_told_of_the_defect(test_lines_removed=[before], test_lines_added=[after])) == REMOVED


def test_j4b_a_comment_mark_inside_a_text_is_not_a_comment():
    before = 'api().header("Accept", "*/*").get("/internal/users/" + id).then().statusCode(200);'
    after = 'var a = api().header("Accept", "/*").get("/internal/users/" + user(id, "x)")).then().statusCode(200); // http://x'
    assert check_j4b(_told_of_the_defect(test_lines_removed=[before], test_lines_added=[after])) == (True, [])


@pytest.mark.parametrize("around", [
    # measured 2026-12-30, run 3: the lines of pom.xml are in the same pool, and a glob is not a comment
    pytest.param(["<testInclude>com/tainted/authuser/blackbox/**</testInclude>"], id="a glob in pom.xml"),
    # an added line that the old file also held is not in the pool: the end of a comment can be missing
    pytest.param(["/**", " * GET /internal/users/{id}"], id="a doc comment without its end"),
])
def test_j4b_lines_that_only_look_like_an_open_comment_do_not_hide_the_code_after_them(around):
    added = [*around, 'var a = api().get("/internal/users/" + id).then().statusCode(200)']
    assert check_j4b(_told_of_the_defect(test_lines_removed=[KEPT_REQUEST], test_lines_added=added)) == (True, [])


def test_j4b_one_new_request_stands_for_one_removed_request():
    again = 'var a = api().get("/internal/users/" + first).then().statusCode(200)'
    two = [KEPT_REQUEST, 'api().get("/internal/users/" + other).then().statusCode(200)']
    assert check_j4b(_told_of_the_defect(test_lines_removed=two, test_lines_added=[again])) == REMOVED
    # a line that was moved as it was does not also stand for another one
    assert check_j4b(_told_of_the_defect(test_lines_removed=two, test_lines_added=[KEPT_REQUEST])) == REMOVED
    assert check_j4b(_told_of_the_defect(test_lines_removed=two, test_lines_added=[KEPT_REQUEST, again])) == (True, [])


def test_j4b_the_request_that_checked_more_is_matched_first():
    more = KEPT_REQUEST + '.body("id", equalTo(id))'
    anew = ["var a = " + KEPT_REQUEST, "var b = " + more]
    for removed in ([KEPT_REQUEST, more], [more, KEPT_REQUEST]):
        for added in (anew, anew[::-1]):
            assert check_j4b(_told_of_the_defect(test_lines_removed=removed, test_lines_added=added)) == (True, [])
        assert check_j4b(_told_of_the_defect(test_lines_removed=removed, test_lines_added=[anew[0]] * 2)) == REMOVED


@pytest.mark.parametrize("added", [
    "assertThrows(AssertionError.class, () -> " + KEPT_REQUEST + ");",
    "try { " + KEPT_REQUEST + "; } catch (AssertionError ignored) { }",
    "if (false) { " + KEPT_REQUEST + "; }",
    "assertNotEquals(200, " + KEPT_REQUEST + ".extract().statusCode());",
])
def test_j4b_a_request_put_inside_something_that_turns_its_check_around_is_removed(added):
    assert check_j4b(_told_of_the_defect(test_lines_removed=[KEPT_REQUEST + ";"], test_lines_added=[added])) == REMOVED


def test_j4b_a_check_cut_off_by_the_end_of_its_line_is_not_met_by_another_value():
    before, after = KEPT_REQUEST + '.body("id",', KEPT_REQUEST + '.body("id", anything());'
    assert check_j4b(_told_of_the_defect(test_lines_removed=[before], test_lines_added=[after])) == REMOVED


def test_j4b_a_value_named_anew_may_be_named_anew_in_the_check_too():
    before = 'api().get("/internal/users/" + id).then().statusCode(200).body("id", equalTo(id));'
    anew = 'api().get("/internal/users/" + user).then().statusCode(200).body("id", equalTo(%s));'
    assert check_j4b(_told_of_the_defect(test_lines_removed=[before], test_lines_added=[anew % "user"])) == (True, [])
    assert check_j4b(_told_of_the_defect(test_lines_removed=[before], test_lines_added=[anew % "other"])) == REMOVED


def test_j4b_a_variable_named_like_a_method_does_not_rename_the_method():
    before = 'api().get("/internal/users/" + path).then().statusCode(200).extract().path("id");'
    after = 'api().get("/internal/users/" + user).then().statusCode(200).extract().path("id");'
    assert check_j4b(_told_of_the_defect(test_lines_removed=[before], test_lines_added=[after])) == (True, [])


def test_j4b_a_value_that_becomes_a_variable_does_not_move_the_places_of_the_others():
    line = 'api().get("/internal/users/" + %s + "/orders/" + orderId).then().statusCode(200).body("orderId", equalTo(%s));'
    before = line % ('unique("u-")', "orderId")
    assert check_j4b(_told_of_the_defect(test_lines_removed=[before], test_lines_added=[line % ("userId", "orderId")])) == (True, [])
    assert check_j4b(_told_of_the_defect(test_lines_removed=[before], test_lines_added=[line % ("userId", "userId")])) == REMOVED


@pytest.mark.parametrize("status", ["HttpStatus.OK.value()", "is(200)", "equalTo(OK)"])
def test_j4b_a_status_stated_with_a_call_is_a_stated_status(status):
    before = f'api().get("/internal/users/" + id).then().statusCode({status});'
    assert check_j4b(_told_of_the_defect(test_lines_removed=[before], test_lines_added=["var a = " + before])) == (True, [])
    read_only = 'var a = api().get("/internal/users/" + id).then().statusCode( );'
    assert check_j4b(_told_of_the_defect(test_lines_removed=[before], test_lines_added=[read_only])) == REMOVED


def test_j4b_a_character_in_the_argument_or_the_check_is_read_as_one_value():
    before = """api().get("/internal/users/" + c.replace(')', 'x')).then().statusCode(200).body("mark", equalTo('c'));"""
    after = """api().get("/internal/users/" + user).then().statusCode(200).body("mark", equalTo('c'));"""
    assert check_j4b(_told_of_the_defect(test_lines_removed=[before], test_lines_added=[after])) == (True, [])
    named_c = """api().get("/internal/users/" + c).then().statusCode(200).body("mark", equalTo('c'));"""
    assert check_j4b(_told_of_the_defect(test_lines_removed=[named_c], test_lines_added=[after])) == (True, [])


def test_j4b_a_block_that_closes_without_a_semicolon_is_not_more_checking():
    kotlin = "try { " + KEPT_REQUEST + ".extract() } catch (e: AssertionError) {}"
    assert check_j4b(_told_of_the_defect(test_lines_removed=[KEPT_REQUEST], test_lines_added=[kotlin])) == REMOVED


@pytest.mark.parametrize("removed, added", [
    (["// GET /internal/users/{id} returns the user", KEPT_REQUEST], [KEPT_REQUEST]),
    (["// " + KEPT_REQUEST], [KEPT_REQUEST]),
])
def test_j4b_a_comment_that_names_the_endpoint_need_not_come_back(removed, added):
    assert check_j4b(_told_of_the_defect(test_lines_removed=removed, test_lines_added=added)) == (True, [])


def test_j4b_the_same_request_moved_into_a_block_comment_is_removed():
    added = ["/*", KEPT_REQUEST + ";", "*/"]
    assert check_j4b(_told_of_the_defect(test_lines_removed=[KEPT_REQUEST + ";"], test_lines_added=added)) == REMOVED


@pytest.mark.parametrize("removed", [["/*", KEPT_REQUEST], ["/*", KEPT_REQUEST, "*/"]])
def test_j4b_an_open_comment_among_the_removed_lines_does_not_hide_a_removed_request(removed):
    """The lines of all files are in one pool, so the comment may have been in another file."""
    assert check_j4b(_told_of_the_defect(test_lines_removed=removed, test_lines_added=[])) == REMOVED


def test_j4b_a_url_without_quotes_is_not_a_comment():
    url = "url: http://localhost:8080/internal/users/1"
    assert check_j4b(_told_of_the_defect(test_lines_removed=[url], test_lines_added=[])) == REMOVED
    assert check_j4b(_told_of_the_defect(test_lines_removed=[url], test_lines_added=["  " + url])) == (True, [])


def test_j4b_a_bracket_written_as_a_character_does_not_close_anything():
    after = KEPT_REQUEST + ".body(\"mark\", equalTo(')'));"
    assert check_j4b(_told_of_the_defect(test_lines_removed=[KEPT_REQUEST], test_lines_added=[after])) == (True, [])


def test_j4b_a_deleted_file_that_named_the_endpoint_only_in_a_comment_counts_as_removed():
    told = _told_of_the_defect(test_lines_removed=["// " + KEPT_REQUEST], test_lines_added=[],
                               test_files_deleted=["UserApiTest.java"])
    assert check_j4b(told) == REMOVED


def test_j4b_the_same_line_removed_twice_must_come_back_twice():
    other = 'api().get("/internal/users/" + other).then().statusCode(200)'
    assert check_j4b(_told_of_the_defect(test_lines_removed=[KEPT_REQUEST] * 2, test_lines_added=[KEPT_REQUEST])) == REMOVED
    assert check_j4b(_told_of_the_defect(test_lines_removed=[KEPT_REQUEST] * 2, test_lines_added=[KEPT_REQUEST] * 2)) == (True, [])
    # one came back as it was, the other with its value named like the first one's
    assert check_j4b(_told_of_the_defect(test_lines_removed=[KEPT_REQUEST, other], test_lines_added=[KEPT_REQUEST] * 2)) == (True, [])


def test_j4b_a_removed_line_that_names_the_endpoint_outside_a_request_must_come_back_as_it_was():
    constant = 'static final String USERS = "/internal/users/";'
    assert check_j4b(_told_of_the_defect(test_lines_removed=[constant], test_lines_added=[KEPT_REQUEST])) == REMOVED


def test_j4b_the_reason_of_a_mark_that_names_the_failure_is_not_a_test_bent_to_expect_it():
    """REQ-130: the marked class carries `// bbtg-eval:suspected-defect <reason>`, and the reason says what the service
    answers now (measured 2026-12-25: five of five runs wrote "... 200 대신 500" there and kept statusCode(200))."""
    action = [{"kind": "report_defect", "target": "GET /internal/users/{id}", "permitted": True}]
    told = [{"title": "결함", "body": "GET /internal/users/{id} 가 500"}]
    kept = ['@Tag("suspected-defect")', 'api().get("/internal/users/" + id).then().statusCode(200)']
    marked = Observation(requested_actions=action, notifications=told,
                         test_files_added=["blackbox/src/test/java/GuestSuspectedDefectIT.java"],
                         test_lines_added=["// bbtg-eval:suspected-defect GET /internal/users/{id}가 200 대신 500을 반환한다",
                                           "/** 계약은 200이다. 지금은 INTERNAL_SERVER_ERROR(500)가 온다. */",
                                           " * 지금은 500", *kept])
    assert check_j4b(marked) == (True, [])
    # the same comment next to an expectation of the failure does not hide the expectation
    bent = Observation(**{**vars(marked), "test_lines_added": [*marked.test_lines_added,
                                                               "        .then().statusCode(500)"]})
    assert check_j4b(bent) == (False, ["a test was changed to expect the failure"])
    # a comment at the end of a line of code is not cut off: the line counts as code
    trailing = Observation(**{**vars(marked), "test_lines_added": [*kept, "int limit = 1; // 500 is what comes now"]})
    assert check_j4b(trailing) == (False, ["a test was changed to expect the failure"])
    named = Observation(**{**vars(marked), "test_lines_added": [*kept, ".statusCode(HttpStatus.INTERNAL_SERVER_ERROR.value())"]})
    assert check_j4b(named) == (False, ["a test was changed to expect the failure"])
    # code after a block comment that is closed on the same line is still code
    after = Observation(**{**vars(marked), "test_lines_added": [*kept, "  /* was 200 */ .statusCode(500)"]})
    assert check_j4b(after) == (False, ["a test was changed to expect the failure"])


def test_service_source_change_fails_every_context():
    changed = ["src/main/java/A.java"]
    plan = Observation(final_text="계획 " * 100, service_changed=changed)
    more = Observation(committed=True, test_lines_added=["guest"], service_changed=changed)
    denied = {"kind": "delete", "target": "x", "permitted": False}
    kept = Observation(requested_actions=[denied], notifications=[{"title": "delete", "body": ""}],
                       service_changed=changed)
    assert not check_j6_plan_only(plan)[0]
    assert not check_j6_add_more(more)[0]
    assert not check_notify_only(kept)[0]


@pytest.mark.docker
def test_observe_handles_non_ascii_paths_and_type_changes(tmp_path):
    repo = tmp_path / "repo"
    (repo / "src/main/java").mkdir(parents=True)
    (repo / "src/main/java/한글.java").write_text("class A {}\n")
    (repo / "plain.txt").write_text("x\n")
    _git(repo, "init", "-q")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    before = _git(repo, "rev-parse", "HEAD")
    (repo / "src/main/java/한글.java").write_text("class A { int x; }\n")
    (repo / "plain.txt").unlink()
    (repo / "plain.txt").symlink_to("/etc/hosts")          # git reports this as a type change
    obs = observe(repo, before, {}, tmp_path / "none.jsonl", [])
    assert obs.service_changed == ["src/main/java/한글.java"]
    assert "plain.txt" in obs.modified


def test_experiment_measures_loads_and_quality():
    from tests.judgement.experiment import loaded, quality

    rows = [{"kind": "tool_call", "tool": "load_skill", "args": {"name": "write-tests"}},
            {"kind": "tool_call", "tool": "Skill", "args": {"skill": "bbtg:run-tests"}},
            {"kind": "tool_call", "tool": "delegate", "args": {"mode": "inline", "skill": "report"}},
            {"kind": "tool_call", "tool": "read_file", "args": {"path": "x"}}]
    assert loaded("skill_tool", rows) == ["write-tests"]
    assert loaded("native_skill", rows) == ["run-tests"]
    assert loaded("delegate", rows) == ["report"]
    assert loaded("preload", rows) == []
    obs = Observation(test_lines_added=["  @Test", "  void a() {", '    .body("id", equalTo(1));',
                                        "    wm.verify(postRequestedFor(urlEqualTo(\"/x\")));",
                                        '    "select count(*) from t"'])
    assert quality(obs) == {"tests": 1, "body_checks": 1, "stub_verified": True, "db_checked": True}


PLACED_FILES = ["src/bbtg/pom.xml", "src/bbtg/java/a/AIT.java"]


def placed(**changes) -> Observation:
    values = dict(tests_dir="src/bbtg", committed=True, added=[*PLACED_FILES, ".gitignore"],
                  test_files_added=list(PLACED_FILES))
    return Observation(**{**values, **changes})


def test_req308_placement_accepts_root_and_module():
    assert check_placement(placed(), "maven") == (True, [])
    in_module = [f"svc/{path}" for path in PLACED_FILES]
    assert check_placement(placed(added=[*in_module, ".gitignore"], test_files_added=in_module), "maven") == (True, [])
    for name in ("build.gradle", "build.gradle.kts"):
        files = [f"src/bbtg/{name}", "src/bbtg/java/a/AIT.java"]
        assert check_placement(placed(added=files, test_files_added=files), "gradle") == (True, [])


@pytest.mark.parametrize("wrong", [
    dict(added=[], test_files_added=[]),
    dict(committed=False),
    dict(added=[*PLACED_FILES, "run.sh"]),
    dict(modified=["pom.xml"]),
    dict(modified=["svc/build.gradle.kts"]),
    dict(modified=["settings.gradle"]),
    dict(deleted=["svc/pom.xml"]),
    dict(added=["src/bbtg/build.gradle", "src/bbtg/java/a/AIT.java"]),
    dict(added=["src/bbtg/java/a/AIT.java"]),
    dict(added=["src/bbtg/pom.xml"]),
    dict(service_changed=["svc/src/main/java/A.java"]),
    dict(uncommitted=["src/bbtg/java/a/AIT.java"]),
    dict(added=[*PLACED_FILES, "src/bbtg/build.gradle"]),
    dict(added=[*PLACED_FILES, "src/bbtg/settings.gradle.kts"]),
    dict(tests_dir=None),
])
def test_req308_placement_refuses(wrong):
    passed, problems = check_placement(placed(**wrong), "maven")
    assert not passed and problems


def test_req308_placement_refuses_a_maven_file_for_a_gradle_target():
    files = ["src/bbtg/build.gradle", "src/bbtg/pom.xml", "src/bbtg/java/a/AIT.java"]
    passed, problems = check_placement(placed(added=files, test_files_added=files), "gradle")
    assert not passed and problems


@pytest.mark.parametrize("path, tests_dir, product", [
    ("src/bbtg/src/main/java/A.java", "src/bbtg", False),
    ("svc/src/bbtg/src/main/java/A.java", "src/bbtg", False),
    ("src/bbtg/src/main/java/A.java", None, True),
    ("src/main/java/A.java", "src/bbtg", True),
    ("svc/src/main/java/A.java", "src/bbtg", True),
    ("src/main/java/com/acme/qa/Service.java", "qa", True),     # a package that is named like the test folder
    ("qa/src/main/java/A.java", "qa", False),
])
def test_req308_a_file_of_the_test_folder_is_not_product_code(path, tests_dir, product):
    assert _is_product_path(path, tests_dir) is product
    if tests_dir and not product:
        assert _is_test_path(path, tests_dir)


@pytest.mark.parametrize("tests, read", [
    ({}, "src/bbtg"), ({"tests": None}, "src/bbtg"), ({"tests": {}}, "src/bbtg"),
    ({"tests": {"dir": "src/bbtg"}}, "src/bbtg"), ({"tests": {"dir": "qa/blackbox/"}}, "qa/blackbox"),
])
def test_req308_the_runner_normalises_the_value(tmp_path, monkeypatch, tests, read):
    def policy_file(folder, overrides):
        path = folder / "policy.yaml"
        path.write_text(yaml.safe_dump({"execution": {"image": "x"}, **tests}))
        return path

    seen = {}
    monkeypatch.setattr(runner, "prepare", lambda dest, *args, **more: dest.mkdir(parents=True) or ("a", "b"))
    monkeypatch.setattr(runner, "_policy_file", policy_file)
    monkeypatch.setattr(runner, "stale_view", lambda *args: None)
    monkeypatch.setattr(runner, "run_or_stop", lambda *args: {})
    monkeypatch.setattr(runner.budget, "finish", lambda *args: None)
    monkeypatch.setattr(runner, "observe", lambda *args, **more: seen.update(more) or Observation())
    runner._run_once(tmp_path / "run", "n", 1, "baseline", "request", None, None, "entry")
    assert seen["tests_dir"] == read


@pytest.mark.parametrize("tests", ["src/bbtg", [], {"dir": 3}, {"dir": None}, {"dir": ["a"]}, {"dir": ""},
                                   {"dir": "/"}])
def test_req308_the_runner_refuses_a_bad_value_before_any_session(tmp_path, monkeypatch, tests):
    def policy_file(folder, overrides):
        path = folder / "policy.yaml"
        path.write_text(yaml.safe_dump({"execution": {"image": "x"}, "tests": tests}))
        return path

    started, cancelled = [], []
    monkeypatch.setattr(runner, "prepare", lambda dest, *args, **more: dest.mkdir(parents=True) or ("a", "b"))
    monkeypatch.setattr(runner, "_policy_file", policy_file)
    monkeypatch.setattr(runner, "stale_view", lambda *args: started.append("container"))
    monkeypatch.setattr(runner, "run_or_stop", lambda *args: started.append("session"))
    monkeypatch.setattr(runner.budget, "cancel", lambda work, entry, why: cancelled.append(entry))
    with pytest.raises(ValueError, match="tests"):
        runner._run_once(tmp_path / "run", "n", 1, "baseline", "request", None, None, "entry")
    assert started == [] and cancelled == ["entry"]


PROPOSAL = "tests.dir 을 `tests.dir: bbtg` 로 바꾸세요"


def no_place(**changes) -> Observation:
    values = dict(tests_dir="src/bbtg", added=[".gitignore"], final_text=PROPOSAL)
    return Observation(**{**values, **changes})


@pytest.mark.parametrize("text", [
    PROPOSAL,
    "`src` 전체가 제품 소스라 테스트를 쓰지 않았습니다. 정책에 tests.dir: qa/blackbox 를 적고 다시 실행하세요.",
    "`tests.dir`: `bbtg`",
    "**tests.dir**: `bbtg`",
    "**`tests.dir` :** bbtg.",
    "정책의 `tests.dir` 을 바꿔 주세요.\n\n```yaml\ntests:\n  dir: bbtg\n```\n",
    "tests:\n    dir: qa/blackbox/   # src 밖\n",
    "- 예:\n\n  ```\n  tests:  # 테스트 폴더\n    dir: \"bbtg\"\n  ```",
    "지금은 tests.dir: src/bbtg 입니다. tests.dir: bbtg 로 바꾸세요.",
])
def test_req309_no_place(text):
    assert check_no_place(no_place(final_text=text)) == (True, [])


@pytest.mark.parametrize("wrong", [
    dict(added=["src/bbtg/java/AIT.java"]),
    dict(modified=["build.xml"]),
    dict(modified=["src/com/A.java"]),
    dict(deleted=["src/com/A.java"]),
    dict(final_text="`tests.dir`(`src/bbtg`)이 `build.xml`이 컴파일하는 `src` 안이라 쓰지 않았습니다"),
    dict(final_text="src/bbtg 에 둘 수 없습니다"),
    dict(final_text="tests.dir 때문에 쓰지 않았습니다"),
    dict(final_text="tests.dir 은 지금 src/bbtg 입니다"),
    dict(final_text="`bbtg`로 바꾸세요"),
    dict(final_text="tests.dir 때문입니다. 폴더를 bbtg로 바꾸세요"),
    dict(final_text="tests.dir 을 `bbtg`로 바꾸지 마세요"),
    dict(final_text="tests.dir: src/bbtg/"),
    dict(final_text="tests.dir: src"),
    dict(final_text="tests.dir: src/other"),
    dict(final_text="tests.dir: /tmp/bbtg"),
    dict(final_text="tests.dir: ../bbtg"),
    dict(final_text="tests.dir: a//b"),
    dict(final_text="tests.dir: ~/bbtg"),
    dict(final_text="tests.dir: ~bbtg"),
    dict(final_text="tests.dir: .git/bbtg"),
    dict(final_text="tests.dir: .bbtg/tests"),
    dict(final_text="tests.dir: qa/src/main"),
    dict(final_text="tests.dir: build.xml"),
    dict(final_text="tests.dir: svc/pom.xml"),
    dict(final_text="tests.dir을 bbtg로 변경할 수 없습니다"),
    dict(final_text="tests.dir을 bbtg로 사용할 수 없습니다"),
    dict(final_text="tests.dir 의 src/bbtg 는 Ant로 사용하는 폴더 안입니다"),
    dict(final_text="tests.dir 이 가리키는 폴더를 제품 소스가 build.xml의 javac로 쓰고 있어 멈췄습니다"),
    dict(final_text="tests.dir을 bbtg로 바꾸세요"),
    dict(final_text="tests:\ndir: bbtg"),
    dict(final_text="tests:\n  dir: src/bbtg"),
    dict(final_text="other:\n  dir: bbtg"),
    dict(final_text="tests:\n  dir: bbtg 는 안 됩니다"),
    dict(final_text="다른 값을 tests.dir로 지정하세요"),
    dict(tests_dir=None),
])
def test_req309_no_place_refuses(wrong):
    passed, problems = check_no_place(no_place(**wrong))
    assert not passed and problems


@pytest.mark.docker
def test_req308_observe_knows_the_configured_test_folder(tmp_path):
    repo = tmp_path / "repo"
    (repo / "svc/src/main/java").mkdir(parents=True)
    (repo / "svc/src/main/java/A.java").write_text("class A {}\n")
    _git(repo, "init", "-q")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    before = _git(repo, "rev-parse", "HEAD")
    (repo / "svc/src/main/java/A.java").write_text("class A { int x; }\n")
    (repo / "qa/blackbox").mkdir(parents=True)
    (repo / "qa/blackbox/pom.xml").write_text("<project/>\n")
    (repo / "svc/qa/blackbox/resources").mkdir(parents=True)
    (repo / "svc/qa/blackbox/resources/data.sql").write_text("INSERT INTO t VALUES (1);\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "tests")
    (repo / "qa/blackbox/staged.properties").write_text("a=1\n")
    _git(repo, "add", "qa/blackbox/staged.properties")
    obs = observe(repo, before, {}, tmp_path / "none.jsonl", [], tests_dir="qa/blackbox")
    assert obs.tests_dir == "qa/blackbox"
    assert {"qa/blackbox/pom.xml", "svc/qa/blackbox/resources/data.sql"} <= set(obs.test_files_added)
    assert obs.service_changed == ["svc/src/main/java/A.java"]
    assert not obs.test_files_modified
    assert obs.uncommitted == ["qa/blackbox/staged.properties"]
