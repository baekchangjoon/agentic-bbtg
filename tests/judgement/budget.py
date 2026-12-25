"""One ledger for what the paid runs of this working copy have cost, and a lock so that they run one at a time.

Every paid run goes through `start` and `finish`. `start` refuses when no budget is given, when
another paid run holds the lock, or when the sum could pass the budget: it sets RESERVE aside
for the run before it starts (twice the cap of one run: the main session and the sessions it
hands work to can each spend up to the cap). `finish` replaces the reserve with what the run
recorded. A run that recorded no cost, or that ended at a limit, counts as the cap or its
recorded cost, whichever is larger: a session cut by the time limit records no cost at all.
A run that never reached `finish` keeps its reserve.

    BBTG_BUDGET=100   the budget in dollars; without it no paid run starts
"""
from __future__ import annotations

import fcntl
import json
import os
import time
import uuid
from pathlib import Path

PER_RUN_CAP = 5.0
RESERVE = 2 * PER_RUN_CAP   # with the default cap of one run


def reserve(per_run_cap: float = PER_RUN_CAP) -> float:
    return 2 * per_run_cap
LEDGER, LOCK = "ledger.jsonl", ".paid.lock"


class BudgetError(RuntimeError):
    """A paid run may not start. The message says why."""


def from_env() -> float | None:
    value = os.environ.get("BBTG_BUDGET")
    return float(value) if value else None


def counted(cost_usd: float | None, stop_reason: str | None, cap: float = PER_RUN_CAP) -> float:
    """What a finished run counts as.

    completed            its recorded cost (the cap, when none was recorded)
    limit:max_cost       the cap or its recorded cost, whichever is larger: the sessions ended with their costs
    anything else        the reserve or its recorded cost, whichever is larger. A session cut by the time limit,
                         or one that died without its result, records no cost: what the run recorded is then
                         only part of what it spent.
    """
    cost, reason = float(cost_usd or 0.0), str(stop_reason or "")
    if reason == "completed" and cost > 0:
        return cost
    if reason in ("completed", "limit:max_cost"):
        return max(cost, cap)
    return max(cost, reserve(cap))


def _rows(work: Path) -> list[dict]:
    path = Path(work) / LEDGER
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _append(work: Path, row: dict) -> None:
    Path(work).mkdir(parents=True, exist_ok=True)
    with (Path(work) / LEDGER).open("a", encoding="utf-8") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        handle.write(json.dumps(row, ensure_ascii=False) + "\n")


def spent(work: Path) -> float:
    """The sum over all runs started: what each one counted as, or its reserve while it has not finished."""
    ended = {row["id"]: row["counted"] for row in _rows(work) if row.get("event") == "end"}
    return sum(ended.get(row["id"], row.get("reserve", RESERVE)) for row in _rows(work) if row.get("event") == "start")


_held: dict[str, int] = {}   # the lock files this process holds, by ledger folder


def _lock(work: Path) -> None:
    """Holds the lock for as long as this process keeps the file open. The kernel lets it go if the process dies."""
    key = str(work.resolve())
    if key in _held:
        return
    descriptor = os.open(work / LOCK, os.O_CREAT | os.O_RDWR)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(descriptor)
        raise BudgetError("another paid run is going: they run one at a time") from None
    _held[key] = descriptor


def start(work: Path, label: str, budget: float | None, per_run_cap: float = PER_RUN_CAP) -> str:
    """Takes the lock and sets the reserve aside (twice the cap of one run). Returns the entry to hand to `finish`."""
    if budget is None:
        raise BudgetError("no budget: set BBTG_BUDGET to the total the paid runs may cost")
    work = Path(work)
    work.mkdir(parents=True, exist_ok=True)
    _lock(work)
    total, aside = spent(work), reserve(per_run_cap)
    if total + aside > budget:
        release(work)
        raise BudgetError(f"the budget is {budget:.2f} and {total:.2f} is spent or set aside: "
                          f"a run needs {aside:.2f} set aside before it starts")
    entry = uuid.uuid4().hex[:12]
    _append(work, {"event": "start", "id": entry, "label": label, "reserve": aside, "cap": per_run_cap,
                   "at": time.strftime("%F %T")})
    return entry


def finish(work: Path, entry: str, cost_usd: float | None, stop_reason: str | None) -> float:
    """Writes down what the run counted as and lets the lock go. Returns that amount."""
    caps = {row["id"]: row.get("cap", PER_RUN_CAP) for row in _rows(work) if row.get("event") == "start"}
    amount = counted(cost_usd, stop_reason, caps.get(entry, PER_RUN_CAP))
    _append(work, {"event": "end", "id": entry, "cost_usd": cost_usd, "stop_reason": stop_reason,
                   "counted": amount, "at": time.strftime("%F %T")})
    release(work)
    return amount


def cancel(work: Path, entry: str, why: str) -> None:
    """Closes an entry at nothing: the run was given up before any session of it started, so it spent nothing."""
    _append(work, {"event": "end", "id": entry, "cost_usd": 0.0, "stop_reason": f"not started: {why}", "counted": 0.0,
                   "at": time.strftime("%F %T")})
    release(work)


def release(work: Path) -> None:
    """Lets the lock go without an end row: a run that had started keeps its reserve in the sum."""
    descriptor = _held.pop(str(Path(work).resolve()), None)
    if descriptor is not None:
        os.close(descriptor)   # closing the file lets the lock go; the file itself stays
