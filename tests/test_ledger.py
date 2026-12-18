"""Budget ledger on per-run refs (Task 5).

Each run writes its own ``refs/heads/agentic-bbtg/ledger-runs/<run-id>``; totals
are summed over all run refs. Reservations are checked before and after the push,
and every failure to write refuses the reservation (fail-closed).
"""

from __future__ import annotations

import copy
import json
import subprocess
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from agentic_bbtg.config.load import load_defaults
from agentic_bbtg.ledger import (
    Ledger,
    LedgerUnavailable,
    RUNS_PREFIX,
    Reservation,
    ReserveRefused,
)
from agentic_bbtg import schemas

ALL = {"per_run", "daily", "monthly"}
T0 = datetime(2026, 12, 18, 10, 0, tzinfo=timezone.utc)


class Clock:
    def __init__(self, now: datetime = T0):
        self.now = now

    def __call__(self) -> datetime:
        return self.now


def _cfg(**budget) -> dict:
    cfg = copy.deepcopy(load_defaults())
    for key, value in budget.items():
        node = cfg["budget"]
        *path, last = key.split("__")
        for part in path:
            node = node[part]
        node[last] = value
    return cfg


def _ledger(remote: str, tmp_path: Path, name: str, cfg: dict | None = None,
            clock: Clock | None = None, **kw) -> Ledger:
    return Ledger(remote, cfg or _cfg(), workdir=tmp_path / f"w-{name}",
                  clock=clock or Clock(), backoff_ms=kw.pop("backoff_ms", 1), **kw)


def _remote_docs(remote: str) -> dict[str, dict]:
    out = subprocess.run(["git", "-C", remote, "for-each-ref", "--format=%(refname)",
                          RUNS_PREFIX], capture_output=True, check=True, text=True).stdout
    docs = {}
    for ref in out.split():
        blob = subprocess.run(["git", "-C", remote, "show", f"{ref}:ledger.json"],
                              capture_output=True, check=True).stdout
        docs[ref] = json.loads(blob)
    return docs


def _remote_reservations(remote: str) -> list[dict]:
    return [r for doc in _remote_docs(remote).values() for r in doc["reservations"]]


def _install_reject_hook(remote: str, log: Path) -> None:
    hook = Path(remote) / "hooks" / "pre-receive"
    hook.write_text(f"#!/bin/sh\necho push >> '{log}'\necho 'blocked by test' >&2\nexit 1\n")
    hook.chmod(0o755)


# ------------------------------------------------------------------ basics
def test_reserve_within_limit(bare_remote, tmp_path):
    ledger = _ledger(bare_remote, tmp_path, "a")
    res = ledger.reserve("run-1", "usd", 2.5, ALL, trigger="pr")
    assert isinstance(res, Reservation)
    assert (res.run_id, res.unit, res.amount, res.settled_amount) == ("run-1", "usd", 2.5, None)
    assert res.expires_at - res.created_at == timedelta(minutes=60)  # lease_min default
    docs = _remote_docs(bare_remote)
    assert list(docs) == [f"{RUNS_PREFIX}run-1"]
    schemas.validate("ledger", docs[f"{RUNS_PREFIX}run-1"])
    (entry,) = docs[f"{RUNS_PREFIX}run-1"]["reservations"]
    assert entry["id"] == res.id and entry["amount"] == 2.5
    assert sorted(entry["scope"]) == sorted(ALL)
    assert entry["created_at"] == "2026-12-18T10:00:00Z"
    assert ledger.totals(day="2026-12-18", month="2026-12") == {"usd": 2.5, "credits": 0.0}


def test_reserve_over_limit_refused(bare_remote, tmp_path):
    ledger = _ledger(bare_remote, tmp_path, "a")  # per_run pr 5, daily 50
    assert isinstance(ledger.reserve("run-1", "usd", 4, ALL, trigger="pr"), Reservation)
    refused = ledger.reserve("run-1", "usd", 2, ALL, trigger="pr")  # 6 > per_run 5
    assert isinstance(refused, ReserveRefused)
    assert refused.reason == "over-limit" and "per_run" in refused.detail
    assert (refused.scope, refused.unit) == ("per_run", "usd")  # structured, not parsed
    # Another run is not held by run-1's per-run cap, but by the daily one.
    cfg = _cfg(daily=10)
    other = _ledger(bare_remote, tmp_path, "b", cfg)
    assert isinstance(other.reserve("run-2", "usd", 5, ALL, trigger="pr"), Reservation)
    refused = other.reserve("run-3", "usd", 2, ALL, trigger="pr")  # 4 + 5 + 2 > 10
    assert refused.reason == "over-limit" and "daily" in refused.detail
    assert (refused.scope, refused.unit) == ("daily", "usd")
    assert sum(r["amount"] for r in _remote_reservations(bare_remote)) == 9


def test_scope_limits_which_caps_apply(bare_remote, tmp_path):
    ledger = _ledger(bare_remote, tmp_path, "a", _cfg(daily=1))
    # Not in daily scope: the daily cap of 1 does not hold it back.
    assert isinstance(ledger.reserve("run-1", "usd", 3, {"per_run", "monthly"}, trigger="pr"),
                      Reservation)
    assert ledger.totals(day="2026-12-18") == {"usd": 0.0, "credits": 0.0}
    assert ledger.totals(month="2026-12") == {"usd": 3.0, "credits": 0.0}
    with pytest.raises(ValueError):
        ledger.reserve("run-1", "usd", 1, ALL)  # per_run needs the trigger


def test_zero_cap_allows_nothing(bare_remote, tmp_path):
    ledger = _ledger(bare_remote, tmp_path, "a", _cfg(credits__daily=0))
    refused = ledger.reserve("run-1", "credits", 0.5, ALL, trigger="schedule")
    assert isinstance(refused, ReserveRefused) and refused.reason == "over-limit"
    assert _remote_reservations(bare_remote) == []


def test_credits_count_against_money_caps_when_rated(bare_remote, tmp_path):
    ledger = _ledger(bare_remote, tmp_path, "a", _cfg(rates__kiro_credit=0.1, daily=3))
    assert isinstance(ledger.reserve("run-1", "credits", 20, ALL, trigger="schedule"),
                      Reservation)
    assert ledger.totals(day="2026-12-18") == {"usd": 2.0, "credits": 20.0}
    refused = ledger.reserve("run-2", "credits", 20, ALL, trigger="schedule")  # 4.0 usd > 3
    assert refused.reason == "over-limit" and "usd" in refused.detail
    assert (refused.scope, refused.unit) == ("daily", "usd")  # credits counted as money


def test_invalid_run_id_rejected(bare_remote, tmp_path):
    ledger = _ledger(bare_remote, tmp_path, "a")
    for bad in ("", "a/b", "../x", "a..b", "x.lock", ".x", "a b"):
        with pytest.raises(ValueError):
            ledger.reserve(bad, "usd", 1, ALL, trigger="pr")
    with pytest.raises(ValueError):
        ledger.reserve("run-1", "eur", 1, ALL, trigger="pr")
    with pytest.raises(ValueError):
        ledger.reserve("run-1", "usd", -1, ALL, trigger="pr")
    with pytest.raises(ValueError):
        ledger.reserve("run-1", "usd", 1, {"weekly"}, trigger="pr")
    with pytest.raises(ValueError):
        ledger.reserve("run-1", "usd", 1, ALL, trigger="nightly")


# ------------------------------------------------------------- concurrency
def test_concurrent_reservations_never_exceed_limit(bare_remote, tmp_path):
    limit = 50
    cfg = _cfg(daily=limit, per_run={"pr": 1000, "schedule": 1000, "release": 1000})
    granted: list[Reservation] = []
    refused: list[ReserveRefused] = []
    lock = threading.Lock()

    def worker(i: int) -> None:
        ledger = _ledger(bare_remote, tmp_path, f"t{i}", cfg, backoff_ms=20)
        for n in range(20):
            res = ledger.reserve(f"run-{i}", "usd", 1, ALL, trigger="pr")
            with lock:
                (granted if isinstance(res, Reservation) else refused).append(res)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(granted) + len(refused) == 200
    assert granted, "some reservations must go through"
    assert all(r.reason == "over-limit" for r in refused)
    on_remote = _remote_reservations(bare_remote)
    # No lost update: every granted reservation is on the remote, and every refused
    # one was withdrawn again.
    assert sorted(r["id"] for r in on_remote) == sorted(r.id for r in granted)
    assert sum(r["amount"] for r in on_remote) <= limit
    check = _ledger(bare_remote, tmp_path, "check", cfg)
    assert check.totals(day="2026-12-18")["usd"] == len(granted) <= limit


# ------------------------------------------------------------- fail-closed
def test_reserve_fails_closed_when_push_keeps_failing(bare_remote, tmp_path):
    log = tmp_path / "pushes.log"
    _install_reject_hook(bare_remote, log)
    ledger = _ledger(bare_remote, tmp_path, "a", backoff_ms=0)
    refused = ledger.reserve("run-1", "usd", 1, ALL, trigger="pr")
    assert isinstance(refused, ReserveRefused)
    assert refused.reason == "ledger-unavailable"
    # One try plus budget.ledger.push_retries (20) retries.
    assert len(log.read_text().splitlines()) == 21
    # The outcome of a refused push is unknown: the reservation is handed back as
    # possibly made, so the run can release it or let it expire.
    assert refused.pending is not None and refused.pending.amount == 1
    assert _remote_reservations(bare_remote) == []


def test_reserve_fails_closed_when_remote_unreachable(tmp_path):
    ledger = _ledger(str(tmp_path / "missing.git"), tmp_path, "a", backoff_ms=0)
    refused = ledger.reserve("run-1", "usd", 1, ALL, trigger="pr")
    assert isinstance(refused, ReserveRefused) and refused.reason == "ledger-unavailable"
    assert refused.pending is None  # nothing was pushed


def test_unreadable_run_ref_fails_closed(bare_remote, tmp_path):
    from agentic_bbtg.gitstore import RefStore
    RefStore(bare_remote, f"{RUNS_PREFIX}broken", tmp_path / "w-raw").commit_and_push(
        None, {"ledger.json": b"{not json"}, "m")
    ledger = _ledger(bare_remote, tmp_path, "a", backoff_ms=0)
    refused = ledger.reserve("run-1", "usd", 1, ALL, trigger="pr")
    assert isinstance(refused, ReserveRefused) and refused.reason == "ledger-unavailable"
    with pytest.raises(LedgerUnavailable):
        ledger.totals()


def test_retry_after_unknown_outcome_does_not_double_reserve(bare_remote, tmp_path,
                                                             monkeypatch):
    # The first push lands but reports failure and cannot be checked; the retry
    # finds the reservation already there and does not add it twice.
    from agentic_bbtg import gitstore
    ledger = _ledger(bare_remote, tmp_path, "a", backoff_ms=0)
    real = gitstore.RefStore._commit_and_push
    state = {"calls": 0}

    def flaky(self, parent, changes, message):
        state["calls"] += 1
        commit = real(self, parent, changes, message)
        if state["calls"] == 1:
            raise gitstore.GitStoreOutcomeUnknown("push reported failure")
        return commit

    monkeypatch.setattr(gitstore.RefStore, "_commit_and_push", flaky)
    res = ledger.reserve("run-1", "usd", 1, ALL, trigger="pr")
    assert isinstance(res, Reservation)
    assert [r["id"] for r in _remote_reservations(bare_remote)] == [res.id]


# ------------------------------------------------------ expiry and settling
def test_expired_reservation_reclaimed(bare_remote, tmp_path):
    clock = Clock()
    ledger = _ledger(bare_remote, tmp_path, "a", _cfg(daily=5), clock)
    dead = ledger.reserve("run-dead", "usd", 5, ALL, trigger="pr")
    assert isinstance(dead, Reservation)
    assert ledger.reserve("run-2", "usd", 1, ALL, trigger="pr").reason == "over-limit"
    clock.now = T0 + timedelta(minutes=61)  # past lease_min (60)
    # Expired and unsettled: no longer counted, even before it is reclaimed.
    assert ledger.totals(day="2026-12-18")["usd"] == 0
    live = ledger.reserve("run-2", "usd", 1, ALL, trigger="pr")
    assert isinstance(live, Reservation)
    assert ledger.reclaim_expired() == 1
    docs = _remote_docs(bare_remote)
    assert f"{RUNS_PREFIX}run-dead" not in docs  # emptied run ref is deleted
    assert [r["id"] for r in _remote_reservations(bare_remote)] == [live.id]
    assert ledger.reclaim_expired() == 0


def test_reclaim_keeps_settled_and_live_entries(bare_remote, tmp_path):
    clock = Clock()
    ledger = _ledger(bare_remote, tmp_path, "a", clock=clock)
    settled = ledger.reserve("run-1", "usd", 2, ALL, trigger="pr")
    ledger.settle(settled, 1.5)
    stale = ledger.reserve("run-1", "usd", 1, ALL, trigger="pr")
    clock.now = T0 + timedelta(minutes=50)
    fresh = ledger.reserve("run-1", "usd", 1, ALL, trigger="pr")
    clock.now = T0 + timedelta(minutes=70)
    assert ledger.reclaim_expired() == 1
    ids = {r["id"] for r in _remote_reservations(bare_remote)}
    assert ids == {settled.id, fresh.id} and stale.id not in ids
    assert ledger.totals(day="2026-12-18")["usd"] == 2.5


def test_settle_replaces_reservation_with_actual(bare_remote, tmp_path):
    clock = Clock()
    ledger = _ledger(bare_remote, tmp_path, "a", clock=clock)
    res = ledger.reserve("run-1", "usd", 4, ALL, trigger="pr")
    assert ledger.totals(day="2026-12-18")["usd"] == 4
    clock.now = T0 + timedelta(minutes=5)
    settled = ledger.settle(res, 1.25)
    assert settled.settled_amount == 1.25 and settled.id == res.id
    assert ledger.totals(day="2026-12-18")["usd"] == 1.25
    (entry,) = _remote_reservations(bare_remote)
    assert entry["settled_amount"] == 1.25 and entry["settled_at"] == "2026-12-18T10:05:00Z"
    assert entry["amount"] == 4  # the reservation stays on record
    # Settled spending never expires, and frees the per-run cap: 1.25 + 3.5 <= 5.
    clock.now = T0 + timedelta(hours=5)
    assert ledger.totals(day="2026-12-18")["usd"] == 1.25
    assert isinstance(ledger.reserve("run-1", "usd", 3.5, ALL, trigger="pr"), Reservation)


def test_settle_after_reclaim_restores_actual(bare_remote, tmp_path):
    clock = Clock()
    ledger = _ledger(bare_remote, tmp_path, "a", clock=clock)
    res = ledger.reserve("run-1", "usd", 4, ALL, trigger="pr")
    clock.now = T0 + timedelta(minutes=90)
    ledger.reclaim_expired()
    assert _remote_reservations(bare_remote) == []
    ledger.settle(res, 3)  # the run was slow, not dead: what it spent is recorded
    assert ledger.totals(day="2026-12-18")["usd"] == 3


def test_settle_fails_closed(bare_remote, tmp_path):
    ledger = _ledger(bare_remote, tmp_path, "a", backoff_ms=0)
    res = ledger.reserve("run-1", "usd", 1, ALL, trigger="pr")
    _install_reject_hook(bare_remote, tmp_path / "log")
    with pytest.raises(LedgerUnavailable):
        ledger.settle(res, 1)


def test_release_frees_reservation(bare_remote, tmp_path):
    ledger = _ledger(bare_remote, tmp_path, "a", _cfg(daily=5))
    res = ledger.reserve("run-1", "usd", 5, ALL, trigger="pr")
    ledger.release(res)
    assert _remote_reservations(bare_remote) == []
    ledger.release(res)  # releasing twice is a no-op
    assert isinstance(ledger.reserve("run-2", "usd", 5, ALL, trigger="pr"), Reservation)


def test_day_and_month_boundaries_are_utc(bare_remote, tmp_path):
    # 23:30 UTC on the 31st is already the 1st in Seoul; the ledger counts UTC days.
    clock = Clock(datetime(2026, 12, 31, 23, 30, tzinfo=timezone.utc))
    ledger = _ledger(bare_remote, tmp_path, "a", _cfg(daily=5), clock)
    assert isinstance(ledger.reserve("run-1", "usd", 5, ALL, trigger="schedule"), Reservation)
    clock.now = datetime(2027, 1, 1, 0, 10, tzinfo=timezone.utc)  # new UTC day, still leased
    assert ledger.totals(day="2026-12-31") == {"usd": 5.0, "credits": 0.0}
    assert ledger.totals(day="2027-01-01") == {"usd": 0.0, "credits": 0.0}
    assert ledger.totals(month="2027-01") == {"usd": 0.0, "credits": 0.0}
    assert isinstance(ledger.reserve("run-2", "usd", 5, ALL, trigger="schedule"), Reservation)
    with pytest.raises(ValueError):
        Ledger(bare_remote, _cfg(), workdir=tmp_path / "w-x",
               clock=lambda: datetime(2026, 12, 18, 10, 0)).totals()  # naive clock
