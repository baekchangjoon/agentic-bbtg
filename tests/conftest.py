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
