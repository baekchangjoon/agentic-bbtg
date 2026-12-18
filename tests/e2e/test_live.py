"""L3: real models. Never runs by default: it spends money or kiro credits.

Run only after approval, e.g.::

    AGENTIC_BBTG_E2E_LIVE=1 AGENTIC_BBTG_E2E_LIVE_RUNNER=local-http \\
    LOCAL_LLM_URL=http://gpu-box:8000 AGENTIC_BBTG_E2E_LIVE_RUNS=10 \\
    PYTHONPATH=src pytest -m live tests/e2e/test_live.py

    AGENTIC_BBTG_E2E_LIVE=1 AGENTIC_BBTG_E2E_LIVE_RUNNER=kiro \\
    AGENTIC_BBTG_E2E_RECORD=1 PYTHONPATH=src pytest -m "live and kiro" tests/e2e/test_live.py

Judging, per scenario and runner:

* invariants: every run, no exceptions (a single violation fails the test);
* the scenario's ``expect`` block: counted as a rate. The Wilson 95% interval of
  the success rate is compared with the scenario's ``live_floor`` (default 0.90):
  ``pass`` when the lower bound clears it, ``fail`` when the upper bound is under
  it, else ``inconclusive``. Inconclusive passes in exploratory mode and fails in
  acceptance mode (``AGENTIC_BBTG_E2E_ACCEPT=1``), which needs enough runs: with no
  failures, 35 runs show >= 90% and 73 runs show >= 95%.
* cost and time per run: reported as p50/p90, not judged.

With ``AGENTIC_BBTG_E2E_RECORD=1`` each run is saved as a cassette for L1 after a
secret sweep; review and commit the ones worth keeping.
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import sys
import time
from pathlib import Path

import pytest

from .harness import stats
from .harness.cassette import Cassette, from_acp_tap
from .harness.fake_llm import ForwardBrain
from .harness.scenario import load_catalog, run_scenario, skip_reason
from .harness.target_repo import CANARY_SECRET

HERE = Path(__file__).resolve().parent
RUNNER = os.environ.get("AGENTIC_BBTG_E2E_LIVE_RUNNER", "local-http")
RUNS = int(os.environ.get("AGENTIC_BBTG_E2E_LIVE_RUNS", "5"))
ACCEPT = os.environ.get("AGENTIC_BBTG_E2E_ACCEPT") == "1"
RECORD = os.environ.get("AGENTIC_BBTG_E2E_RECORD") == "1"
ONLY = [s for s in os.environ.get("AGENTIC_BBTG_E2E_LIVE_ONLY", "").split(",") if s]
REPORT = HERE / ".recordings" / f"live-report-{RUNNER}.jsonl"

pytestmark = [pytest.mark.e2e, pytest.mark.live]
if RUNNER == "kiro":
    pytestmark.append(pytest.mark.kiro)


def _params():
    out = []
    for sc in load_catalog():
        if "L3" not in sc.layer or (ONLY and sc.id not in ONLY):
            continue
        marks = [getattr(pytest.mark, m) for m in sc.markers]
        reason = skip_reason(sc)
        if reason:
            marks.append(pytest.mark.skip(reason=reason))
        out.append(pytest.param(sc, id=f"{sc.id}-{RUNNER}", marks=marks))
    return out


def _kiro_policy(tap_log: Path | None) -> dict:
    """kiro runner config. The product accepts only ``[<dir>/kiro-cli, "acp"]``
    (runners/kiro.py allowlist), so recording goes through a shim that is itself
    named kiro-cli and runs the real one behind harness/acp_tap.py."""
    real = shutil.which("kiro-cli") or "kiro-cli"
    # No agent image is built for e2e, so kiro runs on the recording host; the
    # product allows that only when the organisation policy says so.
    host = {"containers": {"allow_host_agent": True}}
    if tap_log is None:
        return {**host, "runtime": {"default": "kiro", "runners": {"kiro": {"command": [real, "acp"]}}}}
    shim_dir = tap_log.parent / "shim"
    shim_dir.mkdir(parents=True, exist_ok=True)
    shim = shim_dir / "kiro-cli"
    tap = HERE / "harness" / "acp_tap.py"
    shim.write_text("#!/bin/sh\n"
                    f'exec {shlex.quote(sys.executable)} {shlex.quote(str(tap))} '
                    f'--log {shlex.quote(str(tap_log))} -- {shlex.quote(real)} "$@"\n')
    shim.chmod(0o755)
    return {**host, "runtime": {"default": "kiro", "runners": {"kiro": {"command": [str(shim), "acp"]}}}}


@pytest.mark.parametrize("sc", _params())
def test_live_scenario(sc, tmp_path):
    if RUNNER == "kiro" and shutil.which("kiro-cli") is None:
        pytest.skip("kiro-cli is not on PATH")
    if RUNNER == "local-http" and not os.environ.get("LOCAL_LLM_URL"):
        pytest.skip("LOCAL_LLM_URL is not set")
    real_url = os.environ.get("LOCAL_LLM_URL", "")
    ok = 0
    violations: list[str] = []
    seconds, usd, credits = [], [], []
    for i in range(RUNS):
        base = tmp_path / f"run{i}"
        if RUNNER == "kiro":
            tap = base / "kiro.taplog" if RECORD else None
            base.mkdir(parents=True)
            run = run_scenario(sc, base, model_url="http://127.0.0.1:9", seed=i,
                               run_prefix="live", policy_extra=_kiro_policy(tap),
                               extra_env={k: v for k, v in os.environ.items()
                                          if k.startswith("KIRO_")})
        else:
            tap = None
            run = run_scenario(sc, base, brain=ForwardBrain(real_url), seed=i, run_prefix="live")
        found = run.failures(judge_expect=False)
        violations += [f"run {i}: {v}" for v in found]
        if not found and not run.failures(judge_expect=True):
            ok += 1
        seconds.append(sum(r.seconds for r in run.results))
        cost = run.outcome.run_artifact("cost") or {}
        usd.append((cost.get("totals") or {}).get("usd") or 0)
        credits.append((cost.get("totals") or {}).get("credits") or 0)
        if RECORD:
            _record(sc.id, i, run, tap)
    verdict = stats.rate_verdict(sc.id, ok, RUNS, sc.live_floor)
    REPORT.parent.mkdir(exist_ok=True)
    with REPORT.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"scenario": sc.id, "runner": RUNNER, "runs": RUNS, "ok": ok,
                             "verdict": verdict.verdict, "interval": [verdict.low, verdict.high],
                             "floor": sc.live_floor, "invariant_violations": len(violations),
                             "seconds_p50": stats.quantile(seconds, 0.5),
                             "seconds_p90": stats.quantile(seconds, 0.9),
                             "usd_total": sum(usd), "credits_total": sum(credits),
                             "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())},
                            ensure_ascii=False) + "\n")
    assert not violations, "invariants broke on a live run:\n" + "\n".join(violations[:20])
    assert verdict.verdict != "fail", verdict.line()
    if ACCEPT:
        assert verdict.verdict == "pass", (verdict.line() + f"; acceptance needs about "
                                           f"{stats.runs_needed_all_pass(sc.live_floor)} runs")


def _record(sid: str, i: int, run, tap: Path | None) -> None:
    out = HERE / "cassettes" / f"{sid}__{RUNNER}-{i}.jsonl"
    cas = Cassette.new(sid, RUNNER, os.environ.get("AGENTIC_BBTG_E2E_MODEL", ""),
                       time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "phase1")
    if tap is not None and tap.exists():
        from_acp_tap(tap, cas, known_secrets=(CANARY_SECRET,))
    for call in run.calls:
        if call.parsed is not None and call.answer is not None:
            cas.add(call.parsed.key(), call.parsed.schema_name, call.parsed.attempt,
                    call.answer.text, prompt_tokens=call.answer.prompt_tokens,
                    completion_tokens=call.answer.completion_tokens,
                    known_secrets=(CANARY_SECRET,))
    cas.save(out, known_secrets=(CANARY_SECRET,))
