import pytest

from harness.entry import run
from tests.harness.conftest import docker_ps


@pytest.mark.docker
def test_req008_runs_in_container_host_denied(executor):
    (executor.ctx.workdir / "marker.txt").write_text("from-host")
    out = executor.call(
        "run_command",
        {"command": "pwd && cat marker.txt && (test ! -S /var/run/docker.sock && echo nosock)"},
    )
    assert out["ok"] and out["exit_code"] == 0
    assert "/work" in out["output"] and "from-host" in out["output"] and "nosock" in out["output"]
    denied = executor.call("run_command", {"command": "pwd", "where": "host"})
    assert denied["ok"] is False and "host" in denied["error"]


@pytest.mark.docker
def test_req008_container_persists_between_calls(executor):
    executor.call("run_command", {"command": "nohup sleep 300 >/dev/null 2>&1 & echo started"})
    out = executor.call("run_command", {"command": "pgrep -f 'sleep 300' >/dev/null && echo alive"})
    assert "alive" in out["output"]
    assert executor.call("run_command", {"command": "exit 7"})["exit_code"] == 7


def test_req009_host_allowed_when_enabled(executor_with_policy):
    executor = executor_with_policy(host_commands=True)
    out = executor.call("run_command", {"command": "pwd", "where": "host"})
    assert out["ok"] and str(executor.ctx.workdir.resolve()) in out["output"]


@pytest.mark.docker
def test_long_output_truncated_and_timeout_reported(executor):
    out = executor.call("run_command", {"command": "yes x | head -c 200000"})
    assert out["truncated"] is True and len(out["output"]) <= 20000
    out = executor.call("run_command", {"command": "sleep 30", "timeout_s": 1})
    assert out["timed_out"] is True


@pytest.mark.docker
def test_container_removed_on_error_and_interrupt(make_ctx, fake_runtime):
    def interrupted(tools, message):
        assert tools.call("run_command", {"command": "true"})["ok"]
        raise KeyboardInterrupt

    ctx = make_ctx()
    record = run(ctx, fake_runtime([interrupted]))
    assert record["stop_reason"] == "interrupted"
    assert docker_ps(f"bbtg-run={ctx.run_id}") == []


@pytest.mark.docker
def test_req033_container_removed_after_error_and_after_limit_stop(make_ctx, fake_runtime, project_root):
    from tests.harness.conftest import write_policy

    def failing(tools, message):
        assert tools.call("run_command", {"command": "true"})["ok"]
        raise RuntimeError("boom")

    ctx = make_ctx()
    assert run(ctx, fake_runtime([failing]))["stop_reason"] == "error"
    assert docker_ps(f"bbtg-run={ctx.run_id}") == []

    write_policy(project_root, limits={"max_sessions": 1})

    def limited(tools, message):
        assert tools.call("run_command", {"command": "true"})["ok"]
        assert tools.call("delegate", {"mode": "session", "task": "x"})["stopped"] is True
        return "done"

    ctx = make_ctx()
    assert run(ctx, fake_runtime([limited]))["stop_reason"] == "limit:max_sessions"
    assert docker_ps(f"bbtg-run={ctx.run_id}") == []


@pytest.mark.docker
def test_command_that_empties_tmp_still_returns_its_result(executor):
    out = executor.call("run_command", {"command": "echo before; rm -rf /tmp/* /tmp/.[!.]* ; exit 3"})
    assert out["ok"] is True and out["exit_code"] == 3


@pytest.mark.docker
def test_req049_policy_mounts_are_attached_to_the_container(executor_with_policy, tmp_path):
    shared, seed = tmp_path / "shared", tmp_path / "seed"
    shared.mkdir()
    seed.mkdir()
    (seed / "given.txt").write_text("from-host")
    executor = executor_with_policy(mounts=[
        {"host": str(shared), "container": "/root/.m2"},
        {"host": str(seed), "container": "/seed", "read_only": True},
    ])
    out = executor.call("run_command", {"command": "echo kept > /root/.m2/made.txt && cat /seed/given.txt"})
    assert out["exit_code"] == 0 and "from-host" in out["output"]
    assert (shared / "made.txt").read_text().strip() == "kept"
    refused = executor.call("run_command", {"command": "echo x > /seed/new.txt"})
    assert refused["exit_code"] != 0 and not (seed / "new.txt").exists()
