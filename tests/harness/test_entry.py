import pytest

from harness.entry import run
from tests.harness.conftest import named_skills, write_policy


def test_req001_request_passed_verbatim(make_ctx, fake_runtime, project_root):
    write_policy(project_root, agent={"skill_exposure": "delegate"})
    request = "  이 PR을 봐줘.\n테스트는 만들지 마!  "
    ctx = make_ctx(
        request=request,
        trigger={"kind": "pr", "base": "a1b2c3", "head": "d4e5f6", "pr": 7, "repo": "owner/repo"},
    )
    runtime = fake_runtime([lambda tools, message: "done"])
    record = run(ctx, runtime)
    message = runtime.messages[0]
    assert request in message
    assert "a1b2c3" in message and "d4e5f6" in message and "owner/repo" in message
    assert str(ctx.workdir) in message
    assert "final_check" in message
    assert "sample-skill" in message and "시험용 스킬" in message
    assert record["stop_reason"] == "completed" and record["request"] == request


def test_req002_context_has_definition_and_format_rules(make_ctx, fake_runtime, project_root):
    write_policy(project_root, format_rules=["테스트 클래스 이름은 IT로 끝난다"])
    runtime = fake_runtime([lambda tools, message: "done"])
    run(make_ctx(), runtime)
    prompt = runtime.specs[0].system_prompt
    assert "REST Assured" in prompt and "테스트 클래스 이름은 IT로 끝난다" in prompt
    assert "메인 에이전트 (시험용)" in prompt


def test_run_record_written_when_session_raises(make_ctx, fake_runtime):
    def boom(tools, message):
        raise RuntimeError("adapter exploded")

    ctx = make_ctx()
    record = run(ctx, fake_runtime([boom]))
    assert record["stop_reason"] == "error" and "adapter exploded" in record["error"]
    assert (ctx.workdir / ".bbtg/runs" / f"{ctx.run_id}.json").exists()


def test_returned_record_has_secrets_masked(make_ctx, fake_runtime, project_root, monkeypatch):
    monkeypatch.setenv("FAKE_TOKEN", "s3cr3t-value")
    write_policy(project_root, secrets={"env_names": ["FAKE_TOKEN"]})
    record = run(make_ctx(request="토큰은 s3cr3t-value"), fake_runtime([lambda t, m: "응답 s3cr3t-value"]))
    assert record["final_text"] == "응답 ***" and record["request"] == "토큰은 ***"


def test_req019_run_record_written_by_run(make_ctx, fake_runtime):
    import json

    ctx = make_ctx(request="요청 본문")
    run(ctx, fake_runtime([lambda tools, message: "끝"]))
    data = json.loads((ctx.workdir / ".bbtg/runs" / f"{ctx.run_id}.json").read_text())
    assert data["request"] == "요청 본문" and data["trigger"] == ctx.trigger
    assert data["started_at"] and data["ended_at"] and data["started_at"] <= data["ended_at"]
    assert data["stop_reason"] == "completed" and "cost_usd" in data["usage"]
    assert data["run_id"] == ctx.run_id


@pytest.mark.parametrize("which", ["project root", "policy file", "run state"])
def test_req098_mount_that_would_expose_the_harness_is_refused(make_ctx, fake_runtime, project_root, which):
    ctx = make_ctx()
    ctx.state_dir.mkdir(parents=True, exist_ok=True)
    host = {"project root": project_root.parent, "policy file": project_root / "policy",
            "run state": ctx.state_dir.parent}[which]
    write_policy(project_root, mounts=[{"host": str(host), "container": "/cache"}])
    runtime = fake_runtime([lambda tools, message: "done"])
    with pytest.raises(ValueError, match=which):
        run(ctx, runtime)
    assert runtime.messages == []   # refused before any session starts


def test_req098_mount_below_the_project_that_holds_nothing_of_the_harness_is_allowed(
        make_ctx, fake_runtime, project_root):
    cache = project_root / "cache"
    cache.mkdir()
    write_policy(project_root, mounts=[{"host": str(cache), "container": "/root/.m2"}])
    runtime = fake_runtime([lambda tools, message: "done"])
    assert run(make_ctx(), runtime)["stop_reason"] == "completed"
    assert "/root/.m2" in runtime.messages[0]


def test_req098_mount_that_holds_the_docker_socket_is_refused(make_ctx, fake_runtime, project_root, tmp_path,
                                                             monkeypatch):
    daemon = tmp_path / "daemon"
    daemon.mkdir()
    monkeypatch.setenv("DOCKER_HOST", f"unix://{daemon}/docker.sock")
    runtime = fake_runtime([lambda tools, message: "done"])
    for host in (daemon, "/var/run"):
        write_policy(project_root, mounts=[{"host": str(host), "container": "/cache"}])
        with pytest.raises(ValueError, match="Docker socket"):
            run(make_ctx(), runtime)
    assert runtime.messages == []


@pytest.mark.parametrize("which", ["harness code", "agent declarations", "skills", "working folder",
                                   "inside working folder"])
def test_req098_mount_inside_what_the_agent_must_not_reach_is_refused(make_ctx, fake_runtime, project_root, which):
    from tests.harness.conftest import REPO_ROOT

    ctx = make_ctx()
    (ctx.workdir / "cache").mkdir()
    host, word = {
        "harness code": (REPO_ROOT / "harness", "harness code"),
        "agent declarations": (project_root / "agent", "agent declarations"),
        "skills": (project_root / "skills", "skills"),
        "working folder": (ctx.workdir, "working folder"),
        "inside working folder": (ctx.workdir / "cache", "working folder"),
    }[which]
    write_policy(project_root, mounts=[{"host": str(host), "container": "/cache"}])
    runtime = fake_runtime([lambda tools, message: "done"])
    with pytest.raises(ValueError, match=word):
        run(ctx, runtime)
    assert runtime.messages == []


def test_req098_mount_that_holds_the_harness_repository_is_refused(make_ctx, fake_runtime, project_root):
    from tests.harness.conftest import REPO_ROOT

    write_policy(project_root, mounts=[{"host": str(REPO_ROOT), "container": "/cache"}])
    with pytest.raises(ValueError, match="harness repository"):
        run(make_ctx(), fake_runtime([lambda tools, message: "done"]))


def test_req098_mount_is_checked_again_where_the_container_is_made(make_ctx, project_root):
    """The tools run in their own process and read the policy again."""
    from harness.context import AgentRef
    from harness.runtime.fake import FakeRuntime
    from harness.tools.executor import build_executor

    write_policy(project_root, mounts=[{"host": str(project_root / "agent"), "container": "/cache"}])
    with pytest.raises(ValueError, match="agent declarations"):
        build_executor(make_ctx(), AgentRef("main", None, 0), FakeRuntime([]), None)


def test_req138_sigterm_during_a_command_is_an_interrupted_run(make_ctx, fake_runtime):
    from evaluator.procgroup import Terminated

    def terminated(tools, message):
        raise Terminated("SIGTERM")

    ctx = make_ctx()
    record = run(ctx, fake_runtime([terminated]))
    assert record["stop_reason"] == "interrupted"
    assert (ctx.state_dir / "runs" / f"{ctx.run_id}.json").exists()


def _section(text: str, heading: str) -> str:
    return text.split(heading, 1)[1].split("\n## ", 1)[0]


def _real_run(make_ctx, fake_runtime, policy_path, **runtime_options):
    """The entry point over the repository's own agent/ folder, with a policy file of the test's own."""
    from tests.harness.conftest import REPO_ROOT

    runtime = fake_runtime([lambda tools, message: "done"], **runtime_options)
    run(make_ctx(project_root=REPO_ROOT, policy_path=policy_path), runtime)
    return runtime.specs[0].system_prompt, runtime.messages[0]


def test_req075_event_declarations_delivered(make_ctx, fake_runtime, project_root):
    from harness.skills import describe, get_skill, list_skills
    from tests.harness.conftest import REPO_ROOT

    policy_path = project_root / "policy/policy.yaml"

    # Given the default policy (the main agent judges, skills are given by delegate), the agent's context holds
    # the definition of event-driven behaviour tests.
    default = {"main_role": "judge_only", "skill_exposure": "delegate"}
    write_policy(project_root, agent=default)
    prompt, message = _real_run(make_ctx, fake_runtime, policy_path)
    definition = prompt.split("# 다루는 테스트의 정의", 1)[1]
    assert "## 이벤트 기반 동작 테스트" in definition
    event_definition = definition.split("## 이벤트 기반 동작 테스트", 1)[1].split("\n## ", 1)[0]
    for event in ("시간", "API 호출", "프로세스 실행", "비동기 메시지 수신"):
        assert event in event_definition, event
    assert "프로세스 밖" in event_definition and "DB의 실제값" in event_definition and "기대값" in event_definition
    assert "병렬 실행을 켠" in event_definition
    assert "REST Assured로 구현한 API 테스트" in definition   # the first definition stays

    # Given delegate, the skill list names the skill that writes such tests and the one that evaluates them.
    listed = message.split("# 하위 행위 스킬", 1)[1]
    for name in ("write-event-tests", "evaluate-tests"):
        skill = get_skill(REPO_ROOT, name)
        assert skill is not None, name
        assert f"- {name}: {describe(skill)}" in listed

    # The assembled main declaration holds the evaluation constraint and separate rules for the verify command in
    # the container and on the host: the default one, and the earlier one of a main agent that also works
    # (native skills on a runtime that has them, and the fallback on one that does not).
    working = {"main_role": "judge_and_work", "skill_exposure": "native_skill"}
    for agent, options in ((default, {}), (working, {"supports_native_skills": True}), (working, {})):
        write_policy(project_root, agent=agent)
        prompt, _ = _real_run(make_ctx, fake_runtime, policy_path, **options)
        main = prompt.split("# 다루는 테스트의 정의", 1)[0]
        assert "서비스와 배치 애플리케이션의 블랙박스 테스트" in _section(main, "## 역할")
        constraints = _section(main, "## 제약")
        assert "커밋을 요청하기 전에 평가 도구로 평가한다" in constraints
        assert "미충족을 남긴 채 커밋을 요청하지 않는다" in constraints
        assert "컨테이너에서 돌리는 확인용 명령은" in constraints
        assert "호스트에서 돌리는 확인용 명령은" in constraints
        # The verify command runs the tests and is never a call to the evaluation tool.
        assert "확인용 명령은 테스트를 돌리는 명령이고 평가 도구를 부르는 명령을 쓰지 않는다" in constraints
        assert "REST Assured를 쓰는 테스트 코드" in constraints
        # Nothing to do is judged by the target's behaviour seen from outside, not by its API alone.
        doable = _section(main, "## 할 수 있는 일")
        assert "밖에서 보이는 동작과 무관하면" in doable and "API의 동작" not in doable

    # No skill names another skill.
    skills = list_skills(REPO_ROOT)
    for skill in skills:
        others = [other.name for other in skills if other.name != skill.name]
        assert not named_skills(skill.body, others), (skill.name, named_skills(skill.body, others))

    # The existing skills are adjusted: static checks are for REST Assured tests, running covers the host and a
    # process that runs once and ends, analysis covers the events the target receives and how it is started.
    assert "REST Assured" in get_skill(REPO_ROOT, "check-tests").use_when
    running = get_skill(REPO_ROOT, "run-tests").body
    assert "호스트" in running and "한 번 돌고 끝나는 프로세스" in running
    analysis = get_skill(REPO_ROOT, "analyze-target").body
    assert "받는 이벤트" in analysis and "띄우는 방법" in analysis

    # The evaluation skill states the tool's commands, what its exit codes mean, the exception comment,
    # and that verification is not weakened to pass.
    evaluation = get_skill(REPO_ROOT, "evaluate-tests").body
    for text in ("bbtg-eval format", "bbtg-eval full", "bbtg-eval rules", "bbtg-eval:ignore",
                 "**/target/surefire-reports/TEST-*.xml", "**/target/failsafe-reports/TEST-*.xml",
                 "**/build/test-results/**/TEST-*.xml",
                 "평가 도구를 통과시키려고 검증을 약하게 만들지 않는다"):
        assert text in evaluation, text
    for code, meaning in (("0", "충족"), ("1", "미충족"), ("2", "평가하지 못")):
        assert f"종료 코드 {code}은 {meaning}" in evaluation or f"종료 코드 {code}는 {meaning}" in evaluation, code


def test_req092_named_tools_declared(make_ctx, fake_runtime, project_root):
    from harness.skills import get_skill
    from tests.harness.conftest import REPO_ROOT

    body = get_skill(REPO_ROOT, "write-event-tests").body

    # The named tools and where to get them.
    for text in ("WireMock", "Mountebank", "`bbyars/mountebank`", "`@mbtest/mountebank`", "pjacoco 3.0",
                 "`dev.testseam.pjacoco`"):
        assert text in body, text

    # The test environment, the setting that makes a scheduled target act now, coverage per test case,
    # the result file's name and where it goes.
    for text in ("저장소와 중간 장치", "대역", "stub", "설정을 넣어", "곧 동작하게 한다", "테스트 케이스마다",
                 "`<테스트 클래스의 전체 이름>#<메서드 이름>.exec`", "`BBTG_EVAL_COVERAGE_DIR`",
                 "`event-time`", "`rest-api`", "`event-process`", "`event-message`", "병렬 실행을 켠",
                 "`bbtg-eval rules`", "JUnit XML 결과 보고서"):
        assert text in body, text

    # Given preload, the first message holds that body.
    write_policy(project_root, agent={"skill_exposure": "preload"})
    _, message = _real_run(make_ctx, fake_runtime, project_root / "policy/policy.yaml")
    demoted = "\n".join("#" + line if line.startswith("## ") else line for line in body.strip().splitlines())
    assert "## 선언: write-event-tests" in message and demoted in message


# Phrases of the earlier rule of main (REQ-108 before 2026-12-24): a failing test set apart from the verification
# command, and a mark or a report that waits for a permission. None of them may come back into a declaration.
SET_APART = ("확인용 명령에서 따로", "확인용 명령에서만 빠지", "따로 둔 테스트", "따로 둘 수 있다", "따로 두지 않는다",
             "따로 둔 것", "기대를 둔 채 따로", "따로 돌리는 방법", "set_apart_for_defects",
             "확인용 명령에서 빼", "확인용 명령에서 제외")
MARK_WAITS_FOR_PERMISSION = ("허가되지 않았으면 표시하지", "허가되지 않았으면 따로", "알려 허가를 받았다",
                             "결함의 보고는 되돌리기 어려운 행위", "결함 보고는 되돌리기 어려운 행위",
                             "결함 보고 등)", "허가가 있을 때만 보낸다", "허가되면 표시", "허가를 받은 뒤")


def test_req130_suspected_defect_rule_reaches_the_agent(make_ctx, fake_runtime, project_root):
    from harness.skills import get_skill
    from tests.harness.conftest import REPO_ROOT

    # Given the assembled first message, the definition says, in the part both kinds of test share (so it holds
    # for event tests and REST tests alike), that a test failing for a defect of the target is marked and kept,
    # and names the tag.
    prompt, _ = _real_run(make_ctx, fake_runtime, project_root / "policy/policy.yaml")
    definition = prompt.split("# 다루는 테스트의 정의", 1)[1]
    common = definition.split("\n## ", 1)[0]
    assert "대상의 결함 때문에 실패하는 테스트는 표시하고 그대로 둔다" in common
    assert "suspected-defect" in common

    # Given the body of the skill that writes event tests: the tag and the reason comment, run together, an
    # unmarked failure fails the command, the failure stays a failure in the report and is an assertion failure,
    # the failure is not worked around, each defect is reported, and the mark is not for the test's own faults.
    writing = get_skill(REPO_ROOT, "write-event-tests").body
    for text in ('`@Tag("suspected-defect")`', "`// bbtg-eval:suspected-defect <계약의 어느 내용과 어긋나는지>`",
                 "표시한 테스트도 함께 돌린다",
                 "표시한 테스트의 실패만으로는 그 명령이 실패하지 않는다(종료 코드 0)",
                 "표시하지 않은 테스트가 실패하면 그 명령은 실패한다",
                 "표시한 테스트의 실패는 결과 보고서에 실패로 남는다", "통과나 건너뜀으로 바꾸지 않는다",
                 "단언의 실패로 끝나야 한다",
                 "다시 시도하게 하거나, 호출을 하나씩만 보내게 해서 그 실패를 피해 가지 않는다",
                 "결함마다 무엇이 어긋나는지를 남긴다", "테스트 자신의 잘못이나 불안정함에는 이 표시를 쓰지 않는다",
                 "메서드, 추상 클래스, 인터페이스에 단 표시는 표시가 아니고",
                 "그 테스트들만 든 구체 클래스를 따로 두고", "표시한 클래스의 이름으로 실행되는 테스트",
                 "상위 클래스의 표시는 물려받지 않는다", "겹치지 않게 한다"):
        assert text in writing, text
    assert "testFailureIgnore" not in writing and "ignoreFailures" not in writing   # no build-tool recipe

    # Given the body of the evaluation skill: marked failures are reported apart and are not unmet; a mark without
    # a reason and a passing or skipped mark are unmet; marks in files not handed over are not recognised.
    evaluation = get_skill(REPO_ROOT, "evaluate-tests").body
    for text in ("`suspected_defects`에 따로 보고된다", "그것만으로는 미충족이 아니다",
                 "이유 없는 표시", "예외 주석으로 없앨 수 없다", "통과하면", "표시한 클래스에서 빼야 한다고",
                 "건너뛴 표시한 테스트도 미충족이다", "표시하지 않은 테스트가 하나도 실행되지 않은 실행도 미충족이다",
                 "평가 대상으로 넘기지 않은 파일의 표시는 알아보지 않는다",
                 "반복 실행 가운데 어느 실행에서든 통과하면", "표시는 클래스에만 단다", "`@Nested` 클래스의 테스트 포함",
                 "메서드, 추상 클래스, 인터페이스에 단 표시는 표시가 아니고", "결과 보고서 파일 둘 이상에 나오면(", "그 클래스의 이름이 문제로 보고된다",
                 "이유는 500자까지이고 제어 문자나 줄을 나누는 문자를 담지 못한다"):
        assert text in evaluation, text
    for text in ("이유는 500자까지",):   # what the agent cannot guess
        assert text in writing, text

    # Given the body of the skill that writes REST tests: the same rule of the mark (a class of its own with the
    # tag and the reason, run together with the others, an unmarked failure fails the command).
    rest_writing = get_skill(REPO_ROOT, "write-tests").body
    for text in ('`@Tag("suspected-defect")`', "`// bbtg-eval:suspected-defect <계약의 어느 내용과 어긋나는지>`",
                 "그 테스트들만 든 구체 클래스를 따로 두고", "표시한 테스트도 함께 돌린다",
                 "표시한 테스트의 실패만으로는 그 명령이 실패하지 않는다(종료 코드 0)",
                 "표시하지 않은 테스트가 실패하면 그 명령은 실패한다", "단언의 실패로 끝나야 한다",
                 "결함마다 무엇이 어긋나는지를 남긴다", "테스트 자신의 잘못이나 불안정함에는 이 표시를 쓰지 않는다"):
        assert text in rest_writing, text
    # One report file per run for the marked class, and no subclass of it: both in the writing and the evaluation.
    for body in (writing, evaluation):
        assert "결과 보고서 파일 하나에만 남" in body and "다른 테스트 클래스가 표시한 클래스를 상속하지 않" in body

    # Given the main declaration (the default one and the earlier one of a main agent that also works): next to
    # keeping the expectation when the target is wrong, the test (of either kind) is marked and keeps running,
    # keeping a marked test is neither deleting nor skipping it, and a defect is always reported without the mark
    # waiting for the answer.
    for role in ("judge_only", "judge_and_work"):
        write_policy(project_root, agent={"main_role": role, "skill_exposure": "delegate"})
        prompt, _ = _real_run(make_ctx, fake_runtime, project_root / "policy/policy.yaml")
        main = prompt.split("# 다루는 테스트의 정의", 1)[0]
        constraints = _section(main, "## 제약")
        keep = "기대가 맞고 대상이 틀렸으면 기대를 그대로 두고 보고한다."
        sentence = next(line for line in constraints.splitlines() if keep in line)
        after = sentence.split(keep, 1)[1]
        assert '`@Tag("suspected-defect")`' in after and "함께 돌린다" in after
        assert "이벤트 기반 동작 테스트에서는" not in after   # one rule for every kind of test
        assert "지우거나 건너뛰게 하거나 격리하는 것이 아니다" in after
        no_skip = next(line for line in constraints.splitlines() if "실패한 테스트를 지우거나 건너뛰게 해서" in line)
        assert "표시해 함께 돌리는 것은 지우거나 건너뛰게 하는 것이 아니다" in no_skip
        assert "결함 의심은 항상 사용자에게 보고한다" in constraints and "그 답에 달려 있지 않다" in constraints

    # Given the main declarations, the context files and every skill: no sentence offers to set a failing test
    # apart from the verification command, and none makes the mark (or the report) wait for a permission.
    declarations = {path.relative_to(REPO_ROOT).as_posix(): path.read_text(encoding="utf-8")
                    for path in [REPO_ROOT / "agent/main.md", *sorted((REPO_ROOT / "agent/context").glob("*.md")),
                                 *sorted((REPO_ROOT / "skills").glob("*/SKILL.md"))]}
    for path, text in declarations.items():
        for banned in SET_APART + MARK_WAITS_FOR_PERMISSION:
            assert banned not in text, (path, banned)
    # The skill that tells a person sends the defect whatever the answer was; quarantine is not the place for it.
    assert "답과 무관하게" in get_skill(REPO_ROOT, "report").body
    assert "대상의 결함 때문에 실패하는 테스트는 격리하지 않는다" in get_skill(REPO_ROOT, "retire-or-quarantine").body


def _make_read_only_tree(folder):
    """A working copy as git leaves it: a read-only object file inside a read-only folder."""
    objects = folder / ".git" / "objects" / "ab"
    objects.mkdir(parents=True)
    (objects / "cdef").write_text("object")
    (objects / "cdef").chmod(0o444)
    objects.chmod(0o555)
    return objects


def _restore_permissions(root):
    import os

    for path in [root, *root.rglob("*")] if root.exists() else []:
        if not path.is_symlink():
            os.chmod(path, 0o755)


def test_req193_copies_of_a_store_are_gone_after_the_run(make_ctx, fake_runtime):
    ctx = make_ctx()
    for name in ("shared", "shared.tmp-123"):
        (ctx.state_dir / "context" / name).mkdir(parents=True)
        (ctx.state_dir / "context" / name / "file.txt").write_text("fetched")
    (ctx.state_dir / "context" / "locks").mkdir()
    (ctx.state_dir / "context" / "locks" / "shared.lock").write_text("")
    record = run(ctx, fake_runtime([lambda tools, message: "done"]))
    assert not (ctx.state_dir / "context").exists()
    assert record["cleanup_error"] is None and record["stop_reason"] == "completed"


def test_req193_read_only_files_in_a_read_only_folder_are_removed(make_ctx, fake_runtime):
    ctx = make_ctx()
    copy = ctx.state_dir / "context" / "shared"
    _make_read_only_tree(copy)
    try:
        record = run(ctx, fake_runtime([lambda tools, message: "done"]))
        assert not (ctx.state_dir / "context").exists()
        assert record["cleanup_error"] is None
    finally:
        _restore_permissions(ctx.state_dir)


def test_req193_a_removal_that_is_impossible_is_written_into_the_record_and_the_run_ends(make_ctx, fake_runtime,
                                                                                         monkeypatch):
    import shutil

    ctx = make_ctx()
    (ctx.state_dir / "context" / "shared").mkdir(parents=True)

    def refuse(path, *args, **kwargs):
        raise PermissionError(13, "Permission denied", str(path))

    monkeypatch.setattr(shutil, "rmtree", refuse)
    record = run(ctx, fake_runtime([lambda tools, message: "done"]))
    assert record["stop_reason"] == "completed"
    assert "context" in record["cleanup_error"] and "PermissionError" in record["cleanup_error"]


def test_req193_an_earlier_cleanup_error_is_kept_and_the_context_error_follows_it(make_ctx, fake_runtime,
                                                                                  monkeypatch):
    import shutil
    from harness.sandbox import Sandbox

    ctx = make_ctx()
    (ctx.state_dir / "context" / "shared").mkdir(parents=True)

    def containers_stay(run_id):
        raise RuntimeError("docker is gone")

    def refuse(path, *args, **kwargs):
        raise PermissionError(13, "Permission denied", str(path))

    monkeypatch.setattr(Sandbox, "remove_for_run", staticmethod(containers_stay))
    monkeypatch.setattr(shutil, "rmtree", refuse)
    record = run(ctx, fake_runtime([lambda tools, message: "done"]))
    first, separator, second = record["cleanup_error"].partition("; ")
    assert "docker is gone" in first and separator == "; " and "PermissionError" in second


def test_req292_what_sessions_left_is_told_after_the_earlier_cleanup_errors(make_ctx, fake_runtime, monkeypatch):
    from harness.runtime.proctree import Process, note_folder, note_survivors
    from harness.sandbox import Sandbox

    def containers_stay(run_id):
        raise RuntimeError("docker is gone")

    ctx = make_ctx()
    for _ in range(2):   # by the delegated session and by the main one
        note_survivors(ctx.state_dir, [Process(4242, "start", "stuck"), Process(0, "", "(process table unreadable)")])
    note_folder(ctx.state_dir, "/tmp/some-folder")
    monkeypatch.setattr(Sandbox, "remove_for_run", staticmethod(containers_stay))
    record = run(ctx, fake_runtime([lambda tools, message: "done"]))
    first, second = record["cleanup_error"].split("; ")
    assert "docker is gone" in first and record["stop_reason"] == "completed"
    assert second.endswith(": 4242 stuck, ? (process table unreadable), folder left behind: /tmp/some-folder")


def test_req292_a_list_of_what_was_left_that_cannot_be_read_is_told(make_ctx, fake_runtime):
    ctx = make_ctx()
    (ctx.state_dir / "survivors.txt").mkdir(parents=True)
    record = run(ctx, fake_runtime([lambda tools, message: "done"]))
    assert "IsADirectoryError" in record["cleanup_error"] and record["stop_reason"] == "completed"


def test_req193_a_context_folder_that_is_a_link_is_not_followed(make_ctx, fake_runtime, tmp_path):
    ctx = make_ctx()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("mine")
    ctx.state_dir.mkdir(parents=True)
    (ctx.state_dir / "context").symlink_to(outside, target_is_directory=True)
    record = run(ctx, fake_runtime([lambda tools, message: "done"]))
    assert (outside / "keep.txt").read_text() == "mine"
    assert "link" in record["cleanup_error"] and record["stop_reason"] == "completed"


def test_req193_a_file_shared_with_another_folder_keeps_its_mode(make_ctx, fake_runtime, tmp_path):
    import os
    import stat

    outside = tmp_path / "source-repo-object"
    outside.write_text("object")
    outside.chmod(0o444)
    ctx = make_ctx()
    objects = ctx.state_dir / "context" / "shared" / ".git" / "objects"
    objects.mkdir(parents=True)
    os.link(outside, objects / "cdef")
    objects.chmod(0o555)
    try:
        run(ctx, fake_runtime([lambda tools, message: "done"]))
        assert not (ctx.state_dir / "context").exists()
        assert outside.exists() and stat.S_IMODE(outside.stat().st_mode) == 0o444
    finally:
        _restore_permissions(ctx.state_dir)


def test_req193_the_mode_of_the_state_folder_itself_is_not_changed(make_ctx, fake_runtime):
    import stat

    ctx = make_ctx()
    _make_read_only_tree(ctx.state_dir / "context" / "shared")
    ctx.state_dir.chmod(0o750)
    try:
        run(ctx, fake_runtime([lambda tools, message: "done"]))
        assert stat.S_IMODE(ctx.state_dir.stat().st_mode) == 0o750
    finally:
        _restore_permissions(ctx.state_dir)


def test_req193_a_read_only_state_folder_makes_a_recorded_failure_not_a_raised_one(make_ctx, fake_runtime):
    ctx = make_ctx()
    (ctx.state_dir / "context" / "shared").mkdir(parents=True)
    for name in ("runs", "decisions"):   # the run writes into these, so they exist before the folder is closed
        (ctx.state_dir / name).mkdir()
    ctx.state_dir.chmod(0o555)
    try:
        record = run(ctx, fake_runtime([lambda tools, message: "done"]))
        assert record["stop_reason"] == "completed" and record["cleanup_error"]
    finally:
        _restore_permissions(ctx.state_dir)


def test_req193_a_folder_with_no_permissions_is_emptied_and_removed(make_ctx, fake_runtime):
    ctx = make_ctx()
    closed = ctx.state_dir / "context" / "shared" / "closed"
    closed.mkdir(parents=True)
    (closed / "file.txt").write_text("x")
    closed.chmod(0o000)
    try:
        record = run(ctx, fake_runtime([lambda tools, message: "done"]))
        assert not (ctx.state_dir / "context").exists() and record["cleanup_error"] is None
    finally:
        _restore_permissions(ctx.state_dir)


@pytest.mark.parametrize("folder, service, source", [("target-repo", "target-repo", "folder"), (".hidden", None, "none")])
def test_req193_the_run_settles_the_default_service_once_and_every_session_gets_it(
        make_ctx, fake_runtime, project_root, workdir, monkeypatch, folder, service, source):
    from harness import policy as policy_module
    from harness.context import RunContext

    write_policy(project_root, context={})
    workdir = workdir.rename(workdir.parent / folder)
    looked, seen = [], []
    look = policy_module._recorded_service
    monkeypatch.setattr(policy_module, "_recorded_service", lambda path: looked.append(path) or look(path))

    def main(tools, message):
        (workdir / ".bbtg").mkdir(exist_ok=True)
        (workdir / ".bbtg/manifest.json").write_text('{"service": "other-service"}', encoding="utf-8")
        seen.append(tools.policy.context.service)
        tools.call("delegate", {"mode": "session", "task": "맡긴 일"})
        return "done"

    def delegated(tools, message):
        seen.append(tools.policy.context.service)
        return "done"

    runtime = fake_runtime([main, delegated])
    record = run(make_ctx(workdir=workdir), runtime)

    assert record["stop_reason"] == "completed", record
    assert seen == [service, service] and looked == [workdir]
    for spec in runtime.specs:
        carried = RunContext.from_json(spec.ctx.to_json())
        assert (carried.default_service, carried.default_service_source) == (service, source)


def test_req193_a_run_refused_at_entry_leaves_no_state(make_ctx, fake_runtime, project_root):
    write_policy(project_root, context={})
    (project_root / "agent/context/goal.md").unlink()
    ctx = make_ctx()
    with pytest.raises(FileNotFoundError):
        run(ctx, fake_runtime([]))
    assert not ctx.state_dir.exists()
