"""Tests against real services. Nothing here is collected unless BBTG_LIVE=1: they read from the network and, for
GitHub, spend a share of an hourly limit. Also the second barrier against a printed token."""
import base64
import os
import re
from pathlib import Path

import pytest

HERE = Path(__file__).parent
LIVE = os.environ.get("BBTG_LIVE") == "1"
collect_ignore_glob = [] if LIVE else ["test_*.py"]   # a file named on the command line is not ignored by this


def pytest_collection_modifyitems(config, items):
    """A test file named on the command line is collected all the same: with no BBTG_LIVE=1 nothing of this folder
    is left."""
    if LIVE:
        return
    left = [item for item in items if HERE not in Path(str(item.path)).parents]
    if len(left) < len(items):
        config.hook.pytest_deselected(items=[item for item in items if item not in left])
        items[:] = left


def _secrets() -> list[str]:
    values = [value for name, value in os.environ.items() if re.fullmatch(r"BBTG_.*TOKEN.*", name) and value]
    hidden = values + [base64.b64encode(value.encode()).decode() for value in values]
    user, token = os.environ.get("BBTG_JIRA_USER", ""), os.environ.get("BBTG_JIRA_TOKEN", "")
    if user:   # the account of Jira is no token, and with the token it makes the Basic header
        hidden.append(user)
        if token:
            hidden.append(base64.b64encode(f"{user}:{token}".encode()).decode())
    return hidden


def _hidden(text: str, secrets: list[str]) -> str:
    for secret in secrets:
        text = text.replace(secret, "<secret>")
    return text


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    """Whatever got into a report: the values of the BBTG_*TOKEN* variables and the Jira account are replaced in the failure text and in the
    captured output."""
    outcome = yield
    report = outcome.get_result()
    secrets = _secrets()
    if not secrets:
        return
    if report.longrepr is not None and not isinstance(report.longrepr, tuple):
        shown = str(report.longrepr)
        if _hidden(shown, secrets) != shown:
            report.longrepr = _hidden(shown, secrets)
    report.sections = [(name, _hidden(text, secrets)) for name, text in report.sections]
