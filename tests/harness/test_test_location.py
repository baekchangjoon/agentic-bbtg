"""Where the generated tests go (tests.dir)."""
import pytest

from harness import entry
from harness.entry import run
from harness.placement import NoStartRecord, read_start
from harness.sandbox import ListingError, Sandbox
from tests.harness.conftest import add_skill, docker_ps, write_policy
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


def test_req303_the_start_is_recorded_once_before_the_first_session(make_ctx, fake_runtime, monkeypatch):
    seen = []
    ctx = make_ctx()
    monkeypatch.setattr(entry, "record_start",
                        lambda state_dir, sandbox: seen.append((state_dir, sandbox.kind, sandbox.run_id)))
    run(ctx, fake_runtime([lambda tools, message: seen.append("session") or "done"]))
    assert seen == [(ctx.state_dir, "git", ctx.run_id), "session"]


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

    assert run(make_ctx(workdir=plain), fake_runtime([main]))["stop_reason"] == "completed"
    [out] = answers
    assert out["ok"] is False and "git" in out["error"]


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
