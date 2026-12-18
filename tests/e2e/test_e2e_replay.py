"""L1: recorded real-model runs, replayed exactly.

A cassette (cassettes/<scenario id>__<runner>-<n>.jsonl) holds the answers a real
model (kiro or a local LLM) gave during an approved live run. Replay serves them
by prompt key; a prompt that is not in the cassette fails the test instead of
being guessed, because a changed prompt means the recording no longer describes
what the pipeline asks. So replay is deterministic like L0, but its answers have
the shape and mistakes of a real model, which a scripted brain never has.

When a prompt change is intended, re-record with approval (live runs spend money or
credits) and review the cassette diff like code.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from .harness.cassette import Cassette
from .harness.fake_llm import ReplayBrain
from .harness.scenario import load_catalog, run_scenario, skip_reason

pytestmark = pytest.mark.e2e
CASSETTES = Path(__file__).resolve().parent / "cassettes"


def _params():
    by_id = {s.id: s for s in load_catalog()}
    out = []
    for path in sorted(CASSETTES.glob("*.jsonl")):
        sid = path.name.split("__", 1)[0]
        sc = by_id.get(sid)
        if sc is None:
            out.append(pytest.param(None, path, id=path.stem,
                                    marks=pytest.mark.skip(reason=f"no scenario {sid}")))
            continue
        marks = [getattr(pytest.mark, m) for m in sc.markers]
        reason = skip_reason(sc)
        if reason:
            marks.append(pytest.mark.skip(reason=reason))
        out.append(pytest.param(sc, path, id=path.stem, marks=marks))
    if not out:
        out.append(pytest.param(None, None, id="no-cassettes",
                                marks=pytest.mark.skip(reason="no cassettes recorded yet; "
                                                       "they come from approved live runs")))
    return out


@pytest.mark.parametrize("sc,path", _params())
def test_replay(sc, path, tmp_path):
    cassette = Cassette.load(path)
    run = run_scenario(sc, tmp_path, brain=ReplayBrain(cassette), run_prefix="replay")
    misses = [c.error for c in run.calls if c.error]
    assert not misses, "prompts drifted from the recording:\n" + "\n".join(misses[:5])
    problems = run.failures()
    assert not problems, run.report() + "\n" + "\n".join(problems)
