"""Facts about where the evaluator runs. Imports nothing from the evaluator."""
from __future__ import annotations

import os
from pathlib import Path

CONTAINER_MARKERS = ("docker", "kubepods")
SANDBOX_VARIABLE = "BBTG_SANDBOX"


def in_container() -> bool:
    if Path("/.dockerenv").exists():
        return True
    try:
        cgroup = Path("/proc/1/cgroup").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    return any(marker in cgroup for marker in CONTAINER_MARKERS)


def in_sandbox() -> bool:
    """True only in the sandbox image, which sets `ENV BBTG_SANDBOX=1` (added by a later task).

    Being in some container is not enough: a CI job grading an agent-written repository is a
    container too, and must not run that repository's git configuration in its own environment.
    """
    return os.environ.get(SANDBOX_VARIABLE) == "1"
