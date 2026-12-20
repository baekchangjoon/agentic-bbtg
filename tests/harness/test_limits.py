import json

from harness.entry import run
from tests.harness.conftest import write_policy


def sub(tools, message):
    return "sub done"


def test_req016_limit_stops_run_with_reason(make_ctx, fake_runtime, project_root):
    write_policy(project_root, limits={"max_sessions": 1})
    seen = {}

    def main(tools, message):
        seen["delegate"] = tools.call("delegate", {"mode": "session", "task": "x"})
        seen["after"] = tools.call("list_files", {"path": "."})
        return "done"

    ctx = make_ctx()
    runtime = fake_runtime([main, sub])
    record = run(ctx, runtime)
    assert seen["delegate"]["ok"] is False and seen["delegate"]["stopped"] is True
    assert seen["after"]["stopped"] is True and len(runtime.specs) == 1
    assert record["stop_reason"] == "limit:max_sessions"
    stored = json.loads((ctx.workdir / ".bbtg/runs" / f"{ctx.run_id}.json").read_text())
    assert stored["stop_reason"] == "limit:max_sessions"
    from harness.limits import stop_path

    assert not stop_path(ctx.state_dir).exists()   # the marker is cleared once the run has ended


def test_req016_no_limits_no_stop(make_ctx, fake_runtime):
    def main(tools, message):
        for _ in range(3):
            assert tools.call("delegate", {"mode": "session", "task": "x"})["ok"]
        return "done"

    record = run(make_ctx(), fake_runtime([main, sub, sub, sub]))
    assert record["stop_reason"] == "completed"


def test_req016_delegate_depth_limit(make_ctx, fake_runtime, project_root):
    write_policy(project_root, limits={"max_delegate_depth": 1})
    seen = {}

    def main(tools, message):
        seen["first"] = tools.call("delegate", {"mode": "session", "task": "x"})
        return "done"

    def child(tools, message):
        seen["second"] = tools.call("delegate", {"mode": "session", "task": "y"})
        return "child done"

    record = run(make_ctx(), fake_runtime([main, child, sub]))
    assert seen["second"]["stopped"] is True
    assert record["stop_reason"] == "limit:max_delegate_depth"


def test_req016_cost_limit(make_ctx, fake_runtime, project_root):
    write_policy(project_root, limits={"max_cost": 1.0})
    seen = {}

    def main(tools, message):
        seen["first"] = tools.call("delegate", {"mode": "session", "task": "x"})
        seen["after"] = tools.call("list_files", {"path": "."})
        return "done"

    record = run(make_ctx(), fake_runtime([main, sub], costs=[0.0, 5.0]))
    assert seen["first"]["ok"] is True and seen["after"]["stopped"] is True
    assert record["stop_reason"] == "limit:max_cost" and record["usage"]["cost_usd"] == 5.0


def test_req016_wall_time_limit(make_ctx, fake_runtime, project_root):
    write_policy(project_root, limits={"max_wall_minutes": 0})
    seen = {}

    def main(tools, message):
        seen["call"] = tools.call("list_files", {"path": "."})
        return "done"

    record = run(make_ctx(), fake_runtime([main]))
    assert seen["call"]["stopped"] is True and record["stop_reason"] == "limit:max_wall_minutes"


def test_wall_limit_caps_command_timeouts(make_ctx, fake_runtime, project_root):
    """A single long command must not outlive the wall-clock limit."""
    from harness.context import MAIN_AGENT
    from harness.limits import remaining_wall_seconds
    from harness.policy import load_policy
    from harness.records import RecordStore
    from harness.tools.executor import build_executor

    write_policy(project_root, limits={"max_wall_minutes": 1})
    ctx = make_ctx()
    records = RecordStore(ctx.state_dir, ctx.run_id, [])
    assert remaining_wall_seconds(load_policy(ctx.policy_path), records) is not None
    records.append_session(MAIN_AGENT, "main", None)
    left = remaining_wall_seconds(load_policy(ctx.policy_path), records)
    assert 50 <= left <= 60
    tools = build_executor(ctx, MAIN_AGENT, fake_runtime([]))
    asked = []
    tools.sandbox.exec = lambda command, timeout_s: asked.append(timeout_s) or type(
        "Done", (), {"exit_code": 0, "output": "", "timed_out": False, "truncated": False})()
    tools.call("run_command", {"command": "true", "timeout_s": 1000000})
    assert asked and asked[0] <= 60


def test_no_wall_limit_leaves_timeouts_alone(make_ctx, project_root):
    from harness.limits import remaining_wall_seconds
    from harness.policy import load_policy
    from harness.records import RecordStore

    ctx = make_ctx()
    assert remaining_wall_seconds(load_policy(ctx.policy_path), RecordStore(ctx.state_dir, ctx.run_id, [])) is None
