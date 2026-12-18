"""Budget: reserve before every prompt, meter while it runs, cut at the cap (Task 12).

Spec '상한' and '상한을 런타임 밖에서 지키는 법': every unit (money, credits,
prompts, read requests, time) has its own cap and the first one reached stops the
run; a prompt is sent only after its expected maximum is reserved on the ledger;
running metering past the reservation cancels the turn, so the overrun stays within
one metering interval; daily/monthly caps switch the run to run-only.
Offline: local bare git remotes, a fake runner, and the fake ACP agent as kiro.
"""

from __future__ import annotations

import copy
import json
import subprocess
import sys
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from agentic_bbtg import schemas
from agentic_bbtg.budget import Budget, BudgetedRunner, CapReached, PromptReservation
from agentic_bbtg.config.load import load_defaults
from agentic_bbtg.ledger import RUNS_PREFIX, Ledger, LedgerUnavailable, ReserveRefused
from agentic_bbtg.runners.base import (Abandoned, JsonResult, RunnerError,
                                       RunnerRequest, RunnerTurn, Usage, ask_json,
                                       usage_event)
from agentic_bbtg.runners.fake import FakeRunner
from agentic_bbtg.runners.kiro import KiroRunner
from agentic_bbtg.runners.local_http import LocalHttpRunner

T0 = datetime(2026, 12, 18, 10, 0, tzinfo=timezone.utc)
FAKE_ACP = str(Path(__file__).with_name("fake_acp_agent.py"))
ANSWER = json.dumps({"site": "example.atlassian.net", "project_key": "PROJ",
                     "last_comment_id": None, "last_seen_at": None, "processed_ids": []})
FREE = Usage(credits=0.0, input_tokens=0, output_tokens=0, seconds=0.0)


class Clock:
    def __init__(self, now: datetime = T0):
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kw) -> None:
        self.now += timedelta(**kw)


def _cfg(**overrides) -> dict:
    """Defaults with ``section__key__sub=value`` overrides."""
    cfg = copy.deepcopy(load_defaults())
    for key, value in overrides.items():
        node = cfg
        *path, last = key.split("__")
        for part in path:
            node = node[part]
        node[last] = value
    return cfg


def _make(remote: str, tmp_path: Path, cfg: dict | None = None, *, trigger: str = "pr",
          run_id: str = "run-1", clock: Clock | None = None, **kw) -> tuple[Budget, Ledger]:
    cfg = cfg or _cfg()
    clock = clock or Clock()
    ledger = Ledger(remote, cfg, workdir=tmp_path / f"w-{run_id}", clock=clock, backoff_ms=1)
    return Budget(run_id, trigger, cfg, ledger, clock, **kw), ledger


def _req(**limits) -> RunnerRequest:
    return RunnerRequest(task_kind="t", schema_name="jira-cursor",
                         instructions="Fill the cursor.", inputs={}, limits=limits)


def _turn(credits: float | None = 0.0, reads: int = 0, cancelled: bool = False,
          unknown: int = 0, **usage) -> RunnerTurn:
    u = Usage(credits=credits, input_tokens=usage.get("input_tokens"),
              output_tokens=usage.get("output_tokens"), seconds=usage.get("seconds", 1.0),
              unknown_turns=unknown)
    return RunnerTurn(text=ANSWER, usage=u, read_requests=reads, cancelled=cancelled)


def _entries(remote: str) -> list[dict]:
    out = subprocess.run(["git", "-C", remote, "for-each-ref", "--format=%(refname)",
                          RUNS_PREFIX], capture_output=True, check=True, text=True).stdout
    items = []
    for ref in out.split():
        blob = subprocess.run(["git", "-C", remote, "show", f"{ref}:ledger.json"],
                              capture_output=True, check=True).stdout
        items += json.loads(blob)["reservations"]
    return items


def _reject_pushes(remote: str) -> None:
    hook = Path(remote) / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\necho 'blocked by test' >&2\nexit 1\n")
    hook.chmod(0o755)


class StreamingRunner(FakeRunner):
    """Reports cumulative usage every metering interval until it is cancelled.

    Like a runtime that meters while the turn runs: each event adds ``step`` to the
    unit and the turn stops only when the cancel arrives (between two events).
    """

    def __init__(self, step: float, unit: str = "credits", max_events: int = 1000):
        super().__init__([], metered_units=(unit,))
        self.step, self.unit, self.max_events = step, unit, max_events
        self.events = 0

    def _running(self, n: int) -> Usage:
        if self.unit == "credits":
            return Usage(credits=self.step * n, input_tokens=None, output_tokens=None,
                         seconds=float(n))
        return Usage(credits=None, input_tokens=int(self.step * n), output_tokens=0,
                     seconds=float(n))

    def prompt(self, req, on_progress=None):
        if self.cancel_requested:
            return RunnerTurn(text="", usage=FREE, cancelled=True)
        self.requests.append(req)
        n = 0
        while not self.cancel_requested and n < self.max_events:
            n += 1
            self.events = n
            if on_progress is not None:
                on_progress(usage_event(self._running(n)))
        return RunnerTurn(text="", usage=self._running(n), cancelled=self.cancel_requested)


# ------------------------------------------------------------ required tests
def test_no_prompt_without_reservation(bare_remote, tmp_path):
    # While the prompt runs, its reservation is already on the remote ledger.
    seen: list[list[dict]] = []

    def answer(req):
        seen.append(_entries(bare_remote))
        return ANSWER

    budget, _ = _make(bare_remote, tmp_path)
    fake = FakeRunner([answer], usage=_turn(0.5).usage)
    runner = BudgetedRunner(fake, budget, {"credits": 2})
    assert isinstance(ask_json(runner, _req()), JsonResult)
    (during,) = seen
    assert [(e["unit"], e["amount"], e["settled_amount"]) for e in during] == \
        [("credits", 2.0, None)]
    assert [(e["amount"], e["settled_amount"]) for e in _entries(bare_remote)] == [(2.0, 0.5)]

    # Ledger unreachable: refused before anything is sent (fail-closed), run stops.
    budget, _ = _make(str(tmp_path / "missing.git"), tmp_path, run_id="run-2")
    fake = FakeRunner([ANSWER])
    result = ask_json(BudgetedRunner(fake, budget, {"credits": 2}), _req())
    assert isinstance(result, Abandoned) and result.reason == "cancelled"
    assert fake.requests == []
    assert isinstance(budget.refusal, CapReached) and budget.refusal.scope == "ledger"
    assert budget.mode == "stopped" and not budget.tests_allowed

    # Pushes rejected: same.
    remote2 = tmp_path / "r2.git"
    subprocess.run(["git", "init", "-q", "--bare", str(remote2)], check=True)
    _reject_pushes(str(remote2))
    budget, _ = _make(str(remote2), tmp_path, run_id="run-3")
    fake = FakeRunner([ANSWER])
    assert isinstance(budget.before_prompt({"credits": 1}), CapReached)
    assert isinstance(ask_json(BudgetedRunner(fake, budget, {"credits": 1}), _req()), Abandoned)
    assert fake.requests == []

    # Over the cap: refused, nothing sent, nothing left on the ledger.
    budget, _ = _make(bare_remote, tmp_path, run_id="run-4")
    fake = FakeRunner([ANSWER])
    result = ask_json(BudgetedRunner(fake, budget, {"credits": 51}), _req())  # pr cap 50
    assert isinstance(result, Abandoned) and fake.requests == []
    assert budget.refusal.unit == "credits" and budget.refusal.scope == "run"
    assert not [e for e in _entries(bare_remote) if e["run_id"] == "run-4"]


def test_prompt_cap_40(bare_remote, tmp_path):
    budget, _ = _make(bare_remote, tmp_path)
    for n in range(40):
        res = budget.before_prompt({"credits": 0.5})
        assert isinstance(res, PromptReservation), n
        budget.after_prompt(_turn(0.25))
    cap = budget.before_prompt({"credits": 0.5})
    assert isinstance(cap, CapReached)
    assert (cap.unit, cap.scope, cap.limit, cap.used) == ("prompts", "run", 40, 40)
    assert budget.mode == "stopped"
    assert len(_entries(bare_remote)) == 40  # the 41st never reached the ledger
    assert budget.summary()["totals"]["prompts"] == 40
    assert budget.summary()["cap_reached"] == "prompts"


def test_prompt_cap_zero_allows_nothing(bare_remote, tmp_path):
    budget, _ = _make(bare_remote, tmp_path, _cfg(limits__prompts_per_run=0))
    cap = budget.before_prompt({"credits": 0})
    assert isinstance(cap, CapReached) and cap.unit == "prompts"
    assert _entries(bare_remote) == []


def test_read_request_caps(bare_remote, tmp_path):
    budget, _ = _make(bare_remote, tmp_path)  # 30 per prompt, 300 per run
    fake = FakeRunner([lambda r: _turn(0.1, reads=30, cancelled=True)]
                      + [lambda r: _turn(0.1, reads=29)] * 8
                      + [lambda r: _turn(0.1, reads=29)] * 2)
    runner = BudgetedRunner(fake, budget, {"credits": 1})
    # The per-prompt cap is passed to the runner, which cancels that prompt only.
    runner.prompt(_req())
    assert fake.requests[0].limits["read_requests_per_prompt"] == 30
    assert [(m["unit"], m["scope"]) for m in budget.materials] == [("read_requests", "prompt")]
    assert budget.mode == "full"
    runner.reset_cancel()
    for _ in range(8):  # 30 + 8 x 29 = 262
        runner.prompt(_req())
    # A request's own lower limit is kept; the run's remainder lowers it further.
    runner.prompt(_req(read_requests_per_prompt=20))
    assert fake.requests[-1].limits["read_requests_per_prompt"] == 20  # 262 used
    res = budget.before_prompt({"credits": 1})
    assert res.limits["read_requests_per_prompt"] == 300 - 291
    budget.after_prompt(_turn(0.1, reads=9))  # 300: the run cap is reached
    cap = budget.before_prompt({"credits": 1})
    assert isinstance(cap, CapReached)
    assert (cap.unit, cap.scope, cap.limit, cap.used) == ("read_requests", "run", 300, 300)
    # Ruling: the run read cap ends prompting but test execution goes on (run-only).
    assert cap.effect == "run-only" and budget.mode == "run-only"
    assert not budget.agent_allowed and budget.tests_allowed
    assert budget.materials[-1]["effect"] == "run-only"
    assert budget.summary()["totals"]["read_requests"] == 300
    assert budget.summary()["cap_reached"] == "read_requests"


def test_prompt_using_exactly_its_reads_is_not_a_cut(bare_remote, tmp_path):
    budget, _ = _make(bare_remote, tmp_path)  # 30 per prompt
    budget.before_prompt({"credits": 1})
    budget.after_prompt(_turn(0.1, reads=30))  # finished normally with 30 reads
    assert budget.materials == []
    budget.before_prompt({"credits": 1})
    budget.after_prompt(_turn(0.1, reads=30, cancelled=True))  # cut at the cap
    assert [(m["unit"], m["scope"]) for m in budget.materials] == [("read_requests", "prompt")]


def test_run_timeout(bare_remote, tmp_path):
    clock = Clock()
    budget, _ = _make(bare_remote, tmp_path, clock=clock)  # pr: 30 minutes
    assert budget.check_time() is None
    clock.advance(minutes=25)
    res = budget.before_prompt({"credits": 1})
    assert res.limits["prompt_timeout_sec"] == 300  # remaining run time < 600
    budget.after_prompt(_turn(0.5))
    clock.advance(minutes=4, seconds=59)
    assert budget.check_time() is None
    clock.advance(seconds=1)
    cap = budget.check_time()
    assert (cap.unit, cap.scope, cap.limit) == ("seconds", "run", 1800)
    assert budget.mode == "stopped" and not budget.tests_allowed
    assert budget.before_prompt({"credits": 1}) == cap
    assert budget.summary()["cap_reached"] == "seconds"

    # Other triggers use their own limit (manual counts as schedule).
    clock2 = Clock()
    b2, _ = _make(bare_remote, tmp_path, trigger="manual", run_id="run-2", clock=clock2)
    clock2.advance(minutes=179)
    assert b2.check_time() is None
    clock2.advance(minutes=1)
    assert b2.check_time().limit == 180 * 60


@pytest.mark.parametrize("unit", ["credits", "usd"])
def test_cap_overrun_bounded_by_one_interval(bare_remote, tmp_path, unit):
    # usd is metered from tokens at a configured price (1 per 1000 tokens).
    cfg = _cfg(budget__rates__tokens={"m1": {"input": 0.001, "output": 0.001}})
    budget, ledger = _make(bare_remote, tmp_path, cfg, model="m1")
    cap = 50.0 if unit == "credits" else 5.0
    step = 3.0 if unit == "credits" else 400  # 0.4 usd per event
    increment = 3.0 if unit == "credits" else 0.4

    # Earlier spend leaves part of the cap; the next prompt reserves the rest.
    first = budget.before_prompt({unit: cap * 0.4})
    budget.after_prompt(_turn(cap * 0.4) if unit == "credits"
                        else _turn(None, input_tokens=int(cap * 400), output_tokens=0))
    stream = StreamingRunner(step, unit)
    runner = BudgetedRunner(stream, budget, {unit: cap * 0.6})
    result = ask_json(runner, _req())
    assert isinstance(result, Abandoned) and result.reason == "cancelled"
    assert stream.cancel_calls == 1
    spent = ledger.totals()[unit]
    assert spent > cap
    assert spent - cap <= increment + 1e-9  # bounded by one metering interval
    assert [m["scope"] for m in budget.materials] == ["reservation", "reservation", "run"]
    # (one at the cut while metering, one for the overrun found at settle, and the
    # run cap: the settled spend is over it, so the run stops at once)
    assert budget.mode == "stopped" and budget.refusal.scope == "run"
    nxt = budget.before_prompt({unit: 0.01})
    assert isinstance(nxt, CapReached) and (nxt.unit, nxt.scope) == (unit, "run")
    assert budget.mode == "stopped"
    assert first.ledger_reservations  # used


def test_kiro_turn_end_only_metering(bare_remote, tmp_path):
    def kiro(name: str, *args: str) -> KiroRunner:
        bindir = tmp_path / name
        bindir.mkdir()
        script = bindir / "kiro-cli"
        script.write_text(f"#!/bin/sh\nexec '{sys.executable}' '{FAKE_ACP}' "
                          f"--answer '{ANSWER}' {' '.join(args)} \"$@\"\n")
        script.chmod(0o755)
        cfg = _cfg(runtime__runners__kiro__command=[str(script), "acp"])
        return KiroRunner(cfg, cwd=tmp_path, cancel_grace_sec=1.0, metering_wait_sec=1.0,
                          metering_settle_sec=0.3)

    snap = tmp_path / "snap"
    snap.mkdir()
    req = RunnerRequest(task_kind="t", schema_name="jira-cursor", instructions="x",
                        inputs={}, snapshot_dir=snap)

    # Credits arrive only after the turn (two metering messages, summed): the turn is
    # bounded by the per-turn reservation at the expected maximum, then settled.
    budget, ledger = _make(bare_remote, tmp_path)
    kr = kiro("a", "--mode", "normal", "--credits", "0.4,0.3", "--metering-messages", "2")
    try:
        result = ask_json(BudgetedRunner(kr, budget, {"credits": 5}), req)
    finally:
        kr.close()
    assert isinstance(result, JsonResult)
    (entry,) = _entries(bare_remote)
    assert entry["amount"] == 5.0 and entry["settled_amount"] == pytest.approx(1.4)
    assert budget.materials == []

    # No metering at all: the cost is unknown, so the full reservation is charged.
    budget, ledger = _make(bare_remote, tmp_path, run_id="run-2")
    kr = kiro("b", "--mode", "no-metering")
    try:
        kr.metering_wait_sec = 0.3
        ask_json(BudgetedRunner(kr, budget, {"credits": 5}), req)
    finally:
        kr.close()
    (entry,) = [e for e in _entries(bare_remote) if e["run_id"] == "run-2"]
    assert entry["settled_amount"] == 5.0

    # More than the expected maximum: settled at the actual value and flagged.
    budget, ledger = _make(bare_remote, tmp_path, run_id="run-3")
    kr = kiro("c", "--mode", "normal", "--credits", "4,3")
    try:
        ask_json(BudgetedRunner(kr, budget, {"credits": 5}), req)
    finally:
        kr.close()
    (entry,) = [e for e in _entries(bare_remote) if e["run_id"] == "run-3"]
    assert entry["settled_amount"] == pytest.approx(7.0)
    (m,) = budget.materials
    assert (m["kind"], m["unit"], m["scope"]) == ("cap-reached", "credits", "reservation")
    assert m["used"] == pytest.approx(7.0) and m["limit"] == 5.0


@pytest.mark.parametrize("which", ["daily", "monthly"])
def test_daily_monthly_exceeded_switches_to_run_only(bare_remote, tmp_path, which):
    key = f"budget__credits__{which}"
    cfg = _cfg(**{key: 10})
    other, _ = _make(bare_remote, tmp_path, cfg, trigger="schedule", run_id="other")
    other.before_prompt({"credits": 9})
    other.after_prompt(_turn(9.0))

    budget, _ = _make(bare_remote, tmp_path, cfg, trigger="schedule", run_id="run-1")
    cap = budget.before_prompt({"credits": 2})
    assert isinstance(cap, CapReached) and (cap.unit, cap.scope) == ("credits", which)
    assert budget.mode == "run-only"
    assert not budget.agent_allowed and budget.tests_allowed  # tests keep running
    assert budget.summary()["cap_reached"] == "credits"
    # Later prompts are refused without asking the ledger again.
    _reject_pushes(bare_remote)
    assert budget.before_prompt({"credits": 0.1}) == cap

    # on_exceed: stop ends the whole run instead.
    stop_cfg = _cfg(**{key: 10, "budget__on_exceed": "stop"})
    remote2 = tmp_path / "r2.git"
    subprocess.run(["git", "init", "-q", "--bare", str(remote2)], check=True)
    o2, _ = _make(str(remote2), tmp_path, stop_cfg, trigger="schedule", run_id="other2")
    o2.before_prompt({"credits": 9})
    o2.after_prompt(_turn(9.0))
    b2, _ = _make(str(remote2), tmp_path, stop_cfg, trigger="schedule", run_id="run-2")
    assert isinstance(b2.before_prompt({"credits": 2}), CapReached)
    assert b2.mode == "stopped" and not b2.tests_allowed


# ------------------------------------------------------------ carried notes
def test_incomplete_usage_charges_full_reservation(bare_remote, tmp_path):
    budget, ledger = _make(bare_remote, tmp_path)
    budget.before_prompt({"credits": 4})
    budget.after_prompt(_turn(None, unknown=1))
    budget.before_prompt({"credits": 4})
    budget.after_prompt(_turn(1.0, unknown=1))  # known part below: still the reservation
    budget.before_prompt({"credits": 4})
    budget.after_prompt(_turn(6.0, unknown=1))  # known part above: the known part
    assert [e["settled_amount"] for e in _entries(bare_remote)] == [4.0, 4.0, 6.0]


def test_usd_without_price_charges_full_reservation(bare_remote, tmp_path):
    budget, _ = _make(bare_remote, tmp_path)  # no token price configured
    budget.before_prompt({"usd": 1})
    budget.after_prompt(_turn(None, input_tokens=10, output_tokens=10))
    assert [e["settled_amount"] for e in _entries(bare_remote)] == [1.0]


def test_runner_error_settles_full_reservation(bare_remote, tmp_path):
    budget, _ = _make(bare_remote, tmp_path)

    def boom(req):
        raise RunnerError("transport died")

    runner = BudgetedRunner(FakeRunner([boom]), budget, {"credits": 3})
    with pytest.raises(RunnerError):
        ask_json(runner, _req())
    assert [e["settled_amount"] for e in _entries(bare_remote)] == [3.0]
    assert budget.summary()["totals"]["credits"] == 3.0


def test_settle_failure_stops_run(bare_remote, tmp_path):
    budget, _ = _make(bare_remote, tmp_path)

    def answer(req):
        _reject_pushes(bare_remote)
        return ANSWER

    runner = BudgetedRunner(FakeRunner([answer], usage=_turn(1.0).usage), budget,
                            {"credits": 3})
    with pytest.raises(LedgerUnavailable):
        ask_json(runner, _req())
    assert budget.mode == "stopped"


def test_money_cap_zero_allows_nothing(bare_remote, tmp_path):
    budget, _ = _make(bare_remote, tmp_path, _cfg(budget__credits__per_run__pr=0))
    cap = budget.before_prompt({"credits": 0})
    assert isinstance(cap, CapReached) and (cap.unit, cap.scope) == ("credits", "run")
    assert budget.mode == "stopped" and _entries(bare_remote) == []

    budget, _ = _make(bare_remote, tmp_path, _cfg(budget__daily=0), run_id="run-2")
    cap = budget.before_prompt({"usd": 0})
    assert (cap.unit, cap.scope) == ("usd", "daily") and budget.mode == "run-only"
    # With a credit price, credits count against the money caps too.
    budget, _ = _make(bare_remote, tmp_path,
                      _cfg(budget__per_run__pr=0, budget__rates__kiro_credit=0.1),
                      run_id="run-3")
    cap = budget.before_prompt({"credits": 0})
    assert (cap.unit, cap.scope) == ("usd", "run")
    assert _entries(bare_remote) == []


def test_prompt_ends_before_reservation_lease(bare_remote, tmp_path):
    # Reservations are per prompt; the prompt's deadline ends before the lease, so a
    # reservation never expires (and gets reclaimed by another run) mid-prompt.
    cfg = _cfg(budget__ledger__lease_min=5, limits__prompt_timeout_sec=3600)
    clock = Clock()
    budget, _ = _make(bare_remote, tmp_path, cfg, trigger="release_tag", clock=clock)
    res = budget.before_prompt({"credits": 1})
    deadline = clock.now + timedelta(seconds=res.limits["prompt_timeout_sec"])
    (lr,) = res.ledger_reservations
    assert 0 < res.limits["prompt_timeout_sec"] < 300
    assert lr.expires_at > deadline
    budget.after_prompt(_turn(0.5))
    # A later prompt gets a fresh reservation with its own lease.
    clock.advance(minutes=30)
    res2 = budget.before_prompt({"credits": 1})
    assert res2.ledger_reservations[0].expires_at == clock.now + timedelta(minutes=5)


def test_one_prompt_at_a_time(bare_remote, tmp_path):
    budget, _ = _make(bare_remote, tmp_path)
    budget.before_prompt({"credits": 1})
    with pytest.raises(RuntimeError):
        budget.before_prompt({"credits": 1})
    with pytest.raises(ValueError):
        Budget("run-x", "pr", _cfg(), None, Clock()).before_prompt({"bananas": 1})


@pytest.mark.parametrize("estimate", [{}, {"credits": -1}, {"usd": float("nan")},
                                      {"credits": True}])
def test_invalid_estimate_rejected(estimate):
    budget = Budget("run-x", "pr", _cfg(), None, Clock())
    with pytest.raises(ValueError):
        budget.before_prompt(estimate)


def test_metering_past_run_time_cuts_turn(bare_remote, tmp_path):
    clock = Clock()
    budget, _ = _make(bare_remote, tmp_path, clock=clock)
    cancels = []
    budget.before_prompt({"credits": 50}, cancel=lambda: cancels.append(1))
    clock.advance(minutes=31)
    budget.on_usage(Usage(1.0, None, None, 5.0))
    budget.on_usage(Usage(2.0, None, None, 6.0))
    assert cancels == [1]  # cut once
    assert [(m["unit"], m["scope"]) for m in budget.materials] == [("seconds", "run")]


def test_summary_is_cost_json(bare_remote, tmp_path):
    clock = Clock()
    budget, _ = _make(bare_remote, tmp_path,
                      _cfg(budget__rates__kiro_credit=0.1), trigger="release_tag", clock=clock)
    budget.before_prompt({"credits": 5})
    clock.advance(seconds=90)
    budget.after_prompt(_turn(2.0, reads=4))
    doc = budget.summary()
    schemas.validate("cost", doc)
    assert doc["run_id"] == "run-1" and doc["trigger"] == "release_tag"
    assert doc["totals"] == {"usd": pytest.approx(0.2), "credits": 2.0, "prompts": 1,
                             "read_requests": 4, "seconds": 90.0}
    assert doc["caps"] == {"usd": 30, "credits": 300, "prompts": 40,
                           "read_requests": 300, "seconds": 240 * 60}
    assert doc["cap_reached"] is None


def test_concurrent_metering_cancels_once(bare_remote, tmp_path):
    budget, _ = _make(bare_remote, tmp_path)
    cancels = []
    budget.before_prompt({"credits": 1}, cancel=lambda: cancels.append(1))
    threads = [threading.Thread(target=budget.on_usage, args=(Usage(2.0, None, None, 1.0),))
               for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert cancels == [1]


# ------------------------------------------------------------ review fix round 1
def _kiro_runner(tmp_path: Path) -> KiroRunner:
    cfg = _cfg(runtime__runners__kiro__command=[str(tmp_path / "kiro-cli"), "acp"])
    return KiroRunner(cfg, cwd=tmp_path)  # not started: nothing runs


def test_runners_declare_metered_units(tmp_path):
    assert _kiro_runner(tmp_path).metered_units == ("credits",)
    assert LocalHttpRunner("http://127.0.0.1:9", model="m").metered_units == ("usd",)
    assert FakeRunner([]).metered_units == ()


def test_estimate_must_reserve_every_metered_unit(bare_remote, tmp_path):
    budget, _ = _make(bare_remote, tmp_path)
    # kiro meters credits: an estimate in usd only would let credits escape the caps.
    with pytest.raises(ValueError, match="credits"):
        BudgetedRunner(_kiro_runner(tmp_path), budget, {"usd": 1})
    with pytest.raises(ValueError, match="usd"):
        BudgetedRunner(LocalHttpRunner("http://127.0.0.1:9", model="m"), budget,
                       {"credits": 1})
    BudgetedRunner(_kiro_runner(tmp_path), budget, {"credits": 1, "usd": 1})  # fine

    class Undeclared:  # a runner that does not say what it meters is refused
        def cancel(self):
            pass

    with pytest.raises(ValueError, match="metered_units"):
        BudgetedRunner(Undeclared(), budget, {"credits": 1})

    # A credits cap of 0 with a credits-metering runner sends nothing: the estimate
    # must name credits, and then the 0 cap refuses the prompt.
    budget, _ = _make(bare_remote, tmp_path, _cfg(budget__credits__per_run__pr=0),
                      run_id="run-2")
    fake = FakeRunner([ANSWER], metered_units=("credits",))
    with pytest.raises(ValueError):
        BudgetedRunner(fake, budget, {"usd": 1})
    result = ask_json(BudgetedRunner(fake, budget, {"credits": 1}), _req())
    assert isinstance(result, Abandoned) and fake.requests == []
    assert (budget.refusal.unit, budget.refusal.scope) == ("credits", "run")
    assert _entries(bare_remote) == []


def test_usage_in_unreserved_unit_is_an_overrun(bare_remote, tmp_path):
    # After the prompt: credits came back on a usd-only reservation. The spend cannot
    # be put on the ledger, so it is recorded and the run stops.
    budget, _ = _make(bare_remote, tmp_path)
    fake = FakeRunner([ANSWER], usage=_turn(3.0).usage)  # declares nothing
    assert isinstance(ask_json(BudgetedRunner(fake, budget, {"usd": 1}), _req()), JsonResult)
    assert budget.mode == "stopped" and not budget.tests_allowed
    (m,) = budget.materials
    assert (m["unit"], m["scope"], m["limit"], m["used"], m["effect"]) == \
        ("credits", "reservation", 0, 3.0, "stop")
    assert budget.summary()["totals"]["credits"] == 3.0
    assert isinstance(budget.before_prompt({"usd": 1}), CapReached)

    # While the turn runs: a running credits report cuts the turn at once.
    budget, _ = _make(bare_remote, tmp_path, run_id="run-2")
    running = Usage(credits=2.0, input_tokens=None, output_tokens=None, seconds=1.0)
    fake = FakeRunner([FakeRunner.wait_for_cancel], progress=[running])
    result = ask_json(BudgetedRunner(fake, budget, {"usd": 1}), _req())
    assert isinstance(result, Abandoned) and result.reason == "cancelled"
    assert fake.cancel_calls == 1
    assert [(m["unit"], m["effect"]) for m in budget.materials][0] == ("credits", "none")
    assert budget.mode == "stopped"

    # Tokens on a credits-only reservation: usd spend (here of unknown amount, no
    # price) that no reservation covers.
    budget, _ = _make(bare_remote, tmp_path, run_id="run-3")
    budget.before_prompt({"credits": 1})
    budget.after_prompt(_turn(0.5, input_tokens=10, output_tokens=0))
    assert budget.mode == "stopped"
    assert (budget.refusal.unit, budget.refusal.scope) == ("usd", "reservation")
    # Zero usage in an unreserved unit is no spend.
    budget, _ = _make(bare_remote, tmp_path, run_id="run-4")
    budget.before_prompt({"credits": 1})
    budget.after_prompt(_turn(0.5, input_tokens=0, output_tokens=0))
    assert budget.mode == "full" and budget.materials == []


def test_cancel_hook_follows_the_prompting_runner(bare_remote, tmp_path):
    budget, ledger = _make(bare_remote, tmp_path)
    stream = StreamingRunner(3.0)
    first = BudgetedRunner(stream, budget, {"credits": 5})
    other = FakeRunner([ANSWER])
    BudgetedRunner(other, budget, {"credits": 1})  # built last, on the same budget
    turn = first.prompt(_req())
    assert turn.cancelled
    assert stream.cancel_calls == 1 and other.cancel_calls == 0
    assert stream.events == 2  # 3, then 6 > 5: cut at the first event past it
    # Cleared after the prompt: late metering cancels nobody.
    budget.on_usage(Usage(99.0, None, None, 1.0))
    assert stream.cancel_calls == 1 and other.cancel_calls == 0


class _StubLedger:
    def __init__(self, refused: ReserveRefused):
        self.refused = refused

    def reserve(self, *a, **kw):
        return self.refused

    def release(self, r):
        pass


@pytest.mark.parametrize("refused, scope, effect", [
    (ReserveRefused("over-limit", "free text", scope="daily", unit="credits"),
     "daily", "run-only"),
    (ReserveRefused("over-limit", "free text", scope="monthly", unit="credits"),
     "monthly", "run-only"),
    (ReserveRefused("over-limit", "free text", scope="per_run", unit="credits"),
     "run", "stop"),
    # No structured fields: the stricter reading (per-run, stop), whatever the text.
    (ReserveRefused("over-limit", "daily credits cap 10 exceeded: 11"), "run", "stop"),
])
def test_refusal_scope_read_from_structured_fields(refused, scope, effect):
    budget = Budget("run-1", "schedule", _cfg(), _StubLedger(refused), Clock())
    cap = budget.before_prompt({"credits": 1})
    assert (cap.unit, cap.scope, cap.effect) == ("credits", scope, effect)


def test_failed_multi_unit_settle_leaves_reservations_pending(bare_remote, tmp_path):
    budget, _ = _make(bare_remote, tmp_path)
    res = budget.before_prompt({"usd": 1, "credits": 2})
    _reject_pushes(bare_remote)
    with pytest.raises(LedgerUnavailable):
        budget.after_prompt(_turn(1.0))
    assert sorted(r.id for r in budget.pending) == \
        sorted(r.id for r in res.ledger_reservations)
    assert budget.mode == "stopped"


def test_metering_after_a_cut_still_raises_the_settle(bare_remote, tmp_path):
    # Task 23 carry: settle with the larger of the last running usage and the
    # turn-end usage, also for running reports that arrive after the cut.
    budget, _ = _make(bare_remote, tmp_path)
    cancels = []
    budget.before_prompt({"credits": 2}, cancel=lambda: cancels.append(1))
    budget.on_usage(Usage(3.0, None, None, 1.0))  # past the reservation: cut
    budget.on_usage(Usage(5.0, None, None, 2.0))  # the cancel had not landed yet
    assert cancels == [1]
    assert [(m["unit"], m["scope"]) for m in budget.materials] == [("credits", "reservation")]
    budget.after_prompt(_turn(4.0, cancelled=True))  # turn-end report below the last seen
    assert budget.summary()["totals"]["credits"] == 5.0


def test_unknown_unreserved_spend_is_recorded_as_unknown(bare_remote, tmp_path):
    # Tokens with no price on a credits-only reservation: spent, amount unknown.
    budget, _ = _make(bare_remote, tmp_path)
    budget.before_prompt({"credits": 1})
    budget.after_prompt(_turn(0.5, input_tokens=10, output_tokens=3))
    doc = budget.summary()
    schemas.validate("cost", doc)
    assert doc["totals"]["usd"] is None
    assert doc["totals"]["credits"] == 0.5
    assert doc["cap_reached"] == "usd"


def test_seed_carries_an_earlier_attempt(bare_remote, tmp_path):
    """Resume (Task 23 review 3): the earlier attempt's prompts, reads, time and
    spend count against this attempt's caps and go into its cost.json."""
    cfg = _cfg(limits__prompts_per_run=3)
    first, ledger = _make(bare_remote, tmp_path, cfg)
    for _ in range(2):
        assert not isinstance(first.before_prompt({"credits": 1}), CapReached)
        first.after_prompt(_turn(1.0, reads=4))
    entries = ledger.run_entries("run-1")
    assert len(entries) == 2 and sum(e.settled_amount for e in entries) == 2.0
    assert ledger.run_entries("run-other") == ()

    clock = Clock()
    again, _ = _make(bare_remote, tmp_path, cfg, clock=clock, run_id="run-1")
    again.seed(prompts=2, read_requests=8, seconds=600, charged={"credits": 2.0})
    s = again.summary()["totals"]
    assert (s["prompts"], s["read_requests"], s["credits"]) == (2, 8, 2.0)
    assert s["seconds"] >= 600
    assert not isinstance(again.before_prompt({"credits": 1}), CapReached)
    again.after_prompt(_turn(1.0))
    cap = again.before_prompt({"credits": 1})
    assert isinstance(cap, CapReached) and (cap.unit, cap.scope) == ("prompts", "run")
    assert again.summary()["totals"]["prompts"] == 3
