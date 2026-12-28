"""Run-wide and per-agent identity passed to every part of the harness."""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from pathlib import Path

from harness.skills import describe


@dataclass(frozen=True)
class AgentRef:
    agent_id: str
    parent_agent_id: str | None
    depth: int
    read_only: bool = False   # set by the harness when the session's skill only reads

    def to_json(self) -> str:
        return json.dumps(asdict(self))

    @classmethod
    def from_json(cls, text: str) -> "AgentRef":
        return cls(**json.loads(text))


@dataclass(frozen=True)
class RunContext:
    run_id: str
    workdir: Path
    project_root: Path
    policy_path: Path
    runtime_name: str
    request: str
    trigger: dict
    state_dir: Path  # this run's records and stop marker; outside the working folder
    # The service for a policy that names none, settled once by the entry point (harness.policy.settle_default_service).
    default_service: str | None = None
    default_service_source: str | None = None   # "manifest", "folder", "none" (settled: there is none); None: not settled

    def to_json(self) -> str:
        data = asdict(self)
        for key in ("workdir", "project_root", "policy_path", "state_dir"):
            data[key] = str(data[key])
        return json.dumps(data, ensure_ascii=False)

    @classmethod
    def from_json(cls, text: str) -> "RunContext":
        data = json.loads(text)
        for key in ("workdir", "project_root", "policy_path", "state_dir"):
            data[key] = Path(data[key])
        return cls(**data)


MAIN_AGENT = AgentRef("main", None, 0)


SKILLS_HEADING = "## 하위 행위 스킬과 위임"


def _main_declaration(agent_dir: Path, exposure: str, main_role: str = "judge_only") -> str:
    """main.md as written; for another exposure, its section on skills is swapped for that mode's.

    main.md declares a main agent that judges and hands the work over. Where the policy lets the
    main agent do the work as well, the earlier declaration is used.
    """
    earlier = agent_dir / "context" / "main-judge-and-work.md"
    source = earlier if main_role == "judge_and_work" and earlier.exists() else agent_dir / "main.md"
    text = source.read_text(encoding="utf-8")
    variant = agent_dir / "context" / f"skills-{exposure.replace('_', '-')}.md"
    if exposure == "delegate" or not variant.exists() or SKILLS_HEADING not in text:
        return text
    before, _, rest = text.partition(SKILLS_HEADING)
    _, marker, after = rest.partition("\n## ")
    return before + variant.read_text(encoding="utf-8").strip() + "\n" + marker + after


def effective_exposure(policy_value: str, runtime) -> str:
    """native_skill needs a runtime with a skill feature of its own; without one, skills are delegated."""
    if policy_value == "native_skill" and not getattr(runtime, "supports_native_skills", False):
        return "delegate"
    return policy_value


def goal_path(project_root: Path) -> Path:
    return project_root / "agent" / "context" / "goal.md"


def check_goal(project_root: Path) -> None:
    """Every session is given the goal, so a run without the file does not start."""
    if not goal_path(project_root).is_file():
        raise FileNotFoundError(f"the goal every session is given is missing: {goal_path(project_root)}")


def _goal(project_root: Path) -> str:
    """What every session works towards. Handed over as written; nothing here reads meaning into it."""
    return goal_path(project_root).read_text(encoding="utf-8")


def build_system_prompt(ctx: RunContext, policy, extra: str = "") -> str:
    """The main agent's declaration, the goal, the test definition and any format rules."""
    agent_dir = ctx.project_root / "agent"
    parts = [
        _main_declaration(agent_dir, policy.skill_exposure, getattr(policy, "main_role", "judge_only")),
        _goal(ctx.project_root),
        (agent_dir / "context" / "test-definition.md").read_text(encoding="utf-8"),
    ]
    if policy.format_rules:
        rules = "\n".join(f"- {rule}" for rule in policy.format_rules)
        parts.append("# 형식 규칙 (정책이 정한 것)\n\n" + rules)
    if extra:
        parts.append(extra)
    return "\n\n".join(part.strip() for part in parts) + "\n"


def build_sub_prompt(ctx: RunContext, policy, skill_body: str | None, skills: list | None = None,
                     read_only: bool = False) -> str:
    """What a delegated session starts from: the skill's declaration and the shared context.

    skills: what the session may take into itself to carry several pieces of work together.
    A session that only reads is given none.
    """
    agent_dir = ctx.project_root / "agent"
    parts = []
    if skill_body:
        parts.append(skill_body)
    earlier = agent_dir / "context" / "subagent-judge-and-work.md"
    reading = agent_dir / "context" / "subagent-read-only.md"
    judge_and_work = getattr(policy, "main_role", "judge_only") == "judge_and_work"
    if read_only and reading.exists():
        shared = reading
    else:
        shared = earlier if judge_and_work and earlier.exists() else agent_dir / "context" / "subagent.md"
    if shared.exists():
        parts.append(shared.read_text(encoding="utf-8"))
    parts.append(_goal(ctx.project_root))
    if skills and not judge_and_work:
        lines = "\n".join(f"- {skill.name}: {describe(skill)}{_marks(skill)}" for skill in skills)
        parts.append("# 하위 행위 스킬\n\n" + lines)
    parts.append((agent_dir / "context" / "test-definition.md").read_text(encoding="utf-8"))
    if policy.format_rules:
        rules = "\n".join(f"- {rule}" for rule in policy.format_rules)
        parts.append("# 형식 규칙 (정책이 정한 것)\n\n" + rules)
    parts.append("# 정책 요약\n\n" + policy.summary())
    parts.append(f"# 작업 폴더\n\n- 호스트 경로: {ctx.workdir}\n"
                 "- 파일 도구의 경로는 이 폴더 기준 상대 경로다. 컨테이너 안에서는 /work 다.")
    return "\n\n".join(part.strip() for part in parts) + "\n"


def _marks(skill) -> str:
    marks = [name for name, on in (("별도 세션 전용", skill.own_session), ("읽기 전용", skill.read_only)) if on]
    return f" ({', '.join(marks)})" if marks else ""


def _demote(body: str) -> str:
    """Skill headings one level down, so that they sit under the skill's own heading."""
    return "\n".join("#" + line if line.startswith("## ") else line for line in body.strip().splitlines())


def build_first_message(ctx: RunContext, policy, skills: list) -> str:
    """Hands over the request as written, plus where things are. It interprets nothing."""
    trigger = ctx.trigger or {}
    trigger_lines = [f"- {key}: {value}" for key, value in trigger.items() if value is not None]
    exposure = getattr(policy, "skill_exposure", "delegate")
    if exposure == "skill_tool":
        heading = "# 스킬"
        skill_lines = [f"- {skill.name}: {describe(skill)}" for skill in skills]
    elif exposure == "native_skill":
        heading = "# 스킬"
        skill_lines = ["- 스킬은 런타임의 스킬 기능으로 주어져 있다."] if skills else []
        # a skill that must have its own session is left out of the runtime's bundle: named here, or it is unknown
        skill_lines += [f"- {skill.name}: {describe(skill)}{_marks(skill)}" for skill in skills if skill.own_session]
    elif exposure == "preload":
        heading = "# 하위 행위 선언"
        # a skill that must have its own session is named here; its body goes to that session only
        skill_lines = [f"## 선언: {skill.name}\n\n{skill.summary}\n\n"
                        + ("별도 세션 전용이다. `delegate`의 `session` 방식으로만 맡긴다." if skill.own_session
                           else _demote(skill.body))
                        for skill in skills]
    elif getattr(policy, "main_role", "judge_only") == "judge_only":
        heading = "# 하위 행위 스킬"
        skill_lines = [f"- {skill.name}: {describe(skill)}{_marks(skill)}" for skill in skills]
    else:
        heading = "# 하위 행위 스킬"
        skill_lines = [f"- {skill.name}: {skill.summary}" for skill in skills]
    return "\n".join(
        [
            "# 요청",
            "<<<REQUEST",
            ctx.request,
            "REQUEST>>>",
            "",
            "# 트리거",
            *(trigger_lines or ["- (정보 없음)"]),
            "",
            "# 작업 폴더",
            f"- 호스트 경로: {ctx.workdir}",
            "- 파일 도구의 경로는 이 폴더 기준 상대 경로다. 컨테이너 안에서는 /work 다.",
            "",
            "# 정책 요약",
            policy.summary(),
            "",
            heading,
            *(skill_lines or ["- (없음)"]),
        ]
    )
