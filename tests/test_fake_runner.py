"""FakeRunner, the scripted runner the offline tests use (Task 10)."""

from __future__ import annotations

import threading

import pytest

from agentic_bbtg.runners.base import (RunnerError, RunnerRequest, RunnerTurn,
                                       Usage)
from agentic_bbtg.runners.fake import FakeRunner


def _req() -> RunnerRequest:
    return RunnerRequest(task_kind="t", schema_name="jira-cursor",
                         instructions="x", inputs={})


def test_script_in_order_and_requests_kept():
    turn = RunnerTurn(text="b", usage=Usage(1.0, 2, 3, 4.0), read_requests=2)
    runner = FakeRunner(["a", lambda req: turn, lambda req: req.task_kind],
                        usage=Usage(None, 5, 6, 0.1))
    runner.start()
    first = runner.prompt(_req())
    assert first.text == "a" and first.usage == Usage(None, 5, 6, 0.1)
    assert runner.prompt(_req()) is turn
    assert runner.prompt(_req()).text == "t"
    assert len(runner.requests) == 3
    with pytest.raises(RunnerError, match="exhausted"):
        runner.prompt(_req())


def test_lifecycle():
    runner = FakeRunner(["a"])
    assert not runner.started and not runner.closed
    runner.start()
    runner.close()
    assert runner.started and runner.closed
    with pytest.raises(RunnerError, match="closed"):
        runner.prompt(_req())


def test_progress_events_passed_on():
    events = []
    runner = FakeRunner(["a"], progress=[{"kind": "read", "target": "a.java"}])
    runner.prompt(_req(), events.append)
    assert events == [{"kind": "read", "target": "a.java"}]


def test_cancel_wakes_a_waiting_entry():
    runner = FakeRunner([FakeRunner.wait_for_cancel])
    out = {}
    worker = threading.Thread(target=lambda: out.setdefault("t", runner.prompt(_req())))
    worker.start()
    assert runner.prompting.wait(2)
    runner.cancel()
    worker.join(2)
    assert not worker.is_alive()
    assert out["t"].cancelled and runner.cancel_calls == 1


def test_cancel_is_sticky_until_reset_or_start():
    runner = FakeRunner(["a", "b"])
    runner.cancel()
    assert runner.cancel_requested
    turn = runner.prompt(_req())
    assert turn.cancelled and runner.requests == []  # nothing sent
    assert turn.usage == Usage(0.0, 0, 0, 0.0)
    runner.reset_cancel()
    assert not runner.cancel_requested
    assert runner.prompt(_req()).text == "a"
    runner.cancel()
    runner.start()
    assert not runner.cancel_requested and runner.prompt(_req()).text == "b"


def test_waited_cancel_has_unknown_cost():
    runner = FakeRunner([FakeRunner.wait_for_cancel])
    out = {}
    worker = threading.Thread(target=lambda: out.setdefault("t", runner.prompt(_req())))
    worker.start()
    assert runner.prompting.wait(2)
    runner.cancel()
    worker.join(2)
    assert not out["t"].usage.complete


def test_metered_units_configurable_and_usage_events():
    from agentic_bbtg.runners.base import usage_from_event
    assert FakeRunner([]).metered_units == ()
    assert FakeRunner([], metered_units=("credits",)).metered_units == ("credits",)
    running = Usage(credits=2.0, input_tokens=None, output_tokens=None, seconds=1.0)
    seen = []
    FakeRunner(["{}"], progress=[running]).prompt(
        RunnerRequest(task_kind="t", schema_name="jira-cursor", instructions="x", inputs={}),
        seen.append)
    assert [usage_from_event(e) for e in seen] == [running]
