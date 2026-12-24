from harness.entry import run
from harness.records import RecordStore
from tests.harness.conftest import add_skill


def test_req005_inline_returns_skill_body(executor_with_policy, fake_runtime, project_root):
    add_skill(project_root, "m1", "요약", body="## 목표\n값을 구한다\n")
    runtime = fake_runtime([])
    executor = executor_with_policy(runtime=runtime)
    out = executor.call("delegate", {"mode": "inline", "skill": "m1"})
    assert out["ok"] and out["mode"] == "inline" and "값을 구한다" in out["body"]
    assert runtime.specs == []
    assert executor.call("delegate", {"mode": "inline"})["ok"] is False
    missing = executor.call("delegate", {"mode": "inline", "skill": "nope"})
    assert missing["ok"] is False and "sample-skill" in missing["error"]


def test_delegate_called_with_the_earlier_argument_name_is_refused(executor_with_policy, fake_runtime, project_root):
    """Ignored, the earlier name would start a session that was never given the skill."""
    add_skill(project_root, "m1", "요약")
    runtime = fake_runtime([])
    out = executor_with_policy(runtime=runtime).call("delegate", {"mode": "session", "module": "m1", "task": "해라"})
    assert out["ok"] is False and "skill" in out["error"] and runtime.specs == []


def test_req006_session_starts_new_session(make_ctx, fake_runtime, project_root):
    add_skill(project_root, "m1", "요약", body="## 목표\n값을 구한다\n")
    seen = {}

    def main(tools, message):
        seen["with_skill"] = tools.call(
            "delegate", {"mode": "session", "skill": "m1", "task": "주문 API의 값을 구해라"}
        )
        seen["task_only"] = tools.call("delegate", {"mode": "session", "task": "README를 요약해라"})
        seen["no_task"] = tools.call("delegate", {"mode": "session", "skill": "m1"})
        return "done"

    runtime = fake_runtime([main, lambda t, m: "sub-result-1", lambda t, m: "sub-result-2"])
    record = run(make_ctx(), runtime)
    assert record["stop_reason"] == "completed"
    assert "값을 구한다" in runtime.specs[1].system_prompt
    assert "REST Assured" in runtime.specs[1].system_prompt
    assert runtime.messages[1] == "주문 API의 값을 구해라"
    assert seen["with_skill"]["final_text"] == "sub-result-1" and seen["with_skill"]["agent_id"]
    assert runtime.messages[2] == "README를 요약해라"
    assert "값을 구한다" not in runtime.specs[2].system_prompt
    assert seen["task_only"]["final_text"] == "sub-result-2"
    assert seen["no_task"]["ok"] is False and len(runtime.specs) == 3
    assert runtime.specs[1].agent.parent_agent_id == "main" and runtime.specs[1].agent.depth == 1


DECISION = {"subject": "s", "background": "b", "rationale": "r", "chosen": "c", "level": "lower"}


def test_req018_tree_reconstructible(make_ctx, fake_runtime):
    def main(tools, message):
        tools.call("record_decision", {**DECISION, "level": "upper", "agent_role": "main"})
        tools.call("delegate", {"mode": "session", "task": "a"})
        tools.call("delegate", {"mode": "session", "task": "b"})
        return "done"

    def sub_with_child(tools, message):
        tools.call("record_decision", {**DECISION, "agent_role": "sub"})
        tools.call("delegate", {"mode": "session", "task": "grandchild"})
        return "sub done"

    def leaf(tools, message):
        tools.call("record_decision", {**DECISION, "agent_role": "leaf"})
        return "leaf done"

    ctx = make_ctx()
    run(ctx, fake_runtime([main, sub_with_child, leaf, leaf]))
    rows = RecordStore(ctx.state_dir, ctx.run_id, []).read_all()
    parents = {row["agent_id"]: row["parent_agent_id"] for row in rows}
    children_of_main = [agent for agent, parent in parents.items() if parent == "main"]
    assert parents["main"] is None and len(children_of_main) == 2
    grandchildren = [agent for agent, parent in parents.items() if parent in children_of_main]
    assert len(grandchildren) == 1
    for agent in [*children_of_main, *grandchildren]:
        assert any(row["kind"] == "decision" and row["agent_id"] == agent for row in rows)
    # every agent can be walked back to main
    for agent in parents:
        cursor, hops = agent, 0
        while parents[cursor] is not None:
            cursor, hops = parents[cursor], hops + 1
            assert hops < 10
        assert cursor == "main"


def test_req018_tool_calls_recorded_without_decisions(make_ctx, fake_runtime):
    def main(tools, message):
        tools.call("list_files", {"path": "."})
        return "done"

    ctx = make_ctx()
    run(ctx, fake_runtime([main]))
    rows = RecordStore(ctx.state_dir, ctx.run_id, []).read_all()
    assert [row["tool"] for row in rows if row["kind"] == "tool_call"] == ["list_files"]
    assert not [row for row in rows if row["kind"] == "decision"]
