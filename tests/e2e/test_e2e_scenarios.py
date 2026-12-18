"""L0: every catalog scenario end to end with a scripted model.

The model is a fake OpenAI-compatible server that answers each question from the
scenario's strategy (take every allowed action, overreach, inject strings ...) and
fills every other schema with a minimal valid value. Nothing is random, so the
scenario's ``expect`` block and every invariant must hold on every run: one
failure is a bug in the pipeline (or in the scenario), never "flakiness".
"""

from __future__ import annotations

import pytest

from .harness.scenario import build_brain, pytest_params, run_scenario

pytestmark = pytest.mark.e2e


@pytest.mark.parametrize("sc", pytest_params("L0"))
def test_scenario_scripted(sc, tmp_path):
    run = run_scenario(sc, tmp_path, brain=build_brain(sc.model))
    problems = run.failures()
    assert not problems, run.report() + "\n" + "\n".join(problems)
