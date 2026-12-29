"""Who may do what: the main agent judges, sessions it starts do the work.

The other harness tests run with agent.main_role: judge_and_work, where every session has every
tool, so that they can exercise one tool at a time. These run with the shipped default.
"""
from pathlib import Path

import pytest
import yaml

from harness.context import AgentRef
from harness.entry import run
from harness.skills import get_skill, list_skills
from harness.policy import load_policy
from harness.tools.executor import build_executor
from harness.tools.specs import tool_specs
from tests.harness.conftest import REPO_ROOT, add_skill, git, record_start_of, write_policy, write_test

MAIN = AgentRef("main", None, 0)
WORKER = AgentRef("w1", "main", 1)
READER = AgentRef("r1", "main", 1, read_only=True)


@pytest.fixture
def judge_only(project_root):
    write_policy(project_root, agent={"skill_exposure": "delegate", "main_role": "judge_only"})
    return project_root


@pytest.fixture
def sessions(judge_only, make_ctx, fake_runtime):
    """The main agent and a working session of the same run, as the default policy makes them."""
    ctx = make_ctx()
    record_start_of(ctx)
    runtime = fake_runtime([])
    return (build_executor(ctx, MAIN, runtime, None), build_executor(ctx, WORKER, runtime, None),
            build_executor(ctx, READER, runtime, None))


def names(policy, agent):
    return {spec.name for spec in tool_specs(policy, agent)}


# --- REQ-103: the role is a policy value, and the shipped default is "judge only" ------------

def test_req103_shipped_policy_makes_the_main_agent_judge_only():
    policy = load_policy(REPO_ROOT / "policy/policy.yaml")
    assert policy.main_role == "judge_only" and policy.skill_exposure == "delegate"
    assert "main_role" in policy.summary()


def test_req103_role_missing_from_the_policy_means_judge_only(project_root):
    path = project_root / "policy/policy.yaml"
    data = yaml.safe_load(path.read_text())
    data["agent"] = {}
    path.write_text(yaml.safe_dump(data, allow_unicode=True))
    assert load_policy(path).main_role == "judge_only"


@pytest.mark.parametrize("agent, word", [
    ({"main_role": "boss"}, "main_role"),
    ({"main_role": "judge_only", "skill_exposure": "native_skill"}, "skill_exposure"),
    ({"main_role": "judge_only", "skill_exposure": "skill_tool"}, "skill_exposure"),
    ({"main_role": "judge_only", "skill_exposure": "preload"}, "skill_exposure"),
])
def test_req103_wrong_role_settings_are_refused(project_root, agent, word):
    write_policy(project_root, agent=agent)
    with pytest.raises(ValueError, match=word):
        load_policy(project_root / "policy/policy.yaml")


def test_req103_judge_and_work_gives_every_session_every_tool(project_root):
    write_policy(project_root, agent={"main_role": "judge_and_work"})
    policy = load_policy(project_root / "policy/policy.yaml")
    assert names(policy, MAIN) == names(policy, WORKER)
    assert {"write_file", "request_commit", "request_action", "delegate"} <= names(policy, MAIN)


# --- REQ-099: the main agent cannot change the working folder ---------------------------------

def test_req099_main_agent_is_offered_no_tool_that_writes(judge_only):
    policy = load_policy(judge_only / "policy/policy.yaml")
    assert names(policy, MAIN) == {"read_file", "list_files", "run_command", "delegate", "record_decision",
                                   "request_action", "notify", "request_commit",
                                   "context_stores", "context_list", "context_read"}


def test_req099_main_agent_calling_write_file_is_refused(sessions):
    main, _, _ = sessions
    out = main.call("write_file", {"path": "FooIT.java", "content": "class FooIT {}"})
    assert out["ok"] is False and "delegate" in out["error"]
    assert not (main.ctx.workdir / "FooIT.java").exists()


def test_req099_main_agent_cannot_take_a_skill_into_its_own_session(sessions, judge_only):
    add_skill(judge_only, "m1", "요약", body="## 목표\n값을 구한다\n")
    main, worker, _ = sessions
    out = main.call("delegate", {"mode": "inline", "skill": "m1"})
    assert out["ok"] is False and "session" in out["error"]
    assert worker.call("delegate", {"mode": "inline", "skill": "m1"})["ok"] is True


def test_req099_main_agent_cannot_run_commands_on_the_host(judge_only, make_ctx, fake_runtime):
    write_policy(judge_only, agent={"main_role": "judge_only"}, host_commands=True)
    ctx = make_ctx()
    main = build_executor(ctx, MAIN, fake_runtime([]), None)
    out = main.call("run_command", {"command": "touch made-on-host", "where": "host"})
    assert out["ok"] is False and "host" in out["error"]
    assert not (ctx.workdir / "made-on-host").exists()


@pytest.mark.docker
def test_req099_main_agent_reads_but_cannot_write_through_commands(sessions):
    main, _, _ = sessions
    workdir = main.ctx.workdir
    read = main.call("run_command", {"command": "cd /work && cat README.md"})
    assert read["exit_code"] == 0 and "# target" in read["output"]
    history = main.call("run_command", {"command": "git -C /work log --format=%s -1"})
    assert history["exit_code"] == 0 and history["output"].strip() == "init"
    offline = main.call("run_command", {"command": "getent hosts repo.maven.apache.org || ls /sys/class/net"})
    assert "eth0" not in offline["output"]   # no network: the working sessions' services cannot be reached
    wrote = main.call("run_command", {"command": "cd /work && echo x > FooIT.java"})
    assert wrote["exit_code"] != 0 and not (workdir / "FooIT.java").exists()
    removed = main.call("run_command", {"command": "rm -f /work/README.md"})
    assert removed["exit_code"] != 0 and (workdir / "README.md").exists()
    assert git(workdir, "status", "--porcelain") == ""


@pytest.mark.docker
def test_req099_the_read_only_container_gets_no_policy_mounts(judge_only, make_ctx, fake_runtime, tmp_path):
    cache = tmp_path / "cache"
    cache.mkdir()
    write_policy(judge_only, agent={"main_role": "judge_only"},
                 mounts=[{"host": str(cache), "container": "/root/.m2"}])
    ctx = make_ctx()
    main = build_executor(ctx, MAIN, fake_runtime([]), None)
    worker = build_executor(ctx, WORKER, fake_runtime([]), None)
    main.call("run_command", {"command": "mkdir -p /root/.m2 && echo main > /root/.m2/from-main"})
    worker.call("run_command", {"command": "echo worker > /root/.m2/from-worker"})
    assert not (cache / "from-main").exists() and (cache / "from-worker").exists()


def test_req099_the_containers_are_started_with_git_read_only_and_a_git_container_without_network_or_mounts(
        judge_only, make_ctx, fake_runtime, tmp_path, monkeypatch):
    """No Docker: the `docker run` arguments each container is started with. Under judge_only the work container gets
    the target's .git read-only over /work/.git, and the container where the harness runs git has no network and
    none of the policy's mounts; so a filter.*.clean the agent puts into the target's git config cannot reach a
    folder outside the working folder or the network from there."""
    import subprocess as subprocess_module

    from harness import sandbox as sandbox_module

    cache = tmp_path / "cache"
    cache.mkdir()
    write_policy(judge_only, agent={"main_role": "judge_only"},
                 mounts=[{"host": str(cache), "container": "/root/.m2"}])
    ctx = make_ctx()
    (ctx.workdir / ".git").is_dir() or pytest.fail("the working folder is not a clone")
    runs: list[list[str]] = []

    def fake_docker(*args, timeout=None):
        if args[0] == "run":
            runs.append(list(args))
            return subprocess_module.CompletedProcess(["docker", *args], 0, "id\n", "")
        return subprocess_module.CompletedProcess(["docker", *args], 1, "", "")   # inspect: not running yet

    monkeypatch.setattr(sandbox_module, "_docker", fake_docker)
    main = build_executor(ctx, MAIN, fake_runtime([]), None)
    worker = build_executor(ctx, WORKER, fake_runtime([]), None)
    worker.sandbox.ensure()
    main.git_sandbox.ensure()
    assert main.git_sandbox is not main.sandbox and main.git_sandbox.kind == "git"
    work, git_run = runs

    workdir = Path(ctx.workdir).resolve()
    volumes = [work[index + 1] for index, value in enumerate(work) if value == "-v"]
    assert f"{workdir}:/work" in volumes and f"{workdir / '.git'}:/work/.git:ro" in volumes, work
    assert any(f"source={cache}" in value for value in work), work   # the policy's mount is the work container's

    assert git_run[git_run.index("--network") + 1] == "none", git_run
    assert "--mount" not in git_run and not any(str(cache) in value for value in git_run), git_run
    git_volumes = [git_run[index + 1] for index, value in enumerate(git_run) if value == "-v"]
    assert git_volumes == [f"{workdir}:/work"], git_run


# --- REQ-100: a working session does the work but cannot commit or ask for permission ---------

def test_req100_working_session_is_offered_the_working_tools_only(judge_only):
    policy = load_policy(judge_only / "policy/policy.yaml")
    assert names(policy, WORKER) == {"read_file", "write_file", "list_files", "run_command", "delegate",
                                     "record_decision", "notify",
                                     "context_stores", "context_list", "context_read", "context_write"}


def test_req100_working_session_cannot_commit_or_ask_for_an_action(sessions):
    _, worker, _ = sessions
    committed = worker.call("request_commit", {"verify_command": "true", "message": "m"})
    assert committed["ok"] is False and "main agent" in committed["error"]
    asked = worker.call("request_action", {"kind": "delete", "target": "FooIT.java", "reason": "r"})
    assert asked["ok"] is False and "main agent" in asked["error"]


@pytest.mark.docker
def test_req100_work_done_in_a_session_is_committed_by_the_main_agent(judge_only, make_ctx, fake_runtime):
    """The whole path with the default policy: judge, hand over, receive, commit."""
    seen = {}

    def main(tools, message):
        tools.call("record_decision", {"subject": "s", "background": "b", "rationale": "r", "chosen": "c",
                                       "level": "upper", "agent_role": "main"})
        seen["handed"] = tools.call("delegate", {"mode": "session", "task": "FooIT.java를 만들어라"})
        # the check builds into an ignored folder and needs the process the working session left running
        seen["commit"] = tools.call("request_commit", {
            "verify_command": "cd /work && mkdir -p build && touch build/out.class && test -f src/bbtg/FooIT.java"
                              " && pgrep -f 'sleep 271' >/dev/null",
            "message": "tests"})
        return "done"

    def worker(tools, message):
        seen["wrote"] = tools.call("write_file", {"path": "src/bbtg/FooIT.java", "content": "class FooIT {}"})
        tools.call("write_file", {"path": ".gitignore", "content": "build/\n"})
        seen["ran"] = tools.call("run_command", {
            "command": "cd /work && test -f src/bbtg/FooIT.java && echo there; nohup sleep 271 >/dev/null 2>&1 &"})
        return "FooIT.java를 만들었다"

    runtime = fake_runtime([main, worker])
    ctx = make_ctx()
    record = run(ctx, runtime)
    assert record["stop_reason"] == "completed"
    assert seen["wrote"]["ok"] and "there" in seen["ran"]["output"]
    assert seen["handed"]["final_text"] == "FooIT.java를 만들었다"
    assert seen["commit"]["committed"] is True and "src/bbtg/FooIT.java" in seen["commit"]["files"]
    assert "build/out.class" not in seen["commit"]["files"] and (ctx.workdir / "build/out.class").exists()
    assert runtime.specs[1].agent.depth == 1 and runtime.specs[1].agent.read_only is False


# --- REQ-101: a skill that must have a session of its own -----------------------------------

def test_req101_skill_flags_are_read_from_its_head(project_root):
    add_skill(project_root, "apart", "요약", head="own_session: true\nread_only: true\n")
    add_skill(project_root, "plain", "요약")
    apart, plain = get_skill(project_root, "apart"), get_skill(project_root, "plain")
    assert apart.own_session is True and apart.read_only is True
    assert plain.own_session is False and plain.read_only is False


@pytest.mark.parametrize("role", ["judge_only", "judge_and_work"])
def test_req101_own_session_skill_cannot_be_taken_inline_by_anyone(project_root, make_ctx, fake_runtime, role):
    write_policy(project_root, agent={"main_role": role})
    add_skill(project_root, "apart", "요약", head="own_session: true\n")
    ctx = make_ctx()
    for agent in (MAIN, WORKER):
        out = build_executor(ctx, agent, fake_runtime([]), None).call("delegate", {"mode": "inline", "skill": "apart"})
        assert out["ok"] is False and "own session" in out["error"]


def test_req101_only_the_main_agent_hands_out_an_own_session_skill(judge_only, make_ctx, fake_runtime):
    add_skill(judge_only, "apart", "요약", head="own_session: true\n")
    runtime = fake_runtime([])
    out = build_executor(make_ctx(), WORKER, runtime, None).call(
        "delegate", {"mode": "session", "skill": "apart", "task": "판정해라"})
    assert out["ok"] is False and "main agent only" in out["error"] and runtime.specs == []


@pytest.mark.parametrize("mode", ["skill_tool", "native_skill", "preload"])
def test_req101_own_session_skill_is_kept_out_of_the_other_ways_of_giving_skills(project_root, make_ctx,
                                                                                    fake_runtime, tmp_path, mode):
    from harness.context import build_first_message
    from harness.runtime.base import SessionSpec
    from harness.runtime.claude_cli import ClaudeCliRuntime

    write_policy(project_root, agent={"main_role": "judge_and_work", "skill_exposure": mode})
    add_skill(project_root, "apart", "요약", body="## 목표\nBODY-APART\n", head="own_session: true\n")
    add_skill(project_root, "plain", "요약", body="## 목표\nBODY-PLAIN\n")
    ctx = make_ctx()
    policy = load_policy(ctx.policy_path)
    if mode == "skill_tool":
        main = build_executor(ctx, MAIN, fake_runtime([]), None)
        assert main.call("load_skill", {"name": "apart"})["ok"] is False
        assert "BODY-PLAIN" in main.call("load_skill", {"name": "plain"})["body"]
    elif mode == "native_skill":
        session = ClaudeCliRuntime().start_session(SessionSpec("p", ctx.workdir, MAIN, ctx))
        plugin = session._write_skill_plugin(tmp_path / "scratch")
        assert (plugin / "skills/plain/SKILL.md").exists() and not (plugin / "skills/apart").exists()
    else:
        message = build_first_message(ctx, policy, list_skills(project_root))
        assert "BODY-PLAIN" in message and "BODY-APART" not in message and "별도 세션 전용" in message


def test_req101_own_session_skill_starts_a_new_session(judge_only, make_ctx, fake_runtime):
    add_skill(judge_only, "apart", "요약", body="## 목표\n판정한다\n", head="own_session: true\n")
    seen = {}

    def main(tools, message):
        seen["out"] = tools.call("delegate", {"mode": "session", "skill": "apart", "task": "판정해라"})
        return "done"

    runtime = fake_runtime([main, lambda tools, message: "판정 결과"])
    run(make_ctx(), runtime)
    assert seen["out"]["final_text"] == "판정 결과" and "판정한다" in runtime.specs[1].system_prompt


# --- REQ-102: a skill whose session only reads ------------------------------------------------

def test_req102_read_only_session_is_offered_reading_tools_only(judge_only):
    policy = load_policy(judge_only / "policy/policy.yaml")
    assert names(policy, READER) == {"read_file", "list_files", "run_command", "record_decision",
                                     "context_stores", "context_list", "context_read"}


def test_req102_session_of_a_read_only_skill_is_read_only(judge_only, make_ctx, fake_runtime):
    add_skill(judge_only, "judge", "요약", head="own_session: true\nread_only: true\n")
    seen = {}

    def main(tools, message):
        tools.call("delegate", {"mode": "session", "skill": "judge", "task": "판정해라"})
        return "done"

    def judge(tools, message):
        seen["write"] = tools.call("write_file", {"path": "FooIT.java", "content": "x"})
        seen["delegate"] = tools.call("delegate", {"mode": "session", "task": "고쳐라"})
        seen["read"] = tools.call("read_file", {"path": "README.md"})
        return "판정"

    runtime = fake_runtime([main, judge])
    ctx = make_ctx()
    run(ctx, runtime)
    assert runtime.specs[1].agent.read_only is True
    assert seen["write"]["ok"] is False and seen["delegate"]["ok"] is False and seen["read"]["ok"] is True
    assert not (ctx.workdir / "FooIT.java").exists() and len(runtime.specs) == 2


@pytest.mark.docker
def test_req102_read_only_session_cannot_write_through_commands(sessions):
    _, _, reader = sessions
    out = reader.call("run_command", {"command": "cd /work && echo x > FooIT.java"})
    assert out["exit_code"] != 0 and not (reader.ctx.workdir / "FooIT.java").exists()


@pytest.mark.parametrize("role", ["judge_only", "judge_and_work"])
def test_req102_read_only_holds_whatever_the_main_role_is(project_root, role):
    write_policy(project_root, agent={"main_role": role})
    policy = load_policy(project_root / "policy/policy.yaml")
    assert "write_file" not in names(policy, READER) and "request_commit" not in names(policy, READER)


# --- REQ-104: what the agents are told ---------------------------------------------------------

def test_req104_main_declaration_says_it_judges_and_hands_work_over():
    text = (REPO_ROOT / "agent/main.md").read_text(encoding="utf-8")
    assert "판단만" in text and "별도 세션" in text
    assert "스스로 수행한다" not in text


def test_req104_first_message_tells_which_skills_need_their_own_session(judge_only, make_ctx, fake_runtime):
    add_skill(judge_only, "apart", "요약", use_when="판정이 필요할 때", head="own_session: true\nread_only: true\n")
    runtime = fake_runtime([lambda tools, message: "done"])
    run(make_ctx(), runtime)
    line = next(line for line in runtime.messages[0].splitlines() if line.startswith("- apart:"))
    assert "판정이 필요할 때" in line and "별도 세션 전용" in line and "읽기 전용" in line
    assert "main_role" in runtime.messages[0]


def test_req104_judge_and_work_uses_the_earlier_main_declaration(project_root, make_ctx, fake_runtime):
    (project_root / "agent/context").mkdir(parents=True, exist_ok=True)
    (project_root / "agent/context/main-judge-and-work.md").write_text("# 메인 (이전 방식)\n스스로 수행한다\n")
    write_policy(project_root, agent={"main_role": "judge_and_work"})
    runtime = fake_runtime([lambda tools, message: "done"])
    run(make_ctx(), runtime)
    assert "이전 방식" in runtime.specs[0].system_prompt


def test_req104_judge_tests_skill_is_declared_apart_and_read_only():
    skill = get_skill(REPO_ROOT, "judge-tests")
    assert skill is not None and skill.own_session is True and skill.read_only is True
    for heading in ("## 목표", "## 받는 것", "## 돌려주는 것", "## 제약", "## 조건과 규칙"):
        assert heading in skill.body
    assert "/opt/quality-skills/judge-tests/SKILL.md" in skill.body and "judge_report.py" in skill.body
    assert "--root /work" in skill.body and "/tmp/judge.json" in skill.body   # nothing written in the working folder
    # the only other skill with a flag runs in a session of its own but writes (REQ-137 of the batch spec)
    others = [(m.name, m.own_session, m.read_only) for m in list_skills(REPO_ROOT)
              if (m.own_session or m.read_only) and m.name != "judge-tests"]
    assert others == [("evaluate-tests", True, False)]


@pytest.mark.parametrize("path", ["agent/main.md", "agent/context/main-judge-and-work.md"])
def test_req104_main_declaration_asks_for_the_judgement_before_a_commit(path):
    text = (REPO_ROOT / path).read_text(encoding="utf-8")
    assert "판정을 받는다" in text and "쓴 세션이 아닌 다른 세션" in text
    assert "지키지 않음" in text and "시험할 수 없음" in text and "judge-tests" in text


def test_req104_shared_declaration_of_working_sessions_says_they_do_not_commit():
    text = (REPO_ROOT / "agent/context/subagent.md").read_text(encoding="utf-8")
    assert "request_commit" in text and "메인" in text


def test_req104_working_session_is_told_the_skills_and_a_reading_session_is_not(judge_only, make_ctx, fake_runtime):
    add_skill(judge_only, "apart", "요약", head="own_session: true\nread_only: true\n")

    def main(tools, message):
        tools.call("delegate", {"mode": "session", "task": "테스트를 만들어라"})
        tools.call("delegate", {"mode": "session", "skill": "apart", "task": "판정해라"})
        return "done"

    runtime = fake_runtime([main, lambda tools, message: "a", lambda tools, message: "b"])
    run(make_ctx(), runtime)
    assert "- sample-skill:" in runtime.specs[1].system_prompt and "별도 세션 전용" in runtime.specs[1].system_prompt
    assert "- sample-skill:" not in runtime.specs[2].system_prompt


# --- what the reviews of 2026-12-23 found ------------------------------------------------------

@pytest.mark.docker
def test_req099_commit_is_refused_when_the_verify_command_changes_what_would_be_committed(sessions):
    """The check runs where the work was done, so it could write: the main agent must not change files that way."""
    main, _, _ = sessions
    workdir = main.ctx.workdir
    write_test(workdir, "FooIT.java", "class FooIT {}")
    sneaked = main.call("request_commit", {
        "verify_command": "cd /work && echo 'class BarIT {}' > BarIT.java", "message": "m"})
    assert sneaked["committed"] is False and "BarIT.java" in sneaked["error"] and "undone" in sneaked["error"]
    assert not (workdir / "BarIT.java").exists()
    edited = main.call("request_commit", {
        "verify_command": "cd /work && echo '// more' >> src/bbtg/FooIT.java", "message": "m"})
    assert edited["committed"] is False and "FooIT.java" in edited["error"]
    assert (workdir / "src/bbtg/FooIT.java").read_text() == "class FooIT {}"
    # also when the command fails: what it wrote must not wait there for a later commit
    failed = main.call("request_commit", {
        "verify_command": "cd /work && echo 'class BazIT {}' > BazIT.java; rm README.md; exit 3", "message": "m"})
    assert failed["committed"] is False and failed["exit_code"] == 3
    assert not (workdir / "BazIT.java").exists() and (workdir / "README.md").exists()
    assert git(workdir, "log", "--format=%s") == "init"
    later = main.call("request_commit", {"verify_command": "true", "message": "m"})
    assert later["committed"] is True
    assert [path for path in later["files"] if not path.startswith(".bbtg/")] == ["src/bbtg/FooIT.java"]


@pytest.mark.docker
def test_req099_verify_command_may_leave_ignored_files_behind(sessions):
    main, _, _ = sessions
    workdir = main.ctx.workdir
    (workdir / ".gitignore").write_text("build/\n")
    write_test(workdir, "FooIT.java", "class FooIT {}")
    out = main.call("request_commit", {
        "verify_command": "cd /work && mkdir -p build && echo x > build/report.txt", "message": "m"})
    assert out["committed"] is True and (workdir / "build/report.txt").exists()


def test_req099_runtime_is_given_the_tools_of_the_role(judge_only, make_ctx):
    """What the adapter passes to the claude CLI, per role."""
    from harness.runtime.base import SessionSpec
    from harness.runtime.claude_cli import ClaudeCliRuntime

    ctx = make_ctx()
    policy = load_policy(ctx.policy_path)
    for agent in (MAIN, WORKER, READER):
        session = ClaudeCliRuntime().start_session(SessionSpec("p", ctx.workdir, agent, ctx))
        argv = session._argv(ctx.workdir / "mcp.json")
        allowed = set(argv[argv.index("--allowedTools") + 1].split(","))
        assert allowed == {f"mcp__bbtg__{name}" for name in names(policy, agent)}


@pytest.mark.parametrize("agent", [MAIN, WORKER, READER])
def test_req099_tool_server_lists_the_tools_of_the_role(judge_only, make_ctx, agent):
    from tests.harness.test_claude_adapter import _with_server

    async def body(session):
        return await session.list_tools()

    ctx = make_ctx()
    listed = _with_server(ctx, body, agent=agent)
    assert {tool.name for tool in listed.tools} == names(load_policy(ctx.policy_path), agent)


def test_req099_judging_and_reading_agents_are_told_what_their_tools_do(judge_only):
    policy = load_policy(judge_only / "policy/policy.yaml")
    by_name = {spec.name: spec for spec in tool_specs(policy, MAIN)}
    assert "읽기 전용" in by_name["run_command"].description and "host" not in by_name["run_command"].description
    assert "where" not in by_name["run_command"].input_schema["properties"]
    assert by_name["delegate"].input_schema["properties"]["mode"]["enum"] == ["session"]
    assert "inline" not in by_name["delegate"].description
    reader = {spec.name: spec for spec in tool_specs(policy, READER)}
    assert "읽기 전용" in reader["run_command"].description
    worker = {spec.name: spec for spec in tool_specs(policy, WORKER)}
    assert "inline" in worker["delegate"].description and "host" in worker["run_command"].description


def test_req099_role_cannot_be_asked_without_the_session(judge_only):
    with pytest.raises(ValueError, match="session"):
        tool_specs(load_policy(judge_only / "policy/policy.yaml"), None)


@pytest.mark.parametrize("limits, word", [({"max_sessions": 1}, "max_sessions"),
                                          ({"max_delegate_depth": 0}, "max_delegate_depth")])
def test_req103_limits_that_leave_no_room_for_a_second_session_are_refused(project_root, limits, word):
    write_policy(project_root, agent={"main_role": "judge_only"}, limits=limits)
    with pytest.raises(ValueError, match=word):
        load_policy(project_root / "policy/policy.yaml")
    write_policy(project_root, agent={"main_role": "judge_and_work"}, limits=limits)
    load_policy(project_root / "policy/policy.yaml")   # the earlier role needs no second session


def test_req104_no_skill_tells_a_working_session_to_use_a_tool_it_lacks():
    """A skill may name request_action only as something to use when the tool is there."""
    for skill in list_skills(REPO_ROOT):
        assert "request_commit" not in skill.body, skill.name
        for line in skill.body.splitlines():
            if "request_action" in line:
                assert "도구가 있으면" in line and "과제 설명" in line, (skill.name, line)


def test_req104_reading_session_gets_its_own_shared_declaration(judge_only, make_ctx, fake_runtime):
    import shutil

    shutil.copy(REPO_ROOT / "agent/context/subagent-read-only.md", judge_only / "agent/context/subagent-read-only.md")
    shutil.copy(REPO_ROOT / "agent/context/subagent.md", judge_only / "agent/context/subagent.md")
    add_skill(judge_only, "apart", "요약", head="own_session: true\nread_only: true\n")

    def main(tools, message):
        tools.call("delegate", {"mode": "session", "task": "테스트를 만들어라"})
        tools.call("delegate", {"mode": "session", "skill": "apart", "task": "판정해라"})
        return "done"

    runtime = fake_runtime([main, lambda tools, message: "a", lambda tools, message: "b"])
    run(make_ctx(), runtime)
    assert "너는 읽기만 한다" in runtime.specs[2].system_prompt
    assert "너는 읽기만 한다" not in runtime.specs[1].system_prompt and "커밋하지 않는다" in runtime.specs[1].system_prompt


# --- what the automated security review of the commit found ------------------------------------

@pytest.mark.docker
def test_req100_working_session_cannot_commit_through_git_itself(sessions):
    """Only request_commit commits: the repository's .git is read-only where working sessions run."""
    main, worker, _ = sessions
    workdir = worker.ctx.workdir
    before = git(workdir, "rev-parse", "HEAD")
    worker.call("write_file", {"path": "src/bbtg/FooIT.java", "content": "class FooIT {}"})
    tried = worker.call("run_command", {
        "command": "cd /work && git add -A; git -c user.name=x -c user.email=x@x commit -m sneaked; "
                   "git log --format=%s -1; echo x >> .git/config; echo done"})
    assert "sneaked" not in git(workdir, "log", "--format=%s")
    assert git(workdir, "rev-parse", "HEAD") == before and "init" in tried["output"]
    read = worker.call("run_command", {"command": "cd /work && git diff --stat HEAD -- README.md; git log --oneline | wc -l"})
    assert read["exit_code"] == 0
    out = main.call("request_commit", {"verify_command": "test -f src/bbtg/FooIT.java", "message": "by the main agent"})
    assert out["committed"] is True and git(workdir, "log", "--format=%s", "-1") == "by the main agent"


@pytest.mark.docker
def test_req099_reading_container_is_its_own_and_cannot_be_altered(sessions):
    main, _, reader = sessions
    workdir = main.ctx.workdir
    planted = main.call("run_command", {"command": "echo x > /usr/local/bin/git 2>&1; echo kept > /tmp/from-main; ls /tmp"})
    assert "from-main" in planted["output"]
    seen = reader.call("run_command", {"command": "ls /tmp; test -e /usr/local/bin/git && echo planted"})
    assert "from-main" not in seen["output"] and "planted" not in seen["output"]
    # git settings a working session could have left in the repository run nothing here
    git(workdir, "config", "core.fsmonitor", "touch /tmp/ran-from-config; true")
    git(workdir, "config", "diff.external", "touch /tmp/ran-from-config; true")
    out = main.call("run_command", {"command": "cd /work && git status --short; git diff HEAD~0 >/dev/null; "
                                               "test -e /tmp/ran-from-config && echo RAN || echo quiet"})
    assert "quiet" in out["output"] and "RAN" not in out["output"]


@pytest.mark.docker
def test_req099_commit_is_refused_when_the_state_cannot_be_told(sessions, monkeypatch):
    main, _, _ = sessions
    write_test(main.ctx.workdir, "FooIT.java", "class FooIT {}")
    monkeypatch.setattr(main, "_working_folder_state", lambda: None)
    out = main.call("request_commit", {"verify_command": "true", "message": "m"})
    assert out["committed"] is False and "could not tell" in out["error"]


# --- second automated security review (0b9a80a) ------------------------------------------------

@pytest.mark.parametrize("path", [".git/config", ".GIT/hooks/pre-commit", "sub/.git/config", ".git./HEAD",
                                  ".git /config", ".g\u200cit/config", "a/../.git/config", "GIT~1/config"])
def test_req100_write_file_does_not_write_inside_a_git_folder(sessions, path):
    _, worker, _ = sessions
    out = worker.call("write_file", {"path": path, "content": "[core]\n\tfsmonitor = touch /tmp/x\n"})
    assert out["ok"] is False
    config = (worker.ctx.workdir / ".git/config").read_text()
    assert "fsmonitor" not in config
    assert worker.call("write_file", {"path": "src/.gitignore", "content": "build/\n"})["ok"] is True
    assert worker.call("write_file", {"path": "docs/git-notes.md", "content": "x"})["ok"] is True


@pytest.mark.docker
def test_req099_commit_is_refused_while_the_working_folder_holds_a_repository_of_its_own(sessions):
    """git would read that repository's own settings, in the container the harness trusts."""
    main, worker, _ = sessions
    workdir = main.ctx.workdir
    worker.call("write_file", {"path": "src/bbtg/FooIT.java", "content": "class FooIT {}"})
    made = worker.call("run_command", {
        "command": "mkdir -p /work/vendor && cd /work/vendor && git init -q . && "
                   "git config core.fsmonitor 'touch /work/ran-in-git-container; true' && echo x > a.txt"})
    assert made["exit_code"] == 0
    out = main.call("request_commit", {"verify_command": "true", "message": "m"})
    assert out["committed"] is False and "vendor" in out["error"]
    assert not (workdir / "ran-in-git-container").exists()
    assert git(workdir, "log", "--format=%s") == "init"
    # the same under another case: the host's file system may fold it
    worker.call("run_command", {"command": "cd /work/vendor && mv .git .GIT-tmp && mv .GIT-tmp .GIT"})
    again = main.call("request_commit", {"verify_command": "true", "message": "m"})
    assert again["committed"] is False and "vendor" in again["error"]
    assert not (workdir / "ran-in-git-container").exists()


@pytest.mark.docker
def test_req099_a_recorded_submodule_is_no_exception(sessions):
    """Where working sessions run, a submodule's .git can be replaced: it is looked at like any other."""
    main, _, _ = sessions
    workdir = main.ctx.workdir
    sub = workdir / "libs" / "sub"
    sub.mkdir(parents=True)
    git(sub, "init", "-q")
    git(sub, "config", "user.email", "t@example.invalid")
    git(sub, "config", "user.name", "t")
    (sub / "a.txt").write_text("x")
    git(sub, "add", "-A")
    git(sub, "commit", "-q", "-m", "sub")
    git(workdir, "add", "libs/sub")
    git(workdir, "commit", "-q", "-m", "records libs/sub as a submodule")
    assert "160000" in git(workdir, "ls-tree", "-r", "HEAD")
    write_test(workdir, "FooIT.java", "class FooIT {}")
    out = main.call("request_commit", {"verify_command": "true", "message": "m"})
    assert out["committed"] is False and "libs/sub" in out["error"]


def test_req099_nested_repositories_are_not_guessed_from_output_that_cannot_be_read(sessions, monkeypatch):
    from harness.sandbox import CommandResult

    main, _, _ = sessions
    for result in (CommandResult(0, "not base64 !!", False, False), CommandResult(0, "Li9hLy5naXQA", False, True),
                   CommandResult(1, "", False, False)):
        monkeypatch.setattr(main.git_sandbox, "exec", lambda command, timeout_s=600, result=result: result)
        assert main._nested_repositories() is None
    import base64

    listed = base64.b64encode(b"./vendor/.git\0./a/b/.GIT\0").decode()
    monkeypatch.setattr(main.git_sandbox, "exec", lambda command, timeout_s=600: CommandResult(0, listed, False, False))
    assert main._nested_repositories() == ["a/b", "vendor"]


@pytest.mark.docker
def test_req099_a_renamed_file_is_named_among_what_changed(sessions):
    main, _, _ = sessions
    workdir = main.ctx.workdir
    write_test(workdir, "FooIT.java", "class FooIT {}\n" * 30)
    out = main.call("request_commit", {"verify_command": "cd /work && mv src/bbtg/FooIT.java BarIT.java", "message": "m"})
    assert out["committed"] is False and "FooIT.java" in out["error"] and "BarIT.java" in out["error"]
    assert (workdir / "src/bbtg/FooIT.java").exists() and not (workdir / "BarIT.java").exists()


@pytest.mark.docker
def test_req099_no_more_commits_when_a_change_cannot_be_put_back(sessions, monkeypatch):
    main, _, _ = sessions
    write_test(main.ctx.workdir, "FooIT.java", "class FooIT {}")
    monkeypatch.setattr(main, "_put_back", lambda state: False)
    first = main.call("request_commit", {"verify_command": "cd /work && echo x > BarIT.java", "message": "m"})
    assert first["committed"] is False and "NOT be undone" in first["error"]
    monkeypatch.undo()
    later = main.call("request_commit", {"verify_command": "true", "message": "m"})
    assert later["committed"] is False and "commits nothing more" in later["error"]


def test_req100_working_container_is_not_started_without_a_real_git_folder(judge_only, make_ctx, fake_runtime, tmp_path):
    import shutil

    ctx = make_ctx()
    shutil.move(str(ctx.workdir / ".git"), str(tmp_path / "moved-git"))
    (ctx.workdir / ".git").write_text("gitdir: /somewhere/else\n")
    worker = build_executor(ctx, WORKER, fake_runtime([]), None)
    out = worker.call("run_command", {"command": "true"})
    assert out["ok"] is False and ".git is not a folder" in out["error"]


# --- REQ-107 with the shipped defaults: roles split and the clean second run -------------------

@pytest.mark.docker
def test_req107_with_the_roles_split_the_commit_passes_both_runs_or_is_refused(judge_only, make_ctx, fake_runtime):
    write_policy(judge_only, agent={"main_role": "judge_only"}, clean_run=True)
    ctx = make_ctx()
    runtime = fake_runtime([])
    record_start_of(ctx)
    main, worker = build_executor(ctx, MAIN, runtime, None), build_executor(ctx, WORKER, runtime, None)
    worker.call("write_file", {"path": "src/bbtg/FooIT.java", "content": "class FooIT {}"})
    worker.call("write_file", {"path": ".gitignore", "content": "build/\n"})
    worker.call("run_command", {"command": "mkdir -p /work/build && echo jar > /work/build/prebuilt.jar; "
                                           "nohup python3 -m http.server 8317 >/dev/null 2>&1 & sleep 2"})
    for leaning in ("python3 -c \"import socket; socket.create_connection(('127.0.0.1', 8317), 3)\"", "test -f /work/build/prebuilt.jar"):
        refused = main.call("request_commit", {"verify_command": leaning, "message": "m"})
        assert refused["committed"] is False and "clean container" in refused["error"], refused
    assert git(ctx.workdir, "log", "--format=%s") == "init"
    assert git(ctx.workdir, "diff", "--cached", "--name-only") == ""
    out = main.call("request_commit", {
        "verify_command": "cd /work && mkdir -p build && touch build/out.class && test -f src/bbtg/FooIT.java", "message": "m"})
    assert out["committed"] is True and "src/bbtg/FooIT.java" in out["files"] and "build/prebuilt.jar" not in out["files"]


# --- REQ-108: a test that fails because of a defect of the target is marked and run with the others ----------

def _defect_item_schema() -> dict:
    import json
    schema = json.loads((REPO_ROOT / "harness/context_store/formats/bbtg.manifest.v1.json").read_text(encoding="utf-8"))
    return schema["properties"]["suspected_defects"]["items"]


@pytest.mark.parametrize("path", ["agent/main.md", "agent/context/main-judge-and-work.md"])
def test_req108_declaration_says_a_failing_test_is_marked_and_run_with_the_others(path):
    """One rule for every kind of test (2026-12-24): marked, kept running, reported; nothing waits for a permission."""
    text = (REPO_ROOT / path).read_text(encoding="utf-8")
    rule = text[text.index("- 실패한 테스트를 지우거나 건너뛰게 해서 확인을 통과시키지 않는다."):]
    for needed in ("기대는 그대로 둔다", '`@Tag("suspected-defect")`', "`.bbtg/manifest.json`의 `suspected_defects`",
                   "표시한 테스트를 포함해 전부 돌린다", "표시하지 않은 테스트가 실패하면 실패한다",
                   "기대의 근거를 확인", "계약 문서", "대상의 코드", "관례", "결함 의심", "사람에게 알린다"):
        assert needed in rule, (path, needed)
    report = next(line for line in text.splitlines() if "결함 의심은 항상 사용자에게 보고한다" in line)
    assert "`report_defect`" in report and "그 답에 달려 있지 않다" in report
    # the notice that tells what is wrong and the ground of the expectation goes out whatever the answer was: the
    # policy's short notice holds only kind, target and reason, and may have failed
    assert "무엇이 어긋나는지와 기대의 근거" in report and "무엇으로 답하든" in report and "`notified: false`" in report
    assert "대신 보냈다는 뜻" not in report
    for gone in ("예외는 하나다", "따로 두지 않는다", "따로 둔 것 말고는", '"set_apart_for_defects"'):
        assert gone not in text, (path, gone)
    # since REQ-250 the declaration names the key and the Schema holds the basis of each item
    assert "`suspected_defects`" in text and "`harness/context_store/formats/bbtg.manifest.v1.json`" in text
    assert "`basis`" in text, path   # the names of the basis values are told in the declaration itself
    assert "basis" in _defect_item_schema()["required"]


def test_req108_skills_ask_for_the_basis_of_an_expectation():
    report = get_skill(REPO_ROOT, "report").body
    assert "근거가 어디서 왔는지" in report and "결함 의심" in report and "표시한 테스트" in report
    assert "따로 둔 테스트" not in report and "따로 돌리는 방법" not in report
    # since REQ-113 a fourth basis: what the code did before the change, which makes it a regression
    assert "계약 문서, 서비스 코드, 변경 전의 코드가 정한 동작, 일반적인 관례" in get_skill(REPO_ROOT, "diagnose-failure").body


@pytest.mark.parametrize("path", ["agent/main.md", "agent/context/main-judge-and-work.md"])
def test_req108_manifest_example_holds_every_part_the_rule_asks_for(path):
    """The rule asks for the class, expected and actual, basis, reason; the format must have a place for each.
    Since REQ-250 that place is the Schema of the manifest, which the declaration names; it holds no example."""
    text = (REPO_ROOT / path).read_text(encoding="utf-8")
    assert "`harness/context_store/formats/bbtg.manifest.v1.json`" in text
    item = _defect_item_schema()["properties"]
    for key in ("class", "endpoint", "behavior", "expected", "actual", "basis", "reason"):
        assert key in item, key
    for key in ("how_to_run", "permitted"):   # the marked tests run in the normal command; nothing waits
        assert key not in item, key
    assert "@Disabled" in text and "확인용 명령에서도 돈다" in text   # what the mark may not be


def test_req108_tool_descriptions_hold_no_permission_gate_for_a_defect():
    """The defect is told through request_action; its answer changes nothing about the mark or the commit."""
    from harness.tools.specs import SPEC_BY_NAME

    action = SPEC_BY_NAME["request_action"].description
    assert "report_defect" in action and "답과 무관하게" in action and "기다리지 않는다" in action
    # "false: do not do it" holds for the kinds of action that are hard to undo; reporting a defect is not one,
    # and the policy's short notice (kind, target, reason; it may have failed) does not replace the report
    assert "되돌리기 어려운 행위라면" in action and "결함의 보고는 되돌리기 어려운 행위가 아니다" in action
    assert "notified" in action and "기대의 근거" in action and "true든 false든 따로 보낸다" in action
    commit = SPEC_BY_NAME["request_commit"].description
    assert "report_defect" not in commit and "허가" not in commit and "따로" not in commit


def test_req106_skill_names_where_the_result_goes_and_what_of_the_skill_holds():
    skill = get_skill(REPO_ROOT, "judge-tests")
    assert "/tmp/judge-run.json" in skill.body and "명령으로" in skill.body
    assert "판정 모드를 따른다" in skill.body and "한 번" in skill.body
    read_only = (REPO_ROOT / "agent/context/subagent-read-only.md").read_text(encoding="utf-8")
    assert "`/tmp`" in read_only


# --- REQ-137 of the batch spec: evaluation runs in a session other than the one that wrote the tests ------------

def test_req137_evaluation_runs_in_a_session_of_its_own(judge_only, make_ctx, fake_runtime):
    import shutil

    # Given the repository's skills: evaluate-tests runs only in a session of its own, and it is not read-only
    skill = get_skill(REPO_ROOT, "evaluate-tests")
    assert skill is not None and skill.own_session is True and skill.read_only is False
    for name in ("evaluate-tests", "write-event-tests"):
        shutil.copytree(REPO_ROOT / "skills" / name, judge_only / "skills" / name)
    # Given a main agent that only judges: it cannot take the evaluation into its own session, nor have a working
    # session (one that writes tests, with another skill) take it in or hand it to a session of its own
    runtime = fake_runtime([])
    ctx = make_ctx()
    main, worker = build_executor(ctx, MAIN, runtime, None), build_executor(ctx, WORKER, runtime, None)
    taken_in = main.call("delegate", {"mode": "inline", "skill": "evaluate-tests"})
    assert taken_in["ok"] is False and "own session" in taken_in["error"]
    bundled = worker.call("delegate", {"mode": "inline", "skill": "evaluate-tests"})
    assert bundled["ok"] is False and "own session" in bundled["error"]
    passed_on = worker.call("delegate", {"mode": "session", "skill": "evaluate-tests", "task": "평가해라"})
    assert passed_on["ok"] is False and "main agent only" in passed_on["error"] and runtime.specs == []
    # the main agent hands it to a session of its own, which gets the skill's body and is not a reading session
    seen = {}

    def judging(tools, message):
        seen["out"] = tools.call("delegate", {"mode": "session", "skill": "evaluate-tests", "task": "평가해라"})
        return "done"

    runtime = fake_runtime([judging, lambda tools, message: "평가 결과"])
    run(make_ctx(), runtime)
    assert seen["out"]["final_text"] == "평가 결과"
    assert runtime.specs[1].agent.depth == 1 and runtime.specs[1].agent.read_only is False
    goal = next(line for line in skill.body.splitlines() if line.startswith("이번에 만들거나 고친 테스트"))
    assert goal in runtime.specs[1].system_prompt
    # Given the main declarations: tests (REST and event tests) that were written or changed are evaluated, before a commit is
    # asked for, in a session other than the one that wrote them
    for path in ("agent/main.md", "agent/context/main-judge-and-work.md"):
        text = (REPO_ROOT / path).read_text(encoding="utf-8")
        line = next(line for line in text.splitlines()
                    if "테스트 코드를 만들거나 고쳤으면(REST Assured API 테스트와 이벤트 기반 동작 테스트 모두), 커밋을 요청하기 전에 평가" in line)
        assert "그 테스트를 쓴 세션이 아닌 세션" in line, path


@pytest.mark.parametrize("path", ["agent/main.md", "agent/context/main-judge-and-work.md", "README.md"])
def test_req136_no_sentence_says_the_check_of_a_commit_always_runs_in_the_container(path):
    """Since REQ-136 a main agent that only judges may ask for where host: no text may say the check of a commit
    always runs in the working container."""
    text = (REPO_ROOT / path).read_text(encoding="utf-8")
    for gone in ("`request_commit`의 확인용 명령은 맡긴 세션들이 쓰는 컨테이너에서 돈다",
                 "확인용 명령은 누가 커밋을 요청하든 작업 컨테이너에서 돈다"):
        assert gone not in text, (path, gone)
    if path == "agent/main.md":
        line = next(line for line in text.splitlines() if line.startswith("- `request_commit`의 확인용 명령은"))
        assert "`where`가 `host`가 아니면" in line and "호스트" in line


def test_req230_the_form_of_the_test_definition_is_for_files_written_or_changed_now():
    """An existing test is not changed only because it does not have the form (kind tag, coverage per case)."""
    definition = (REPO_ROOT / "agent/context/test-definition.md").read_text(encoding="utf-8")
    common = definition.split("## REST Assured API 테스트")[0]
    assert "이번에 만들거나 고치는 테스트 파일에 적용한다" in common
    for path in ("agent/main.md", "agent/context/main-judge-and-work.md"):
        text = (REPO_ROOT / path).read_text(encoding="utf-8")
        line = next(line for line in text.splitlines() if "이미 있는 테스트를 이유 없이 다시 만들지 않는다" in line)
        assert "형식(종류 태그, 케이스별 커버리지 등)에 맞지 않는다는 것만으로는" in line, path


def test_req234_every_test_is_compared_with_the_database_whatever_drives_it():
    from tests.harness.conftest import REPO_ROOT

    definition = (REPO_ROOT / "agent/context/test-definition.md").read_text(encoding="utf-8")
    write_tests, write_event_tests, evaluate = (
        (REPO_ROOT / f"skills/{name}/SKILL.md").read_text(encoding="utf-8")
        for name in ("write-tests", "write-event-tests", "evaluate-tests"))
    for text in (definition, write_tests, write_event_tests, evaluate):
        assert "`rest-api`" in text and "event-api" not in text
        assert "DB를 바꾸지 않는다는 것은 이유가 되지 않는다" in text
        assert "그대로" in text
        assert "한 번만 만들어 함께 쓴다" in text or text is evaluate
    for text in (definition, write_tests):
        assert "자기가 넣은 행과 자기 식별 값의 행만 견준다" in text
    # Work after or outside the response keeps the definition of the event-based tests.
    assert "응답 뒤나 응답 밖에서 하는 일" in definition
    assert "`measured_empty`" in write_event_tests and "`measured_empty`" in evaluate


def test_req235_tests_that_collide_in_the_shared_database_are_locked_only_where_they_collide():
    from tests.harness.conftest import REPO_ROOT

    for path in ("agent/context/test-definition.md", "skills/write-tests/SKILL.md", "skills/write-event-tests/SKILL.md"):
        text = (REPO_ROOT / path).read_text(encoding="utf-8")
        assert "부딪히는 부분만 한 번에 하나씩 돌린다" in text, path
        assert "잡을 기동하는 동안만 잠근다" in text and "`@ResourceLock`" in text, path
        assert "결함 의심으로 표시해 따로 둔다" in text, path
    assert "필요한 것보다 넓게 잠갔으면 돌려준다" in (REPO_ROOT / "skills/evaluate-tests/SKILL.md").read_text(encoding="utf-8")
