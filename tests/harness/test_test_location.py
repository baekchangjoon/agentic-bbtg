"""Where the generated tests go (tests.dir)."""
import pytest

from harness.entry import run
from tests.harness.conftest import add_skill, write_policy
from tests.judgement import runner
from tests.judgement.observe import Observation


def _sessions(make_ctx, fake_runtime):
    """A main session that hands work to a session with a skill, one without, and one that only reads."""
    handed = []

    def main(tools, message):
        for skill in ("sample-skill", None, "reader"):
            named = {"skill": skill} if skill else {}
            handed.append(tools.call("delegate", {"mode": "session", "task": "해라", **named}))
        return "done"

    runtime = fake_runtime([main, *[lambda tools, message: "끝"] * 3])
    run(make_ctx(), runtime)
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
