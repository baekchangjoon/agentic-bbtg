"""Runs the exposure variants over the contexts where lower actions are needed, then writes the comparison.

A measurement, not a gate: a run that fails its acceptance check is recorded, not asserted on.
BBTG_EXP_REPEAT (default 3) runs per variant and context; BBTG_EXP_VARIANTS narrows the variants.
"""
import os
from pathlib import Path

import pytest

from tests.judgement.experiment import CONTEXTS, collect, report, run_folder
from tests.judgement.runner import WORK, request_text, run_once

pytestmark = pytest.mark.judgement

REPORT = Path(__file__).resolve().parents[2] / "docs/checks/skills-experiment.md"
VARIANTS = [name for name in os.environ.get("BBTG_EXP_VARIANTS", "native_skill,skill_tool,preload").split(",") if name]
REPEAT = int(os.environ.get("BBTG_EXP_REPEAT", "3"))


@pytest.mark.parametrize("variant", VARIANTS)
@pytest.mark.parametrize("context", list(CONTEXTS))
def test_exposure_variant(variant, context):
    _, _, base, patch, request, _ = CONTEXTS[context]
    for iteration in range(1, REPEAT + 1):
        if (run_folder(WORK, variant, context, iteration) / "observation.json").exists():
            continue   # already measured: a re-run after an interruption does not pay twice
        obs, _ = run_once(f"exp-{variant}-{context}", iteration, base=base, patch=patch,
                          request=request_text(request),
                          policy_overrides={"agent": {"skill_exposure": variant, "main_role": "judge_and_work"}})
        print(f"{variant} {context} #{iteration}: {obs.stop_reason} ${obs.cost_usd:.2f} {obs.outcome_kinds()}")


def test_zz_write_comparison():
    rows = collect(WORK, REPEAT)
    assert rows
    REPORT.parent.mkdir(parents=True, exist_ok=True)   # docs/ is not in the repository
    REPORT.write_text(report(rows), encoding="utf-8")
