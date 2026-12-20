"""Inputs the design does not spell out but the guard will meet (plan Review Focus 1-2).

Target names with spaces, slashes and braces; arguments of the wrong shape or
size; a backend that raises something unexpected. The guard answers each with
a ``GuardReply`` and keeps its state file readable.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from agentic_bbtg.declarative.backend import SpecError, ToolResult
from agentic_bbtg.declarative.guard import WITHHELD, Guard
from agentic_bbtg.declarative.policy import MAX_TEXT_CHARS, Limits, load_policy

from .fakes import FakeBackend

VETS = "GET /stats/vets"
PETS = "GET /stats/owners/{ownerId}/pets"
TARGETS = [VETS, PETS]
LIMITS = Limits(runs_per_target=3, probes_per_target=5, tool_calls_per_run=80)
SPEC = {"cases": [{"name": "happyPath_code200", "expected_status": 200}]}
WHY = {"reason": "needed now", "alternatives": "considered the other tools"}


def make_guard(tmp_path: Path, backend: FakeBackend | None = None, **guard_kwargs) -> Guard:
    return Guard(load_policy(None, LIMITS), backend or FakeBackend(TARGETS),
                 state_path=tmp_path / "guard-state.json", log_path=tmp_path / "guard-calls.jsonl",
                 **guard_kwargs)


def read_state(tmp_path: Path) -> dict:
    return json.loads((tmp_path / "guard-state.json").read_text(encoding="utf-8"))


def read_log(tmp_path: Path) -> list[dict]:
    lines = (tmp_path / "guard-calls.jsonl").read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines]


def test_target_names_with_slashes_and_braces_round_trip(tmp_path):
    guard = make_guard(tmp_path)
    assert guard.call("write-spec", {**WHY, "target": PETS, "spec": SPEC}).outcome == "ok"
    assert guard.call("render", {**WHY, "target": PETS}).outcome == "ok"
    before = {target: guard.allowed_tools(target) for target in TARGETS}
    assert "validate" in before[PETS] and "validate" not in before[VETS]
    assert PETS in read_state(tmp_path)["targets"]  # the name is the key, verbatim

    reopened = make_guard(tmp_path)  # same state_path, new guard and backend
    assert {target: reopened.allowed_tools(target) for target in TARGETS} == before
    assert reopened.call("validate", {**WHY, "target": PETS}).outcome == "ok"
    # The spec came back with the state: rendering again needs no new write-spec.
    backend = FakeBackend(TARGETS)
    again = make_guard(tmp_path, backend)
    assert again.call("render", {**WHY, "target": PETS}).outcome == "ok"
    assert backend.rendered == [(PETS, SPEC)]


def test_malformed_arguments_are_rejected_not_raised(tmp_path):
    backend = FakeBackend(TARGETS)
    guard = make_guard(tmp_path, backend)
    huge_spec = {"cases": [{"name": "x" * (2 * 1024 * 1024), "expected_status": 200}]}
    malformed = {
        "object as reason": ("facts", {"reason": {"x": 1}, "alternatives": "none"}),
        "unknown key": ("write-spec", {**WHY, "target": VETS, "spec": SPEC, "force": True}),
        "integer target": ("write-spec", {**WHY, "target": 7, "spec": SPEC}),
        "2 MB spec": ("write-spec", {**WHY, "target": VETS, "spec": huge_spec}),
        "list as spec": ("write-spec", {**WHY, "target": VETS, "spec": ["cases"]}),
        "arguments not an object": ("facts", ["reason", "alternatives"]),
        "unknown tool": ("shell", {**WHY, "command": "ls"}),
        "tool name not a string": ({"name": "facts"}, dict(WHY)),
    }
    for label, (tool, args) in malformed.items():
        reply = guard.call(tool, args)
        assert reply.outcome == "rejected", label
        assert reply.detail.get("error"), label

    assert backend.calls == [("facts", None)]  # only the guard's own read of the target list
    state = read_state(tmp_path)
    assert state["tool_calls"] == len(malformed)
    assert state["targets"][VETS]["spec_version"] == 0
    records = read_log(tmp_path)
    assert [record["outcome"] for record in records] == ["rejected"] * len(malformed)
    assert all(isinstance(record["rejection"], str) and record["rejection"] for record in records)
    assert records[0]["reason"] is None  # not a string, so not recorded as one
    # The log stays small: the oversized spec is not echoed into it.
    assert (tmp_path / "guard-calls.jsonl").stat().st_size < 64 * 1024

    # A spec just under the 256 KiB limit is accepted.
    fitting = {"cases": [{"name": "x" * (255 * 1024), "expected_status": 200}]}
    assert guard.call("write-spec", {**WHY, "target": VETS, "spec": fitting}).outcome == "ok"


class RaisingBackend(FakeBackend):
    """Raises from the methods named in ``broken``."""

    def __init__(self, *args, broken: set[str], **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.broken = broken

    def _fail(self, method: str) -> None:
        if method in self.broken:
            raise RuntimeError(f"{method} blew up")

    def check_spec(self, target, spec):
        self._fail("check_spec")
        return super().check_spec(target, spec)

    def render(self, target, spec):
        self._fail("render")
        return super().render(target, spec)

    def run(self, target):
        self._fail("run")
        return super().run(target)

    def validate(self, target):
        if "validate" in self.broken:
            return ToolResult(True, {"not json": object()})  # a reply the guard cannot record as is
        return super().validate(target)


def test_unexpected_backend_exception_is_a_tool_failure(tmp_path):
    backend = RaisingBackend(TARGETS, broken={"check_spec"})
    guard = make_guard(tmp_path, backend)

    reply = guard.call("write-spec", {**WHY, "target": VETS, "spec": SPEC})
    assert reply.outcome == "fail" and "RuntimeError" in reply.detail["error"]
    assert read_state(tmp_path)["targets"][VETS]["spec_version"] == 0  # nothing stored

    backend.broken = {"render"}
    assert guard.call("write-spec", {**WHY, "target": VETS, "spec": SPEC}).outcome == "ok"
    assert guard.call("render", {**WHY, "target": VETS}).outcome == "fail"
    assert read_state(tmp_path)["targets"][VETS]["rendered_version"] == 0

    backend.broken = {"validate"}
    assert guard.call("render", {**WHY, "target": VETS}).outcome == "ok"
    reply = guard.call("validate", {**WHY, "target": VETS})
    assert reply.outcome == "ok"
    json.dumps(reply.detail)  # made serialisable before it is returned and logged

    backend.broken = {"run"}
    reply = guard.call("run", {**WHY, "target": VETS})
    assert reply.outcome == "fail" and "RuntimeError" in reply.detail["error"]
    target_state = read_state(tmp_path)["targets"][VETS]
    assert target_state["runs"] == 1  # a run that blew up still spends an attempt
    assert target_state["last_run"] == {"spec_version": 1, "passed": False}
    assert guard.passed_targets() == []

    backend.broken = set()
    assert guard.call("run", {**WHY, "target": VETS}).outcome == "ok"
    assert guard.passed_targets() == [VETS]
    outcomes = [record["outcome"] for record in read_log(tmp_path)]
    assert outcomes == ["fail", "ok", "fail", "ok", "ok", "fail", "ok"]


# ------------------------------------------------- secret-like backend replies

# Assembled at run time and shaped like no vendor's token: only ``scan`` below
# makes it a secret.
MARKER = "FAKE-SECRET-" + "0" * 24


def scan(text: str) -> str | None:
    return "marker" if MARKER in text else None


def assert_marker_nowhere(tmp_path: Path, reply) -> None:
    assert MARKER not in json.dumps(reply.detail, ensure_ascii=False)
    assert MARKER not in "".join(reply.unmet)
    assert MARKER not in (tmp_path / "guard-calls.jsonl").read_text(encoding="utf-8")
    assert MARKER not in (tmp_path / "guard-state.json").read_text(encoding="utf-8")


def ready_to_validate(guard: Guard, target: str = VETS) -> None:
    assert guard.call("write-spec", {**WHY, "target": target, "spec": SPEC}).outcome == "ok"
    assert guard.call("render", {**WHY, "target": target}).outcome == "ok"


def ready_to_run(guard: Guard, target: str = VETS) -> None:
    ready_to_validate(guard, target)
    assert guard.call("validate", {**WHY, "target": target}).outcome == "ok"


SECRET_FAILURES = [
    {"case": "non_numeric_owner_id", "expected_status": 400, "actual_status": 404,
     "message": f"expected 400 but the body was {MARKER}"},
    {"case": f"case with {MARKER}", "expected_status": "400", "actual_status": True},
    {"case": MARKER, "expected_status": 200, "actual_status": 500},  # a secret shaped like a name
    {"case": "Fake1Test#happy[1]", "actual_status": 500, "body": {"token": MARKER}},
    "not an object",
]
KEPT_FAILURES = [
    {"case": "non_numeric_owner_id", "expected_status": 400, "actual_status": 404},
    {"expected_status": 200, "actual_status": 500},
    {"case": "Fake1Test#happy[1]", "actual_status": 500},
]


def test_run_failure_with_secret_keeps_only_structure(tmp_path):
    backend = FakeBackend(TARGETS, run_results={VETS: [ToolResult(False, {
        "gate": "green", "output": f"BUILD FAILURE {MARKER}", "failures": SECRET_FAILURES})]})
    guard = make_guard(tmp_path, backend, scanner=scan)
    ready_to_run(guard)

    reply = guard.call("run", {**WHY, "target": VETS})
    assert reply.outcome == "fail"  # what the backend said
    assert reply.detail == {**WITHHELD, "failures": KEPT_FAILURES}
    assert_marker_nowhere(tmp_path, reply)
    target_state = read_state(tmp_path)["targets"][VETS]
    assert target_state["runs"] == 1
    assert target_state["last_run"] == {"spec_version": 1, "passed": False}
    record = read_log(tmp_path)[-1]
    assert (record["tool"], record["outcome"], record["detail"]) == ("run", "fail", reply.detail)
    assert guard.passed_targets() == []


def test_run_pass_with_secret_is_still_a_pass(tmp_path):
    backend = FakeBackend(TARGETS, run_results={VETS: [ToolResult(True, {
        "gates": "passed", "output": f"Tests run: 3 ... {MARKER}"})]})
    guard = make_guard(tmp_path, backend, scanner=scan)
    ready_to_run(guard)

    reply = guard.call("run", {**WHY, "target": VETS})
    assert reply.outcome == "ok"
    assert reply.detail == WITHHELD
    assert_marker_nowhere(tmp_path, reply)
    assert read_state(tmp_path)["targets"][VETS]["last_run"] == {"spec_version": 1, "passed": True}
    record = read_log(tmp_path)[-1]
    assert (record["outcome"], record["detail"]) == ("ok", WITHHELD)
    assert guard.passed_targets() == [VETS]  # reply, log and state agree


def test_validate_with_secret(tmp_path):
    backend = FakeBackend(TARGETS, validate_results={VETS: [
        ToolResult(False, {"gate": "compile", "output": MARKER, "failures": SECRET_FAILURES}),
        ToolResult(True, {"gates": "validated", "output": f"warning: {MARKER}"})]})
    guard = make_guard(tmp_path, backend, scanner=scan)
    ready_to_validate(guard)

    reply = guard.call("validate", {**WHY, "target": VETS})
    assert reply.outcome == "fail"
    assert reply.detail == {**WITHHELD, "failures": KEPT_FAILURES}
    assert_marker_nowhere(tmp_path, reply)
    assert read_state(tmp_path)["targets"][VETS]["validated_version"] == 0

    reply = guard.call("validate", {**WHY, "target": VETS})
    assert reply.outcome == "ok"
    assert reply.detail == WITHHELD
    assert_marker_nowhere(tmp_path, reply)
    assert read_state(tmp_path)["targets"][VETS]["validated_version"] == 1
    assert "run" in guard.allowed_tools(VETS)
    assert [(record["outcome"], record["detail"]) for record in read_log(tmp_path)[-2:]] == [
        ("fail", {**WITHHELD, "failures": KEPT_FAILURES}), ("ok", WITHHELD)]


class LeakyBackend(FakeBackend):
    """``render`` and ``facts`` answer with the marker in them."""

    def facts(self) -> dict:
        return {**super().facts(), "sut": {"notes": f"admin password is {MARKER}"}}

    def render(self, target, spec):
        result = super().render(target, spec)
        return ToolResult(result.ok, {**result.detail, "preview": f'header("X-Api-Key", "{MARKER}")',
                                      "failures": [{"case": "kept_only_for_run_and_validate"}]})


def test_render_with_secret(tmp_path):
    guard = make_guard(tmp_path, LeakyBackend(TARGETS), scanner=scan)
    assert guard.call("write-spec", {**WHY, "target": VETS, "spec": SPEC}).outcome == "ok"

    reply = guard.call("render", {**WHY, "target": VETS})
    assert reply.outcome == "ok"
    assert reply.detail == WITHHELD  # no structural fields for render
    assert_marker_nowhere(tmp_path, reply)
    assert read_state(tmp_path)["targets"][VETS]["rendered_version"] == 1
    record = read_log(tmp_path)[-1]
    assert (record["outcome"], record["detail"]) == ("ok", WITHHELD)
    assert "validate" in guard.allowed_tools(VETS)


def test_facts_with_secret(tmp_path):
    guard = make_guard(tmp_path, LeakyBackend(TARGETS), scanner=scan)

    reply = guard.call("facts", dict(WHY))
    assert reply.outcome == "fail"
    assert reply.detail == WITHHELD
    assert_marker_nowhere(tmp_path, reply)
    record = read_log(tmp_path)[-1]
    assert (record["outcome"], record["detail"]) == ("fail", WITHHELD)

    # Control: without a scanner hit the facts reach the caller whole.
    clean = make_guard(tmp_path / "clean", LeakyBackend(TARGETS))
    reply = clean.call("facts", dict(WHY))
    assert reply.outcome == "ok" and MARKER in reply.detail["sut"]["notes"]


def test_spec_error_text_with_secret(tmp_path):
    cut_by_the_length_limit = "x" * (MAX_TEXT_CHARS - 6) + MARKER
    backend = FakeBackend(TARGETS, spec_errors={VETS: [
        SpecError("/cases/0/headers", f"value {MARKER} is not allowed"),
        SpecError(f"/cases/{MARKER}", "unknown case"),
        SpecError("/cases/0", cut_by_the_length_limit),
        SpecError("/cases/0/name", "must be a method name")]})
    guard = make_guard(tmp_path, backend, scanner=scan)

    for tool in ("write-spec", "write-spec", "write-spec"):
        reply = guard.call(tool, {**WHY, "target": VETS, "spec": SPEC})
        assert reply.outcome == "fail"
        assert reply.detail == WITHHELD
        assert MARKER[:8] not in json.dumps(reply.detail)
        assert_marker_nowhere(tmp_path, reply)
    assert MARKER[:8] not in (tmp_path / "guard-calls.jsonl").read_text(encoding="utf-8")
    assert read_state(tmp_path)["targets"][VETS]["spec_version"] == 0
    assert [record["detail"] for record in read_log(tmp_path)] == [WITHHELD] * 3

    # Control: a spec error the scanner does not object to is passed on as before.
    reply = guard.call("write-spec", {**WHY, "target": VETS, "spec": SPEC})
    assert reply.outcome == "fail"
    assert reply.detail == {"pointer": "/cases/0/name", "message": "must be a method name"}


class BrokenScanner:
    """Raises on whatever holds one of ``on`` (on everything when empty)."""

    def __init__(self, *on: str) -> None:
        self.on = on

    def __call__(self, text: str) -> str | None:
        if not self.on or any(word in text for word in self.on):
            raise RuntimeError("scanner blew up")
        return None


def test_scanner_that_raises_counts_as_a_hit(tmp_path):
    guard = make_guard(tmp_path, scanner=BrokenScanner("gates"))  # raises on the backend's answers
    assert guard.call("write-spec", {**WHY, "target": VETS, "spec": SPEC}).outcome == "ok"
    assert guard.call("render", {**WHY, "target": VETS}).outcome == "ok"
    reply = guard.call("validate", {**WHY, "target": VETS})
    assert reply.outcome == "ok" and reply.detail == WITHHELD
    reply = guard.call("run", {**WHY, "target": VETS})
    assert reply.outcome == "ok" and reply.detail == WITHHELD
    assert guard.passed_targets() == [VETS]  # the state did not drift from the reply


def test_scanner_that_raises_on_the_call_text_rejects_the_call(tmp_path):
    backend = FakeBackend(TARGETS)
    guard = make_guard(tmp_path, backend, scanner=BrokenScanner())
    reply = guard.call("write-spec", {**WHY, "target": VETS, "spec": SPEC})
    assert reply.outcome == "rejected"
    assert reply.detail == {"error": "call rejected: secret-like content in reason, alternatives, spec"}
    assert backend.calls == [("facts", None)]
    record = read_log(tmp_path)[-1]
    assert (record["target"], record["reason"], record["alternatives"]) == (VETS, None, None)


# ------------------------------------------- secret-like text written by the agent

def rejected_for(field: str) -> dict:
    return {"error": f"call rejected: secret-like content in {field}"}


def assert_rejected_untouched(tmp_path: Path, backend: FakeBackend, reply, field: str, calls: int) -> dict:
    """The call was refused for ``field`` before the backend or the state saw
    it; returns its log record."""
    assert reply.outcome == "rejected"
    assert reply.detail == rejected_for(field)
    assert_marker_nowhere(tmp_path, reply)
    assert backend.calls == [("facts", None)]  # only the guard's own read of the target list
    state = read_state(tmp_path)
    assert state["tool_calls"] == calls  # the call is counted, nothing else moved
    assert state["finished"] is None
    assert all(target == {"spec_version": 0, "rendered_version": 0, "validated_version": 0, "runs": 0,
                          "probes": 0, "last_run": None, "deferred": False, "spec": None}
               for target in state["targets"].values())
    record = read_log(tmp_path)[-1]
    assert (record["outcome"], record["detail"], record["rejection"]) == (
        "rejected", None, rejected_for(field)["error"])
    return record


def test_reason_with_secret_is_rejected_before_the_backend(tmp_path):
    backend = FakeBackend(TARGETS)
    guard = make_guard(tmp_path, backend, scanner=scan)
    reply = guard.call("probe-sut", {"target": VETS, "method": "GET", "path": "/stats/vets",
                                     "reason": f"the snapshot says {MARKER}",
                                     "alternatives": WHY["alternatives"]})
    record = assert_rejected_untouched(tmp_path, backend, reply, "reason", 1)
    assert (record["tool"], record["target"]) == ("probe-sut", VETS)
    assert record["reason"] is None
    assert record["alternatives"] == WHY["alternatives"]  # the other fields as usual


def test_alternatives_with_secret_is_rejected_before_the_backend(tmp_path):
    backend = FakeBackend(TARGETS)
    guard = make_guard(tmp_path, backend, scanner=scan)
    reply = guard.call("facts", {"reason": WHY["reason"], "alternatives": f"could send {MARKER}"})
    record = assert_rejected_untouched(tmp_path, backend, reply, "alternatives", 1)
    assert record["reason"] == WHY["reason"]
    assert record["alternatives"] is None

    reply = guard.call("facts", {"reason": MARKER, "alternatives": f"or {MARKER}"})
    assert reply.detail == rejected_for("reason, alternatives")
    record = assert_rejected_untouched(tmp_path, backend, reply, "reason, alternatives", 2)
    assert record["reason"] is None and record["alternatives"] is None


def test_spec_with_secret_is_rejected_and_never_stored(tmp_path):
    backend = FakeBackend(TARGETS)
    guard = make_guard(tmp_path, backend, scanner=scan)
    as_value = {"cases": [{"name": "happyPath_code200", "expected_status": 200,
                           "headers": [{"name": "X-Api-Key", "value": MARKER}]}]}
    as_key = {"cases": [{"name": "happyPath_code200", "expected_status": 200, MARKER: 1}]}
    quoted = {"cases": [{"name": 'a"' + MARKER, "expected_status": 200}]}
    for calls, (tool, spec) in enumerate([("write-spec", as_value), ("edit-spec", as_value),
                                          ("write-spec", as_key), ("edit-spec", quoted)], 1):
        reply = guard.call(tool, {**WHY, "target": VETS, "spec": spec})
        record = assert_rejected_untouched(tmp_path, backend, reply, "spec", calls)
        # reason and alternatives are kept; the spec is never a field of the log
        assert (record["tool"], record["reason"], record["alternatives"]) == (
            tool, WHY["reason"], WHY["alternatives"])
        assert set(record) == {"ts", "tool", "target", "reason", "alternatives", "outcome", "detail",
                               "rejection"}

    # A spec that was stored stays when a later edit is refused.
    assert guard.call("write-spec", {**WHY, "target": VETS, "spec": SPEC}).outcome == "ok"
    reply = guard.call("edit-spec", {**WHY, "target": VETS, "spec": as_value})
    assert reply.outcome == "rejected" and reply.detail == rejected_for("spec")
    assert_marker_nowhere(tmp_path, reply)
    target_state = read_state(tmp_path)["targets"][VETS]
    assert (target_state["spec"], target_state["spec_version"]) == (SPEC, 1)
    assert backend.count("check_spec") == 1


def test_no_log_line_holds_a_spec(tmp_path):
    guard = make_guard(tmp_path)
    spec = {"cases": [{"name": "onlyInTheSpec_code200", "expected_status": 200}]}
    assert guard.call("write-spec", {**WHY, "target": VETS, "spec": spec}).outcome == "ok"
    assert guard.call("edit-spec", {**WHY, "target": VETS, "spec": spec}).outcome == "ok"
    assert "onlyInTheSpec_code200" not in (tmp_path / "guard-calls.jsonl").read_text(encoding="utf-8")
    assert read_state(tmp_path)["targets"][VETS]["spec"] == spec  # the state file is where it lives


def test_defer_with_secret_in_reason_does_not_reach_the_backlog(tmp_path):
    backend = FakeBackend(TARGETS)
    guard = make_guard(tmp_path, backend, scanner=scan)
    reply = guard.call("defer", {"target": VETS, "reason": f"needs the token {MARKER}",
                                 "alternatives": WHY["alternatives"]})
    assert_rejected_untouched(tmp_path, backend, reply, "reason", 1)
    assert backend.deferred == [] and backend.count("defer") == 0
    assert "defer" in guard.allowed_tools(VETS)  # still open

    assert guard.call("defer", {**WHY, "target": VETS}).outcome == "ok"
    assert backend.deferred == [(VETS, WHY["reason"])]


def test_unknown_target_text_is_not_recorded(tmp_path):
    backend = FakeBackend(TARGETS)
    guard = make_guard(tmp_path, backend, scanner=scan)
    for calls, unknown in enumerate([f"GET /stats/{MARKER}", "GET /stats/unknown"], 1):
        reply = guard.call("render", {**WHY, "target": unknown})
        assert reply.outcome == "rejected" and reply.unmet == ("target_selected",)
        assert_marker_nowhere(tmp_path, reply)
        assert unknown not in (tmp_path / "guard-calls.jsonl").read_text(encoding="utf-8")
        assert unknown not in (tmp_path / "guard-state.json").read_text(encoding="utf-8")
        record = read_log(tmp_path)[-1]
        assert record["target"] is None and record["reason"] == WHY["reason"]
        assert set(read_state(tmp_path)["targets"]) == set(TARGETS)
    assert backend.calls == [("facts", None)]


def test_secret_in_other_agent_text_is_not_recorded(tmp_path):
    """Tool name, argument names: text of the agent that a rejection could quote."""
    backend = FakeBackend(TARGETS)
    guard = make_guard(tmp_path, backend, scanner=scan)
    calls = [
        (MARKER, dict(WHY)),                                       # tool name
        ("facts", {**WHY, MARKER: "x"}),                           # unknown argument name
        ("facts", {"reason": {"x": MARKER}, "alternatives": "none"}),  # reason that is no text
        ("write-spec", {**WHY, "target": 7, "spec": {"k": MARKER}}),   # refused for its shape first
        ("facts", [MARKER]),                                       # arguments that are no object
    ]
    for tool, args in calls:
        reply = guard.call(tool, args)
        assert reply.outcome == "rejected" and reply.detail["error"]
        assert_marker_nowhere(tmp_path, reply)
    assert backend.calls == [("facts", None)]

    # After finish the call is refused for that, and its reason is still not recorded.
    done = make_guard(tmp_path / "done", FakeBackend([]), scanner=scan)
    assert done.call("finish", {**WHY, "status": "success"}).outcome == "ok"
    reply = done.call("facts", {"reason": MARKER, "alternatives": "none"})
    assert reply.outcome == "rejected" and "finished" in reply.detail["error"]
    assert_marker_nowhere(tmp_path / "done", reply)
    assert read_log(tmp_path / "done")[-1]["reason"] is None


# -------------------------------------------------- no token-shaped literals

TOKEN_SHAPED = re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16}|sk-[A-Za-z0-9]{20,}|xox[bap]-")


def test_no_token_shaped_literal_in_declarative_sources():
    """A fake secret in a test is assembled at run time, never written out."""
    repo = Path(__file__).resolve().parents[2]
    hits = []
    for folder in (repo / "tests" / "declarative", repo / "src" / "agentic_bbtg" / "declarative"):
        for path in sorted(folder.rglob("*.py")):
            for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if TOKEN_SHAPED.search(line):
                    hits.append(f"{path.relative_to(repo)}:{number}")  # the place, never the text
    assert hits == []


# --------------------------------- a new rendering or validation starts over (D-31)


class FailingRenderBackend(FakeBackend):
    """``render`` answers a tool failure while ``render_fails`` is set."""

    render_fails = False

    def render(self, target, spec):
        if self.render_fails:
            with self._invoked("render", target):
                return ToolResult(False, {"error": "render refused"})
        return super().render(target, spec)


def passed_once(guard: Guard, target: str = VETS) -> None:
    ready_to_run(guard, target)
    assert guard.call("run", {**WHY, "target": target}).outcome == "ok"
    assert guard.passed_targets() == [target]


def test_req037_render_again_invalidates_validation_and_pass(tmp_path):
    backend = FakeBackend([VETS])
    guard = make_guard(tmp_path, backend)
    passed_once(guard)

    assert guard.call("render", {**WHY, "target": VETS}).outcome == "ok"
    state = read_state(tmp_path)["targets"][VETS]
    assert (state["spec_version"], state["rendered_version"], state["validated_version"]) == (1, 1, 0)
    assert state["last_run"] is None
    assert guard.passed_targets() == []
    assert "run" not in guard.allowed_tools(VETS) and "validate" in guard.allowed_tools(VETS)

    reply = guard.call("run", {**WHY, "target": VETS})
    assert reply.outcome == "rejected" and reply.unmet == ("validated_current",)
    assert read_state(tmp_path)["targets"][VETS]["runs"] == 1   # no run was spent
    assert backend.count("run", VETS) == 1                      # the gates did not start
    finish = guard.call("finish", {**WHY, "status": "success"})
    assert finish.outcome == "rejected"

    # validating and running the new rendering makes it pass again
    assert guard.call("validate", {**WHY, "target": VETS}).outcome == "ok"
    assert guard.passed_targets() == []
    assert guard.call("run", {**WHY, "target": VETS}).outcome == "ok"
    assert guard.passed_targets() == [VETS]
    assert guard.call("finish", {**WHY, "status": "success"}).outcome == "ok"


def test_req037_failed_validate_invalidates_validation_and_pass(tmp_path):
    ok, failed = ToolResult(True, {"gates": "validated"}), ToolResult(False, {"gate": "compile"})
    backend = FakeBackend([VETS], validate_results={VETS: [ok, failed, ok]})
    guard = make_guard(tmp_path, backend)
    passed_once(guard)

    assert guard.call("validate", {**WHY, "target": VETS}).outcome == "fail"
    state = read_state(tmp_path)["targets"][VETS]
    assert state["validated_version"] == 0 and state["last_run"] is None
    assert guard.passed_targets() == []
    reply = guard.call("run", {**WHY, "target": VETS})
    assert reply.outcome == "rejected" and reply.unmet == ("validated_current",)
    assert backend.count("run", VETS) == 1
    assert guard.call("finish", {**WHY, "status": "success"}).outcome == "rejected"

    # a validation that passes again is not a run that passed
    assert guard.call("validate", {**WHY, "target": VETS}).outcome == "ok"
    assert read_state(tmp_path)["targets"][VETS]["validated_version"] == 1
    assert guard.passed_targets() == []
    assert guard.call("finish", {**WHY, "status": "success"}).outcome == "rejected"


def test_req037_validate_again_needs_a_new_run(tmp_path):
    guard = make_guard(tmp_path, FakeBackend([VETS]))
    passed_once(guard)

    assert guard.call("validate", {**WHY, "target": VETS}).outcome == "ok"
    assert read_state(tmp_path)["targets"][VETS]["last_run"] is None
    assert guard.passed_targets() == []          # the pass was of the validation before
    assert guard.call("run", {**WHY, "target": VETS}).outcome == "ok"
    assert guard.passed_targets() == [VETS]


def test_req037_failed_render_leaves_nothing_rendered_validated_or_passed(tmp_path):
    backend = FailingRenderBackend([VETS])
    guard = make_guard(tmp_path, backend)
    passed_once(guard)

    backend.render_fails = True
    assert guard.call("render", {**WHY, "target": VETS}).outcome == "fail"
    state = read_state(tmp_path)["targets"][VETS]
    assert (state["spec_version"], state["rendered_version"], state["validated_version"]) == (1, 0, 0)
    assert state["last_run"] is None
    assert guard.passed_targets() == []
    reply = guard.call("validate", {**WHY, "target": VETS})
    assert reply.outcome == "rejected" and reply.unmet == ("rendered_current",)
    reply = guard.call("run", {**WHY, "target": VETS})
    assert reply.outcome == "rejected" and reply.unmet == ("validated_current",)
    assert backend.count("run", VETS) == 1


def test_req037_render_or_validate_that_raises_leaves_no_pass(tmp_path):
    backend = RaisingBackend([VETS], broken=set())
    guard = make_guard(tmp_path, backend)
    passed_once(guard)

    backend.broken = {"render"}
    assert guard.call("render", {**WHY, "target": VETS}).outcome == "fail"
    state = read_state(tmp_path)["targets"][VETS]
    assert (state["rendered_version"], state["validated_version"], state["last_run"]) == (0, 0, None)
    assert guard.passed_targets() == []


# ------------------------------------ a policy cannot take a condition away (D-32)


def policy_without(tool_name: str, *removed: str):
    """The default policy as an object whose ``tool_name`` lacks ``removed``:
    what a loader that did not check would hand to the guard."""
    import dataclasses
    policy = load_policy(None, Limits(runs_per_target=2, probes_per_target=2, tool_calls_per_run=80))
    tools = tuple(dataclasses.replace(tool, when=tuple(c for c in tool.when if c not in removed))
                  if tool.name == tool_name else tool for tool in policy.tools)
    return dataclasses.replace(policy, tools=tools)


def guard_with(tmp_path: Path, policy, backend: FakeBackend) -> Guard:
    return Guard(policy, backend, state_path=tmp_path / "guard-state.json",
                 log_path=tmp_path / "guard-calls.jsonl")


def test_req036_guard_keeps_the_run_limit_without_the_policy_condition(tmp_path):
    failed = ToolResult(False, {"gate": "green"})
    backend = FakeBackend([VETS], run_results={VETS: [failed, failed, failed]})
    guard = guard_with(tmp_path, policy_without("run", "under_attempt_limit"), backend)
    ready_to_run(guard)
    assert guard.call("run", {**WHY, "target": VETS}).outcome == "fail"
    assert guard.call("run", {**WHY, "target": VETS}).outcome == "fail"

    reply = guard.call("run", {**WHY, "target": VETS})        # the limit is 2
    assert reply.outcome == "rejected" and reply.unmet == ("under_attempt_limit",)
    assert backend.count("run", VETS) == 2
    assert "run" not in guard.allowed_tools(VETS)


def test_req036_guard_keeps_the_probe_limit_without_the_policy_condition(tmp_path):
    backend = FakeBackend([VETS])
    guard = guard_with(tmp_path, policy_without("probe-sut", "under_probe_limit"), backend)
    probe = {**WHY, "target": VETS, "method": "GET", "path": "/stats/vets"}
    assert guard.call("probe-sut", probe).outcome == "ok"
    assert guard.call("probe-sut", probe).outcome == "ok"

    reply = guard.call("probe-sut", probe)                    # the limit is 2
    assert reply.outcome == "rejected" and reply.unmet == ("under_probe_limit",)
    assert len(backend.probes) == 2


def test_req036_guard_keeps_the_order_conditions_without_the_policy_conditions(tmp_path):
    backend = FakeBackend([VETS])
    policy = policy_without("run", "validated_current")
    policy = type(policy)(**{**vars(policy), "tools": tuple(
        type(tool)(**{**vars(tool), "when": ()}) if tool.name in ("render", "validate") else tool
        for tool in policy.tools)})
    guard = guard_with(tmp_path, policy, backend)

    assert guard.call("render", {**WHY, "target": VETS}).unmet == ("has_spec",)
    assert guard.call("validate", {**WHY, "target": VETS}).unmet == ("rendered_current",)
    assert guard.call("run", {**WHY, "target": VETS}).unmet == ("validated_current",)
    assert [name for name, _ in backend.calls if name != "facts"] == []


DEFAULT_POLICY_FILE = Path(__file__).resolve().parents[2] / "src/agentic_bbtg/declarative/policy.yaml"
POLICY_GUIDE = Path(__file__).resolve().parents[2] / "docs/declarative/policy.md"
MANDATORY = {
    "probe-sut": ("target_selected", "under_probe_limit"), "write-spec": ("target_selected",),
    "edit-spec": ("has_spec",), "render": ("has_spec",), "validate": ("rendered_current",),
    "run": ("validated_current", "under_attempt_limit"), "defer": ("target_selected",),
}


def policy_file(tmp_path: Path, change) -> Path:
    import yaml
    document = yaml.safe_load(DEFAULT_POLICY_FILE.read_text(encoding="utf-8"))
    change({tool["name"]: tool for tool in document["tools"]})
    path = tmp_path / "policy.yaml"
    path.write_text(yaml.safe_dump(document, allow_unicode=True, sort_keys=False), encoding="utf-8")
    return path


def test_req036_policy_that_omits_a_mandatory_condition_is_refused(tmp_path):
    import pytest
    from agentic_bbtg.declarative.policy import MANDATORY_CONDITIONS, PolicyError

    assert {name: tuple(conditions) for name, conditions in MANDATORY_CONDITIONS.items()
            if conditions} == MANDATORY
    for tool_name, conditions in MANDATORY.items():
        for condition in conditions:
            def drop(tools, tool_name=tool_name, condition=condition):
                tools[tool_name]["when"] = [c for c in tools[tool_name]["when"] if c != condition]
            with pytest.raises(PolicyError) as refused:
                load_policy(policy_file(tmp_path, drop), LIMITS)
            assert repr(tool_name) in str(refused.value) and condition in str(refused.value)

    def no_when(tools):
        del tools["run"]["when"]
    with pytest.raises(PolicyError) as refused:
        load_policy(policy_file(tmp_path, no_when), LIMITS)
    assert "'run'" in str(refused.value) and "validated_current" in str(refused.value)


def test_req036_policy_may_add_known_conditions(tmp_path):
    def tighten(tools):
        tools["render"]["when"] = ["has_spec", "under_attempt_limit"]
        tools["facts"]["when"] = []
    policy = load_policy(policy_file(tmp_path, tighten), LIMITS)
    assert {tool.name: tool.when for tool in policy.tools}["render"] == ("has_spec",
                                                                         "under_attempt_limit")
    load_policy(None, LIMITS)   # the packaged policy has every mandatory condition


def test_req036_example_policy_of_the_guide_loads(tmp_path):
    blocks = re.findall(r"```yaml\n(.*?)```", POLICY_GUIDE.read_text(encoding="utf-8"), re.DOTALL)
    examples = [block for block in blocks if block.lstrip().startswith("goal:")]
    assert len(examples) == 1
    path = tmp_path / "example.yaml"
    path.write_text(examples[0], encoding="utf-8")
    policy = load_policy(path, LIMITS)
    assert policy.limits.runs_per_target == 2 and policy.limits.tool_calls_per_run == 40
    assert "probe-sut" not in {tool.name for tool in policy.tools}


# ------------------------------------------------------------------ the tool-call limit (D-39)

def limited_guard(tmp_path: Path, backend: FakeBackend | None = None, tool_calls: int = 3) -> Guard:
    limits = Limits(runs_per_target=3, probes_per_target=5, tool_calls_per_run=tool_calls)
    return Guard(load_policy(None, limits), backend or FakeBackend(TARGETS),
                 state_path=tmp_path / "guard-state.json", log_path=tmp_path / "guard-calls.jsonl")


def use_up_calls(guard: Guard, so_far: int, limit: int) -> None:
    for _ in range(limit - so_far):
        assert guard.call("facts", dict(WHY)).outcome == "ok"


def test_req040_finish_stopped_is_accepted_at_the_tool_call_limit_with_open_targets(tmp_path):
    """REQ-040: nothing passed, both targets open, the limit is reached."""
    backend = FakeBackend(TARGETS)
    guard = limited_guard(tmp_path, backend)
    use_up_calls(guard, 0, 3)
    calls_before = list(backend.calls)

    refused = guard.call("defer", {**WHY, "target": VETS})
    assert refused.outcome == "rejected"
    assert refused.detail["error"] == ("tool call limit reached (3 per run); "
                                       "only finish with status stopped is accepted")
    for status in ("success", "partial"):
        reply = guard.call("finish", {**WHY, "status": status})
        assert reply.outcome == "rejected", status
        assert "only finish with status stopped is accepted" in reply.detail["error"], status
    assert backend.calls == calls_before

    reply = guard.call("finish", {**WHY, "status": "stopped"})
    assert reply.outcome == "ok" and reply.detail == {"status": "stopped", "passed": []}
    state = read_state(tmp_path)
    assert state["finished"] == "stopped" and state["finished_at_limit"] is True
    assert guard.call("facts", dict(WHY)).outcome == "rejected"


def test_req040_finish_partial_is_accepted_at_the_tool_call_limit_when_a_target_passed(tmp_path):
    guard = limited_guard(tmp_path, tool_calls=6)
    passed_once(guard)                       # four calls: VETS passed, PETS is open
    use_up_calls(guard, 4, 6)

    refused = guard.call("facts", dict(WHY))
    assert refused.detail["error"] == ("tool call limit reached (6 per run); "
                                       "only finish with status partial is accepted")
    assert guard.call("finish", {**WHY, "status": "stopped"}).outcome == "rejected"
    assert guard.call("finish", {**WHY, "status": "success"}).outcome == "rejected"
    reply = guard.call("finish", {**WHY, "status": "partial"})
    assert reply.outcome == "ok" and reply.detail["passed"] == [VETS]
    assert read_state(tmp_path)["finished_at_limit"] is True
    assert guard.passed_targets() == [VETS]


def test_req040_success_at_the_tool_call_limit_keeps_its_rule(tmp_path):
    guard = limited_guard(tmp_path, tool_calls=8)
    passed_once(guard, VETS)
    ready_to_run(guard, PETS)
    assert guard.call("run", {**WHY, "target": PETS}).outcome == "ok"   # eight calls: everything passed
    refused = guard.call("facts", dict(WHY))
    assert refused.detail["error"] == ("tool call limit reached (8 per run); "
                                       "only finish with status success or partial is accepted")
    assert guard.call("finish", {**WHY, "status": "success"}).outcome == "ok"


def test_req040_under_the_limit_open_targets_still_block_partial_and_stopped(tmp_path):
    guard = limited_guard(tmp_path, tool_calls=3)
    use_up_calls(guard, 0, 2)
    reply = guard.call("finish", {**WHY, "status": "stopped"})   # call 3: the limit is not passed yet
    assert reply.outcome == "rejected" and "still open" in reply.detail["error"]
    assert read_state(tmp_path)["finished"] is None
    assert guard.call("finish", {**WHY, "status": "stopped"}).outcome == "ok"   # call 4
    assert read_state(tmp_path)["finished_at_limit"] is True


def test_finish_within_the_limit_is_not_marked_as_at_the_limit(tmp_path):
    guard = make_guard(tmp_path)
    for target in TARGETS:
        assert guard.call("defer", {**WHY, "target": target}).outcome == "ok"
    assert guard.call("finish", {**WHY, "status": "stopped"}).outcome == "ok"
    assert read_state(tmp_path)["finished_at_limit"] is False


def test_rejections_over_the_tool_call_limit_stop_being_logged_after_twenty(tmp_path):
    from agentic_bbtg.declarative import guard as guard_module
    backend = FakeBackend(TARGETS)
    guard = limited_guard(tmp_path, backend)
    use_up_calls(guard, 0, 3)
    calls_before = list(backend.calls)
    kept = guard_module.MAX_LOGGED_OVER_LIMIT
    assert kept == 20
    for _ in range(kept + 15):
        assert guard.call("facts", dict(WHY)).outcome == "rejected"

    log = read_log(tmp_path)
    assert len(log) == 3 + kept + 1
    assert all(line["rejection"].startswith("tool call limit reached") for line in log[3:])
    assert all(guard_module.NOT_RECORDED_NOTE not in line["rejection"] for line in log[3:-1])
    assert log[-1]["rejection"].endswith(guard_module.NOT_RECORDED_NOTE)
    assert read_state(tmp_path)["tool_calls"] == 3 + kept + 15      # still counted
    assert backend.calls == calls_before

    # an accepted finish is always on record, and what follows it is not
    assert guard.call("finish", {**WHY, "status": "stopped"}).outcome == "ok"
    assert guard.call("facts", dict(WHY)).outcome == "rejected"
    log = read_log(tmp_path)
    assert len(log) == 3 + kept + 2 and (log[-1]["tool"], log[-1]["outcome"]) == ("finish", "ok")


# ------------------------------------------------------------------ the session is over (D-40)

def test_req041_call_after_shut_is_rejected_unrecorded_and_uncounted(tmp_path):
    backend = FakeBackend(TARGETS)
    guard = make_guard(tmp_path, backend)
    assert guard.call("facts", dict(WHY)).outcome == "ok"
    calls_before = list(backend.calls)
    guard.shut()
    reply = guard.call("facts", dict(WHY))
    assert (reply.outcome, reply.detail, reply.unmet) == ("rejected", {"error": "session is over"}, ())
    assert backend.calls == calls_before
    assert len(read_log(tmp_path)) == 1 and read_state(tmp_path)["tool_calls"] == 1


def test_passed_targets_with_a_timeout_does_not_wait_for_a_call_in_flight(tmp_path):
    import threading
    import time

    import pytest

    from agentic_bbtg.declarative.guard import GuardBusy

    release, entered = threading.Event(), threading.Event()

    class Stuck(FakeBackend):
        def render(self, target, spec):
            entered.set()
            release.wait(30)
            return super().render(target, spec)

    guard = make_guard(tmp_path, Stuck(TARGETS))
    assert guard.call("write-spec", {**WHY, "target": VETS, "spec": SPEC}).outcome == "ok"
    thread = threading.Thread(target=guard.call, args=("render", {**WHY, "target": VETS}))
    thread.start()
    try:
        assert entered.wait(10)
        started = time.monotonic()
        with pytest.raises(GuardBusy):
            guard.passed_targets(timeout=0.1)
        assert time.monotonic() - started < 2
    finally:
        release.set()
        thread.join(10)
    assert guard.passed_targets(timeout=0.1) == []


# ------------------------------------------------------------------ a call that cannot be recorded (D-41)

BROKEN = "guard is broken: could not record a call"


def assert_broken(tmp_path: Path, guard: Guard, backend: FakeBackend, reply) -> None:
    assert reply.outcome == "fail" and reply.detail == {"error": "guard could not record the call"}
    assert guard.broken == "could not record a call"
    assert guard.passed_targets() == []
    calls_before = list(backend.calls)
    state_before = (tmp_path / "guard-state.json").read_bytes()
    log_before = (tmp_path / "guard-calls.jsonl").read_bytes()
    for tool, args in (("facts", dict(WHY)), ("finish", {**WHY, "status": "success"}),
                       ("run", {**WHY, "target": VETS})):
        later = guard.call(tool, args)
        assert later.outcome == "rejected" and later.detail == {"error": BROKEN}, tool
    assert backend.calls == calls_before
    assert (tmp_path / "guard-state.json").read_bytes() == state_before
    assert (tmp_path / "guard-calls.jsonl").read_bytes() == log_before


def test_req042_state_save_failure_after_a_passing_run_reports_no_pass(tmp_path, monkeypatch):
    from agentic_bbtg.declarative import guard as guard_module
    backend = FakeBackend(TARGETS)
    guard = make_guard(tmp_path, backend)
    ready_to_run(guard)
    assert guard.broken is None

    def no_space(path, state):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(guard_module, "save_state", no_space)
    reply = guard.call("run", {**WHY, "target": VETS})
    monkeypatch.undo()
    assert backend.count("run", VETS) == 1
    assert_broken(tmp_path, guard, backend, reply)
    # the evidence was written before the state: the run is in the call log
    assert [line["tool"] for line in read_log(tmp_path)][-1] == "run"
    assert read_state(tmp_path)["targets"][VETS]["last_run"] is None


def test_req042_log_append_failure_after_a_passing_run_reports_no_pass(tmp_path, monkeypatch):
    backend = FakeBackend(TARGETS)
    guard = make_guard(tmp_path, backend)
    ready_to_run(guard)

    def no_log(*args, **kwargs):
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(guard, "_append_log", no_log)
    reply = guard.call("run", {**WHY, "target": VETS})
    monkeypatch.undo()
    assert backend.count("run", VETS) == 1
    assert_broken(tmp_path, guard, backend, reply)
    # no evidence, so no state either: on disk the run never happened
    assert [line["tool"] for line in read_log(tmp_path)][-1] == "validate"
    assert read_state(tmp_path)["targets"][VETS]["runs"] == 0


def test_allowed_tools_is_empty_once_the_guard_is_broken_or_shut(tmp_path):
    guard = make_guard(tmp_path)
    assert "facts" in guard.allowed_tools(None)
    guard.shut()
    assert guard.allowed_tools(None) == frozenset()
