"""The unit of cost and the limit in credits, with the scripted runtime standing in for a runtime that reports credits."""
import errno
import os
import threading
from pathlib import Path

import pytest
import yaml

from harness.context import MAIN_AGENT, AgentRef
from harness.entry import run
from harness.limits import check_limits, read_stop, stop_path, total_usage, write_stop
from harness.policy import load_policy
from harness.records import RecordStore
from harness.runtime.base import Usage
from harness.runtime.fake import FakeRuntime
from tests.harness.conftest import write_policy


def sub(tools, message):
    return "sub done"


def delegating(seen):
    """A main session that delegates once and then calls one more tool."""
    def main(tools, message):
        seen["first"] = tools.call("delegate", {"mode": "session", "task": "x"})
        seen["after"] = tools.call("list_files", {"path": "."})
        return "done"

    return main


def credit_runtime(scripts, credits):
    return FakeRuntime(scripts, cost_unit="credits", credits=credits)


@pytest.mark.parametrize("limits, unit, refused", [
    ({}, "usd", None), ({}, "credits", None),
    ({"max_cost": 1}, "usd", None), ({"max_cost": 1}, "credits", "max_credits"),
    ({"max_credits": 1}, "usd", "max_cost"), ({"max_credits": 1}, "credits", None),
    ({"max_cost": 1, "max_credits": 1}, "usd", None), ({"max_cost": 1, "max_credits": 1}, "credits", None)])
def test_req288_a_limit_in_the_other_unit_alone_is_refused(limits, unit, refused, project_root, make_ctx):
    write_policy(project_root, limits=limits)
    ctx = make_ctx()
    runtime = FakeRuntime([lambda tools, message: "done"], cost_unit=unit)
    if refused is None:
        assert run(ctx, runtime)["stop_reason"] == "completed"
        return
    with pytest.raises(ValueError, match=rf"\({unit}\): set limits\.{refused} as well"):
        run(ctx, runtime)
    assert runtime.specs == [] and not ctx.state_dir.exists()


@pytest.mark.parametrize("limits, unit, spent", [
    ({"max_cost": 0, "max_credits": 100}, "credits", {"credits": [0.0, 0.5]}),
    ({"max_cost": 100, "max_credits": 1}, "usd", {"costs": [0.0, 5.0]})])
def test_req288_the_limit_in_the_other_unit_is_not_applied(limits, unit, spent, project_root, make_ctx):
    write_policy(project_root, limits=limits)
    seen = {}
    record = run(make_ctx(), FakeRuntime([delegating(seen), sub], cost_unit=unit, **spent))
    assert seen["after"]["ok"] is True and record["stop_reason"] == "completed"
    assert "cost_limit_after_end" not in record


@pytest.mark.parametrize("value", [0, -1, "1", True, float("nan"), float("inf"), [1]])
def test_req288_max_credits_must_be_a_finite_positive_number(value, project_root):
    write_policy(project_root, limits={"max_credits": value})
    with pytest.raises(ValueError, match="limits.max_credits"):
        load_policy(project_root / "policy/policy.yaml")


def test_req288_a_wrong_max_credits_exits_2(workdir, project_root, monkeypatch, capsys):
    from harness import cli

    write_policy(project_root, limits={"max_credits": 0})
    runtime = credit_runtime([sub], [])
    monkeypatch.setattr(cli, "make_runtime", lambda name, model, outermost: runtime)
    code = cli.main(["run", "--workdir", str(workdir), "--request", "r", "--project-root", str(project_root)])
    err = capsys.readouterr().err
    assert code == 2 and err.startswith("bbtg: ") and "limits.max_credits" in err
    assert runtime.specs == []


@pytest.mark.parametrize("limits, named", [({"max_credit": 5}, "max_credit'"), ({5: 5}, "5"), ([5], "limits")])
def test_an_unknown_limit_exits_2_and_is_named(limits, named, workdir, project_root, monkeypatch, capsys):
    from harness import cli

    path = project_root / "policy/policy.yaml"
    path.write_text(yaml.safe_dump({**yaml.safe_load(path.read_text()), "limits": limits}))
    runtime = credit_runtime([sub], [])
    monkeypatch.setattr(cli, "make_runtime", lambda name, model, outermost: runtime)
    code = cli.main(["run", "--workdir", str(workdir), "--request", "r", "--project-root", str(project_root)])
    err = capsys.readouterr().err
    assert code == 2 and err.startswith("bbtg: ") and len(err.splitlines()) == 1
    assert named in err
    assert all(name in err for name in ("max_cost", "max_credits", "max_sessions", "max_delegate_depth", "max_wall_minutes"))
    assert runtime.specs == []


def test_req287_usd_records_have_no_credits():
    assert Usage(1.0, 2, 3).to_dict() == {"cost_usd": 1.0, "input_tokens": 2, "output_tokens": 3}
    assert Usage(credits=None, cost_unit="credits").to_dict() == {
        "cost_usd": 0.0, "input_tokens": 0, "output_tokens": 0, "credits": None}


def test_req287_a_usd_run_has_no_credit_fields(project_root, make_ctx):
    write_policy(project_root, limits={"max_credits": 1, "max_cost": 100})
    ctx = make_ctx()
    record = run(ctx, FakeRuntime([delegating({}), sub], costs=[0.5, 0.25]))
    assert record["cost_unit"] == "usd" and record["stop_reason"] == "completed"
    assert record["usage"] == {"cost_usd": 0.75, "input_tokens": 0, "output_tokens": 0}
    ends = [row for row in RecordStore(ctx.state_dir, ctx.run_id, []).read_all() if row["kind"] == "session_end"]
    assert len(ends) == 2
    assert all(set(row["usage"]) == {"cost_usd", "input_tokens", "output_tokens"} for row in ends)
    assert "cost_limit_after_end" not in record


def test_req287_a_credits_run_records_credits_per_session_and_per_run(make_ctx):
    ctx = make_ctx()
    record = run(ctx, credit_runtime([delegating({}), sub], [0.5, 0.25]))
    ends = [row for row in RecordStore(ctx.state_dir, ctx.run_id, []).read_all() if row["kind"] == "session_end"]
    assert [row["usage"]["credits"] for row in ends] == [0.25, 0.5]   # the delegated session ends first
    assert record["cost_unit"] == "credits"
    assert record["usage"] == {"cost_usd": 0.0, "input_tokens": 0, "output_tokens": 0, "credits": 0.75}


def test_req289_a_finished_session_over_the_limit_stops_the_run(project_root, make_ctx):
    write_policy(project_root, limits={"max_credits": 1})
    seen = {}
    record = run(make_ctx(), credit_runtime([delegating(seen), sub], [0.1, 1.5]))
    assert seen["first"]["ok"] is True
    assert seen["after"]["stopped"] is True and "run stopped" in seen["after"]["error"]
    assert record["stop_reason"] == "limit:max_credits" and record["usage"]["credits"] == 1.6
    assert "cost_limit_after_end" not in record   # the reason for the stop says it already


def test_req289_no_new_session_starts_over_the_limit(project_root, make_ctx):
    write_policy(project_root, limits={"max_credits": 1})
    ctx = make_ctx()
    records = RecordStore(ctx.state_dir, ctx.run_id, [])
    records.append_session(MAIN_AGENT, "main", None)
    records.append_session_end(AgentRef("child", "main", 1), _credits(1.0), "completed")
    assert check_limits(load_policy(ctx.policy_path), records, new_session_depth=1,
                        cost_unit="credits") == "limit:max_credits"   # reaching the limit is enough


@pytest.mark.parametrize("limited", [True, False])
def test_req290_unknown_credits_stop_a_limited_run_and_mark_an_unlimited_one(limited, project_root, make_ctx):
    if limited:
        write_policy(project_root, limits={"max_credits": 1})
    seen = {}
    record = run(make_ctx(), credit_runtime([delegating(seen), sub], [0.1, None]))
    assert record["stop_reason"] == ("limit:credits_unknown" if limited else "completed")
    assert seen["after"]["ok"] is (not limited)
    assert record["usage"]["credits"] == 0.1 and record["usage"]["credits_incomplete"] is True


def _credits(value):
    return Usage(credits=value, cost_unit="credits").to_dict()


@pytest.mark.parametrize("order", [(None, 1.5), (1.5, None)])
def test_req290_a_confirmed_excess_comes_before_an_unknown(order, project_root, make_ctx):
    write_policy(project_root, limits={"max_credits": 1})
    ctx = make_ctx()
    records = RecordStore(ctx.state_dir, ctx.run_id, [])
    for number, value in enumerate(order):
        records.append_session_end(AgentRef(f"child{number}", "main", 1), _credits(value), "completed")
    assert check_limits(load_policy(ctx.policy_path), records, cost_unit="credits") == "limit:max_credits"


@pytest.mark.parametrize("ended", [False, True])
def test_req290_an_end_without_usage_is_unknown(ended, project_root, make_ctx):
    write_policy(project_root, limits={"max_credits": 1})
    ctx = make_ctx()
    records = RecordStore(ctx.state_dir, ctx.run_id, [])
    child = AgentRef("child", "main", 1)
    records.append_session(child, None, None)
    records.append_session_end(child, None, "error")
    total = total_usage(records.read_all(), "credits", ended=ended)
    assert total["credits_incomplete"] is True and total["credits"] == 0.0
    assert check_limits(load_policy(ctx.policy_path), records, cost_unit="credits") == "limit:credits_unknown"
    assert "credits_incomplete" not in total_usage(records.read_all(), "usd", ended=ended)


def test_req290_a_running_session_is_not_unknown(project_root, make_ctx):
    write_policy(project_root, limits={"max_credits": 1})
    ctx = make_ctx()
    records = RecordStore(ctx.state_dir, ctx.run_id, [])
    records.append_session(MAIN_AGENT, "main", None)
    assert check_limits(load_policy(ctx.policy_path), records, cost_unit="credits") is None
    assert "credits_incomplete" not in total_usage(records.read_all(), "credits")


def listed_after(executor_with_policy, note) -> dict:
    """What a tool call of the main session answers after `note` has written rows, in a run limited to 1 credit."""
    executor = executor_with_policy(runtime=credit_runtime([], []), limits={"max_credits": 1})
    executor.records.append_session(MAIN_AGENT, "main", None)
    note(executor.records)
    return executor.call("list_files", {"path": "."})


CHILD, GRANDCHILD = AgentRef("child", "main", 1), AgentRef("grandchild", "child", 2)


def test_req290_a_delegated_session_still_running_does_not_stop_the_run(executor_with_policy):
    def note(records):
        records.append_session(CHILD, None, None)
        records.append_session(GRANDCHILD, None, None)
        records.append_session(AgentRef("other", "main", 1), None, None)
        records.append_session_end(AgentRef("other", "main", 1), _credits(0.1), "completed")

    assert listed_after(executor_with_policy, note)["ok"] is True


def test_req290_a_session_left_open_by_one_that_ended_is_unknown_during_the_run(executor_with_policy):
    """Its parent's tool server would have written its end."""
    def note(records):
        records.append_session(CHILD, None, None)
        records.append_session(GRANDCHILD, None, None)
        records.append_session_end(CHILD, _credits(0.1), "completed")

    answer = listed_after(executor_with_policy, note)
    assert answer == {"ok": False, "stopped": True, "error": "run stopped: limit:credits_unknown"}


def test_req290_a_session_left_open_is_no_matter_in_a_usd_run():
    rows = [{"kind": "session", "agent_id": "child", "parent_agent_id": "main"},
            {"kind": "session", "agent_id": "grandchild", "parent_agent_id": "child"},
            {"kind": "session_end", "agent_id": "child", "usage": {"cost_usd": 1.0}}]
    assert total_usage(rows) == {"cost_usd": 1.0, "input_tokens": 0, "output_tokens": 0}
    assert total_usage(rows, "credits")["credits_incomplete"] is True


def test_req290_a_session_without_an_end_is_unknown_at_the_end(make_ctx):
    ctx = make_ctx()
    records = RecordStore(ctx.state_dir, ctx.run_id, [])
    records.append_session(MAIN_AGENT, "main", None)
    records.append_session(AgentRef("child", "main", 1), None, None)
    records.append_session_end(MAIN_AGENT, _credits(0.5), "completed")
    total = total_usage(records.read_all(), "credits", ended=True)
    assert total["credits_incomplete"] is True and total["credits"] == 0.5


def test_req290_the_final_record_counts_a_session_without_an_end_as_unknown(make_ctx):
    def main(tools, message):   # a delegated session whose tool server was killed: it started and never ended
        tools.records.append_session(AgentRef("child", "main", 1), None, None)
        return "done"

    record = run(make_ctx(), credit_runtime([main], [0.5]))
    assert record["usage"]["credits"] == 0.5 and record["usage"]["credits_incomplete"] is True


@pytest.mark.parametrize("credits, reason", [(1.5, "limit:max_credits"), (None, "limit:credits_unknown")])
def test_req291_an_excess_seen_after_the_end_is_told(credits, reason, workdir, project_root, monkeypatch, capsys):
    from harness import cli, entry

    write_policy(project_root, limits={"max_credits": 1})
    records = []
    real_run = entry.run
    monkeypatch.setattr(entry, "run", lambda ctx, runtime: records.append(real_run(ctx, runtime)) or records[-1])
    monkeypatch.setattr(cli, "make_runtime",
                        lambda name, model, outermost: credit_runtime([lambda tools, message: "done"], [credits]))
    code = cli.main(["run", "--workdir", str(workdir), "--request", "r", "--project-root", str(project_root)])
    err = capsys.readouterr().err
    assert records[0]["stop_reason"] == "completed" and records[0]["cost_limit_after_end"] == reason
    assert code == 0
    assert err.startswith("bbtg: ") and len(err.splitlines()) == 1 and reason in err


def test_req289_the_first_stop_reason_stays(tmp_path, monkeypatch):
    """Another process sets the marker at the last moment before this writer does."""
    mine, theirs = "limit:max_credits", "limit:max_wall_minutes"
    real_link, linked = os.link, []

    def link_after_a_competitor(source, target):
        linked.append(Path(source).read_text(encoding="utf-8"))
        Path(target).write_text(theirs, encoding="utf-8")
        real_link(source, target)

    monkeypatch.setattr(os, "link", link_after_a_competitor)
    write_stop(tmp_path, mine)
    assert read_stop(tmp_path) == theirs
    assert linked == [mine]   # the reason was whole before it could be seen as the marker
    assert [path.name for path in tmp_path.iterdir()] == ["stop"]   # no temporary file is left


@pytest.fixture(params=[errno.ENOTSUP, errno.EPERM], ids=["ENOTSUP", "EPERM"])
def no_hard_links(request, monkeypatch):
    """A file system without them."""
    def link(source, target):
        raise OSError(request.param, os.strerror(request.param))

    monkeypatch.setattr(os, "link", link)


def test_a_limit_stops_the_run_also_without_hard_links(no_hard_links, project_root, make_ctx):
    write_policy(project_root, limits={"max_sessions": 2})
    ctx, answers = make_ctx(), []

    def main(tools, message):
        answers.extend(tools.call("delegate", {"mode": "session", "task": "x"}) for _ in range(3))
        answers.append(tools.call("list_files", {"path": "."}))
        return "done"

    record = run(ctx, FakeRuntime([main, sub, sub, sub]))
    assert [answer["ok"] for answer in answers] == [True, False, False, False]
    assert {answer.get("error") for answer in answers[1:]} == {"run stopped: limit:max_sessions"}
    assert record["stop_reason"] == "limit:max_sessions"
    assert not list(ctx.state_dir.glob("stop*"))


def test_the_first_reason_stays_also_without_hard_links(no_hard_links, tmp_path):
    write_stop(tmp_path, "limit:max_wall_minutes")
    write_stop(tmp_path, "limit:max_credits")
    assert read_stop(tmp_path) == "limit:max_wall_minutes"
    assert [path.name for path in tmp_path.iterdir()] == ["stop"]


def test_a_marker_without_a_reason_stops_the_run(make_ctx):
    """Seen between its creation and the writing of its reason, or left so by a writer that was killed."""
    ctx, answers = make_ctx(), []
    assert read_stop(ctx.state_dir) is None

    def main(tools, message):
        stop_path(ctx.state_dir).touch()
        answers.append(tools.call("list_files", {"path": "."}))
        return "done"

    record = run(ctx, FakeRuntime([main]))
    assert answers == [{"ok": False, "stopped": True, "error": "run stopped: limit"}]
    assert record["stop_reason"] == "limit"


def test_req289_a_stopped_tool_names_the_recorded_reason(executor, monkeypatch):
    """Another session writes its reason between this one's check and its own writing."""
    from harness.tools import executor as module

    def check(*_, **__):
        write_stop(executor.ctx.state_dir, "limit:max_wall_minutes")
        return "limit:max_credits"

    monkeypatch.setattr(module, "check_limits", check)
    answer = executor.call("list_files", {"path": "."})
    assert answer == {"ok": False, "stopped": True, "error": "run stopped: limit:max_wall_minutes"}


def test_req289_writers_at_once_leave_one_whole_reason(tmp_path):
    reasons = [f"limit:reason-{number}" * 200 for number in range(16)]
    for round_number in range(30):
        state_dir = tmp_path / str(round_number)
        barrier, done, seen = threading.Barrier(len(reasons) + 1), threading.Event(), set()

        def write(reason):
            barrier.wait()
            write_stop(state_dir, reason)

        def watch():
            barrier.wait()
            while not done.is_set():
                seen.add(read_stop(state_dir))
            seen.add(read_stop(state_dir))

        writers = [threading.Thread(target=write, args=(reason,)) for reason in reasons]
        reader = threading.Thread(target=watch)
        for thread in [reader, *writers]:
            thread.start()
        for thread in writers:
            thread.join()
        done.set()
        reader.join()
        seen.discard(None)
        assert len(seen) == 1 and seen <= set(reasons)
        write_stop(state_dir, "limit:later")
        assert {read_stop(state_dir)} == seen
        assert [path.name for path in state_dir.iterdir()] == ["stop"]


def test_req289_the_policy_summary_names_max_credits(project_root):
    write_policy(project_root, limits={"max_credits": 7})
    assert "max_credits=7" in load_policy(project_root / "policy/policy.yaml").summary()
