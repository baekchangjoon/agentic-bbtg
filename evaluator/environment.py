"""Facts about where the evaluator runs. Imports nothing from the evaluator."""
from __future__ import annotations

from pathlib import Path

CONTAINER_MARKERS = ("docker", "kubepods")


def in_container() -> bool:
    if Path("/.dockerenv").exists():
        return True
    try:
        cgroup = Path("/proc/1/cgroup").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    return any(marker in cgroup for marker in CONTAINER_MARKERS)
