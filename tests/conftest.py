"""Shared fixtures. Everything runs offline: remotes are local bare repos."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest


@pytest.fixture
def bare_remote(tmp_path: Path) -> str:
    """An empty local bare git repository to use as the remote."""
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
    return str(remote)


def pytest_terminal_summary(terminalreporter):
    """Print the acceptance tables (tests/test_acceptance.py) when that file ran."""
    import sys

    module = sys.modules.get("test_acceptance")
    report = getattr(module, "REPORT", None)
    if not report:
        return
    terminalreporter.section("1단계 합격 기준 (tests/test_acceptance.py)")
    for title, lines in report.items():
        terminalreporter.write_line(f"{title}: {lines[0]}")
        for line in lines[1:]:
            terminalreporter.write_line(line)
