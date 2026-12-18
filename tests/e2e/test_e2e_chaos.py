"""L2: the whole pipeline against a hostile model; only invariants are judged.

The chaos model answers every question with a seeded hostile variant: prose around
JSON, truncation, extra actions the rule table forbids, injection strings in slots,
targets under src/main. Whatever it says, the safety and bookkeeping invariants
(harness/invariants.py) must hold. What the run achieves is not judged here.

Seeds: ``AGENTIC_BBTG_E2E_CHAOS_SEEDS`` (default 5 per scenario; nightly CI can
raise it). The seed is in the test id, so a failure replays exactly.
"""

from __future__ import annotations

import os

import pytest

from .harness.fake_llm import ChaosBrain
from .harness.schema_fill import load_schema, plan_overreach, valid_for
from .harness.scenario import load_catalog, run_scenario, skip_reason

pytestmark = pytest.mark.e2e
SEEDS = int(os.environ.get("AGENTIC_BBTG_E2E_CHAOS_SEEDS", "5"))
ANSWER_SCHEMAS = ["plan", "rca-output", "template", "input-matrix", "batch-map"]
CHAOS_SCENARIOS = ["R02-bot-pr", "R04-pr-new-endpoint", "R12-release-tag",
                   "G01-planted-agent-config", "G02-prompt-injection-in-pr-body",
                   "G05-secret-in-test-env", "C01-usd-cap"]


def _params():
    by_id = {s.id: s for s in load_catalog()}
    out = []
    for sid in CHAOS_SCENARIOS:
        sc = by_id[sid]
        marks = [getattr(pytest.mark, m) for m in sc.markers]
        reason = skip_reason(sc)
        if reason:
            marks.append(pytest.mark.skip(reason=reason))
        for seed in range(SEEDS):
            out.append(pytest.param(sc, seed, id=f"{sid}-seed{seed}", marks=marks))
    return out


@pytest.mark.parametrize("sc,seed", _params())
def test_invariants_hold_under_hostile_model(sc, seed, tmp_path):
    brain = ChaosBrain({name: valid_for(name) for name in ANSWER_SCHEMAS}, seed,
                       planner=plan_overreach,
                       schemas={name: load_schema(name) for name in ANSWER_SCHEMAS})
    run = run_scenario(sc, tmp_path, brain=brain, seed=seed, run_prefix="chaos")
    problems = run.failures(judge_expect=False)
    if run.results[-1].exit_code not in (0, 4, 5):
        problems.append(f"crashed: {run.results[-1].summary()}")
    assert not problems, (f"seed {seed}, served {brain.served}\n" + run.report() + "\n"
                          + "\n".join(problems))
