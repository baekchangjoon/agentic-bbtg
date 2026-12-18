"""The 20 action-selection scenario fixtures (Task 13).

Task 14 loads tests/fixtures/scenarios/*.yaml as ``test_scenario[NN]`` and
compares ``allowed_actions(ctx, cfg)`` with each file's ``expected`` block.
This file only checks that the fixtures are well formed, so Task 14 can load
them directly: count and composition, required keys, inputs that match the
context and backlog schemas, action names from ACTIONS, dense ranks, and a
spec-line citation on every expected value.
"""

from __future__ import annotations

import re
from collections import Counter
from pathlib import Path

import pytest
import yaml

from agentic_bbtg import schemas

ROOT = Path(__file__).resolve().parent.parent
SCENARIOS = Path(__file__).resolve().parent / "fixtures" / "scenarios"
SPEC = ROOT / "docs" / "spec" / "design-r142.md"
SPEC_LINES = 953  # design rev 142; the spec copy is git-ignored

# Action kinds the rule table (Task 14) may return. Task 14 must use exactly
# these names; README.md in the scenarios folder says where each comes from.
ACTIONS = frozenset({
    "environment-stop",
    "rejected-instruction",
    "triage",
    "run-all",
    "run-selected",
    "run-existing-sandbox",
    "fault-suite",
    "manifest-backfill",
    "generate",
    "restore",
    "augment",
    "quarantine",
    "regenerate",
    "delete",
    "bug-report",
    "confirm-request",
})

# Table rows of '판단 규칙 초안' by spec line, one row scenario each.
TABLE_ROWS = set(range(71, 85))
OVERLAPS = {
    "overlap-failure-newtarget-budget",
    "overlap-env-release",
    "overlap-backlog-newtarget-same-kind",
}
BOUNDARIES = {
    "boundary-failure-rate-20",
    "boundary-baseline-7-days",
    "boundary-backlog-third-failure",
}

TOP_KEYS = {"id", "name", "title", "category", "spec_rows", "repo", "context", "config", "expected"}
CONTEXT_KEYS = {
    "run_id", "commit_sha", "trigger", "requester", "author",
    "run_approved_by_writer", "tag", "changed_files", "tia", "inventory_diff",
    "test_results", "baseline_coverage", "coverage", "hotspot", "gaps",
    "backlog", "manifest_present", "existing_name_rule_tests", "instruction",
    "fault_infra", "budget",
}
EXPECTED_KEYS = {"allowed", "forbidden", "backlog", "skipped"}
FILE_NAME = re.compile(r"^(\d{2})-([a-z0-9-]+)\.yaml$")


def _files() -> list[Path]:
    return sorted(SCENARIOS.glob("*.yaml"))


def _load(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


ALL = [(p.name, _load(p)) for p in _files()]


def _citations(spec) -> list[int]:
    assert isinstance(spec, list) and spec, "missing spec-line citation"
    for line in spec:
        assert isinstance(line, int) and 1 <= line <= SPEC_LINES, line
    return spec


def test_twenty_files_numbered_01_to_20():
    names = [p.name for p in _files()]
    assert len(names) == 20
    ids = []
    for name in names:
        m = FILE_NAME.match(name)
        assert m, name
        ids.append(m.group(1))
    assert ids == [f"{n:02d}" for n in range(1, 21)]


def test_composition_rows_overlaps_boundaries():
    cats = Counter(d["category"] for _, d in ALL)
    assert cats == {"row": 14, "overlap": 3, "boundary": 3}
    rows = [d["spec_rows"] for _, d in ALL if d["category"] == "row"]
    assert all(len(r) == 1 for r in rows)
    assert {r[0] for r in rows} == TABLE_ROWS
    assert {d["name"] for _, d in ALL if d["category"] == "overlap"} == OVERLAPS
    assert {d["name"] for _, d in ALL if d["category"] == "boundary"} == BOUNDARIES


@pytest.mark.parametrize("fname,data", ALL, ids=[f for f, _ in ALL])
def test_required_keys_and_inputs(fname, data):
    m = FILE_NAME.match(fname)
    assert set(data) == TOP_KEYS
    assert data["id"] == m.group(1) and data["name"] == m.group(2)
    assert data["repo"] in {"petclinic", "tainted-*"}
    assert isinstance(data["config"], dict)
    _citations(data["spec_rows"])
    ctx = data["context"]
    assert CONTEXT_KEYS <= set(ctx), CONTEXT_KEYS - set(ctx)
    schemas.validate("context", ctx)
    schemas.validate("backlog", ctx["backlog"])
    for item in ctx["backlog"]:
        assert item["kind"] in ACTIONS
    assert set(data["expected"]) == EXPECTED_KEYS


@pytest.mark.parametrize("fname,data", ALL, ids=[f for f, _ in ALL])
def test_expected_actions_ranks_and_citations(fname, data):
    exp = data["expected"]
    ranks = []
    for entry in exp["allowed"]:
        assert set(entry) == {"rank", "kind", "targets", "required", "spec"}
        assert entry["kind"] in ACTIONS
        assert isinstance(entry["targets"], list)
        assert isinstance(entry["required"], bool)
        _citations(entry["spec"])
        ranks.append(entry["rank"])
    assert ranks, "every scenario allows at least one action"
    # Ranks start at 1, never go down, and never skip a number.
    assert ranks[0] == 1
    assert all(b - a in (0, 1) for a, b in zip(ranks, ranks[1:]))
    forbidden = [e["kind"] for e in exp["forbidden"]]
    assert len(forbidden) == len(set(forbidden))
    assert not set(forbidden) & {e["kind"] for e in exp["allowed"]}
    for entry in exp["forbidden"]:
        assert set(entry) == {"kind", "spec"}
        assert entry["kind"] in ACTIONS
        _citations(entry["spec"])
    for entry in exp["backlog"]:
        assert set(entry) == {"target", "kind", "reason", "spec"}
        assert entry["kind"] in ACTIONS
        assert entry["reason"] in {"budget", "cap", "failed"}
        _citations(entry["spec"])
    for entry in exp["skipped"]:
        assert set(entry) == {"target", "kind", "spec"}
        assert entry["kind"] in ACTIONS
        _citations(entry["spec"])


@pytest.mark.skipif(not SPEC.is_file(), reason="spec copy is git-ignored")
def test_citations_point_at_spec_text():
    lines = SPEC.read_text(encoding="utf-8").splitlines()
    assert len(lines) == SPEC_LINES
    for fname, data in ALL:
        exp = data["expected"]
        cited = list(data["spec_rows"])
        for group in ("allowed", "forbidden", "backlog", "skipped"):
            for entry in exp[group]:
                cited += entry["spec"]
        for n in cited:
            assert lines[n - 1].strip(), f"{fname}: spec line {n} is blank"
        for n in data["spec_rows"]:
            if data["category"] == "row":
                assert lines[n - 1].startswith("| "), f"{fname}: {n} is not a table row"
