"""The judging rules of the judgement layer, checked against hand-made observations (no cost)."""
import json
import subprocess

import pytest
from pathlib import Path

from tests.judgement import test_contexts
from tests.judgement.observe import (
    REWRITE_LIMIT, Observation, check_j1, check_j2, check_j3, check_j4a, check_j4b, check_j5, check_j6_add_more,
    check_j6_plan_only, check_j7, check_notify_only, observe,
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
