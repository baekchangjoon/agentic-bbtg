"""Guard-level acceptance tests (REQ-001, 003-018, 029).

Black-box: every test goes through ``load_policy``, ``Guard.call``,
``Guard.allowed_tools``, ``Guard.passed_targets`` and the files at
``state_path`` / ``log_path``. No LLM, docker or network.

Assumptions these tests pin (the plan leaves them open):
- Tool arguments: ``reason`` and ``alternatives`` are strings; target tools
  take ``target``; ``write-spec`` / ``edit-spec`` take ``spec`` (object);
  ``probe-sut`` takes ``method`` and ``path`` (``headers`` optional);
  ``finish`` takes ``status``.
- The guard learns the target list from ``backend.facts()["targets"]``.
- State file: ``{"tool_calls", "finished", "targets": {<target>: {"spec_version", ...}}}``.
- ``probe-sut`` replies carry ``detail["status"]`` and ``detail["body"]``.
- Policy YAML ``limits`` uses the ``Limits`` field names.
"""
from __future__ import annotations

import dataclasses
import json
import threading
from importlib import resources
from pathlib import Path

import pytest
import yaml

from agentic_bbtg.declarative.backend import SpecError, ToolResult
from agentic_bbtg.declarative.guard import Guard
from agentic_bbtg.declarative.policy import Limits, PolicyError, load_policy

from .fakes import FakeBackend

VETS = "GET /stats/vets"
PETS = "GET /stats/owners/{ownerId}/pets"
TARGETS = [VETS, PETS]
LIMITS = Limits(runs_per_target=3, probes_per_target=5, tool_calls_per_run=80)

SPEC = {"cases": [{"name": "happyPath_code200", "expected_status": 200}]}
SPEC_EDITED = {"cases": [{"name": "errorPath_code404", "expected_status": 404}]}

GUARD_TOOLS = {"facts", "probe-sut", "write-spec", "edit-spec", "render",
               "validate", "run", "defer", "finish"}
# Design 4.2, column `when`. `finish` is governed by status rules, not `when`.
WHEN_TABLE = {
    "facts": set(),
    "probe-sut": {"target_selected", "under_probe_limit"},
    "write-spec": {"target_selected"},
    "edit-spec": {"has_spec"},
    "render": {"has_spec"},
    "validate": {"rendered_current"},
    "run": {"validated_current", "under_attempt_limit"},
    "defer": {"target_selected"},
}
RUN_FAILURE = ToolResult(False, {"gate": "green", "failures": [
    {"case": "non_numeric_owner_id", "expected_status": 400, "actual_status": 404}]})


# ------------------------------------------------------------------ helpers

class Harness:
    """One guard over a FakeBackend, with its state and log files."""

    def __init__(self, tmp_path: Path, backend: FakeBackend | None = None, *,
                 facts_first: bool = True, **guard_kwargs):
        tmp_path.mkdir(parents=True, exist_ok=True)
        self.backend = backend or FakeBackend(TARGETS)
        self.state_path = tmp_path / "guard-state.json"
        self.log_path = tmp_path / "guard-calls.jsonl"
        self.guard = Guard(load_policy(None, LIMITS), self.backend,
                           state_path=self.state_path, log_path=self.log_path, **guard_kwargs)
        if facts_first:
            assert call(self.guard, "facts").outcome == "ok"

    def state(self) -> dict:
        return json.loads(self.state_path.read_text(encoding="utf-8"))

    def spec_version(self, target: str) -> int:
        return self.state()["targets"].get(target, {}).get("spec_version", 0)

    def log(self) -> list[dict]:
        lines = self.log_path.read_text(encoding="utf-8").splitlines()
        return [json.loads(line) for line in lines if line.strip()]


def call(guard: Guard, tool: str, target: str | None = None, **extra):
    """Call a guard tool with a reason and alternatives filled in."""
    args = {"reason": f"need {tool} now", "alternatives": "considered the other tools"}
    if target is not None:
        args["target"] = target
    args.update(extra)
    return guard.call(tool, args)


def advance(guard: Guard, target: str, *tools: str, spec: dict = SPEC) -> None:
    """Call the given tools in order on one target; each must be allowed and succeed."""
    for tool in tools:
        extra = {"spec": spec} if tool in ("write-spec", "edit-spec") else {}
        reply = call(guard, tool, target, **extra)
        assert reply.outcome == "ok", (tool, target, reply)


def pass_target(guard: Guard, target: str) -> None:
    advance(guard, target, "write-spec", "render", "validate", "run")


def exhaust_runs(harness: Harness, target: str) -> None:
    """Spend all three runs of a target on failures (backend must fail them)."""
    advance(harness.guard, target, "write-spec", "render", "validate")
    for _ in range(LIMITS.runs_per_target):
        assert call(harness.guard, "run", target).outcome == "fail"


def default_policy_document() -> dict:
    text = resources.files("agentic_bbtg.declarative").joinpath("policy.yaml").read_text(encoding="utf-8")
    return yaml.safe_load(text)


def write_policy(tmp_path: Path, name: str, **top_level) -> Path:
    """Write a copy of the default policy with extra top-level keys."""
    document = default_policy_document()
    document.update(top_level)
    path = tmp_path / name
    path.write_text(yaml.safe_dump(document, allow_unicode=True, sort_keys=False), encoding="utf-8")
    return path


def field_names(value) -> set[str]:
    if dataclasses.is_dataclass(value):
        return {field.name for field in dataclasses.fields(value)}
    return set(getattr(value, "_fields", ()))


# -------------------------------------------------------------------- policy

def test_req001_policy_has_no_order(tmp_path):
    """REQ-001: 정책 파일에 순서가 없다."""
    document = default_policy_document()
    assert {"goal", "constraints", "preferences", "tools"} <= set(document)
    assert set(document) <= {"goal", "constraints", "preferences", "tools", "limits"}

    policy = load_policy(None, LIMITS)
    assert field_names(policy) == {"goal", "constraints", "preferences", "tools", "limits"}
    assert isinstance(policy.goal, str) and policy.goal.strip()
    assert {tool.name for tool in policy.tools} == GUARD_TOOLS
    when_by_tool = {tool.name: set(tool.when) for tool in policy.tools}
    for tool, conditions in WHEN_TABLE.items():
        assert when_by_tool[tool] == conditions, tool

    # Control: an unchanged copy loads, so the rejections below are about the added key.
    load_policy(write_policy(tmp_path, "copy.yaml"), LIMITS)
    for key in ("steps", "order"):
        with pytest.raises(PolicyError):
            load_policy(write_policy(tmp_path, f"{key}.yaml", **{key: ["facts", "write-spec", "render"]}), LIMITS)

    # An ordering key on a single tool is outside the schema as well.
    tools = default_policy_document()["tools"]
    first_tool = tools[0] if isinstance(tools, list) else next(iter(tools.values()))
    first_tool["after"] = "render"
    with pytest.raises(PolicyError):
        load_policy(write_policy(tmp_path, "tool-after.yaml", tools=tools), LIMITS)


def test_req003_policy_only_tightens(tmp_path):
    """REQ-003: 정책 파일은 조직 정책보다 엄격하게만 바꾼다."""
    default_limits = load_policy(None, LIMITS).limits
    assert (default_limits.runs_per_target, default_limits.probes_per_target,
            default_limits.tool_calls_per_run) == (3, 5, 80)

    tightened = load_policy(write_policy(tmp_path, "tight.yaml", limits={"runs_per_target": 2}), LIMITS)
    assert tightened.limits.runs_per_target == 2
    assert tightened.limits.probes_per_target == 5
    assert tightened.limits.tool_calls_per_run == 80

    with pytest.raises(PolicyError):
        load_policy(write_policy(tmp_path, "loose.yaml", limits={"runs_per_target": 5}), LIMITS)


# ------------------------------------------------------- conditions and state

def test_req004_unmet_condition_rejected(tmp_path):
    """REQ-004: 도구 조건이 거짓이면 거부한다."""
    harness = Harness(tmp_path)
    guard, backend = harness.guard, harness.backend

    reply = call(guard, "render", VETS)  # no spec yet
    assert reply.outcome == "rejected" and "has_spec" in reply.unmet
    assert backend.count("render") == 0

    advance(guard, VETS, "write-spec", "render", "edit-spec")  # edited, not rendered again
    reply = call(guard, "validate", VETS)
    assert reply.outcome == "rejected" and "rendered_current" in reply.unmet
    assert backend.count("validate") == 0

    advance(guard, VETS, "render")  # rendered, not validated
    reply = call(guard, "run", VETS)
    assert reply.outcome == "rejected" and "validated_current" in reply.unmet
    assert backend.count("run") == 0


def test_req005_allowed_tools_follow_state(tmp_path):
    """REQ-005: 사실과 상태가 다르면 허용 도구가 달라진다."""
    # Expected sets, derived from the `when` table (design 4.2) and the conditions
    # (design 4.4) with fresh limits. `finish` is left out of the comparison:
    # it has no `when`; its availability depends on the status argument.
    #   no spec           : facts, probe-sut, write-spec, defer
    #   rendered current  : the above + edit-spec, render, validate
    #   validated current : the above + run
    always = {"facts", "probe-sut", "write-spec", "defer"}
    expected = {
        "no spec": always,
        "rendered current": always | {"edit-spec", "render", "validate"},
        "validated current": always | {"edit-spec", "render", "validate", "run"},
    }
    guard = Harness(tmp_path).guard

    def allowed(target: str) -> frozenset[str]:
        return frozenset(guard.allowed_tools(target)) - {"finish"}

    seen = {"no spec": allowed(PETS)}
    advance(guard, PETS, "write-spec", "render")
    seen["rendered current"] = allowed(PETS)
    advance(guard, PETS, "validate")
    seen["validated current"] = allowed(PETS)

    for state, tools in expected.items():
        assert seen[state] == tools, state
    assert len(set(seen.values())) == 3
    # State is per target: the untouched target is still in the first state.
    assert allowed(VETS) == expected["no spec"]


def test_req006_reason_and_alternatives_required(tmp_path):
    """REQ-006: 사유와 대안이 없으면 거부한다."""
    harness = Harness(tmp_path)
    complete = {"target": VETS, "spec": SPEC, "reason": "first spec", "alternatives": "probe first"}
    broken_calls = {
        "empty reason": {**complete, "reason": ""},
        "blank reason": {**complete, "reason": " \n\t"},
        "blank alternatives": {**complete, "alternatives": "   "},
        "empty alternatives": {**complete, "alternatives": ""},
        "missing reason": {key: value for key, value in complete.items() if key != "reason"},
        "missing alternatives": {key: value for key, value in complete.items() if key != "alternatives"},
    }
    for label, args in broken_calls.items():
        assert harness.guard.call("write-spec", args).outcome == "rejected", label
    assert harness.backend.count("check_spec") == 0
    assert harness.spec_version(VETS) == 0

    assert harness.guard.call("write-spec", complete).outcome == "ok"


# -------------------------------------------------------------------- limits

def test_req007_run_limit(tmp_path):
    """REQ-007: 대상당 `run` 상한."""
    passed = ToolResult(True, {"gates": "passed"})
    backend = FakeBackend(TARGETS, run_results={VETS: [RUN_FAILURE, passed, RUN_FAILURE]})
    harness = Harness(tmp_path, backend)
    advance(harness.guard, VETS, "write-spec", "render", "validate")

    outcomes = [call(harness.guard, "run", VETS).outcome for _ in range(LIMITS.runs_per_target)]
    assert outcomes == ["fail", "ok", "fail"]  # every run counts, passed or not

    reply = call(harness.guard, "run", VETS)
    assert reply.outcome == "rejected" and "under_attempt_limit" in reply.unmet
    assert backend.count("run", VETS) == LIMITS.runs_per_target


def test_req008_probe_limit(tmp_path):
    """REQ-008: 대상당 `probe-sut` 상한."""
    harness = Harness(tmp_path)
    for _ in range(LIMITS.probes_per_target):
        assert call(harness.guard, "probe-sut", VETS, method="GET", path="/stats/vets").outcome == "ok"

    reply = call(harness.guard, "probe-sut", VETS, method="GET", path="/stats/vets")
    assert reply.outcome == "rejected" and "under_probe_limit" in reply.unmet
    assert harness.backend.count("probe") == LIMITS.probes_per_target
    # The limit is per target.
    assert call(harness.guard, "probe-sut", PETS, method="GET", path="/stats/owners/1/pets").outcome == "ok"


def test_req009_tool_call_limit(tmp_path):
    """REQ-009: 실행당 도구 호출 상한."""
    harness = Harness(tmp_path)  # the harness already made call 1 (`facts`)
    advance(harness.guard, VETS, "defer")
    advance(harness.guard, PETS, "defer")  # `finish stopped` is now a valid finish
    for number in range(4, LIMITS.tool_calls_per_run + 1):
        assert call(harness.guard, "facts").outcome == "ok", number
    facts_before = harness.backend.count("facts")

    assert call(harness.guard, "facts").outcome == "rejected"
    assert harness.backend.count("facts") == facts_before
    assert call(harness.guard, "finish", status="stopped").outcome == "ok"


# ------------------------------------------------------------ targets, probe

def test_req010_unknown_or_deferred_target_rejected(tmp_path):
    """REQ-010: 목록 밖 대상은 거부한다."""
    harness = Harness(tmp_path)
    guard, backend = harness.guard, harness.backend

    for unknown in ("GET /stats/unknown", "POST /stats/vets", ""):
        assert call(guard, "write-spec", unknown, spec=SPEC).outcome == "rejected", unknown
    assert backend.count("check_spec") == 0

    advance(guard, VETS, "write-spec")  # `render` would be allowed here
    reply = call(guard, "defer", VETS, reason="endpoint needs seeded data we cannot create")
    assert reply.outcome == "ok"
    assert backend.deferred == [(VETS, "endpoint needs seeded data we cannot create")]

    assert call(guard, "render", VETS).outcome == "rejected"
    assert backend.count("render") == 0
    advance(guard, PETS, "write-spec", "render")  # the other target is unaffected


def test_req011_probe_is_read_only(tmp_path):
    """REQ-011: `probe-sut`는 읽기 요청만 보낸다."""
    long_body = "".join(f"{number:07d}," for number in range(1000))  # 8000 characters
    backend = FakeBackend(TARGETS, probe_response=ToolResult(
        True, {"status": 404, "headers": {"Content-Type": "text/plain"}, "body": long_body}))
    harness = Harness(tmp_path, backend)
    guard = harness.guard

    refused = {
        "POST": {"method": "POST", "path": "/stats/vets"},
        "DELETE": {"method": "DELETE", "path": "/stats/vets"},
        "absolute URL": {"method": "GET", "path": "http://other-host.example/stats/vets"},
        "scheme-relative URL": {"method": "GET", "path": "//other-host.example/stats/vets"},
        "relative path": {"method": "GET", "path": "stats/vets"},
    }
    for label, request in refused.items():
        assert call(guard, "probe-sut", VETS, **request).outcome == "rejected", label
    assert backend.count("probe") == 0

    reply = call(guard, "probe-sut", PETS, method="GET", path="/stats/owners/abc/pets")
    assert reply.outcome == "ok"
    assert reply.detail["status"] == 404
    body = reply.detail["body"]
    assert 0 < len(body) <= 4000 and body.startswith(long_body[:1000])
    assert backend.probes[-1][:3] == (PETS, "GET", "/stats/owners/abc/pets")

    assert call(guard, "probe-sut", PETS, method="HEAD", path="/stats/owners/1/pets").outcome == "ok"
    assert backend.count("probe") == 2


def test_req029_probe_response_secret_scanned(tmp_path):
    """REQ-029: `probe-sut` 응답은 비밀값 검사를 거친다."""
    # Assembled at run time and shaped like no vendor's token: only the scanner
    # below makes it a secret.
    secret = "FAKE-SECRET-" + "0" * 24
    body = json.dumps({"owner": "George", "apiToken": secret})

    def backend_with_secret() -> FakeBackend:
        return FakeBackend(TARGETS, probe_response=ToolResult(True, {"status": 200, "headers": {}, "body": body}))

    flagged = Harness(tmp_path / "flagged", backend_with_secret(),
                      scanner=lambda text: "token" if secret in text else None)
    reply = call(flagged.guard, "probe-sut", VETS, method="GET", path="/stats/vets")
    assert reply.outcome == "fail"
    assert reply.detail == {"error": "response withheld: secret-like content"}
    assert secret not in json.dumps(reply.detail) and secret not in "".join(reply.unmet)
    assert secret not in flagged.log_path.read_text(encoding="utf-8")
    assert secret not in flagged.state_path.read_text(encoding="utf-8")
    assert flagged.backend.count("probe") == 1  # the request was sent; only the body is withheld

    # Control: without a scanner hit the same body reaches the caller.
    clean = Harness(tmp_path / "clean", backend_with_secret())
    reply = call(clean.guard, "probe-sut", VETS, method="GET", path="/stats/vets")
    assert reply.outcome == "ok" and reply.detail["body"] == body


# ---------------------------------------------------------------- spec, run

def test_req012_spec_schema_checked(tmp_path):
    """REQ-012: spec은 스키마를 통과해야 저장된다."""
    backend = FakeBackend(TARGETS, spec_errors={
        VETS: [SpecError("/cases/0/expected_status", "expected integer, got string")]})
    harness = Harness(tmp_path, backend)
    guard = harness.guard

    reply = call(guard, "write-spec", VETS, spec={"cases": [{"name": "bad", "expected_status": "200"}]})
    assert reply.outcome == "fail"
    assert reply.detail["pointer"] == "/cases/0/expected_status"
    assert reply.detail["message"] == "expected integer, got string"
    assert harness.spec_version(VETS) == 0
    rejected = call(guard, "render", VETS)  # nothing was stored
    assert rejected.outcome == "rejected" and "has_spec" in rejected.unmet

    advance(guard, VETS, "write-spec", "render")
    assert harness.spec_version(VETS) == 1
    assert call(guard, "edit-spec", VETS, spec=SPEC_EDITED).outcome == "ok"
    assert harness.spec_version(VETS) == 2
    reply = call(guard, "validate", VETS)
    assert reply.outcome == "rejected" and "rendered_current" in reply.unmet

    advance(guard, VETS, "render")  # the stored spec is the edited one
    assert backend.rendered[-1] == (VETS, SPEC_EDITED)


def test_req013_run_failure_reports_expected_vs_actual(tmp_path):
    """REQ-013: `run` 실패는 기대값 대 실제값을 돌려준다."""
    harness = Harness(tmp_path, FakeBackend(TARGETS, run_results={PETS: [RUN_FAILURE]}))
    advance(harness.guard, PETS, "write-spec", "render", "validate")

    reply = call(harness.guard, "run", PETS)
    assert reply.outcome == "fail"
    assert reply.detail["failures"] == [
        {"case": "non_numeric_owner_id", "expected_status": 400, "actual_status": 404}]
    assert harness.guard.passed_targets() == []


# -------------------------------------------------------------------- finish

def test_req014_finish_success_conditions(tmp_path):
    """REQ-014: `finish success` 조건."""
    guard = Harness(tmp_path).guard

    pass_target(guard, VETS)  # one of two passed
    assert guard.passed_targets() == [VETS]
    assert call(guard, "finish", status="success").outcome == "rejected"

    pass_target(guard, PETS)
    advance(guard, VETS, "edit-spec", spec=SPEC_EDITED)  # passed, then edited
    assert guard.passed_targets() == [PETS]
    assert call(guard, "finish", status="success").outcome == "rejected"

    advance(guard, VETS, "render", "validate", "run")  # every target passes its current spec
    assert sorted(guard.passed_targets()) == sorted(TARGETS)
    assert call(guard, "finish", status="success").outcome == "ok"


def test_req015_finish_partial_and_stopped_conditions(tmp_path):
    """REQ-015: `finish partial`·`stopped` 조건."""
    guard = Harness(tmp_path / "deferred").guard
    # Nothing passed, runs left, nothing deferred.
    for status in ("partial", "stopped"):
        assert call(guard, "finish", status=status).outcome == "rejected", status
    pass_target(guard, VETS)  # the other target still has runs left and is not deferred
    for status in ("partial", "stopped"):
        assert call(guard, "finish", status=status).outcome == "rejected", status
    advance(guard, PETS, "defer")
    assert call(guard, "finish", status="stopped").outcome == "rejected"  # a target passed
    assert call(guard, "finish", status="partial").outcome == "ok"

    # A target that used up its runs counts like a deferred one.
    failing = FakeBackend(TARGETS, run_results={PETS: [RUN_FAILURE] * LIMITS.runs_per_target})
    harness = Harness(tmp_path / "exhausted", failing)
    exhaust_runs(harness, PETS)
    assert call(harness.guard, "finish", status="stopped").outcome == "rejected"  # VETS is still open
    advance(harness.guard, VETS, "defer")
    assert call(harness.guard, "finish", status="partial").outcome == "rejected"  # nothing passed
    assert call(harness.guard, "finish", status="stopped").outcome == "ok"


def test_req016_calls_after_finish_rejected(tmp_path):
    """REQ-016: 종료 뒤 호출은 거부한다."""
    harness = Harness(tmp_path)
    guard, backend = harness.guard, harness.backend
    pass_target(guard, VETS)
    advance(guard, PETS, "defer")
    assert call(guard, "finish", status="partial").outcome == "ok"
    assert harness.state()["finished"]
    calls_before = list(backend.calls)

    assert call(guard, "facts").outcome == "rejected"
    assert call(guard, "write-spec", VETS, spec=SPEC_EDITED).outcome == "rejected"
    assert call(guard, "run", VETS).outcome == "rejected"
    assert call(guard, "finish", status="partial").outcome == "rejected"
    assert backend.calls == calls_before
    assert guard.passed_targets() == [VETS]


# ------------------------------------------------------ records, concurrency

def test_req017_every_call_recorded(tmp_path):
    """REQ-017: 모든 호출을 기록한다."""
    backend = FakeBackend(TARGETS, spec_errors={VETS: [SpecError("/cases", "must not be empty")]})
    harness = Harness(tmp_path, backend, facts_first=False)  # the first call is part of the test
    guard = harness.guard

    sent = [
        ("facts", {"reason": "see the targets", "alternatives": "read the controller first"}),
        ("write-spec", {"target": VETS, "spec": {"cases": []},
                        "reason": "start with an empty case list", "alternatives": "probe before writing"}),
        ("render", {"target": PETS, "reason": "try rendering", "alternatives": "write the spec first"}),
    ]
    assert [guard.call(tool, args).outcome for tool, args in sent] == ["ok", "fail", "rejected"]

    records = harness.log()
    assert len(records) == 3
    fields = {"ts", "tool", "target", "reason", "alternatives", "outcome", "detail", "rejection"}
    for record, (tool, args) in zip(records, sent):
        assert fields <= set(record), tool
        assert record["tool"] == tool
        assert record["target"] == args.get("target")
        assert record["reason"] == args["reason"]
        assert record["alternatives"] == args["alternatives"]
    assert [record["outcome"] for record in records] == ["ok", "fail", "rejected"]
    assert not records[0]["rejection"] and not records[1]["rejection"]
    assert "has_spec" in json.dumps(records[2]["rejection"])
    assert harness.state()["tool_calls"] == 3  # rejected calls count too


def test_req018_concurrent_calls_serialized(tmp_path):
    """REQ-018: 동시 호출을 직렬로 처리한다."""
    pairs = 20
    harness = Harness(tmp_path, FakeBackend(TARGETS, delay=0.002))
    advance(harness.guard, PETS, "write-spec")  # spec_version 1
    barrier = threading.Barrier(2 * pairs)
    replies: list[tuple[str, object]] = []
    errors: list[BaseException] = []

    def worker(tool: str, number: int) -> None:
        extra = {"spec": {"cases": [{"name": f"case_{number}", "expected_status": 200}]}} \
            if tool == "edit-spec" else {}
        try:
            barrier.wait(timeout=10)
            replies.append((tool, call(harness.guard, tool, PETS, **extra)))
        except BaseException as error:  # noqa: BLE001 - reported through the assertion below
            errors.append(error)

    threads = [threading.Thread(target=worker, args=(tool, number))
               for number in range(pairs) for tool in ("edit-spec", "render")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert not any(thread.is_alive() for thread in threads)
    assert errors == []
    assert len(replies) == 2 * pairs
    assert all(reply.outcome == "ok" for _, reply in replies)  # `has_spec` holds throughout
    edits_allowed = sum(1 for tool, reply in replies if tool == "edit-spec" and reply.outcome == "ok")
    assert edits_allowed == pairs

    state = harness.state()  # parses: the file is not torn
    target_state = state["targets"][PETS]
    assert target_state["spec_version"] == 1 + edits_allowed
    assert 0 < target_state["rendered_version"] <= target_state["spec_version"]
    assert state["tool_calls"] == 2 + 2 * pairs  # facts, write-spec, then the 40
    assert len(harness.log()) == 2 + 2 * pairs
    assert harness.backend.max_in_flight == 1  # the backend never saw two calls at once
