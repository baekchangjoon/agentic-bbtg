"""Per-run limits from the policy. Reaching one stops the run; it chooses nothing else.

Counts come from the run's record file, which every session of the run appends to, so
separate processes of the same run agree without any shared state of their own.
"""
from __future__ import annotations

import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from harness.policy import Limits, Policy
from harness.records import RecordStore


def stop_path(state_dir: Path) -> Path:
    return Path(state_dir) / "stop"


def read_stop(state_dir: Path) -> str | None:
    """The reason of the stop, or None. A marker without a reason (see write_stop) is a stop too, told as "limit"."""
    path = stop_path(state_dir)
    return (path.read_text(encoding="utf-8").strip() or "limit") if path.exists() else None


def write_stop(state_dir: Path, reason: str) -> None:
    path = stop_path(state_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    # The first limit reached is the reason for the stop, also between processes writing at once. The reason is
    # written whole beside the marker and then linked into place, so that no reader sees a part of it.
    handle, name = tempfile.mkstemp(prefix="stop-", dir=path.parent)
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as file:
            file.write(reason)
        try:
            os.link(name, path)
        except FileExistsError:
            raise
        except OSError:   # a file system without hard links; here a reader may see the marker before its reason
            with open(path, "x", encoding="utf-8") as file:
                file.write(reason)
    except FileExistsError:
        pass
    finally:
        os.unlink(name)


def total_usage(rows: list[dict], cost_unit: str = "usd", ended: bool = False) -> dict:
    """The sum over the sessions that ended. In a credits run a session whose credits are not known marks the sum
    with credits_incomplete. A session without an end is one of those when its parent has ended, whose tool server
    would have written the end, and when the run is over (ended).
    """
    total = {"cost_usd": 0.0, "input_tokens": 0, "output_tokens": 0}
    credits, unknown, finished = 0.0, False, set()
    for row in rows:
        if row["kind"] != "session_end":
            continue
        finished.add(row.get("agent_id"))
        usage = row.get("usage") or {}
        for key in total:
            total[key] += usage.get(key) or 0
        if usage.get("credits") is None:
            unknown = True
        else:
            credits += usage["credits"]
    if cost_unit == "credits":
        total["credits"] = credits
        if unknown or any(row["kind"] == "session" and row.get("agent_id") not in finished
                          and (ended or row.get("parent_agent_id") in finished) for row in rows):
            total["credits_incomplete"] = True
    return total


def cost_reason(limits: Limits, total: dict, cost_unit: str) -> str | None:
    """The stop reason the cost limit of this unit gives for a total, or None. A limit that cannot be counted
    would be no limit, so unknown credits count against it; a confirmed excess is named first.
    """
    if cost_unit != "credits":
        if limits.max_cost is not None and total["cost_usd"] >= limits.max_cost:
            return "limit:max_cost"
    elif limits.max_credits is not None:
        if total["credits"] >= limits.max_credits:
            return "limit:max_credits"
        if total.get("credits_incomplete"):
            return "limit:credits_unknown"
    return None


def refuse_other_cost_unit(policy: Policy, cost_unit: str) -> None:
    """A limit in the other unit alone would never be reached: the run is refused instead."""
    mine, other = ("max_credits", "max_cost") if cost_unit == "credits" else ("max_cost", "max_credits")
    if getattr(policy.limits, other) is not None and getattr(policy.limits, mine) is None:
        raise ValueError(f"limits.{other} is in another unit than this runtime reports ({cost_unit}): "
                         f"set limits.{mine} as well")


def remaining_wall_seconds(policy: Policy, records: RecordStore) -> float | None:
    """Seconds left before the wall-clock limit, or None when there is no such limit."""
    limit = policy.limits.max_wall_minutes
    if limit is None:
        return None
    rows = records.read_all()
    if not rows:
        return limit * 60
    started = datetime.fromisoformat(rows[0]["ts"])
    return limit * 60 - (datetime.now(timezone.utc) - started).total_seconds()


def check_limits(policy: Policy, records: RecordStore, new_session_depth: int | None = None,
                 cost_unit: str = "usd") -> str | None:
    """Returns the stop reason of a limit that is reached, or None.

    new_session_depth is given when a new session is about to start at that depth.
    """
    limits = policy.limits
    rows = records.read_all()
    left = remaining_wall_seconds(policy, records) if rows else None
    if left is not None and left <= 0:
        return "limit:max_wall_minutes"
    reason = cost_reason(limits, total_usage(rows, cost_unit), cost_unit)
    if reason:
        return reason
    if new_session_depth is not None:
        sessions = sum(1 for row in rows if row["kind"] == "session")
        if limits.max_sessions is not None and sessions + 1 > limits.max_sessions:
            return "limit:max_sessions"
        if limits.max_delegate_depth is not None and new_session_depth > limits.max_delegate_depth:
            return "limit:max_delegate_depth"
    return None
