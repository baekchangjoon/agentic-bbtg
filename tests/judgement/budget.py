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

RESERVE = 10.0
PER_RUN_CAP = 5.0
LEDGER, LOCK = "ledger.jsonl", ".paid.lock"


class BudgetError(RuntimeError):
    """A paid run may not start. The message says why."""


def from_env() -> float | None:
    value = os.environ.get("BBTG_BUDGET")
    return float(value) if value else None


def counted(cost_usd: float | None, stop_reason: str | None, cap: float = PER_RUN_CAP) -> float:
    """What a finished run counts as."""
    cost = float(cost_usd or 0.0)
    if cost <= 0 or str(stop_reason or "").startswith(("limit:", "cut")):
        return max(cost, cap)
    return cost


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


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def start(work: Path, label: str, budget: float | None) -> str:
    """Takes the lock and sets the reserve aside. Returns the entry to hand to `finish`."""
    if budget is None:
        raise BudgetError("no budget: set BBTG_BUDGET to the total the paid runs may cost")
    work = Path(work)
    work.mkdir(parents=True, exist_ok=True)
    lock = work / LOCK
    try:
        descriptor = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        holder = lock.read_text(encoding="utf-8").strip()
        if holder.isdigit() and _alive(int(holder)) and int(holder) != os.getpid():
            raise BudgetError(f"another paid run is going (process {holder}): they run one at a time") from None
        lock.unlink(missing_ok=True)   # left by a process that is gone, or by this one
        descriptor = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    with os.fdopen(descriptor, "w") as handle:
        handle.write(str(os.getpid()))
    total = spent(work)
    if total + RESERVE > budget:
        lock.unlink(missing_ok=True)
        raise BudgetError(f"the budget is {budget:.2f} and {total:.2f} is spent or set aside: "
                          f"a run needs {RESERVE:.2f} set aside before it starts")
    entry = uuid.uuid4().hex[:12]
    _append(work, {"event": "start", "id": entry, "label": label, "reserve": RESERVE, "at": time.strftime("%F %T")})
    return entry


def finish(work: Path, entry: str, cost_usd: float | None, stop_reason: str | None) -> float:
    """Writes down what the run counted as and lets the lock go. Returns that amount."""
    amount = counted(cost_usd, stop_reason)
    _append(work, {"event": "end", "id": entry, "cost_usd": cost_usd, "stop_reason": stop_reason,
                   "counted": amount, "at": time.strftime("%F %T")})
    release(work)
    return amount


def release(work: Path) -> None:
    """Lets the lock go without an end row: the run keeps its reserve in the sum."""
    (Path(work) / LOCK).unlink(missing_ok=True)
