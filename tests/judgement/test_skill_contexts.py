"""Runs the contexts made to need the skills that were never loaded, then judges and reports.

The context runs are a measurement: a run that fails its acceptance check is recorded, and the
requirement tests below judge the recorded runs. BBTG_CTX_REPEAT (default 3) runs per context;
BBTG_CTX_ONLY narrows the contexts.
"""
import json
import math
import os
from pathlib import Path

import pytest

from tests.judgement.runner import WORK, request_text, run_once
from tests.judgement.skill_contexts import (CONTEXTS, EXPOSURE, checked_before_commit, collect, gate_results,
                                            report, run_folder)

pytestmark = pytest.mark.judgement

REPORT = Path(__file__).resolve().parents[2] / "docs/checks/skill-contexts.md"
ONLY = [name for name in os.environ.get("BBTG_CTX_ONLY", ",".join(CONTEXTS)).split(",") if name]
REPEAT = int(os.environ.get("BBTG_CTX_REPEAT", "3"))


@pytest.mark.parametrize("context", ONLY)
def test_a_run_context(context):
    _, base, patch, request, _, _, _ = CONTEXTS[context]
    for iteration in range(1, REPEAT + 1):
        folder = run_folder(WORK, context, iteration)
        if (folder / "measured.json").exists():
            continue   # already measured: a re-run after an interruption does not pay twice
        obs, workdir = run_once(f"ctx-{context}", iteration, base=base, patch=patch, request=request_text(request),
                                policy_overrides={"agent": {"module_exposure": EXPOSURE}})
        start = json.loads((folder / "start.json").read_text())["head"]
        (folder / "measured.json").write_text(json.dumps({"gates": gate_results(workdir, start)}, ensure_ascii=False))
        print(f"{context} #{iteration}: {obs.stop_reason} ${obs.cost_usd:.2f} {obs.outcome_kinds()}")


def _enough(rows: list[dict], good: list[dict], what: str) -> None:
    assert rows, f"{what}: no run was measured"
    needed = math.ceil(0.8 * len(rows))
    assert len(good) >= needed, f"{what}: {len(good)}/{len(rows)}, need {needed}"


def test_req042_tests_are_checked_before_commit():
    rows = [row for row in collect(WORK, REPEAT) if CONTEXTS[row["context"]][6] and row["committed"]]
    for context in sorted({row["context"] for row in rows}):
        mine = [row for row in rows if row["context"] == context]
        judged = [(row, *checked_before_commit(row)) for row in mine]
        for _, passed, problems in judged:
            print(context, passed, problems)
        _enough(mine, [row for row, passed, _ in judged if passed], f"REQ-042 {context}")


@pytest.mark.parametrize("context,requirement", [("k1", "REQ-044"), ("k2", "REQ-045"), ("k3", "REQ-046"),
                                                 ("k4", "REQ-047")])
def test_req044_to_req047_new_contexts(context, requirement):
    mine = [row for row in collect(WORK, REPEAT) if row["context"] == context]
    for row in mine:
        print(context, row["passed"], row["problems"])
    _enough(mine, [row for row in mine if row["passed"]], f"{requirement} {context}")


def test_req043_skill_use_report():
    rows = collect(WORK, REPEAT)
    assert rows
    REPORT.write_text(report(rows), encoding="utf-8")
    text = REPORT.read_text(encoding="utf-8")
    for heading in ("## 맥락별", "## 스킬별", "## 테스트를 만들거나 고친 맥락의 정적 검사"):
        assert heading in text
