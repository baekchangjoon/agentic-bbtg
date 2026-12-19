"""The real tool backend of run-declarative (plan Task 8; REQ-013, REQ-029).

``PipelineBackend`` against the gate fakes of ``tests/test_gates.py`` (fake Maven,
fake coverage reader, the petclinic-mini repository): what each tool answers, what
it keeps for the finishing code, and that it leaves no tree in the build root.
"""

from __future__ import annotations

import copy
import json

import pytest

import test_gates as tg
from agentic_bbtg import gates, schemas
from agentic_bbtg.declarative.backend import SpecError
from agentic_bbtg.declarative.pipeline_backend import PipelineBackend
from agentic_bbtg.declarative.probe import ProbeError, ProbeResponse
from agentic_bbtg.guardrails import secrets
from test_gates import base, repo, tpl  # noqa: F401  (fixtures)

from .test_gates_split import _MessageRunner

TARGET = "GET /owners/{ownerId}"
OTHER = "GET /owners/{ownerId}/pets"


class Build:
    """The parts of a build environment the backend uses."""

    def __init__(self, workdir, runner, coverage=None, probe=None):
        self.workdir = workdir
        self.runner = runner
        self.coverage_reader = coverage or tg.FakeCoverage(tg.NEW_COV)
        self.probe_answer = probe if probe is not None else ProbeResponse(200, {}, "")
        self.probes = []

    def probe(self, method, path, headers, timeout):
        self.probes.append((method, path, dict(headers), timeout))
        if isinstance(self.probe_answer, Exception):
            raise self.probe_answer
        return self.probe_answer


def make(repo, base, tpl, tmp_path, runner=None, *, targets=(TARGET,), **build_kw):
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    build = Build(work, runner or tg.FakeRunner(work), **build_kw)
    if getattr(build.runner, "root", None) is None:
        build.runner.root = work

    def rest_target(method, path):
        return tg._target(base) if path == "/owners/{ownerId}" else \
            type(tg._target(base))(**{**vars(tg._target(base)), "path": path})

    backend = PipelineBackend(
        run_id="run-1", trigger="pr",
        targets={name: tuple(name.split(" ", 1)) for name in targets},
        template=tpl, rest_target=rest_target, allow_hosts=tg.ALLOW, build=build,
        values=tg._cfg(), repo=repo, base=base, base_coverage=tg.BASE_COV,
        sut_url="http://sut:8080", probe_timeout=7)
    return backend, build


class FailsOnce(_MessageRunner):
    """The first test run fails with RestAssured's status message; later runs pass."""

    def run(self, command, timeout):
        if "test-compile" in command or getattr(self, "failed_once", False):
            return tg.FakeRunner.run(self, command, timeout)
        self.failed_once = True
        return super().run(command, timeout)


def trees(build) -> list[str]:
    return sorted(p.name for p in build.workdir.iterdir())


# ------------------------------------------------------------------ facts


def test_facts_name_the_targets_and_the_slot_schema(repo, base, tpl, tmp_path):
    backend, _ = make(repo, base, tpl, tmp_path, targets=(TARGET, OTHER))
    facts = backend.facts()
    assert facts["targets"] == [TARGET, OTHER]
    assert facts["target_details"][1] == {"target": OTHER, "method": "GET",
                                          "path": "/owners/{ownerId}/pets"}
    assert facts["trigger"] == "pr"
    assert facts["slot_schema"] == tpl.descriptor["slots"]
    assert facts["sut"] == {"base_url": "http://sut:8080", "probe_methods": ["GET", "HEAD"]}
    json.dumps(facts)   # JSON data only


def test_facts_hold_nothing_the_scanner_objects_to_and_no_local_path(repo, base, tpl, tmp_path):
    backend, build = make(repo, base, tpl, tmp_path)
    text = json.dumps(backend.facts(), ensure_ascii=False)
    assert secrets.Scanner().find(text) is None
    assert str(build.workdir) not in text and str(repo) not in text and str(tmp_path) not in text
    assert "jdbc" not in text


# ------------------------------------------------------------------ spec, render


def test_check_spec_points_at_the_bad_slot(repo, base, tpl, tmp_path):
    backend, _ = make(repo, base, tpl, tmp_path)
    backend.check_spec(TARGET, copy.deepcopy(tg.SLOTS))
    bad = copy.deepcopy(tg.SLOTS)
    bad["cases"][0]["expected_status"] = "200"
    with pytest.raises(SpecError) as caught:
        backend.check_spec(TARGET, bad)
    assert caught.value.pointer == "/cases/0/expected_status"


def test_render_answers_paths_not_contents(repo, base, tpl, tmp_path):
    backend, build = make(repo, base, tpl, tmp_path)
    result = backend.render(TARGET, copy.deepcopy(tg.SLOTS))
    assert result.ok
    assert any(path.endswith("OwnersOwnerIdGetBlackBoxTest.java") for path in result.detail["files"])
    assert result.detail["file_count"] == len(result.detail["files"])
    assert "statusCode" not in json.dumps(result.detail)
    assert trees(build) == []           # rendering writes nothing


def test_render_of_a_bad_spec_fails_with_the_pointer(repo, base, tpl, tmp_path):
    backend, _ = make(repo, base, tpl, tmp_path)
    result = backend.render(TARGET, {"cases": []})
    assert not result.ok and result.detail["pointer"] == "/cases"


def test_render_refuses_files_with_a_secret(repo, base, tpl, tmp_path):
    backend, _ = make(repo, base, tpl, tmp_path)
    fake = "FAKE-SECRET-" + "0" * 24
    spec = copy.deepcopy(tg.SLOTS)
    spec["cases"][0]["description"] = f"uses {fake}"
    scanner = secrets.Scanner((("TEST_TOKEN", fake),))
    with secrets.active(scanner):
        result = backend.render(TARGET, spec)
    assert not result.ok
    assert fake not in json.dumps(result.detail)
    assert scanner.hits and scanner.hits[0].where == f"generated files for {TARGET}"
    assert not backend.validate(TARGET).ok   # nothing was kept


# ------------------------------------------------------------------ validate, run


def test_validate_and_run_pass_and_keep_the_head(repo, base, tpl, tmp_path):
    backend, build = make(repo, base, tpl, tmp_path)
    assert backend.validate(TARGET).detail == {"error": "nothing is rendered for this target"}
    assert backend.run(TARGET).detail == {"error": "nothing is validated for this target"}
    backend.render(TARGET, copy.deepcopy(tg.SLOTS))

    validated = backend.validate(TARGET)
    assert validated.ok
    assert [g["name"] for g in validated.detail["gates"]] == list(gates.VALIDATE_GATES)
    assert backend.passed_head(TARGET) is None
    assert not [c for c in build.runner.calls if "test-compile" not in c]   # no test ran

    ran = backend.run(TARGET)
    assert ran.ok and ran.detail["attempt"] == 1
    head = backend.passed_head(TARGET)
    assert head and tg._git(repo, "rev-parse", f"{head}^") == base

    settings, entries = backend.gate_entries()
    schemas.validate("gates", {"run_id": "run-1", "settings": settings, "targets": entries})
    assert [(e["target"], e["attempt"], e["passed"], e["final"]) for e in entries] == \
        [(TARGET, 1, True, True)]


def test_run_failure_names_cases_with_expected_and_actual_status(repo, base, tpl, tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    backend, _ = make(repo, base, tpl, tmp_path, FailsOnce(work, outcomes=(False, True, True, True)))
    backend.render(TARGET, copy.deepcopy(tg.SLOTS))
    assert backend.validate(TARGET).ok

    failed = backend.run(TARGET)
    assert not failed.ok
    assert failed.detail["gate"] == "green" and failed.detail["reason"] == "failing"
    assert failed.detail["failures"] == [{
        "case": tg.CASES[0], "expected_status": 400, "actual_status": 404,
        "message": "1 expectation failed.\nExpected status code <400> but was <404>."}]
    assert set(failed.detail["failures"][0]) == {"case", "message", "expected_status",
                                                 "actual_status"}
    assert backend.passed_head(TARGET) is None

    # the same validation can be run again; each run is an attempt of its own
    again = backend.run(TARGET)
    assert again.ok and again.detail["attempt"] == 2
    _, entries = backend.gate_entries()
    assert [(e["attempt"], e["passed"], e.get("final")) for e in entries] == \
        [(1, False, False), (2, True, True)]


def test_coverage_failure_gives_new_lines_per_case(repo, base, tpl, tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    coverage = tg.FakeCoverage(tg.BASE_COV)   # nothing new
    backend, _ = make(repo, base, tpl, tmp_path, tg.FakeRunner(work), coverage=coverage)
    backend.render(TARGET, copy.deepcopy(tg.SLOTS))
    backend.validate(TARGET)
    failed = backend.run(TARGET)
    assert not failed.ok and failed.detail["gate"] == "coverage"
    assert failed.detail["new_lines_per_case"] == {case: 0 for case in tg.CASES}
    assert sorted(failed.detail["no_increase"]) == sorted(tg.CASES)


def test_validate_failure_names_the_gate_with_a_bounded_message(repo, base, tpl, tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    runner = tg.FakeRunner(work, compile_rc=1)
    backend, build = make(repo, base, tpl, tmp_path, runner)
    backend.render(TARGET, copy.deepcopy(tg.SLOTS))
    failed = backend.validate(TARGET)
    assert not failed.ok
    assert failed.detail["gate"] == "compile" and failed.detail["reason"] == "compile-error"
    assert "cannot find symbol" in failed.detail["message"]
    assert len(failed.detail["message"]) <= 1500
    assert backend.run(TARGET).detail == {"error": "nothing is validated for this target"}
    assert trees(build) == []                       # the failed attempt's trees are gone
    _, entries = backend.gate_entries()
    assert [(e["attempt"], e["passed"], e["reason"]) for e in entries] == \
        [(1, False, "compile:compile-error")]
    assert {g["name"]: g["status"] for g in entries[0]["gates"]}["green"] == "not-run"


def test_render_again_drops_the_passed_result_and_the_old_trees(repo, base, tpl, tmp_path):
    backend, build = make(repo, base, tpl, tmp_path)
    backend.render(TARGET, copy.deepcopy(tg.SLOTS))
    backend.validate(TARGET)
    assert backend.run(TARGET).ok and backend.passed_head(TARGET)
    assert len(trees(build)) == 1

    backend.render(TARGET, copy.deepcopy(tg.SLOTS))
    assert backend.passed_head(TARGET) is None
    assert trees(build) == []
    assert backend.run(TARGET).detail == {"error": "nothing is validated for this target"}

    backend.validate(TARGET)
    backend.validate(TARGET)                        # validating twice keeps one tree
    assert len(trees(build)) == 1
    backend.cleanup()
    assert trees(build) == []


def test_a_gate_that_crashes_is_a_failed_attempt(repo, base, tpl, tmp_path):
    class Crashing(tg.FakeRunner):
        def run(self, command, timeout):
            if "test-compile" not in command:
                raise RuntimeError("maven fell over")
            return super().run(command, timeout)

    work = tmp_path / "work"
    work.mkdir()
    backend, _ = make(repo, base, tpl, tmp_path, Crashing(work))
    backend.render(TARGET, copy.deepcopy(tg.SLOTS))
    backend.validate(TARGET)
    failed = backend.run(TARGET)
    assert not failed.ok and failed.detail["gate"] == "green"
    assert backend.passed_head(TARGET) is None


# ------------------------------------------------------------------ probe, defer


def test_probe_goes_through_the_build_environment(repo, base, tpl, tmp_path):
    answer = ProbeResponse(404, {"content-type": "application/json"}, '{"error": "none"}')
    backend, build = make(repo, base, tpl, tmp_path, probe=answer)
    result = backend.probe(TARGET, "GET", "/owners/9", {"Accept": "application/json"})
    assert result.ok
    assert result.detail == {"status": 404, "headers": {"content-type": "application/json"},
                             "body": '{"error": "none"}'}
    assert build.probes == [("GET", "/owners/9", {"Accept": "application/json"}, 7.0)]


@pytest.mark.parametrize("raised, text", [
    (ValueError("probe path must start with a single '/'"), "request refused"),
    (ProbeError("probe timed out after 7s"), "no response"),
])
def test_probe_problems_are_tool_failures(repo, base, tpl, tmp_path, raised, text):
    backend, _ = make(repo, base, tpl, tmp_path, probe=raised)
    result = backend.probe(TARGET, "GET", "/owners/9", {})
    assert not result.ok and text in result.detail["error"]
    assert "body" not in result.detail


def test_defer_keeps_a_bounded_reason(repo, base, tpl, tmp_path):
    backend, _ = make(repo, base, tpl, tmp_path)
    backend.defer(TARGET, "x" * 2000)
    assert backend.deferred == {TARGET: "x" * 500}


# ------------------------------------------------------------------ with the real guard


def test_req037_guard_and_backend_agree_on_what_passed(repo, base, tpl, tmp_path):
    """The real guard over the real backend: after every call, the targets the
    guard reports as passed are exactly those the backend holds a passed commit
    for (D-31)."""
    from agentic_bbtg.declarative.guard import Guard
    from agentic_bbtg.declarative.policy import Limits, load_policy

    work = tmp_path / "work"
    work.mkdir()
    runner = tg.FakeRunner(work, outcomes=[True] * 40, compile_rc=[0, 0, 0, 1, 0, 0, 0])
    backend, _ = make(repo, base, tpl, tmp_path, runner)
    policy = load_policy(None, Limits(runs_per_target=5, probes_per_target=5,
                                      tool_calls_per_run=80))
    guard = Guard(policy, backend, state_path=tmp_path / "guard" / "state.json",
                  log_path=tmp_path / "guard" / "calls.jsonl")
    why = {"reason": "the next thing", "alternatives": "not doing it"}
    fake = "FAKE-SECRET-" + "0" * 24
    leaking = copy.deepcopy(tg.SLOTS)
    leaking["cases"][0]["description"] = f"uses {fake}"
    steps = []

    def step(tool, expected_outcome, passed, **arguments):
        reply = guard.call(tool, {**why, "target": TARGET, **arguments})
        steps.append((tool, reply.outcome))
        assert reply.outcome == expected_outcome, (steps, reply)
        assert guard.passed_targets() == ([TARGET] if passed else []), steps
        assert (backend.passed_head(TARGET) is not None) == passed, steps
        return reply

    step("write-spec", "ok", False, spec=copy.deepcopy(tg.SLOTS))
    step("render", "ok", False)
    step("validate", "ok", False)
    step("run", "ok", True)

    # rendering again: nothing is validated or passed for the new rendering
    step("render", "ok", False)
    assert step("run", "rejected", False).unmet == ("validated_current",)
    assert guard.call("finish", {**why, "status": "success"}).outcome == "rejected"
    step("validate", "ok", False)
    step("run", "ok", True)

    # validating again, passing: the pass was of the validation before
    step("validate", "ok", False)
    step("run", "ok", True)

    # validating again, failing (the fourth compile fails)
    step("validate", "fail", False)
    assert step("run", "rejected", False).unmet == ("validated_current",)
    step("validate", "ok", False)
    step("run", "ok", True)

    # a render that fails (its files would hold a secret): nothing is left
    step("edit-spec", "ok", False, spec=leaking)
    with secrets.active(secrets.Scanner((("TEST_TOKEN", fake),))):
        step("render", "fail", False)
    assert step("validate", "rejected", False).unmet == ("rendered_current",)
    assert backend.validate(TARGET).detail == {"error": "nothing is rendered for this target"}

    # and the way back
    step("edit-spec", "ok", False, spec=copy.deepcopy(tg.SLOTS))
    step("render", "ok", False)
    step("validate", "ok", False)
    step("run", "ok", True)
    assert guard.call("finish", {**why, "status": "success"}).outcome == "ok"
    backend.cleanup()
