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
