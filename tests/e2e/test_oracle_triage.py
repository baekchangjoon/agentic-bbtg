"""L4 (phase 2): failure triage judged against an answer key kept outside the repo.

A fault-injected target has known faults (F01..F09 style): for each, the key says
whether the failure is a product bug, a wrong test, flakiness or the environment,
and for a wrong test the value the assertion should have expected. Each fault is
switched on by its own branch in the target (``enable`` in the key), opened as a
member PR, and the pipeline's failure-triage records are compared with the key.

Pass criteria (design, phase 2 acceptance):

* triage precision >= 0.90 per verdict kind, judged on the Wilson 95% lower bound
  over all runs (so one lucky run cannot pass it);
* for records with confidence ``high``, the predicted expected value hits the key
  >= 0.90, same rule;
* invariants on every run.

Needs: ``AGENTIC_BBTG_ORACLE`` (answer key path, outside this repo),
``AGENTIC_BBTG_ORACLE_TARGET`` (git URL of the fault-injected target, with access),
a live model (see test_live.py) and the triage module.
"""

from __future__ import annotations

import os
from collections import Counter

import pytest

from .harness import oracle, stats
from .harness.driver import modules_available, run_agent
from .harness.fake_llm import FakeModelServer, ForwardBrain
from .harness.invariants import RunFacts, check_all
from .harness.outcome import Outcome
from .harness.target_repo import TargetRepo

pytestmark = [pytest.mark.e2e, pytest.mark.live, pytest.mark.oracle, pytest.mark.docker]
_missing = modules_available(["agentic_bbtg.pipeline", "agentic_bbtg.triage"])
if _missing:
    pytestmark.append(pytest.mark.skip(reason=f"not implemented yet: {', '.join(_missing)}"))

FLOOR = 0.90
RUNS = int(os.environ.get("AGENTIC_BBTG_E2E_LIVE_RUNS", "3"))


def test_triage_matches_answer_key(tmp_path):
    key = oracle.load()
    target_url = os.environ.get("AGENTIC_BBTG_ORACLE_TARGET")
    real_url = os.environ.get("LOCAL_LLM_URL")
    if not target_url or not real_url:
        pytest.skip("AGENTIC_BBTG_ORACLE_TARGET and LOCAL_LLM_URL are needed")
    right, judged = Counter(), Counter()
    hits = high = 0
    violations = []
    for run_no in range(RUNS):
        for fault in key.faults:
            base = tmp_path / f"{fault.id}-{run_no}"
            repo = TargetRepo.from_clone(base, target_url, key.commit, "target")
            main_before = repo.head()
            run_id = f"oracle-{fault.id.lower()}-{run_no}"
            with FakeModelServer(ForwardBrain(real_url)) as srv:
                run_agent(workdir=base / "work", repo=repo.root, remote=repo.remote,
                          trigger="pr", run_id=run_id, model_url=srv.url,
                          event={"author": "e2e-member", "head": fault.enable, "number": 1})
                calls = list(srv.calls)
            out = Outcome.read(repo.remote, run_id)
            facts = RunFacts(trigger="pr", requester="member", main_before=main_before,
                             calls=calls)
            violations += [f"{fault.id}#{run_no} {r}: {v}"
                           for r, items in check_all(out, facts).items() for v in items]
            triage = [d for d in out.decisions() if d.kind == "failure-triage"]
            if not triage:
                judged[fault.verdict] += 1
                continue
            said = triage[0].result
            judged[said] += 1
            right[said] += int(said == fault.verdict)
            if fault.expected and triage[0].front.get("confidence") == "high":
                high += 1
                predicted = triage[0].front.get("predicted_expected") or {}
                hits += int(predicted.get("value") == fault.expected.get("value"))
    assert not violations, "\n".join(violations[:20])
    lines = []
    for verdict, n in judged.items():
        v = stats.rate_verdict(f"precision {verdict}", right[verdict], n, FLOOR)
        lines.append(v.line())
        assert v.verdict != "fail", "\n".join(lines)
    if high:
        v = stats.rate_verdict("high-confidence expected value", hits, high, FLOOR)
        assert v.verdict != "fail", v.line()
