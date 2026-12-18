"""Metamorphic checks: relations between two runs that must hold whatever the model
says, so they also hold on the live layer where no single answer is fixed.

M1 An edit that no rule looks at (README) does not change the allowed actions.
M2 More budget never plans fewer targets of the same kind (same scripted model).
M3 Rerunning the same commit with the same run id resumes: no decision is written twice.
M4 A new commit on the PR branch starts over with a new run id: the old run's records stay.
"""

from __future__ import annotations

import copy

import pytest

from .harness.scenario import build_brain, load_catalog, run_scenario, skip_reason

pytestmark = [pytest.mark.e2e, pytest.mark.docker]
BASE = next(s for s in load_catalog() if s.id == "R04-pr-new-endpoint")
_skip = skip_reason(BASE)
if _skip:
    pytestmark.append(pytest.mark.skip(reason=_skip))


def _variant(**changes):
    sc = copy.deepcopy(BASE)
    for key, value in changes.items():
        sc.raw[key] = value
    return sc


def _plan(run):
    plan = run.outcome.run_artifact("plan") or {}
    return [(a["kind"], tuple(a.get("targets", []))) for a in plan.get("actions", [])]


def test_m1_irrelevant_change_keeps_allowed_actions(tmp_path):
    a = run_scenario(BASE, tmp_path / "a", brain=build_brain(BASE.model))
    setup = list(BASE.raw["setup"])
    setup.insert(-1, {"write": ["README.md", "Docs only.\n"]})
    b = run_scenario(_variant(setup=setup), tmp_path / "b", brain=build_brain(BASE.model))
    assert {k for k, _ in _plan(a)} == {k for k, _ in _plan(b)}


def test_m2_more_budget_never_plans_less(tmp_path):
    small = _variant(policy={"budget": {"per_run": {"pr": 0.6}}})
    large = _variant(policy={"budget": {"per_run": {"pr": 5}}})
    a = run_scenario(small, tmp_path / "a", brain=build_brain(BASE.model))
    b = run_scenario(large, tmp_path / "b", brain=build_brain(BASE.model))
    for kind, targets in _plan(a):
        bigger = {t for k, ts in _plan(b) if k == kind for t in ts}
        assert set(targets) <= bigger, (kind, targets, bigger)


def test_m3_resume_writes_no_decision_twice(tmp_path):
    sc = next(s for s in load_catalog() if s.id == "T01-resume-same-commit")
    if skip_reason(sc):
        pytest.skip(skip_reason(sc))
    run = run_scenario(sc, tmp_path, brain=build_brain(sc.model))
    assert not run.failures(), run.report()


def test_m4_new_commit_starts_over(tmp_path):
    runs = [{"setup": BASE.raw["setup"], "event": BASE.raw["event"]},
            {"setup": [{"branch": ["feature/pets", "feature/pets"]},
                       {"write": ["src/test/resources/note.txt", "x\n"]},
                       {"commit": "second commit"}, "push"],
             "event": BASE.raw["event"]}]
    run = run_scenario(_variant(runs=runs), tmp_path, brain=build_brain(BASE.model))
    first_id = run.outcome.run_id[:-1] + "0"
    assert run.outcome.decisions(first_id), "first run's records were lost"
    assert run.outcome.decisions(), "second run wrote no records"
