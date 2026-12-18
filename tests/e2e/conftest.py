"""pytest setup for the end-to-end tests (tests/e2e).

Layers and how they are switched on:

* harness self-tests and the runner contract fuzz: always run, offline, seconds.
* L0 scripted / L1 replay / L2 chaos scenarios: run once ``agentic_bbtg.pipeline``
  exists (plan task 23); skipped before that with the missing module named.
  Scenarios marked ``docker`` are excluded by the repository's default
  ``-m 'not docker ...'`` filter. They build through the harness's build double
  (harness/entry.py) and need no container runtime unless
  ``AGENTIC_BBTG_E2E_BUILD=real``.
* L3 live: ``-m live`` plus ``AGENTIC_BBTG_E2E_LIVE=1`` and either
  ``LOCAL_LLM_URL`` (local model) or ``kiro`` marker with kiro-cli signed in.
  Live runs cost money or kiro credits, so they never run by default.
* L4 oracle: ``AGENTIC_BBTG_ORACLE`` must point at an answer key outside the repo.

The markers are registered here, not in pyproject.toml, so this directory can be
added without touching the implementation's files. ``live`` and ``oracle`` tests
are also skipped unless asked for, even when ``-m`` selects them by accident.
"""

from __future__ import annotations

import os
import shutil

import pytest

MARKERS = {
    "e2e": "end-to-end test of the agentic-bbtg CLI against a target repository",
    "live": "calls a real model (local LLM or kiro); costs money or credits",
    "oracle": "needs the out-of-repo answer key in AGENTIC_BBTG_ORACLE",
    "network": "clones a public repository",
    "docker": "needs a container runtime",
    "kiro": "needs kiro-cli signed in; spends kiro credits",
}


def pytest_configure(config: pytest.Config) -> None:
    for name, text in MARKERS.items():
        config.addinivalue_line("markers", f"{name}: {text}")


def _live_enabled() -> bool:
    return os.environ.get("AGENTIC_BBTG_E2E_LIVE") == "1"


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    skip_live = pytest.mark.skip(reason="live model runs cost money or credits: set "
                                        "AGENTIC_BBTG_E2E_LIVE=1 after approval")
    skip_oracle = pytest.mark.skip(reason="AGENTIC_BBTG_ORACLE is not set")
    skip_docker = pytest.mark.skip(reason="no docker on this machine")
    for item in items:
        if "live" in item.keywords and not _live_enabled():
            item.add_marker(skip_live)
        if "oracle" in item.keywords and not os.environ.get("AGENTIC_BBTG_ORACLE"):
            item.add_marker(skip_oracle)
        # The default build double (harness/entry.py) needs no container runtime;
        # only AGENTIC_BBTG_E2E_BUILD=real builds in containers.
        if ("docker" in item.keywords and os.environ.get("AGENTIC_BBTG_E2E_BUILD") == "real"
                and shutil.which("docker") is None):
            item.add_marker(skip_docker)


@pytest.fixture(autouse=True)
def _no_real_model_keys(monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> None:
    """Outside the live layer, no test may reach a paid model by accident."""
    if "live" in request.keywords:
        return
    for name in list(os.environ):
        if name.startswith(("KIRO_", "ANTHROPIC_", "OPENAI_", "AWS_")):
            monkeypatch.delenv(name, raising=False)
