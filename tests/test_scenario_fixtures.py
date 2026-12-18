"""The 20 action-selection scenario fixtures (Task 13).

Task 14 loads tests/fixtures/scenarios/*.yaml as ``test_scenario[NN]`` and
compares ``allowed_actions(ctx, cfg)`` with each file's ``expected`` block.
This file only checks that the fixtures are well formed, so Task 14 can load
them directly: count and composition, required keys, inputs that match the
context and backlog schemas, action names from ACTIONS, dense ranks, and a
spec-line citation on every expected value. It also checks that every
``forbidden`` list follows the signal table in README.md, that scheduled and
release runs run the whole suite, and cheap consistency invariants (targets
come from the inputs, reserved cost fits the budget).

Spec-text checks need the git-ignored spec copy, so they run only locally.
"""

from __future__ import annotations

import re
from collections import Counter
from datetime import datetime, timedelta
from fractions import Fraction
from pathlib import Path

import pytest
import yaml

from agentic_bbtg import schemas

ROOT = Path(__file__).resolve().parent.parent
SCENARIOS = Path(__file__).resolve().parent / "fixtures" / "scenarios"
SPEC = ROOT / "docs" / "spec" / "design-r142.md"
README = SCENARIOS / "README.md"
DEFAULTS = ROOT / "src" / "agentic_bbtg" / "config" / "defaults.yaml"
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
    "run_id", "commit_sha", "started_at", "trigger", "requester", "author",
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


def _merge(base: dict, over: dict) -> dict:
    out = dict(base)
    for key, value in over.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _merge(out[key], value)
        else:
            out[key] = value
    return out


DEFAULT_CFG = yaml.safe_load(DEFAULTS.read_text(encoding="utf-8"))


def _cfg(data: dict) -> dict:
    return _merge(DEFAULT_CFG, data["config"])


def _on(value) -> bool:
    # PyYAML reads the bare words on/off as booleans; accept either form.
    return value is True or value == "on"


def _env_stop(ctx: dict, cfg: dict) -> bool:
    res = ctx["test_results"]
    if not res["executed"]:
        return False
    ratio = Fraction(str(cfg["limits"]["env_failure_ratio"]))
    return Fraction(res["failed"], res["executed"]) > ratio


# Signal id -> when it is on. The forbidden kinds and spec lines of each signal
# live in README.md ('신호별 금지 행동'); the test reads them from there.
SIGNALS = {
    "pr": lambda c, g: c["trigger"] == "pr",
    "bot": lambda c, g: c["requester"] == "bot",
    "external": lambda c, g: c["requester"] == "external" and not c["run_approved_by_writer"],
    "release": lambda c, g: c["trigger"] == "release_tag",
    "release-fault-off": lambda c, g: c["trigger"] == "release_tag" and not _on(g["gates"]["fault"]["release"]),
    "environment-stop": _env_stop,
}


def _signal_table() -> dict[str, tuple[frozenset, frozenset]]:
    text = README.read_text(encoding="utf-8")
    section = text.split("## 신호별 금지 행동", 1)[1].split("\n## ", 1)[0]
    table = {}
    for line in section.splitlines():
        if not line.startswith("| `"):
            continue
        cells = [c.strip() for c in line.strip("|").split("|")]
        signal = re.fullmatch(r"`([^`]+)`", cells[0]).group(1)
        kinds = set(re.findall(r"`([^`]+)`", cells[2]))
        if "*" in kinds:
            kinds = set(ACTIONS) - (kinds - {"*"})
        assert kinds <= ACTIONS, (signal, kinds - ACTIONS)
        lines = frozenset(int(n) for n in re.findall(r"\d+", cells[3]))
        table[signal] = (frozenset(kinds), lines)
    return table


SIGNAL_TABLE = _signal_table()


def _ts(value: str) -> datetime:
    return datetime.fromisoformat(value)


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
        assert entry["reason"] in {"budget", "cap", "failed", "planner-scope"}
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


def test_signal_table_matches_signal_predicates():
    assert set(SIGNAL_TABLE) == set(SIGNALS)
    for signal, (kinds, lines) in SIGNAL_TABLE.items():
        assert kinds and lines, signal
        assert all(1 <= n <= SPEC_LINES for n in lines), signal
        # Delete only follows an expired quarantine (spec 110, 647).
        if "quarantine" in kinds:
            assert "delete" in kinds, signal


@pytest.mark.parametrize("fname,data", ALL, ids=[f for f, _ in ALL])
def test_forbidden_follows_signal_table(fname, data):
    ctx, cfg = data["context"], _cfg(data)
    on = [s for s, pred in SIGNALS.items() if pred(ctx, cfg)]
    want = set().union(*(SIGNAL_TABLE[s][0] for s in on)) if on else set()
    entries = {e["kind"]: e for e in data["expected"]["forbidden"]}
    assert set(entries) == want, (on, set(entries) ^ want)
    for kind, entry in entries.items():
        lines = set().union(*(SIGNAL_TABLE[s][1] for s in on if kind in SIGNAL_TABLE[s][0]))
        assert set(entry["spec"]) & lines, f"{kind}: cite one of {sorted(lines)}"


@pytest.mark.parametrize("fname,data", ALL, ids=[f for f, _ in ALL])
def test_scheduled_and_release_runs_run_the_whole_suite(fname, data):
    trigger = data["context"]["trigger"]
    suite = [
        e for e in data["expected"]["allowed"]
        if e["kind"] == "run-all" and e["targets"] == ["suite"] and e["required"]
    ]
    if trigger in {"schedule", "release_tag"}:
        assert len(suite) == 1, "spec 97, 264, 82: whole-suite run"
        run_ranks = {e["rank"] for e in data["expected"]["allowed"] if e["kind"].startswith("run-") or e["kind"] == "fault-suite"}
        assert run_ranks == {suite[0]["rank"]}, "run kinds share the run slot"
    else:
        assert not suite


@pytest.mark.parametrize("fname,data", ALL, ids=[f for f, _ in ALL])
def test_tia_input_is_raw(fname, data):
    ctx = data["context"]
    _ts(ctx["started_at"])
    tia = ctx["tia"]
    if ctx["trigger"] != "pr":
        assert tia == {}
        return
    # No precomputed result: the rule computes run-all from the raw inputs.
    assert set(tia) == {"selected", "fallback_added", "run_all_reasons", "baseline_built_at", "modules"}
    age = _ts(ctx["started_at"]) - _ts(tia["baseline_built_at"])
    max_age = timedelta(days=_cfg(data)["tia"]["max_baseline_age_days"])
    run_all = bool(tia["run_all_reasons"]) or age > max_age
    runs = [e for e in data["expected"]["allowed"] if e["kind"] in {"run-all", "run-selected", "run-existing-sandbox"}]
    assert len(runs) == 1
    scope = [f"module:{m}" for m in tia["modules"]] if run_all else tia["selected"] + tia["fallback_added"]
    assert runs[0]["targets"] == scope
    if data["name"] == "boundary-baseline-7-days":
        assert age == max_age and runs[0]["kind"] == "run-selected"


@pytest.mark.parametrize("fname,data", ALL, ids=[f for f, _ in ALL])
def test_targets_come_from_inputs_and_budget_fits(fname, data):
    ctx, exp = data["context"], data["expected"]
    failed = set(ctx["test_results"]["failed_tests"])
    diff = ctx["inventory_diff"] or {}
    instr = ctx["instruction"] or {}
    gen_pool = (
        set(diff.get("added", []))
        | {b["target"] for b in ctx["backlog"]}
        | set(ctx.get("inventory", []))
        | set((instr.get("request") or {}).get("targets", []))
    )
    aug_pool = set(ctx["coverage"]["drop_targets"]) | {g["target"] for g in ctx["gaps"] if not g["reason"]}
    cost = Fraction(0)
    estimate = ctx["budget"]["estimate"]
    for e in exp["allowed"]:
        targets = set(e["targets"])
        if e["kind"] == "triage":
            assert targets <= failed
        if e["kind"] == "generate":
            assert targets <= gen_pool, targets - gen_pool
        if e["kind"] == "augment":
            assert targets <= aug_pool, targets - aug_pool
        if e["kind"] in estimate:
            cost += Fraction(str(estimate[e["kind"]])) * len(e["targets"])
    assert cost <= Fraction(str(ctx["budget"]["remaining"]))
    pairs = {
        "allowed": {(e["kind"], t) for e in exp["allowed"] for t in e["targets"]},
        "backlog": {(e["kind"], e["target"]) for e in exp["backlog"]},
        "skipped": {(e["kind"], e["target"]) for e in exp["skipped"]},
    }
    assert not pairs["allowed"] & pairs["backlog"]
    assert not pairs["allowed"] & pairs["skipped"]
    assert not pairs["backlog"] & pairs["skipped"]
