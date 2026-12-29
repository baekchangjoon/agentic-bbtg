"""Tests against real services. Nothing here is collected unless BBTG_LIVE=1: they read from the network and, for
GitHub, spend a share of an hourly limit."""
import os

collect_ignore_glob = [] if os.environ.get("BBTG_LIVE") == "1" else ["test_*.py"]
