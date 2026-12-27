"""Runs the contexts made to need the skills that were never loaded, then judges and reports.

The context runs are a measurement: a run that fails its acceptance check is recorded and reported.
Only the static check (REQ-042) and the report itself (REQ-043) are judged as requirements. BBTG_CTX_REPEAT (default 3) runs per context;
BBTG_CTX_ONLY narrows the contexts.
"""
import json
import math
import os
from pathlib import Path

import pytest

from tests.judgement.runner import REPO_ROOT, WORK, request_text, run_once
from tests.judgement.skill_contexts import (CONTEXTS, EXPOSURE, checked_before_commit, collect, declarations_digest,
                                            gate_results, in_check_scope, report, run_folder)

pytestmark = pytest.mark.judgement

REPORT = Path(__file__).resolve().parents[2] / "docs/checks/skill-contexts.md"
ONLY = [name for name in os.environ.get("BBTG_CTX_ONLY", ",".join(CONTEXTS)).split(",") if name]
REPEAT = int(os.environ.get("BBTG_CTX_REPEAT", "3"))


@pytest.mark.parametrize("context", ONLY)
def test_a_run_context(context):
    _, base, patch, request, _, _, _ = CONTEXTS[context]
    told = declarations_digest(REPO_ROOT)
    for iteration in range(1, REPEAT + 1):
        folder = run_folder(WORK, context, iteration)
        measured = folder / "measured.json"
        if measured.exists() and json.loads(measured.read_text()).get("declarations") == told:
            continue   # measured with these declarations: a re-run after an interruption does not pay twice
        obs, workdir = run_once(f"ctx-{context}", iteration, base=base, patch=patch, request=request_text(request),
                                policy_overrides={"agent": {"skill_exposure": EXPOSURE, "main_role": "judge_and_work"}})
        start = json.loads((folder / "start.json").read_text())["head"]
        measured.write_text(json.dumps({"declarations": told, "gates": gate_results(workdir, start)},
                                       ensure_ascii=False))
        print(f"{context} #{iteration}: {obs.stop_reason} ${obs.cost_usd:.2f} {obs.outcome_kinds()}")


def _measured() -> list[dict]:
    """Every context must have its full count of runs, all measured with the declarations as they are now."""
    assert REPEAT >= 3, "the requirement is judged on at least 3 runs per context"
    told = declarations_digest(REPO_ROOT)
    for context in CONTEXTS:
        for iteration in range(1, REPEAT + 1):
            measured = run_folder(WORK, context, iteration) / "measured.json"
            assert measured.exists(), f"{context} #{iteration} was not measured"
            assert json.loads(measured.read_text()).get("declarations") == told, \
                f"{context} #{iteration} was measured with other declarations"
    rows = collect(WORK, REPEAT)
    assert len(rows) == REPEAT * len(CONTEXTS), f"{len(rows)} runs could be read, need {REPEAT * len(CONTEXTS)}"
    return rows


def test_req042_tests_are_checked_before_commit():
    rows = _measured()
    for context, spec in CONTEXTS.items():
        mine = [row for row in rows if row["context"] == context]
        scope = [row for row in mine if in_check_scope(row)]
        if spec[6]:   # this context is only done when test code is committed, so every run counts
            assert len(scope) == len(mine), f"REQ-042 {context}: {len(mine) - len(scope)} run(s) committed no test code"
        judged = [(row, *checked_before_commit(row)) for row in scope]
        for _, passed, problems in judged:
            print(context, passed, problems)
        good = [row for row, passed, _ in judged if passed]
        needed = math.ceil(0.8 * len(scope))
        assert len(good) >= needed, f"REQ-042 {context}: {len(good)}/{len(scope)}, need {needed}"


def test_req043_skill_use_report():
    rows = _measured()
    REPORT.parent.mkdir(parents=True, exist_ok=True)   # docs/ is not in the repository
    REPORT.write_text(report(rows), encoding="utf-8")
    text = REPORT.read_text(encoding="utf-8")
    for heading in ("## 맥락별", "## 스킬별", "## 테스트 코드를 바꿔 커밋한 실행의 정적 검사"):
        assert heading in text
