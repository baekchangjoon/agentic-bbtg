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
    assert not list((ctx.workdir / ".bbtg/runs").glob("*.stop"))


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
