"""Per-run limits from the policy. Reaching one stops the run; it chooses nothing else.

Counts come from the run's record file, which every session of the run appends to, so
separate processes of the same run agree without any shared state of their own.
"""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from harness.policy import Policy
from harness.records import RecordStore


def stop_path(state_dir: Path) -> Path:
    return Path(state_dir) / "stop"


def read_stop(state_dir: Path) -> str | None:
    path = stop_path(state_dir)
    return path.read_text(encoding="utf-8").strip() if path.exists() else None


def write_stop(state_dir: Path, reason: str) -> None:
    path = stop_path(state_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():  # the first limit reached is the reason for the stop
        path.write_text(reason, encoding="utf-8")


def total_usage(rows: list[dict]) -> dict:
    total = {"cost_usd": 0.0, "input_tokens": 0, "output_tokens": 0}
    for row in rows:
        if row["kind"] == "session_end" and row.get("usage"):
            for key in total:
                total[key] += row["usage"].get(key) or 0
    return total


def check_limits(policy: Policy, records: RecordStore, new_session_depth: int | None = None) -> str | None:
    """Returns the stop reason of a limit that is reached, or None.

    new_session_depth is given when a new session is about to start at that depth.
    """
    limits = policy.limits
    rows = records.read_all()
    if limits.max_wall_minutes is not None and rows:
        started = datetime.fromisoformat(rows[0]["ts"])
        elapsed_minutes = (datetime.now(timezone.utc) - started).total_seconds() / 60
        if elapsed_minutes >= limits.max_wall_minutes:
            return "limit:max_wall_minutes"
    if limits.max_cost is not None and total_usage(rows)["cost_usd"] >= limits.max_cost:
        return "limit:max_cost"
    if new_session_depth is not None:
        sessions = sum(1 for row in rows if row["kind"] == "session")
        if limits.max_sessions is not None and sessions + 1 > limits.max_sessions:
            return "limit:max_sessions"
        if limits.max_delegate_depth is not None and new_session_depth > limits.max_delegate_depth:
            return "limit:max_delegate_depth"
    return None
