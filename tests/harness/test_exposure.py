"""How lower-action declarations reach the agent: four ways, chosen in the policy."""
import json

import pytest
import yaml

from harness.context import MAIN_AGENT, build_first_message, build_system_prompt
from harness.skills import list_skills
from harness.policy import load_policy
from harness.records import RecordStore
from harness.runtime.claude_cli import ClaudeCliRuntime
from harness.runtime.base import SessionSpec
from harness.tools.executor import build_executor
from harness.tools.specs import tool_specs
from tests.harness.conftest import REPO_ROOT, add_skill, write_policy


def expose(project_root, mode):
    write_policy(project_root, agent={"skill_exposure": mode})
    return load_policy(project_root / "policy/policy.yaml")


def test_req077_default_follows_main(make_ctx, project_root, fake_runtime):
    from harness.entry import run

    add_skill(project_root, "write-tests", "테스트를 쓴다", "## 목표\nBODY-OF-WRITE-TESTS")

    # Given a policy that does not name skill_exposure, the value is delegate.
    data = yaml.safe_load((project_root / "policy/policy.yaml").read_text())
    data["agent"].pop("skill_exposure", None)
    (project_root / "policy/policy.yaml").write_text(yaml.safe_dump(data, allow_unicode=True))
    assert load_policy(project_root / "policy/policy.yaml").skill_exposure == "delegate"

    # Given the repository's policy, the main agent only judges and skills are given by delegate.
    shipped = load_policy(REPO_ROOT / "policy/policy.yaml")
    assert (shipped.main_role, shipped.skill_exposure) == ("judge_only", "delegate")

    # Given delegate, the first message names each skill with its summary and not its body.
    delegate = expose(project_root, "delegate")
    message = build_first_message(make_ctx(), delegate, list_skills(project_root))
    assert "- write-tests: 테스트를 쓴다" in message and "BODY-OF-WRITE-TESTS" not in message

    # Given skill_tool, the tool load_skill is given.
    assert "load_skill" in [spec.name for spec in tool_specs(expose(project_root, "skill_tool"), MAIN_AGENT)]

    # Given preload, the first message holds the skill's body.
    preload = expose(project_root, "preload")
    assert "BODY-OF-WRITE-TESTS" in build_first_message(make_ctx(), preload, list_skills(project_root))

    # Given a main agent that works itself and native_skill, the skills are given as the runtime's feature.
    write_policy(project_root, agent={"main_role": "judge_and_work", "skill_exposure": "native_skill"})
    runtime = fake_runtime([lambda tools, message: "done"], supports_native_skills=True)
    record = run(make_ctx(), runtime)
    assert "스킬은 런타임의 스킬 기능으로 주어져 있다" in runtime.messages[0]
    assert "- write-tests: 테스트를 쓴다" not in runtime.messages[0]
    assert record["skill_exposure"] == {"policy": "native_skill", "used": "native_skill"}


def test_req077_own_session_skills_are_named_under_native_skill(make_ctx, project_root, fake_runtime, tmp_path):
    from pathlib import Path

    from harness.entry import run

    working = {"main_role": "judge_and_work", "skill_exposure": "native_skill"}
    write_policy(project_root, agent=working)
    add_skill(project_root, "apart", "따로 판정한다", use_when="커밋 전에", head="own_session: true\n")
    add_skill(project_root, "write-tests", "테스트를 쓴다", use_when="새 테스트가 필요할 때")

    # The runtime's skill bundle leaves the own-session skill out and carries the other one.
    bundled = {}

    def runner(argv, env, cwd, stdin):
        plugin = Path(argv[argv.index("--plugin-dir") + 1])
        bundled["names"] = sorted(path.name for path in (plugin / "skills").iterdir())
        return 0, json.dumps({"result": "ok", "is_error": False, "total_cost_usd": 0, "usage": {}})

    ctx = make_ctx()
    ClaudeCliRuntime(runner=runner).start_session(SessionSpec("S", ctx.workdir, MAIN_AGENT, ctx)).send("m")
    assert "apart" not in bundled["names"] and "write-tests" in bundled["names"]

    # The first message names the own-session skill with its description and the mark; the bundled one is not
    # listed (the runtime gives it).
    runtime = fake_runtime([lambda tools, message: "done"], supports_native_skills=True)
    run(make_ctx(), runtime)
    message = runtime.messages[0]
    assert "스킬은 런타임의 스킬 기능으로 주어져 있다" in message
    assert "- apart: 따로 판정한다. 쓸 때: 커밋 전에 (별도 세션 전용)" in message
    assert "write-tests" not in message and "sample-skill" not in message

    # With the repository's own skills, the two own-session skills are named.
    real = REPO_ROOT / "policy/policy.yaml"
    policy_path = tmp_path / "real-policy.yaml"
    data = yaml.safe_load(real.read_text())
    data["agent"] = working
    policy_path.write_text(yaml.safe_dump(data, allow_unicode=True))
    runtime = fake_runtime([lambda tools, message: "done"], supports_native_skills=True)
    run(make_ctx(project_root=REPO_ROOT, policy_path=policy_path), runtime)
    named = [line for line in runtime.messages[0].splitlines() if "(별도 세션 전용" in line]
    assert sorted(line.split(":", 1)[0] for line in named) == ["- evaluate-tests", "- judge-tests"]
    assert not any(line.startswith("- write-event-tests:") for line in runtime.messages[0].splitlines())


def test_req078_fallback_without_skill_support(make_ctx, project_root, fake_runtime):
    from harness.entry import run

    write_policy(project_root, agent={"main_role": "judge_and_work", "skill_exposure": "native_skill"})
    (project_root / "agent/context/main-judge-and-work.md").write_text(
        "# 메인\n\n## 하위 행위 스킬과 위임\nDELEGATE-SECTION\n\n## 역할\n끝\n")
    (project_root / "agent/context/skills-native-skill.md").write_text("## 스킬과 위임\nNATIVE-SECTION\n")

    runtime = fake_runtime([lambda tools, message: "done"])
    ctx = make_ctx()
    record = run(ctx, runtime)
    assert "# 하위 행위 스킬" in runtime.messages[0] and "- sample-skill: 시험용 스킬" in runtime.messages[0]
    assert "DELEGATE-SECTION" in runtime.specs[0].system_prompt
    assert "## 스킬과 위임" not in runtime.specs[0].system_prompt
    assert record["skill_exposure"] == {"policy": "native_skill", "used": "delegate"}
    on_disk = json.loads((ctx.state_dir / "runs" / f"{ctx.run_id}.json").read_text())
    assert on_disk["skill_exposure"] == {"policy": "native_skill", "used": "delegate"}
    assert "module_exposure" not in on_disk

    runtime = fake_runtime([lambda tools, message: "done"], supports_native_skills=True)
    record = run(make_ctx(), runtime)
    assert "스킬은 런타임의 스킬 기능으로 주어져 있다" in runtime.messages[0]
    assert "- sample-skill: 시험용 스킬" not in runtime.messages[0]
    assert "## 스킬과 위임" in runtime.specs[0].system_prompt
    assert "DELEGATE-SECTION" not in runtime.specs[0].system_prompt
    assert record["skill_exposure"] == {"policy": "native_skill", "used": "native_skill"}

    seen = {}

    def runner(argv, env, cwd, stdin):
        seen["argv"] = argv
        return 0, json.dumps({"result": "ok", "is_error": False, "total_cost_usd": 0, "usage": {}})

    ctx = make_ctx()
    ClaudeCliRuntime(runner=runner).start_session(SessionSpec("S", ctx.workdir, MAIN_AGENT, ctx)).send("m")
    assert "--plugin-dir" in seen["argv"]


def test_default_is_delegate_and_unchanged(make_ctx, project_root):
    add_skill(project_root, "write-tests", "테스트를 쓴다", "## 목표\nBODY-OF-WRITE-TESTS")
    policy = load_policy(project_root / "policy/policy.yaml")
    ctx = make_ctx()
    assert policy.skill_exposure == "delegate"
    message = build_first_message(ctx, policy, list_skills(project_root))
    assert "# 하위 행위 스킬" in message and "- write-tests: 테스트를 쓴다" in message
    assert "BODY-OF-WRITE-TESTS" not in message
    assert "load_skill" not in [spec.name for spec in tool_specs(policy, MAIN_AGENT)]
    assert len(tool_specs(policy, MAIN_AGENT)) == 13


def test_unknown_exposure_is_rejected(project_root):
    with pytest.raises(ValueError, match="skill_exposure"):
        expose(project_root, "something")


def test_earlier_name_of_the_setting_is_still_read(project_root):
    write_policy(project_root, agent={"module_exposure": "preload", "main_role": "judge_and_work"})
    assert load_policy(project_root / "policy/policy.yaml").skill_exposure == "preload"


@pytest.mark.parametrize("agent", [{"module_exposure": "something", "main_role": "judge_and_work"},
                                   {"module_exposure": "preload", "main_role": "judge_only"}])   # these two do not go together
def test_wrong_value_under_the_earlier_name_is_rejected_by_that_name(project_root, agent):
    write_policy(project_root, agent=agent)
    with pytest.raises(ValueError, match="agent.module_exposure"):
        load_policy(project_root / "policy/policy.yaml")


def test_both_names_of_the_setting_together_are_rejected(project_root):
    write_policy(project_root, agent={"module_exposure": "delegate", "skill_exposure": "delegate"})
    with pytest.raises(ValueError, match="earlier name"):
        load_policy(project_root / "policy/policy.yaml")


def test_skill_tool_lists_descriptions_and_loads_bodies(make_ctx, project_root, fake_runtime):
    add_skill(project_root, "write-tests", "테스트를 쓴다", "## 목표\nBODY-OF-WRITE-TESTS",
               use_when="새 테스트 코드를 써야 할 때")
    policy = expose(project_root, "skill_tool")
    ctx = make_ctx()
    message = build_first_message(ctx, policy, list_skills(project_root))
    assert "# 스킬" in message and "write-tests" in message and "새 테스트 코드를 써야 할 때" in message
    assert "BODY-OF-WRITE-TESTS" not in message
    assert "load_skill" in [spec.name for spec in tool_specs(policy, MAIN_AGENT)]
    tools = build_executor(ctx, MAIN_AGENT, fake_runtime([]))
    out = tools.call("load_skill", {"name": "write-tests"})
    assert out["ok"] and "BODY-OF-WRITE-TESTS" in out["body"]
    missing = tools.call("load_skill", {"name": "nope"})
    assert missing["ok"] is False and "write-tests" in missing["error"]


def test_load_skill_is_not_available_in_other_modes(make_ctx, project_root, fake_runtime):
    add_skill(project_root, "write-tests", "테스트를 쓴다", "## 목표\nB")
    tools = build_executor(make_ctx(), MAIN_AGENT, fake_runtime([]))
    assert tools.call("load_skill", {"name": "write-tests"})["ok"] is False


def test_preload_puts_every_body_in_the_first_message(make_ctx, project_root):
    add_skill(project_root, "write-tests", "테스트를 쓴다", "## 목표\nBODY-ONE")
    add_skill(project_root, "run-tests", "테스트를 돌린다", "## 목표\nBODY-TWO")
    policy = expose(project_root, "preload")
    message = build_first_message(make_ctx(), policy, list_skills(project_root))
    assert "BODY-ONE" in message and "BODY-TWO" in message


@pytest.mark.parametrize("mode", ["delegate", "skill_tool", "native_skill", "preload"])
def test_system_prompt_describes_the_way_in_use(mode, make_ctx):
    """With the real declarations: each mode gets its own section, the rest of main.md is the same."""
    project_root = REPO_ROOT
    data = yaml.safe_load((project_root / "policy/policy.yaml").read_text())
    # every way but delegate hands a skill's body to the main session, so it needs the earlier role
    data["agent"] = {"skill_exposure": mode, "main_role": "judge_only" if mode == "delegate" else "judge_and_work"}
    ctx = make_ctx()
    ctx.policy_path.write_text(yaml.safe_dump(data, allow_unicode=True))
    real = type(ctx)(**{**ctx.__dict__, "project_root": project_root})
    prompt = build_system_prompt(real, load_policy(real.policy_path))
    main_text = (project_root / "agent/main.md").read_text()
    if mode == "delegate":
        assert main_text.strip() in prompt
    else:
        assert "## 판단 기록" in prompt and "## 역할" in prompt
        assert "하위 행위 스킬은 한 가지 일의 목표와 제약을 선언한 것이다" not in prompt
        assert ("load_skill" in prompt) == (mode == "skill_tool")
    assert "`session`" in prompt   # delegating to a separate session stays available in every mode


def test_every_real_skill_says_when_to_use_it():
    skills = list_skills(REPO_ROOT)
    assert len(skills) >= 9 and all(skill.use_when for skill in skills)


OK_STREAM = "\n".join(json.dumps(event, ensure_ascii=False) for event in [
    {"type": "system", "subtype": "init"},
    {"type": "assistant", "message": {"content": [
        {"type": "tool_use", "name": "mcp__bbtg__run_command", "input": {"command": "ls"}}]}},
    {"type": "assistant", "message": {"content": [
        {"type": "tool_use", "name": "Skill", "input": {"skill": "bbtg:write-tests"}},
        {"type": "tool_use", "name": "mcp__bbtg__read_file", "input": {"path": "a"}}]}},
    {"type": "result", "subtype": "success", "result": "끝", "is_error": False, "total_cost_usd": 0.02,
     "usage": {"input_tokens": 3, "output_tokens": 4}},
])


def test_native_skill_passes_a_plugin_and_records_skill_use(make_ctx, project_root):
    add_skill(project_root, "write-tests", "테스트를 쓴다", "## 목표\nBODY-OF-WRITE-TESTS",
               use_when="새 테스트 코드를 써야 할 때")
    expose(project_root, "native_skill")
    ctx = make_ctx()
    seen = {}

    def runner(argv, env, cwd, stdin):
        seen["argv"] = argv
        plugin = argv[argv.index("--plugin-dir") + 1]
        from pathlib import Path

        seen["manifest"] = json.loads((Path(plugin) / ".claude-plugin/plugin.json").read_text())
        seen["skill"] = (Path(plugin) / "skills/write-tests/SKILL.md").read_text()
        return 0, OK_STREAM

    result = ClaudeCliRuntime(runner=runner).start_session(SessionSpec("S", ctx.workdir, MAIN_AGENT, ctx)).send("m")
    argv = seen["argv"]
    assert argv[argv.index("--tools") + 1] == "Skill"
    assert "Skill" in argv[argv.index("--allowedTools") + 1].split(",")
    assert argv[argv.index("--output-format") + 1] == "stream-json"
    assert seen["manifest"]["name"] == "bbtg"
    head = yaml.safe_load(seen["skill"].split("---")[1])
    assert head["name"] == "write-tests" and "새 테스트 코드를 써야 할 때" in head["description"]
    assert "BODY-OF-WRITE-TESTS" in seen["skill"]
    assert result.final_text == "끝" and result.stop_reason == "completed" and result.usage.cost_usd == 0.02
    rows = RecordStore(ctx.state_dir, ctx.run_id, []).read_all()
    used = [row for row in rows if row["kind"] == "tool_call" and row["tool"] == "Skill"]
    assert len(used) == 1 and used[0]["args"]["skill"] == "bbtg:write-tests"
    assert used[0]["result"] == {"ok": True, "after_tool_calls": 1, "of_tool_calls": 3}


def test_other_modes_keep_the_runtime_closed(make_ctx, project_root):
    write_policy(project_root, agent={"skill_exposure": "delegate"})
    seen = {}

    def runner(argv, env, cwd, stdin):
        seen["argv"] = argv
        return 0, json.dumps({"result": "ok", "is_error": False, "total_cost_usd": 0, "usage": {}})

    ctx = make_ctx()
    ClaudeCliRuntime(runner=runner).start_session(SessionSpec("S", ctx.workdir, MAIN_AGENT, ctx)).send("m")
    argv = seen["argv"]
    assert argv[argv.index("--tools") + 1] == "" and "--plugin-dir" not in argv
