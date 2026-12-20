"""Judgement-layer tests run a real agent runtime and cost money.

They are skipped unless BBTG_JUDGEMENT=1 is set, and they run one at a time.
"""
import os

import pytest


def pytest_collection_modifyitems(config, items):
    if os.environ.get("BBTG_JUDGEMENT") == "1":
        return
    skip = pytest.mark.skip(reason="costs money; set BBTG_JUDGEMENT=1 after approval")
    for item in items:
        if "judgement" in item.keywords:
            item.add_marker(skip)
