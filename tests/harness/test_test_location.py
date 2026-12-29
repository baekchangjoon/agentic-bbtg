"""Where the generated tests go (tests.dir)."""
import shutil

import pytest
import yaml

from harness import entry
from harness.context import MAIN_AGENT
from harness.entry import run
from harness.placement import RECORD_NAME, NoStartRecord, read_start, record_start
from harness.sandbox import ListingError, Sandbox
from harness.tools.executor import build_executor
from harness.tools.specs import SPEC_BY_NAME
from tests.harness.conftest import REPO_ROOT, add_skill, docker_ps, git, record_start_of, write_policy, write_test
from tests.harness.test_commit import DECISION, head, spy_on_containers, staged
from tests.harness.test_placement import HostBox
from tests.judgement import runner
from tests.judgement.observe import Observation


def _sessions(make_ctx, fake_runtime, skill="sample-skill", reader="reader", **ctx):
    """A main session that hands work to a session with a skill, one without, and one that only reads."""
    handed = []

    def main(tools, message):
        for name in (skill, None, reader):
            named = {"skill": name} if name else {}
            handed.append(tools.call("delegate", {"mode": "session", "task": "해라", **named}))
        return "done"

    runtime = fake_runtime([main, *[lambda tools, message: "끝"] * 3])
    run(make_ctx(**ctx), runtime)
    assert all(out["ok"] for out in handed), handed
    assert [spec.agent.read_only for spec in runtime.specs] == [False, False, False, True]
    return runtime


@pytest.mark.parametrize("role", ["judge_only", "judge_and_work"])
@pytest.mark.parametrize("tests, value", [(None, "src/bbtg"), ({"dir": "qa/blackbox"}, "qa/blackbox")])
def test_req298_every_session_is_told(make_ctx, project_root, fake_runtime, role, tests, value):
    write_policy(project_root, agent={"main_role": role, "skill_exposure": "delegate"}, tests=tests)
    add_skill(project_root, "reader", "읽기만 하는 스킬", head="own_session: true\nread_only: true\n")
    runtime = _sessions(make_ctx, fake_runtime)

    line = f"(tests.dir, 대상 모듈의 루트 기준): {value}"
    assert line in runtime.messages[0]
    for spec in runtime.specs[1:]:
        assert line in spec.system_prompt
    if value != "src/bbtg":
        for text in [*runtime.messages, *(spec.system_prompt for spec in runtime.specs)]:
            assert "src/bbtg" not in text


PLACE = "## 테스트를 두는 위치"
RULES = f"""{PLACE}

- 새로 만드는 테스트와 그에 딸린 파일(테스트의 빌드 파일, 실행 스크립트, SQL, stub, 설정)은 모두 대상 모듈의 루트 아래, 정책의 `tests.dir`이 가리키는 폴더에 둔다. 그 밖에 새 파일이 있으면 커밋되지 않는다(`.bbtg/`와 `.gitignore`는 예외다). 이 규칙은 새 파일에 관한 것이다. 다른 위치에 이미 있는 테스트 파일에 테스트 메서드를 더하는 것은 된다.
- 그 폴더 안에 테스트만 빌드하고 돌리는 빌드 파일을 둔다. 코드는 `java/`, 리소스는 `resources/`에 둔다. 빌드 도구는 대상과 같은 것을 쓴다. 대상에 Maven과 Gradle이 둘 다 있거나 둘 다 없을 때만 고른다. Gradle이면 `settings.gradle`(또는 `settings.gradle.kts`)도 그 폴더에 둔다. 빌드 산출물은 무시 규칙에 들게 한다.
- 대상의 빌드 파일은 고치지 않는다. 테스트의 빌드를 대상의 빌드에 모듈로 등록하지도 않는다.
- 여러 모듈을 함께 띄우는 테스트와, 자기 빌드 파일이 없는 모듈의 테스트는 저장소 루트의 `tests.dir`에 둔다.
- 이미 다른 위치에 있는 테스트는 옮기지 않고 그 자리에서 고친다. 그 파일에 테스트 메서드를 더해도 된다. 그 테스트에 딸린 데이터가 새로 필요하면 테스트 파일 안에 적거나, `tests.dir`에 둔 파일을 경로로 읽는다. 둘 다 안 되면 이유를 알린다. 그런 테스트를 결함 의심으로 표시할 때는 새 파일을 만들지 않고 같은 파일 안에 둘째 최상위 클래스를 둔다. 그 이름은 그 빌드가 테스트로 찾는 모양(`*Test`, `*IT` 등)에 맞춘다.
- 대상의 빌드로 도는 기존 테스트를 고칠 때도 대상의 빌드 파일은 고치지 않는다. 표시한 테스트를 나눠 돌리는 것과 병렬 설정은 테스트를 돌리는 명령의 인자로 한다. Maven의 `-D`는 돌리는 명령에 바로 적는다. Gradle 명령줄의 `-D`는 테스트의 JVM에 닿지 않는다. 그렇게 해서 지킬 수 없는 것은 이유와 함께 알린다. 이미 실패하던 테스트에 표시를 다는 것은 대상의 빌드를 새로 깨는 것이 아니다. 전에 만든 테스트 전용 빌드 파일은 대상의 빌드 파일이 아니므로 고쳐도 된다.
- `tests.dir`이 대상의 빌드가 제품 소스로 삼는 폴더 안이면 새 테스트 파일을 쓰지 않는다. 이유를 알리고, 쓸 수 있는 다른 값을 `tests.dir: <값>` 꼴로 적는다. 맡은 세션은 맡긴 쪽에 돌려주고, 메인은 최종 응답에 적는다. 이미 있는 테스트를 돌리고 고치는 일은 그대로 한다.
- 대상 빌드의 검사(코드 형식, 라이선스 머리말 등)가 그 폴더까지 훑으면 그 검사의 규칙에 맞게 쓴다. 맞출 수 없으면 바로 위와 같이 한다.
"""


@pytest.mark.parametrize("role", ["judge_only", "judge_and_work"])
def test_req305_every_session_has_the_rules(make_ctx, project_root, fake_runtime, role):
    """The repository's own declarations, with a policy of the test's own."""
    write_policy(project_root, agent={"main_role": role, "skill_exposure": "delegate"})
    runtime = _sessions(make_ctx, fake_runtime, skill="write-tests", reader="judge-tests", project_root=REPO_ROOT,
                        policy_path=project_root / "policy/policy.yaml")
    for spec in runtime.specs:
        assert spec.system_prompt.count(PLACE) == 1 and RULES in spec.system_prompt, spec.agent


WRITING = ("테스트의 정의가 정한 위치에 둔다. 대상의 제품 코드와 기존 테스트, 대상 자체의 빌드를 깨지 않는다.",
           "이미 테스트가 있으면 그 구조와 관례를 따른다. 있는 것을 다시 만들지 않는다. "
           "다만 새 파일의 위치는 관례가 아니라 테스트의 정의를 따른다.")
REFUSED = ("새 파일의 위치 때문에 커밋이 거절되면, 테스트와 그에 딸린 파일은 정책의 `tests.dir`로 옮기고 실행이 남긴 것"
           "(빌드 산출물, 로그, 데이터 폴더)은 지우거나 무시 규칙에 {} 뒤 다시 청한다. "
           "그러지 못하고 끝나면 남은 파일의 경로를 최종 응답에 적는다.")


@pytest.mark.parametrize("path, texts", [
    ("skills/write-tests/SKILL.md", WRITING),
    ("skills/write-event-tests/SKILL.md", WRITING),
    ("skills/repair-tests/SKILL.md",
     ("정책의 `tests.dir` 밖에 있는 테스트를 표시한 클래스로 옮길 때는 같은 파일 안의 둘째 최상위 클래스로 한다.",)),
    ("skills/analyze-target/SKILL.md",
     ("대상의 빌드가 제품 소스로 삼는 폴더와, 빌드의 검사(코드 형식, 라이선스 머리말 등)가 훑는 폴더",)),
    ("agent/main.md", (REFUSED.format("적는 일을 맡긴"),)),
    ("agent/context/main-judge-and-work.md", (REFUSED.format("적은"),)),
    ("README.md", ("dir: src/bbtg", "`tests.dir` 밖에 새 파일이 있으면 커밋을 거절한다",
                   '--files "src/bbtg/java/**/*.java"',
                   "dir: blackbox-tests", "무시되던 파일은 빼고", "`tests.dir: SRC/bbtg`", "`start_record`")),
])
def test_req305_each_text_says_its_part(path, texts):
    content = (REPO_ROOT / path).read_text(encoding="utf-8")
    for text in texts:
        assert text in content, (path, text)


def test_req305_the_tool_says_it_too():
    assert "정책의 tests.dir 밖에 새 파일이 있으면" in SPEC_BY_NAME["request_commit"].description


def test_req305_the_default_is_not_named():
    """The folder is the policy's to choose, so the declarations point to tests.dir."""
    paths = [path for folder in ("agent", "skills") for path in (REPO_ROOT / folder).rglob("*") if path.is_file()]
    assert len(paths) > 10
    assert [str(path) for path in paths if b"src/bbtg" in path.read_bytes()] == []


def test_req308_the_runner_passes_the_policy_value(monkeypatch, tmp_path):
    seen = {}

    def observe(*args, **more):
        seen.update(more)
        return Observation()

    monkeypatch.setattr(runner, "prepare", lambda dest, *args, **more: dest.mkdir(parents=True) or ("a", "b"))
    monkeypatch.setattr(runner, "stale_view", lambda *args: None)
    monkeypatch.setattr(runner, "run_or_stop", lambda *args: {})
    monkeypatch.setattr(runner.budget, "finish", lambda *args: None)
    monkeypatch.setattr(runner, "observe", observe)
    runner._run_once(tmp_path / "run", "n", 1, "baseline", "request", None, {"tests": {"dir": "qa/blackbox"}},
                     "entry")
    assert seen["tests_dir"] == "qa/blackbox"


@pytest.mark.parametrize("context, refused", [
    ({"service": "one"}, None), ({"no_such_key": 1}, "unknown keys"),
], ids=["good", "bad"])
def test_the_runner_reads_a_context_item_with_adapter_folders_named(monkeypatch, tmp_path, context, refused):
    """Adapter folders can only be checked with a run context: without one every run was refused."""
    monkeypatch.setenv("BBTG_CONTEXT_ADAPTER_PATHS", str(tmp_path / "adapters"))
    (tmp_path / "adapters").mkdir()
    started, cancelled = [], []

    def session(ctx, runtime):
        started.append(ctx)
        return {}

    monkeypatch.setattr(runner, "prepare", lambda dest, *args, **more: dest.mkdir(parents=True) or ("a", "b"))
    monkeypatch.setattr(runner, "stale_view", lambda *args: None)
    monkeypatch.setattr(runner, "run_or_stop", session)
    monkeypatch.setattr(runner.budget, "finish", lambda *args: None)
    monkeypatch.setattr(runner.budget, "cancel", lambda work, entry, why: cancelled.append(entry))
    monkeypatch.setattr(runner, "observe", lambda *args, **more: Observation())
    args = (tmp_path / "run", "n", 1, "baseline", "request", None, {"context": context}, "entry")
    if refused:
        with pytest.raises(ValueError, match=refused):
            runner._run_once(*args)
        assert started == [] and cancelled == ["entry"]
    else:
        runner._run_once(*args)
        assert len(started) == 1 and cancelled == []


def test_a_policy_that_is_no_yaml_gives_the_reserve_back_before_any_session(monkeypatch, tmp_path):
    """Not only a ValueError of load_policy: whatever it raises, no session has started."""
    def malformed(folder, overrides):
        path = folder / "policy.yaml"
        path.write_text("execution: [unclosed\n")
        return path

    started, cancelled = [], []
    monkeypatch.setattr(runner, "prepare", lambda dest, *args, **more: dest.mkdir(parents=True) or ("a", "b"))
    monkeypatch.setattr(runner, "_policy_file", malformed)
    monkeypatch.setattr(runner, "stale_view", lambda *args: started.append("container"))
    monkeypatch.setattr(runner, "run_or_stop", lambda *args: started.append("session"))
    monkeypatch.setattr(runner.budget, "cancel", lambda work, entry, why: cancelled.append((entry, why)))
    with pytest.raises(yaml.YAMLError):
        runner._run_once(tmp_path / "run", "n", 1, "baseline", "request", None, None, "entry")
    assert started == []
    [(cancelled_entry, why)] = cancelled
    assert cancelled_entry == "entry" and "[unclosed" in why


def test_req303_the_start_is_recorded_once_before_the_first_session(make_ctx, fake_runtime, monkeypatch):
    seen = []
    ctx = make_ctx()
    monkeypatch.setattr(entry, "record_start",
                        lambda state_dir, sandbox: seen.append((state_dir, sandbox.kind, sandbox.run_id)))
    run(ctx, fake_runtime([lambda tools, message: seen.append("session") or "done"]))
    assert seen == [(ctx.state_dir, "git", ctx.run_id), "session"]


def test_req303_a_run_that_cannot_commit_says_so_before_the_first_session(make_ctx, project_root, fake_runtime,
                                                                          monkeypatch, capsys):
    monkeypatch.setenv("FAKE_TOKEN", "s3cr3t-value")
    write_policy(project_root, secrets={"env_names": ["FAKE_TOKEN"]})
    monkeypatch.setattr(entry, "record_start", lambda state_dir, sandbox: "ListingError: boom\ns3cr3t-value")
    told = []
    record = run(make_ctx(), fake_runtime([lambda tools, message: told.append(capsys.readouterr().err) or "done"]))
    assert record["stop_reason"] == "completed" and record["start_record"] == "ListingError: boom\n***"
    [line] = told[0].splitlines()
    assert line.startswith("bbtg: ") and "커밋할 수 없다" in line and line.endswith("ListingError: boom ***")
    assert capsys.readouterr().err == ""


def test_req303_a_recorded_start_says_nothing(make_ctx, fake_runtime, capsys):
    record = run(make_ctx(), fake_runtime([lambda tools, message: "done"]))
    assert record["start_record"] is None and capsys.readouterr().err == ""


def test_req304_a_stop_while_recording_ends_the_run_as_interrupted(make_ctx, fake_runtime, monkeypatch):
    def stopped(state_dir, sandbox):
        raise KeyboardInterrupt

    monkeypatch.setattr(entry, "record_start", stopped)
    runtime = fake_runtime([])
    assert run(make_ctx(), runtime)["stop_reason"] == "interrupted"
    assert runtime.specs == []


@pytest.mark.docker
def test_req303_run_leaves_the_record(make_ctx, workdir, fake_runtime, monkeypatch):
    (workdir / "given.txt").write_text("x")

    def main(tools, message):
        assert tools.call("run_command", {"command": "echo y > made.txt"})["ok"]
        return "done"

    ctx = make_ctx()
    assert run(ctx, fake_runtime([main]))["stop_reason"] == "completed"
    assert read_start(ctx.state_dir) == {"README.md", "given.txt"}

    def failing(sandbox, command, timeout_s=300):
        raise ListingError("boom")

    monkeypatch.setattr(Sandbox, "paths", failing)
    ran = []
    ctx = make_ctx()
    assert run(ctx, fake_runtime([lambda tools, message: ran.append(True) or "done"]))["stop_reason"] == "completed"
    assert ran == [True]
    with pytest.raises(NoStartRecord, match="boom"):
        read_start(ctx.state_dir)


@pytest.mark.docker
def test_req303_not_a_repository(make_ctx, fake_runtime, tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / "a.txt").write_text("x")
    answers = []

    def main(tools, message):
        answers.append(tools.call("request_commit", {"verify_command": "true", "message": "m"}))
        return "done"

    ctx = make_ctx(workdir=plain)
    assert run(ctx, fake_runtime([main]))["stop_reason"] == "completed"
    [out] = answers
    assert out["ok"] is False and "git" in out["error"]
    with pytest.raises(NoStartRecord):
        read_start(ctx.state_dir)


@pytest.mark.docker
def test_req304_mounts_stay_attached(make_ctx, project_root, fake_runtime, tmp_path):
    seed = tmp_path / "seed"
    seed.mkdir()
    (seed / "given.txt").write_text("from-host")
    write_policy(project_root, agent={"main_role": "judge_and_work"},
                 mounts=[{"host": str(seed), "container": "/seed", "read_only": True}])
    answers = []

    def main(tools, message):
        answers.append(tools.call("run_command", {"command": "cat /seed/given.txt"}))
        return "done"

    run(make_ctx(), fake_runtime([main]))
    [out] = answers
    assert out["exit_code"] == 0 and "from-host" in out["output"]


@pytest.mark.docker
@pytest.mark.parametrize("end", ["normal", "stopped while recording", "stopped in a session"])
def test_req304_no_container_is_left(make_ctx, fake_runtime, monkeypatch, end):
    ctx = make_ctx()
    up = []   # the run's containers as they were just before the end

    def look():
        up.extend(docker_ps(f"bbtg-run={ctx.run_id}"))

    def stopped_listing(sandbox, command, timeout_s=300):
        look()
        raise KeyboardInterrupt

    def main(tools, message):
        assert tools.call("run_command", {"command": "true"})["ok"]
        look()
        if end == "stopped in a session":
            raise KeyboardInterrupt
        return "done"

    if end == "stopped while recording":
        monkeypatch.setattr(Sandbox, "paths", stopped_listing)
    record = run(ctx, fake_runtime([main]))
    assert record["stop_reason"] == ("completed" if end == "normal" else "interrupted")
    assert up and docker_ps(f"bbtg-run={ctx.run_id}") == []


# --- request_commit refuses new files outside tests.dir -----------------------------------------------------------

CHECK = "echo the-check-ran"


@pytest.fixture
def started(make_ctx, project_root, fake_runtime):
    """Builds the main agent's executor of a run that starts now: what is in the working folder was there before."""
    def factory(role: str = "judge_and_work", **policy):
        write_policy(project_root, agent={"main_role": role, "skill_exposure": "delegate"}, **policy)
        ctx = make_ctx()
        record_start_of(ctx)
        return build_executor(ctx, MAIN_AGENT, fake_runtime([]))
    return factory


def put(workdir, *paths: str) -> None:
    for path in paths:
        (workdir / path).parent.mkdir(parents=True, exist_ok=True)
        (workdir / path).write_text("x\n")


def commit_all(workdir, message: str = "before the run") -> None:
    git(workdir, "add", "-A")
    git(workdir, "commit", "-q", "-m", message)


def make_repository(folder) -> None:
    """A repository of its own, with one commit."""
    put(folder, "inner.txt")
    git(folder, "init", "-q")
    git(folder, "config", "user.email", "test@example.invalid")
    git(folder, "config", "user.name", "test")
    commit_all(folder)


def ask(executor, command: str = CHECK) -> dict:
    return executor.call("request_commit", {"verify_command": command, "message": "m"})


def assert_nothing_committed(out, workdir, before: str) -> None:
    assert out["ok"] is True and out["committed"] is False, out
    assert head(workdir) == before and staged(workdir) == ""


def assert_misplaced(out, workdir, before: str, *paths: str) -> None:
    assert_nothing_committed(out, workdir, before)
    assert out["misplaced"] == list(paths) and out["misplaced_count"] == len(paths), out
    assert all(path in out["error"] for path in (*paths, out["tests_dir"]))


def assert_committed(out, *paths: str) -> None:
    assert out["committed"] is True and set(paths) <= set(out["files"]), out


@pytest.mark.docker
def test_req299_refused_before_the_verify_command(started, workdir, monkeypatch):
    executor = started()
    write_test(workdir, "A.java")
    put(workdir, "run.sh")
    before, index = head(workdir), (workdir / ".git/index").read_bytes()
    ran = spy_on_containers(monkeypatch)
    out = ask(executor)
    assert (workdir / ".git/index").read_bytes() == index
    assert ran and not any(command == CHECK for _, command in ran) and "output" not in out
    assert_misplaced(out, workdir, before, "run.sh")
    assert out["tests_dir"] == "src/bbtg"


@pytest.mark.docker
def test_req299_twenty_shown_all_counted(started, workdir):
    executor = started()
    names = [f"file-{number:02}.txt" for number in range(25)]
    put(workdir, *names)
    before = head(workdir)
    out = ask(executor)
    assert_nothing_committed(out, workdir, before)
    assert out["misplaced"] == names[:20] and out["misplaced_count"] == 25


@pytest.mark.docker
def test_req299_moved_file(started, workdir):
    executor = started()
    (workdir / "docs").mkdir()
    (workdir / "README.md").rename(workdir / "docs/README.md")
    before = head(workdir)
    assert_misplaced(ask(executor), workdir, before, "docs/README.md")


@pytest.mark.docker
def test_req299_file_made_by_the_verify_command(started, workdir, monkeypatch):
    executor = started(clean_run=True)
    write_test(workdir, "A.java")
    before = head(workdir)
    ran = spy_on_containers(monkeypatch)
    command = "echo x > /work/made.txt"
    out = ask(executor, command)
    assert_misplaced(out, workdir, before, "made.txt")
    assert ("work", command) in ran and not any(kind == "clean" for kind, _ in ran)


@pytest.mark.docker
@pytest.mark.parametrize("role", ["judge_only", "judge_and_work"])
@pytest.mark.parametrize("final_check_enabled", [True, False])
def test_req299_every_role_and_final_check(started, workdir, role, final_check_enabled):
    executor = started(role, final_check_enabled=final_check_enabled)
    put(workdir, "run.sh")
    before = head(workdir)
    assert_misplaced(ask(executor), workdir, before, "run.sh")


@pytest.mark.docker
def test_req300_committed_places(started, workdir):
    put(workdir, "svc/build.gradle", "src/order/pom.xml")
    commit_all(workdir)
    executor = started()
    executor.call("record_decision", DECISION)
    places = ("src/bbtg/A.java", "svc/src/bbtg/B.java", "src/order/src/bbtg/C.java", "docs/.gitignore")
    put(workdir, *places)
    assert_committed(ask(executor), *places, f".bbtg/decisions/{executor.ctx.run_id}.jsonl")


@pytest.mark.docker
@pytest.mark.parametrize("role", ["judge_only", "judge_and_work"])
def test_req300_two_commits_do_not_open_a_folder(started, workdir, role):
    executor = started(role)
    put(workdir, "new/.gitignore")
    assert_committed(ask(executor), "new/.gitignore")
    put(workdir, "new/src/bbtg/A.java")
    before = head(workdir)
    assert_misplaced(ask(executor), workdir, before, "new/src/bbtg/A.java")
    if role == "judge_only":   # there no session can commit with git itself
        return
    put(workdir, "new/pom.xml")
    done = executor.call("run_command", {"command": "cd /work && git add new/pom.xml && git commit -q -m sneaked"})
    assert done["exit_code"] == 0, done
    before = head(workdir)
    assert git(workdir, "log", "-1", "--format=%s") == "sneaked"
    assert_misplaced(ask(executor), workdir, before, "new/src/bbtg/A.java")


@pytest.mark.docker
def test_req300_a_link_in_place_of_the_folder(started, workdir):
    put(workdir, "docs/a.md")
    commit_all(workdir)
    executor = started()
    (workdir / "src").mkdir()
    (workdir / "src/bbtg").symlink_to("../docs")
    before = head(workdir)
    assert_misplaced(ask(executor), workdir, before, "src/bbtg")


@pytest.mark.docker
def test_req301_configured_folder(started, workdir):
    put(workdir, "svc/pom.xml")
    commit_all(workdir)
    executor = started(tests={"dir": "qa/blackbox"})
    put(workdir, "qa/blackbox/A.java", "svc/qa/blackbox/B.java")
    assert_committed(ask(executor), "qa/blackbox/A.java", "svc/qa/blackbox/B.java")
    write_test(workdir, "C.java")
    before = head(workdir)
    out = ask(executor)
    assert_misplaced(out, workdir, before, "src/bbtg/C.java")
    assert out["tests_dir"] == "qa/blackbox"


def test_req301_the_default_is_written_once():
    found = {str(path.relative_to(REPO_ROOT)): path.read_text(encoding="utf-8").count("src/bbtg")
             for folder in ("harness", "evaluator") for path in (REPO_ROOT / folder).rglob("*.py")}
    assert {path: count for path, count in found.items() if count} == {"harness/policy.py": 1}


@pytest.mark.docker
@pytest.mark.parametrize("case", ["untracked", "only added", "no commit", "changed", "deleted"])
def test_req302_what_was_there_does_not_block(started, workdir, case):
    if case == "no commit":
        shutil.rmtree(workdir / ".git")
        git(workdir, "init", "-q")
    else:
        put(workdir, "given/a.txt")
        if case == "only added":
            git(workdir, "add", "given/a.txt")
        elif case != "untracked":
            commit_all(workdir)
    executor = started()
    if case == "changed":
        (workdir / "given/a.txt").write_text("changed\n")
    elif case == "deleted":
        (workdir / "given/a.txt").unlink()
    write_test(workdir, "A.java")
    assert_committed(ask(executor), "src/bbtg/A.java", "README.md" if case == "no commit" else "given/a.txt")


@pytest.mark.docker
def test_req302_untracked_repository_that_was_there(started, workdir):
    make_repository(workdir / "vendor/lib")
    executor = started()
    write_test(workdir, "A.java")
    assert_committed(ask(executor), "src/bbtg/A.java")


@pytest.mark.docker
def test_req302_submodule(started, workdir, monkeypatch):
    make_repository(workdir / "libs/sub")
    commit_all(workdir)
    assert "160000" in git(workdir, "ls-tree", "-r", "HEAD")
    executor = started()
    write_test(workdir, "A.java")
    assert_committed(ask(executor), "src/bbtg/A.java")
    put(workdir, "run.sh")
    before = head(workdir)
    ran = spy_on_containers(monkeypatch)
    assert_misplaced(ask(executor), workdir, before, "run.sh")
    assert ("work", CHECK) in ran   # the first look passes over such a folder: the look at the index refused


@pytest.mark.docker
def test_req302_repository_made_during_the_run_is_a_new_file(started, workdir):
    """A commit holds it as one entry, which git's settings here would leave out of a comparison."""
    executor = started()
    make_repository(workdir / "vendor/lib")
    before = head(workdir)
    assert_misplaced(ask(executor), workdir, before, "vendor/lib")


@pytest.mark.docker
def test_req302_a_merge_brings_files_in_but_makes_no_module(started, workdir):
    main_branch = git(workdir, "rev-parse", "--abbrev-ref", "HEAD")
    git(workdir, "checkout", "-q", "-b", "side")
    put(workdir, "lib/pom.xml")
    commit_all(workdir, "side")
    git(workdir, "checkout", "-q", main_branch)
    executor = started()
    git(workdir, "merge", "--no-commit", "--no-ff", "-q", "side")
    put(workdir, "lib/src/bbtg/A.java")
    before = head(workdir)
    out = ask(executor)
    assert out["committed"] is False and out["misplaced"] == ["lib/src/bbtg/A.java"], out
    assert head(workdir) == before
    (workdir / "lib/src/bbtg/A.java").unlink()
    assert_committed(ask(executor))
    assert "lib/pom.xml" in git(workdir, "ls-files").split()
    assert len(git(workdir, "log", "-1", "--format=%P").split()) == 2


@pytest.mark.docker
def test_req303_long_lists(started, workdir):
    given = [f"given/{number:04}-already-there.txt" for number in range(2000)]
    put(workdir, *given)
    commit_all(workdir)
    executor = started()
    made = [f"src/bbtg/{number:04}-made-by-the-run.txt" for number in range(2000)]
    put(workdir, *made, "aaa.txt")
    assert min(len("".join(given)), len("".join(made))) > 20_000
    before = head(workdir)
    assert_misplaced(ask(executor), workdir, before, "aaa.txt")
    (workdir / "aaa.txt").unlink()
    out = ask(executor)
    assert out["committed"] is True and out["files_outside_traces"] == 2000, out


@pytest.mark.docker
def test_req303_name_in_korean_with_a_space(started, workdir):
    executor = started()
    put(workdir, "밖 폴더/가 나.txt")
    before = head(workdir)
    assert_misplaced(ask(executor), workdir, before, "밖 폴더/가 나.txt")


def test_req303_name_that_is_not_utf8_can_be_told(started, workdir, monkeypatch):
    executor = started()
    executor.ctx.state_dir.mkdir(parents=True, exist_ok=True)
    (executor.ctx.state_dir / RECORD_NAME).write_text('{"files": []}')
    made = ["caf\udcfe.txt", "caf\udcff.txt", "밖 폴더/가 나.txt"]
    monkeypatch.setattr(executor.git_sandbox, "paths",
                        lambda command, timeout_s=300: [] if "MERGE_HEAD" in command else made)
    out = executor._location_refusal(staged=True)
    assert out["misplaced"] == ["caf\\xfe.txt", "caf\\xff.txt", "밖 폴더/가 나.txt"]
    out["error"].encode("utf-8")


def test_req303_the_refusal_says_whether_asking_again_helps(started, monkeypatch):
    executor = started()
    never, again = "This run can commit nothing more", "It may be asked again"
    out = executor._location_refusal(staged=True)
    assert out["committed"] is False and never in out["error"] and again not in out["error"], out

    def failing(command, timeout_s=300):
        raise ListingError("boom")

    executor.ctx.state_dir.mkdir(parents=True, exist_ok=True)
    (executor.ctx.state_dir / RECORD_NAME).write_text('{"files": []}')
    monkeypatch.setattr(executor.git_sandbox, "paths", failing)
    out = executor._location_refusal(staged=True)
    assert out["committed"] is False and again in out["error"] and never not in out["error"], out


@pytest.mark.docker
@pytest.mark.parametrize("failure", [ListingError("boom"), RuntimeError("boom")])
@pytest.mark.parametrize("when", ["before", "after"])
def test_req303_no_listing_no_commit(started, workdir, monkeypatch, when, failure):
    executor = started()
    write_test(workdir, "A.java")
    before = head(workdir)
    ran = spy_on_containers(monkeypatch)
    real = Sandbox.paths

    def failing(sandbox, command, timeout_s=300):
        if when == "before" or any(sent == CHECK for _, sent in ran):
            raise failure
        return real(sandbox, command, timeout_s)

    monkeypatch.setattr(Sandbox, "paths", failing)
    out = ask(executor)
    assert any(command == CHECK for _, command in ran) is (when == "after")
    assert out.get("committed") is not True and "boom" in out["error"] and "misplaced" not in out, out
    assert head(workdir) == before and staged(workdir) == ""


@pytest.mark.docker
def test_req303_a_merge_that_cannot_be_read_is_no_commit(started, workdir):
    executor = started()
    write_test(workdir, "A.java")
    (workdir / ".git/MERGE_HEAD").write_text("--help\n")
    before = head(workdir)
    out = ask(executor)
    assert_nothing_committed(out, workdir, before)
    assert "MERGE_HEAD" in out["error"] and "misplaced" not in out


@pytest.mark.docker
def test_req303_run_starts_without_a_record(make_ctx, workdir, fake_runtime, monkeypatch):
    def failing(sandbox, command, timeout_s=300):
        raise ListingError("boom")

    monkeypatch.setattr(Sandbox, "paths", failing)
    before = head(workdir)
    answers = []

    def main(tools, message):
        write_test(workdir, "A.java")
        answers.append(ask(tools))
        return "done"

    assert run(make_ctx(), fake_runtime([main]))["stop_reason"] == "completed"
    [out] = answers
    assert_nothing_committed(out, workdir, before)
    assert "the files the run started with could not be listed: ListingError: boom" in out["error"]


@pytest.mark.docker
@pytest.mark.parametrize("content, reason", [(None, "not recorded"), ('{"error": "boom"}', "boom"),
                                             ('{"files": ["a', "could not be read")])
def test_req303_no_start_record(started, workdir, content, reason):
    executor = started()
    record = executor.ctx.state_dir / RECORD_NAME
    record.unlink()
    if content is not None:
        record.write_text(content)
    write_test(workdir, "A.java")
    before = head(workdir)
    out = ask(executor)
    assert_nothing_committed(out, workdir, before)
    assert reason in out["error"] and "misplaced" not in out
    assert (record.read_text() if record.exists() else None) == content


@pytest.mark.docker
def test_req303_a_later_executor_sees_the_same_start(started, workdir, fake_runtime):
    first = started()
    put(workdir, "run.sh")
    before = head(workdir)
    later = build_executor(first.ctx, MAIN_AGENT, fake_runtime([]))
    assert_misplaced(ask(later), workdir, before, "run.sh")


@pytest.mark.docker
def test_req304_dropped_output_stays_dropped_after_a_refusal(started, workdir):
    put(workdir, "build/app.jar")
    commit_all(workdir)
    executor = started()
    done = executor.call("run_command", {
        "command": "cd /work && git rm -r -q --cached build && echo build/ > .gitignore"})
    assert done["exit_code"] == 0, done
    put(workdir, "run.sh")
    before = head(workdir)
    out = ask(executor)
    assert out["committed"] is False and out["misplaced"] == ["run.sh"] and head(workdir) == before, out
    (workdir / "src/bbtg").mkdir(parents=True)
    (workdir / "run.sh").rename(workdir / "src/bbtg/run.sh")
    assert_committed(ask(executor), "src/bbtg/run.sh")
    assert "build/app.jar" not in git(workdir, "ls-files").split() and (workdir / "build/app.jar").exists()


class HostRunBox(HostBox):
    """Also the harness's own files under /run, which the host may not have, go to the test's folder."""

    def _here(self, command: str) -> str:
        return super()._here(command).replace("/run/.bbtg", f"{self.workdir.parent}/run.bbtg")


@pytest.fixture(params=["host", pytest.param("container", marks=pytest.mark.docker)])
def started_anywhere(started, request):
    """`started`, with the containers' commands run by the host's git and shell, or in the containers."""
    def factory():
        executor = started()
        if request.param == "host":
            ctx = executor.ctx
            executor.sandbox = executor.git_sandbox = HostRunBox(ctx.run_id, ctx.workdir, "none", kind="git")
            assert record_start(ctx.state_dir, executor.git_sandbox) is None
        return executor
    return factory


MAKES_A_FILE = "echo x > /work/made.txt"


def test_req304_dropped_output_stays_dropped_after_the_second_look(started_anywhere, workdir):
    put(workdir, "build/app.jar")
    commit_all(workdir)
    executor = started_anywhere()
    done = executor.call("run_command", {
        "command": "cd /work && git rm -r -q --cached build && echo build/ > .gitignore"})
    assert done["exit_code"] == 0, done
    before, index = head(workdir), (workdir / ".git/index").read_bytes()
    out = ask(executor, MAKES_A_FILE)
    assert out["committed"] is False and out["misplaced"] == ["made.txt"] and head(workdir) == before, out
    assert (workdir / ".git/index").read_bytes() == index
    (workdir / "src/bbtg").mkdir(parents=True)
    (workdir / "made.txt").rename(workdir / "src/bbtg/made.txt")
    assert_committed(ask(executor), "src/bbtg/made.txt")
    assert "build/app.jar" not in git(workdir, "ls-files").split() and (workdir / "build/app.jar").exists()


@pytest.mark.parametrize("born", [True, False])
def test_req304_an_index_that_was_not_there_is_not_left(started_anywhere, workdir, born):
    if not born:
        shutil.rmtree(workdir / ".git")
        git(workdir, "init", "-q")
    executor = started_anywhere()
    (workdir / ".git/index").unlink(missing_ok=True)
    assert ask(executor, MAKES_A_FILE)["misplaced"] == ["made.txt"]
    assert not (workdir / ".git/index").exists()


def test_req304_a_second_look_that_breaks_puts_the_index_back(started_anywhere, workdir, monkeypatch):
    executor = started_anywhere()
    git(workdir, "rm", "-q", "--cached", "README.md")
    index, real = (workdir / ".git/index").read_bytes(), executor._location_refusal

    def breaking(staged):
        if staged:
            assert (workdir / ".git/index").read_bytes() != index
            raise RuntimeError("boom")
        return real(staged=staged)

    monkeypatch.setattr(executor, "_location_refusal", breaking)
    out = ask(executor)
    assert out.get("committed") is not True and "boom" in out["error"], out
    assert (workdir / ".git/index").read_bytes() == index
    assert [path.name for path in (workdir / ".git").iterdir() if "bbtg" in path.name] == []


def test_req304_an_index_that_cannot_be_put_back_is_told(started_anywhere, workdir, monkeypatch):
    executor = started_anywhere()
    git(workdir, "rm", "-q", "--cached", "README.md")
    monkeypatch.setattr(executor, "_put_index_back", lambda kept: False)
    out = ask(executor, MAKES_A_FILE)
    assert_misplaced(out, workdir, head(workdir), "made.txt")
    assert "git rm --cached" in out["error"]


@pytest.mark.docker
def test_second_commit_of_a_run(started, workdir):
    executor = started()
    write_test(workdir, "A.java")
    assert_committed(ask(executor), "src/bbtg/A.java")
    write_test(workdir, "A.java", "changed")
    write_test(workdir, "B.java")
    assert_committed(ask(executor), "src/bbtg/A.java", "src/bbtg/B.java")


@pytest.mark.docker
def test_ignored_tests_dir_is_seen(started, workdir):
    """A target that ignores tests.dir keeps the tests out of the commit: the agent sees that nothing went in."""
    (workdir / ".gitignore").write_text("src/bbtg/\n")
    commit_all(workdir)
    executor = started()
    executor.call("record_decision", DECISION)
    write_test(workdir, "A.java")
    out = ask(executor)
    assert out["committed"] is True and out["files_outside_traces"] == 0, out
