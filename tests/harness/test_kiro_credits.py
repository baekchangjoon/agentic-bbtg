"""The credit limits and the credits of sessions that were cut short, end to end with the stand-in kiro-cli."""
import json
import os
import signal
import sys

import pytest

from harness.runtime.kiro_cli import credits_from_session_file
from tests.harness.claude_standin import run_bbtg_claude
from tests.harness.conftest import write_policy
from tests.harness.test_kiro_run import DELEGATE, LIST, bbtg, completed, wait_until  # noqa: F401 (bbtg: a fixture)

DELEGATE_AND_LIST = {"steps": [DELEGATE, LIST, ["say", "끝"]]}


def credits_of(run) -> list[tuple[int, float | None]]:
    """(depth, credits) of each session that ended, in that order."""
    return [(row["depth"], row["usage"]["credits"]) for row in run.rows("session_end")]


def refused_with(run, reason) -> None:
    """The main session's second call was refused, and that ended the run."""
    assert run.exit_code == 1 and run.record["stop_reason"] == reason, run.record
    delegated, listed = (json.loads(text) for _, text in run.sessions[0].calls)
    assert delegated["ok"] is True
    assert listed["ok"] is False and f"run stopped: {reason}" in listed["error"] and "entries" not in listed


# --- which limit applies ---------------------------------------------------------------------------------------------

def test_req288_only_max_cost_is_refused_before_kiro_starts(bbtg, project_root):
    write_policy(project_root, limits={"max_cost": 1})
    run = bbtg({})
    assert run.exit_code == 2 and run.pids() == [] and run.record is None
    assert run.stderr.startswith("bbtg: ") and len(run.stderr.splitlines()) == 1 and "limits.max_credits" in run.stderr


def test_req288_max_cost_is_not_applied_to_kiro(bbtg, project_root):
    write_policy(project_root, limits={"max_cost": 0, "max_credits": 100})
    run = completed(bbtg({"main": DELEGATE_AND_LIST}))
    assert [json.loads(text)["ok"] for _, text in run.sessions[0].calls] == [True, True]


def test_req288_only_max_credits_is_refused_before_claude_starts(tmp_path, workdir, project_root):
    write_policy(project_root, limits={"max_credits": 1})
    run = run_bbtg_claude(tmp_path, workdir, project_root)
    assert run.exit_code == 2 and run.sessions == [] and run.record is None
    assert run.stderr.startswith("bbtg: ") and len(run.stderr.splitlines()) == 1 and "limits.max_cost" in run.stderr


def test_req288_max_credits_is_not_applied_to_claude(tmp_path, workdir, project_root):
    write_policy(project_root, limits={"max_cost": 100, "max_credits": 1})
    run = run_bbtg_claude(tmp_path, workdir, project_root, delegate=True, total_cost_usd=5.0)
    assert run.exit_code == 0 and run.record["stop_reason"] == "completed", (run.stdout, run.stderr, run.record)
    assert [(tool, json.loads(text)["ok"]) for tool, text in run.calls] == [("delegate", True), ("list_files", True)]
    assert run.record["usage"]["cost_usd"] == 10.0   # both sessions were counted
    assert run.record["cost_unit"] == "usd"
    assert "credits" not in run.record["usage"] and "credits_incomplete" not in run.record["usage"]
    ends = [row["usage"] for row in run.rows if row["kind"] == "session_end"]
    assert len(ends) == 2 and all("credits" not in usage for usage in ends)


# --- the limit -------------------------------------------------------------------------------------------------------

def test_req289_the_run_stops_at_the_limit(bbtg, project_root):
    write_policy(project_root, limits={"max_credits": 1})
    run = bbtg({"main": DELEGATE_AND_LIST, "sub": {"credits": [1.5]}})
    refused_with(run, "limit:max_credits")
    assert credits_of(run) == [(1, 1.5), (0, 0.1)] and "cost_limit_after_end" not in run.record


@pytest.mark.parametrize("credits, reason", [([1.5], "limit:max_credits"), (None, "limit:credits_unknown")])
def test_req291_an_excess_after_the_end_is_told(credits, reason, bbtg, project_root):
    write_policy(project_root, limits={"max_credits": 1})
    run = completed(bbtg({"main": {"credits": credits}}))
    assert run.record["cost_limit_after_end"] == reason
    assert run.stderr.startswith("bbtg: ") and len(run.stderr.splitlines()) == 1 and reason in run.stderr


# --- credits that no message told ------------------------------------------------------------------------------------

@pytest.mark.parametrize("told, credits", [(None, 0.4), ([0.1], 0.1)], ids=["file only", "message first"])
def test_req290_credits_are_read_from_the_session_file(told, credits, bbtg):
    run = completed(bbtg({"main": {"credits": told, "file_credits": [0.4]}}))
    assert credits_of(run) == [(0, credits)] and "credits_incomplete" not in run.record["usage"]


def test_req290_the_file_of_an_engine_that_died_is_read(bbtg):
    run = bbtg({"main": {"steps": [LIST, ["die"]], "file_credits": [0.4]}})
    assert run.exit_code == 1 and run.record["stop_reason"] == "error" and credits_of(run) == [(0, 0.4)]


@pytest.mark.parametrize("change", [{"credits": None}, {"unit": "token"}], ids=["no report", "another unit"])
def test_req290_unknown_credits_are_null(change, bbtg):
    run = completed(bbtg({"main": change}))
    assert credits_of(run) == [(0, None)] and run.record["usage"]["credits_incomplete"] is True


@pytest.mark.parametrize("reports, credits", [
    ([("compaction", [0.25])], 0.75), ([("compaction", [0.1]), ("compaction", [0.25])], 0.75),
    ([("compaction", ["?"])], None)], ids=["added", "replaced", "one unknown"])
@pytest.mark.parametrize("told", [True, False], ids=["messages", "file"])
def test_req287_the_reports_of_several_executions_in_a_turn_are_added(told, reports, credits, bbtg):
    main = {"steps": [*(["report", *report] for report in reports), ["say", "끝"]], "credits": [0.5]}
    if not told:
        main.update(credits=None, file_credits=[0.5], silent_reports=True)
    run = completed(bbtg({"main": main}))
    assert credits_of(run) == [(0, credits)]
    assert run.record["usage"].get("credits_incomplete") is (True if credits is None else None)


def test_req290_unknown_credits_stop_a_limited_run(bbtg, project_root):
    write_policy(project_root, limits={"max_credits": 1})
    run = bbtg({"main": DELEGATE_AND_LIST, "sub": {"credits": None}})
    refused_with(run, "limit:credits_unknown")
    assert credits_of(run) == [(1, None), (0, 0.1)]


# --- sessions cut short ----------------------------------------------------------------------------------------------

def test_req290_the_time_limit_cancels_the_turn_and_keeps_its_credits(bbtg, project_root):
    write_policy(project_root, limits={"max_wall_minutes": 0.2})   # 12 s, for both sessions have to be in their turn
    main = {"steps": [DELEGATE], "credits": [0.3], "file_credits": []}   # only the message tells them
    run = bbtg({"main": main, "sub": {"steps": [["sleep", 60]], "credits": [0.25]}})
    assert run.exit_code == 1 and run.record["stop_reason"] == "limit:max_wall_minutes", run.record
    main, sub = run.sessions
    assert main.sent("session/cancel") == [{"sessionId": main.sent("session/prompt")[0]["sessionId"]}]
    assert sub.sent("session/prompt") and main.calls == []   # the delegate call was under way
    assert (0, 0.3) in credits_of(run)
    # the delegated session hands its credits on only when its tool server lives long enough: else the sum says so
    usage = run.record["usage"]
    expected = (0.55, None) if (1, 0.25) in credits_of(run) else (0.3, True)
    assert (usage["credits"], usage.get("credits_incomplete")) == expected


def test_req290_a_cancelled_turn_that_tells_nothing_is_looked_up_in_the_file(bbtg, project_root):
    write_policy(project_root, limits={"max_wall_minutes": 0.1})
    run = bbtg({"main": {"steps": [["sleep", 60]], "credits": None, "file_credits": [0.4]}})
    assert run.record["stop_reason"] == "limit:max_wall_minutes" and len(run.sessions[0].sent("session/cancel")) == 1
    assert credits_of(run) == [(0, 0.4)] and "credits_incomplete" not in run.record["usage"]


def test_req290_an_interrupted_main_session_is_unknown(bbtg):
    run = bbtg({"main": {"steps": [DELEGATE, ["sleep", 60]]}, "sub": {"credits": [0.25]}}, wait=False)
    try:
        wait_until(lambda: any(run.records_folder.glob("*/calls.jsonl")), "the delegated session did not end")
        os.kill(run.process.pid, signal.SIGTERM)
        run.finish()
    finally:
        run.kill()
    assert run.exit_code == 1 and run.record["stop_reason"] == "interrupted"
    assert run.sessions[0].sent("session/cancel") == []
    assert run.record["usage"]["credits"] == 0.25 and run.record["usage"]["credits_incomplete"] is True


# --- the session file ------------------------------------------------------------------------------------------------

def summary(used, unit="credit", execution="uuid-2") -> bytes:
    """As the real engine writes it."""
    return json.dumps({"id": "uuid-2-usage", "timestamp": "2026-12-28T04:14:36.722Z", "payload": {
        "type": "usage_summary", "promptTurnSummaries": [
            {"unit": unit, "unitPlural": f"{unit}s", "usage": used, "usedTools": ["tool_load", "tool_call"]}],
        "elapsedTime": 3827, "status": "aborted", "executionId": execution, "turnId": "uuid-2"}}).encode() + b"\n"


USER = b'{"id": "uuid-1", "payload": {"type": "user", "content": "usage_summary"}}\n'


@pytest.mark.parametrize("content, credits", [
    (USER + summary(0.4) + USER, 0.4), (summary(0.4) + summary(0.7), 0.7), (summary(0), 0.0),
    (summary(0.4) + USER[:20], 0.4), (USER + summary(0.4)[:-9], None), (USER, None), (b"", None),
    (summary(5, "token"), None), (summary("0.4"), None), (summary(-1), None), (summary(float("nan")), None),
    (summary(float("inf")), None), (summary(10 ** 400), None),
    (b'\xff\xfe\n[1]\n3\nnull\n{"payload": [1]}\n{"payload": {"type": ["usage_summary"]}}\n'
     b'{"payload": {"type": "usage_summary", "promptTurnSummaries": {"usage": 1}}}\n', None),
    (b"[" * 200_000 + b"\n" + summary(0.4), 0.4),
    (summary(0.25) + summary(0.5, execution="uuid-3") + summary(0.5), 1.0),
    (summary(0.25) + summary("?", execution="uuid-3"), None), (summary("?") + summary(0.25), 0.25),
    (summary(0.25, execution=None) + summary(0.5, execution=None) + summary(0.25), 0.75),
    (summary(sys.float_info.max) + summary(sys.float_info.max, execution="uuid-3"), None)],
    ids=["whole", "the last", "zero", "cut after it", "cut in it", "none", "empty", "token", "text", "negative", "nan",
         "infinite", "huge", "other shapes", "deep", "two executions", "one unknown", "unknown replaced", "without an id",
         "too large a sum"])
def test_req290_what_is_read_from_a_session_file(content, credits, tmp_path):
    path = tmp_path / "sessions/0123456789abcdef/sess_1/messages.jsonl"
    path.parent.mkdir(parents=True)
    path.write_bytes(content)
    assert credits_from_session_file(tmp_path) == credits


def test_req290_a_session_file_that_is_not_there_or_not_readable_is_unknown(tmp_path):
    assert credits_from_session_file(tmp_path / "nowhere") is None
    (tmp_path / "sessions/0123456789abcdef/sess_1/messages.jsonl").mkdir(parents=True)
    assert credits_from_session_file(tmp_path) is None
