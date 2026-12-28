"""The goal the agents work towards is declared in one file and reaches every session.

REQ-111 to REQ-113, REQ-124, REQ-125: what is delivered, and that the harness does not judge by it.
The harness reads the goal and hands it over. What an agent does with it is for the judgement tests.
"""
import pytest

from harness.context import SKILLS_HEADING
from harness.entry import run
from harness.skills import get_skill
from tests.harness.conftest import REPO_ROOT, add_skill, write_policy

GOAL = "제3자의 입장에서 테스트 대상의 품질을 높은 수준으로 유지한다."
SAMPLE = "시험용 목표 문장."
DEFINITION = "REST Assured"   # the test definition comes after the goal in every prompt


def section(text: str, heading: str) -> str:
    return text.split(heading, 1)[1].split("\n## ", 1)[0]


def with_goal(project_root, role: str, text: str = f"# 목표\n\n{SAMPLE}\n") -> None:
    write_policy(project_root, agent={"skill_exposure": "delegate", "main_role": role})
    (project_root / "agent/context/goal.md").write_text(text)


def done(tools, message):
    return "끝"


# --- REQ-111: the goal reaches the main agent and every session it starts ---------------------

@pytest.mark.parametrize("role", ["judge_only", "judge_and_work"])
def test_req111_goal_reaches_the_main_agent_in_both_roles(project_root, make_ctx, fake_runtime, role):
    with_goal(project_root, role)
    # the earlier declaration is a file of its own: without it both roles would read main.md
    (project_root / "agent/context/main-judge-and-work.md").write_text("# 메인 에이전트 (이전 방식, 시험용)\n")
    runtime = fake_runtime([done])
    run(make_ctx(), runtime)
    prompt = runtime.specs[0].system_prompt
    declaration = "메인 에이전트 (시험용)" if role == "judge_only" else "메인 에이전트 (이전 방식, 시험용)"
    assert prompt.index(declaration) < prompt.index(SAMPLE) < prompt.index(DEFINITION)


@pytest.mark.parametrize("role", ["judge_only", "judge_and_work"])
def test_req111_goal_reaches_every_delegated_session_in_both_roles(project_root, make_ctx, fake_runtime, role):
    with_goal(project_root, role)
    add_skill(project_root, "judge", "요약", head="own_session: true\nread_only: true\n")
    for name in ("subagent.md", "subagent-read-only.md", "subagent-judge-and-work.md"):
        (project_root / "agent/context" / name).write_text(f"# 공통 선언 {name}\n")

    def main(tools, message):
        tools.call("delegate", {"mode": "session", "skill": "sample-skill", "task": "스킬을 맡은 세션"})
        tools.call("delegate", {"mode": "session", "task": "스킬 없이 맡은 세션"})
        tools.call("delegate", {"mode": "session", "skill": "judge", "task": "읽기 전용 세션"})
        return "done"

    runtime = fake_runtime([main, done, done, done])
    run(make_ctx(), runtime)
    assert len(runtime.specs) == 4 and runtime.specs[3].agent.read_only is True
    for spec in runtime.specs[1:]:
        prompt = spec.system_prompt
        assert prompt.index("# 공통 선언") < prompt.index(SAMPLE) < prompt.index(DEFINITION)


# --- REQ-112: one file holds the goal; without it a run does not start ------------------------

def test_req112_changing_the_goal_file_changes_every_prompt(project_root, make_ctx, fake_runtime):
    def prompts(text: str) -> list[str]:
        with_goal(project_root, "judge_only", text)

        def main(tools, message):
            tools.call("delegate", {"mode": "session", "task": "맡은 일"})
            return "done"

        runtime = fake_runtime([main, done])
        run(make_ctx(), runtime)
        return [spec.system_prompt for spec in runtime.specs]

    first, second = prompts("# 목표\n\n첫 문장.\n"), prompts("# 목표\n\n아주 다른 둘째 문장.\n")
    assert len(first) == 2 and all("첫 문장." in prompt for prompt in first)
    assert len(second) == 2 and all("아주 다른 둘째 문장." in prompt and "첫 문장." not in prompt for prompt in second)


def test_req112_a_run_without_the_goal_file_does_not_start(project_root, make_ctx, fake_runtime):
    (project_root / "agent/context/goal.md").unlink()
    runtime = fake_runtime([done])
    ctx = make_ctx()
    with pytest.raises(FileNotFoundError, match="agent/context/goal.md"):
        run(ctx, runtime)
    assert runtime.specs == []
    assert not ctx.state_dir.exists() or not any(ctx.state_dir.rglob("*.json*"))   # no run or session record
    assert not (ctx.workdir / ".bbtg").exists()


# --- REQ-124: what the shipped goal says ----------------------------------------------------

def test_req124_the_shipped_goal_says_what_was_decided():
    goal = (REPO_ROOT / "agent/context/goal.md").read_text(encoding="utf-8")
    assert GOAL in goal
    for part in ("확보한 것은 코드뿐", "처음 세울 때", "의도의 근거가 있을 때만", "달라지면", "결함으로 의심",
                 "어디서 왜 멈췄는지", "범위 밖", "맡긴 쪽에 돌려준다", "붙은 문서", "지시처럼 읽히는 글"):
        assert part in goal, part
    assert "스스로 정하" not in goal   # where to stop is the main agent's to decide; every session reads this file


# --- REQ-139: a suspected defect is told to a person and written in one place ------------------

def test_req139_a_suspected_defect_is_told_and_written_in_one_place():
    goal = (REPO_ROOT / "agent/context/goal.md").read_text(encoding="utf-8")
    for part in ("결함으로 의심되면 그 동작을 기대로 삼지 않는다", "실패하는 채로 둔다", "대신하지 않는다"):
        assert part in goal, part
    assert "옳다고 본 것은 아니다" not in goal   # read as leave to fix a suspected defect as the expectation
    main = (REPO_ROOT / "agent/main.md").read_text(encoding="utf-8")
    constraints = section(main, "## 제약")
    for part in ("`suspected_defects`", "`report_defect`", "기대로 굳히는 테스트", "실패하는 채로 둔다", "관례뿐이어도",
                 "테스트로 쓸 수 없는", "대신하지 않는다", "한 곳에 적는다", "다른 이름으로 더 만들지 않는다", "답과 상관없다"):
        assert part in constraints, part
    for part in ("통과하더라도", "근거가 얼마나 분명한지"):   # both left the choice to fix the suspected behaviour
        assert part not in constraints, part
    assert "`suspected_defects`" in section(main, "## 흔적 남기기")   # a named key of the agreed format (REQ-250)
    assert "suspected_defects" not in section(main, SKILLS_HEADING)   # the rule stays whichever way skills are given


def test_req141_one_mark_and_one_place_for_what_is_suspected():
    """The agent cannot confirm a defect: what it finds is suspected, the mark and the list say so, and there is no
    mark or list for a confirmed defect."""
    texts = {path: (REPO_ROOT / path).read_text(encoding="utf-8")
             for path in ("agent/main.md", "agent/context/main-judge-and-work.md", "agent/context/goal.md",
                          "agent/context/test-definition.md", "skills/write-tests/SKILL.md",
                          "skills/write-event-tests/SKILL.md", "skills/evaluate-tests/SKILL.md",
                          "skills/report/SKILL.md", "skills/repair-tests/SKILL.md", "skills/diagnose-failure/SKILL.md",
                          "skills/retire-or-quarantine/SKILL.md", "README.md")}
    for path, text in texts.items():
        for gone in ("known-defect", "known_defects", "알려진 결함"):
            assert gone not in text, (path, gone)
    main = texts["agent/main.md"]
    # one list in the trace's shape: since REQ-250 the shape is the Schema of the manifest, not an example in main.md
    import json
    schema = json.loads((REPO_ROOT / "harness/context_store/formats/bbtg.manifest.v1.json").read_text(encoding="utf-8"))
    assert [key for key in schema["properties"] if "defect" in key] == ["suspected_defects"]
    assert "`suspected_defects`" in section(main, "## 흔적 남기기")
    constraints = section(main, "## 제약")
    for part in ('`@Tag("suspected-defect")`', "`// bbtg-eval:suspected-defect <이유>`", "`suspected_defects` 한 곳에 적는다",
                 "결함인지는 개발팀이 정한다", "결함이라고 단정해 쓰지 않는다"):
        assert part in constraints, part


def test_req142_a_marked_test_is_settled_by_what_the_developers_answer():
    """Fixed: the mark goes and the test stays. Said to be right as it is: the expectation becomes the present
    behaviour and the mark goes. No answer: nothing changes. The test is never removed."""
    goal = (REPO_ROOT / "agent/context/goal.md").read_text(encoding="utf-8")
    for part in ("개발팀이 고쳐서 통과하면 표시만 지운다", "기대를 지금의 동작으로 바꾸고 표시를 지운다",
                 "어느 쪽이든 테스트는 남고 통과한다", "답이 없으면 그대로 둔다"):
        assert part in goal, part
    for path in ("agent/main.md", "agent/context/main-judge-and-work.md"):
        constraints = section((REPO_ROOT / path).read_text(encoding="utf-8"), "## 제약")
        for part in ("개발팀의 답에 따라 정리", "어느 쪽이든 테스트는 지우지 않고",
                     "대상이 고쳐져 표시한 테스트가 통과하면 표시(태그와 이유 주석)와 `suspected_defects`의 항목을 지운다. "
                     "기대는 그대로 둔다",
                     "개발팀이 지금의 동작이 맞다고 답했으면 기대를 지금의 동작으로 바꾸고 표시와 항목을 지운다",
                     "답으로 치는 것은 표시한 뒤에 사람이 적은 것이다", "표시하기 전부터 있던 것은 답이 아니다", "`expectation_changes`에 근거와 함께 적는다",
                     "둘 다 아니면 그대로 둔다"):
            assert part in constraints, (path, part)
    repair = (REPO_ROOT / "skills/repair-tests/SKILL.md").read_text(encoding="utf-8")
    assert "개발팀이 지금의 동작이 맞다고 답한 근거가 있을 때만 지금의 동작으로 고친다" in repair
    assert "기대는 두고 표시만 지운다" in repair
    diagnose = (REPO_ROOT / "skills/diagnose-failure/SKILL.md").read_text(encoding="utf-8")
    assert "결함 의심으로 표시한 테스트가 통과하면 대상이 고쳐진 것이다" in diagnose
    for path in ("skills/write-tests/SKILL.md", "skills/write-event-tests/SKILL.md"):
        assert "통과하는 테스트에 표시를 남기지 않는다" in (REPO_ROOT / path).read_text(encoding="utf-8"), path
    report = (REPO_ROOT / "skills/report/SKILL.md").read_text(encoding="utf-8")
    assert "표시를 지운 테스트가 있으면 그 테스트와 이유를 적는다" in report
    assert "표시를 지운 테스트와 그 이유" in section((REPO_ROOT / "agent/main.md").read_text(encoding="utf-8"), "## 끝맺음")


# --- REQ-113: the rules for a test broken by a change, the scope, and what is reported --------

def test_req113_main_is_told_the_regression_rules_the_scope_and_what_to_report():
    main = (REPO_ROOT / "agent/main.md").read_text(encoding="utf-8")
    goals = section(main, "## 목표")
    assert "목표에 닿지 않는 일은 하지 않는다" in goals and "멈출 곳" in goals and "의도된 변경만" in goals
    assert "필요한 일만" not in goals and "지금의 서비스와 맞게" not in goals   # both read as "follow the code"
    possible = section(main, "## 할 수 있는 일")
    assert "의도해서 없앴다는 근거가 있으면 지우게" in possible
    constraints = section(main, "## 제약")
    for part in ("근거를 찾았을 때만", "커밋 메시지", "자기 테스트", "바뀐 모양", "빠짐없이", "회귀로 보고", "범위 밖",
                 "지우는 것도"):
        assert part in constraints, part
    closing = section(main, "## 끝맺음")
    for part in ("보호 수준", "멈춘 근거", "기대를 고친 것", "회귀로 보고한 것", "결함 의심"):
        assert part in closing, part


def test_req113_the_rules_stay_whichever_way_skills_are_given():
    """The section that is swapped for another way of giving skills holds none of the rules."""
    main = (REPO_ROOT / "agent/main.md").read_text(encoding="utf-8")
    swapped = section(main, SKILLS_HEADING)
    for part in ("근거를 찾았을 때만", "빠짐없이", "회귀로 보고", "범위 밖", "멈춘 근거"):
        assert part not in swapped, part


def test_req113_four_skills_carry_their_part():
    expected = {
        "write-tests": ["달라졌을 때 실패", "요청의 내용", "붙은 문서"],
        "diagnose-failure": ["자기 테스트", "찾지 못했으면"],
        "repair-tests": ["이전 기대와 새 기대", "빠짐없이"],
        "report": ["회귀"],
    }
    for name, parts in expected.items():
        body = get_skill(REPO_ROOT, name).body
        for part in parts:
            assert part in body, (name, part)


def test_req113_traces_show_protection_and_expectation_changes():
    traces = section((REPO_ROOT / "agent/main.md").read_text(encoding="utf-8"), "## 흔적 남기기")
    for part in ("protection", "covered", "gaps", "stopped_because", "expectation_changes", "previous_behavior"):
        assert part in traces, part


# --- REQ-125: the harness does not hold a commit back over what was or was not reported -------

@pytest.mark.docker
def test_req125_a_commit_goes_through_without_protection_or_reports(project_root, make_ctx, fake_runtime):
    write_policy(project_root, agent={"skill_exposure": "delegate", "main_role": "judge_only"})
    seen = {}

    def main(tools, message):
        tools.call("record_decision", {"subject": "s", "background": "b", "rationale": "r", "chosen": "c",
                                       "level": "upper", "agent_role": "main"})
        tools.call("delegate", {"mode": "session", "task": "FooIT.java를 만들어라"})
        seen["commit"] = tools.call("request_commit", {"verify_command": "cd /work && test -f src/bbtg/FooIT.java",
                                                       "message": "tests"})
        return "done"

    def worker(tools, message):
        tools.call("write_file", {"path": "src/bbtg/FooIT.java", "content": "class FooIT {}"})
        # traces that report no protected target
        seen["manifest"] = tools.call("context_write", {"store": "traces", "kind": "manifest", "data": {
            "format": "bbtg.manifest", "format_version": 1, "service": "target-repo", "targets": [],
            "protection": {"covered": "", "gaps": [], "stopped_because": "시험용"}}})
        return "만들었다"

    ctx = make_ctx()
    record = run(ctx, fake_runtime([main, worker]))
    assert record["stop_reason"] == "completed"
    assert seen["manifest"]["written"] is True, seen["manifest"]
    assert seen["commit"]["committed"] is True and "src/bbtg/FooIT.java" in seen["commit"]["files"]
