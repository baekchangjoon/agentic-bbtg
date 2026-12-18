"""Answer keys for the oracle layer (L4), kept outside this public repository.

The fault-injected targets come with an answer key: which failures are real product
bugs, which are wrong tests, and what the expected value should be. Publishing it
would let anyone (and any model trained on this repo) pass the phase 2 checks
without doing the work, so the tests read it from the path in
``AGENTIC_BBTG_ORACLE`` and refuse a path inside this repository.

Format (YAML or JSON)::

    target: <name of the fault-injected repo, as the scenario calls it>
    commit: <commit the key was written for>
    faults:
      - id: F01
        enable: <how the fault is switched on, e.g. an env var value>
        verdict: product-bug | test-wrong | flaky | environment
        test: <test id that should fail>
        expected: {assertion: <path>, value: <value>}   # only for test-wrong
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
ENV = "AGENTIC_BBTG_ORACLE"
VERDICTS = {"product-bug", "test-wrong", "flaky", "environment"}


class OracleError(RuntimeError):
    pass


@dataclass(frozen=True)
class Fault:
    id: str
    enable: str
    verdict: str
    test: str
    expected: dict[str, Any] | None = None


@dataclass
class AnswerKey:
    target: str
    commit: str
    faults: list[Fault] = field(default_factory=list)

    def by_id(self) -> dict[str, Fault]:
        return {f.id: f for f in self.faults}


def oracle_path() -> Path | None:
    raw = os.environ.get(ENV, "").strip()
    return Path(raw).expanduser().resolve() if raw else None


def load(path: Path | None = None) -> AnswerKey:
    path = path or oracle_path()
    if path is None:
        raise OracleError(f"{ENV} is not set")
    path = path.resolve()
    if path == REPO_ROOT or REPO_ROOT in path.parents:
        raise OracleError("the answer key must live outside this repository")
    text = path.read_text("utf-8")
    data = json.loads(text) if path.suffix == ".json" else yaml.safe_load(text)
    faults = []
    for item in data.get("faults", []):
        if item.get("verdict") not in VERDICTS:
            raise OracleError(f"fault {item.get('id')}: unknown verdict {item.get('verdict')!r}")
        faults.append(Fault(str(item["id"]), str(item.get("enable", "")), item["verdict"],
                            str(item.get("test", "")), item.get("expected")))
    if not faults:
        raise OracleError("answer key has no faults")
    return AnswerKey(str(data.get("target", "")), str(data.get("commit", "")), faults)
