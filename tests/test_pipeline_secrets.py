"""Final review finding 1: the model key must never reach anything the run
writes or pushes.

(a) A turn during which the agent read, or tried to read, outside the snapshot
    is dropped: its answer is not used, a guardrail-block record says so, it
    uses one answer retry of that prompt (runtime.json_retries, not a gate
    attempt of the target), and the run goes on.
(b) Every write that leaves the run is scanned for the run's credential values
    and token shapes; a hit refuses the write, leaves a guardrail-block record
    that names the kind of secret but not its value, and ends the run as an
    environment problem (exit 4).

Same offline doubles as tests/test_pipeline.py. Fake secrets are built at run
time, so no token-shaped literal sits in this public repository.
"""

from __future__ import annotations

import json
import subprocess

import test_pipeline as tp
from agentic_bbtg import pipeline
from agentic_bbtg.runners.base import RunnerTurn, Usage

KEY = "model-key-" + "f00dfeed" * 3
FAKE_GH = "ghp" + "_" + "EXAMPLE0" * 5


def _dropped(req):
    return RunnerTurn(text='{"leaked": "anything"}', usage=Usage(0.0, 0, 0, 0.0),
                      cancelled=True, dropped="the runtime read outside the snapshot")


def _leaky(value: str):
    """Slots whose fixture value carries ``value``."""
    def answer(req):
        slots = json.loads(json.dumps(tp.SLOTS))
        slots["fixtures"][0]["values"][0]["value"] = f"George {value}"
        return json.dumps(slots)
    return answer


def _all_agentic_bbtg_content(t: tp.Target) -> str:
    """Every file on every agentic-bbtg ref of the remote, as one text."""
    out = []
    for ref in t.ref_map():
        if not ref.startswith("refs/heads/agentic-bbtg/"):
            continue
        for path in t.files(ref):
            out.append(t.show(ref, path) or "")
        log = subprocess.run(["git", "-C", str(t.remote), "log", "--format=%B", ref],
                             capture_output=True, text=True).stdout
        out.append(log)
    return "\n".join(out)


def _guardrail_results(t: tp.Target) -> list[str]:
    results = []
    for path, front in tp._decisions(t):
        if front["kind"] == "guardrail-block":
            results.append(front["result"])
    return results


# -- (a) dropped turns ----------------------------------------------------------

def test_a_dropped_turn_is_not_used_and_uses_one_answer_retry(tmp_path):
    t = tp.Target(tmp_path)
    t.pr_branch()
    calls: list = []
    brain = tp._brain(calls)
    runner = tp.ScriptedRunnerFactory(script=[brain, _dropped, brain, brain])

    result = tp._run(t, tmp_path, event=tp.MEMBER_PR, runner=runner)

    assert result.exit_code == 0, result.summary()
    # both targets generated: the dropped try was followed by a good one
    gates_doc = tp._artifact(t, "run-1", "gates")
    assert {e["target"] for e in gates_doc["targets"] if e["passed"]} == set(tp.NEW_TARGETS)
    assert any(r.startswith("agent turn dropped: the runtime read outside the snapshot")
               for r in _guardrail_results(t))
    assert "leaked" not in _all_agentic_bbtg_content(t)


def test_a_target_whose_every_try_is_dropped_is_given_up_and_the_run_goes_on(tmp_path):
    t = tp.Target(tmp_path)
    t.pr_branch()
    brain = tp._brain([])
    # plan, then three dropped tries (json_retries 2) for the first target, then the second
    runner = tp.ScriptedRunnerFactory(script=[brain, _dropped, _dropped, _dropped, brain])

    result = tp._run(t, tmp_path, event=tp.MEMBER_PR, runner=runner)

    assert result.exit_code == 0, result.summary()
    gates_doc = tp._artifact(t, "run-1", "gates")
    assert [e["target"] for e in gates_doc["targets"] if e["passed"]] == [tp.NEW_TARGETS[1]]
    backlog = json.loads(t.show(tp.RECORDS, "backlog.json"))
    assert {(b["target"], b["reason"]) for b in backlog} >= {(tp.NEW_TARGETS[0], "failed")}
    gens = [f["result"] for _, f in tp._decisions(t) if f["kind"] == "generate"]
    assert any(r.startswith(f"abandoned: {tp.NEW_TARGETS[0]}: guardrail-block") for r in gens)
    assert sum(r.startswith("agent turn dropped") for r in _guardrail_results(t)) == 3


# -- (b) secret scan ---------------------------------------------------------------

def test_model_key_in_an_answer_is_never_written_and_the_run_exits_4(tmp_path):
    t = tp.Target(tmp_path)
    t.pr_branch()
    brain = tp._brain([])
    runner = tp.ScriptedRunnerFactory(script=[brain, _leaky(KEY), brain, brain])

    result = tp._run(t, tmp_path, event=tp.MEMBER_PR, runner=runner,
                     env={"SUT_MODEL_API_KEY": KEY})

    assert result.exit_code == pipeline.EXIT_ENVIRONMENT, result.summary()
    assert (tp.WORK_PREFIX + "run-1") not in t.ref_map()  # nothing pushed
    assert KEY not in _all_agentic_bbtg_content(t)
    assert KEY not in result.summary()
    assert "secret scan: write refused (credential value (SUT_MODEL_API_KEY))" in \
        _guardrail_results(t)
    # nothing reached the build's work tree either
    assert not any(KEY in p.read_text(errors="replace")
                   for p in (tmp_path / "state" / "build").rglob("*.java"))


def test_token_shape_in_an_answer_is_refused(tmp_path):
    t = tp.Target(tmp_path)
    t.pr_branch()
    brain = tp._brain([])
    runner = tp.ScriptedRunnerFactory(script=[brain, _leaky(FAKE_GH), brain])

    result = tp._run(t, tmp_path, event=tp.MEMBER_PR, runner=runner)

    assert result.exit_code == pipeline.EXIT_ENVIRONMENT, result.summary()
    assert FAKE_GH not in _all_agentic_bbtg_content(t)
    assert "secret scan: write refused (GitHub token)" in _guardrail_results(t)


def test_a_record_carrying_a_token_from_the_repository_is_refused(tmp_path):
    """Repository content (an endpoint path) carries a token shape into a record."""
    t = tp.Target(tmp_path)
    name = "feature/leak"
    tp._git(t.root, "checkout", "-q", "-b", name)
    ctrl = t.root / "src/main/java/org/example/petclinic/OwnerController.java"
    ctrl.write_text(tp.CONTROLLER % (f'    @GetMapping("/hooks/{FAKE_GH}")\n'
                                     "    public Owner hook() { return null; }\n"))
    tp._git(t.root, "commit", "-q", "-am", "hook")
    tp._git(t.root, "push", "-q", "origin", name)

    result = tp._run(t, tmp_path, event={**tp.MEMBER_PR, "head": name},
                     runner=tp.ScriptedRunnerFactory())

    assert result.exit_code == pipeline.EXIT_ENVIRONMENT, result.summary()
    assert FAKE_GH not in _all_agentic_bbtg_content(t)
    assert "secret scan: write refused (GitHub token)" in _guardrail_results(t)


def test_git_errors_carry_no_url_credentials(tmp_path):
    try:
        pipeline._git(tmp_path, "ls-remote", "https://user:" + "s3cretvalue" +
                      "@127.0.0.1:9/repo.git")
    except pipeline.EnvironmentProblem as exc:
        assert "s3cretvalue" not in str(exc)
    else:  # pragma: no cover
        raise AssertionError("ls-remote of an unreachable URL succeeded")
