"""``run_declarative``'s own decisions (plan Task 8; REQ-019, REQ-025, REQ-026, REQ-028).

Without a pipeline run: the session is a function the test gives, the guard and
its server are real, the tools are ``FakeBackend`` and the run (``_Run``) is a
double that writes down what it is asked to do, in order. The whole command, out
of process, is ``test_at_e2e.py``.
"""

from __future__ import annotations

import copy
import json
import socket
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

import test_gates as tg
from agentic_bbtg import pipeline, schemas
from agentic_bbtg.budget import CapReached
from agentic_bbtg.declarative import run as run_mod
from agentic_bbtg.declarative.backend import ToolResult
from agentic_bbtg.declarative.guard import Guard
from agentic_bbtg.declarative.policy import Limits, load_policy
from agentic_bbtg.declarative.run import (Decision, SessionOutcome, ToolUpdateLog, build_prompt,
                                          decide, exit_status, finish_session, read_call_log)
from agentic_bbtg.declarative.session import SessionResult
from agentic_bbtg.declarative.state import GuardState, TargetState
from agentic_bbtg.guardrails import secrets
from agentic_bbtg.runners.base import RunnerTransportError

from .fakes import FakeBackend
from .test_at_e2e import GUARD_TOOLS, ORDERED_TOOLS

A, B = "POST /owners/{id}/pets", "PUT /owners/{id}"
WHY = {"reason": "the next thing", "alternatives": "not doing it"}
HEAD = "a" * 40


def policy(**limits):
    return load_policy(None, Limits(**{"runs_per_target": 3, "probes_per_target": 5,
                                       "tool_calls_per_run": 80, **limits}))


def ended(status="ended", *, reason="", tool_calls=0, seconds=1.0, credits=0.5, prompts=1):
    return SessionResult(status, reason, prompts, credits, seconds, tool_calls)


# ------------------------------------------------------------------ doubles


class Backend(FakeBackend):
    """``FakeBackend`` with what the finishing code reads from the real backend."""

    def __init__(self, targets, *, slow_run=None, **kw):
        super().__init__(targets, **kw)
        self.slow_run = slow_run or {}      # target -> seconds its run takes
        self.deferred = {}
        self.passed = {}                    # target -> time its passing run ended
        self.run_ended = {}
        self.cleaned = False
        self.trees = []                     # what leftover_trees() reports

    def render(self, target, spec):
        self.passed.pop(target, None)
        return super().render(target, spec)

    def run(self, target):
        time.sleep(self.slow_run.get(target, 0))
        result = super().run(target)
        self.run_ended[target] = time.monotonic()
        if result.ok:
            self.passed[target] = self.run_ended[target]
        else:
            self.passed.pop(target, None)
        return result

    def defer(self, target, reason):
        self.calls.append(("defer", target))
        self.deferred[target] = reason

    def passed_head(self, target):
        return HEAD if target in self.passed else None

    def passed_time(self, target):
        return self.passed.get(target)

    def gate_entries(self):
        return None, []

    def cleanup(self):
        self.cleaned = True

    def leftover_trees(self):
        return list(self.trees)


class Budget:
    def __init__(self, refuse=None):
        self.refuse = refuse
        self.prompts = 0
        self.settled = []
        self.estimates = []

    def before_prompt(self, estimate, cancel=None):
        self.estimates.append(dict(estimate))
        if self.refuse is not None:
            return self.refuse
        self.prompts += 1
        return SimpleNamespace(ledger_reservations=())

    def after_prompt(self, turn):
        self.settled.append(turn)

    def summary(self):
        return {"caps": {"seconds": 1800.0}, "totals": {"seconds": 100.0}}

    def check_time(self):
        return None


class Run:
    """What ``run.py`` uses of ``pipeline._Run``; ``events`` is the order of it."""

    def __init__(self, tmp_path: Path, scanner: secrets.Scanner | None = None, budget=None):
        values = copy.deepcopy(tg.DEFAULTS)
        values["declarative"].update({"session_timeout_sec": 600})
        self.values = values
        self.run_id, self.head, self.trigger = "run-1", "b" * 40, "pr"
        self.unit, self.retries = "credits", 2
        self.env = {"PATH": "/usr/bin:/bin"}
        self.snapshot_dir = tmp_path / "snapshot"
        self.snapshot_dir.mkdir()
        self.scanner = scanner or secrets.Scanner()
        self.budget = budget or Budget()
        self.events: list[tuple] = []
        self.backlog_add: list[dict] = []
        self.backlog_clear: set = set()
        self.gates_entries: list[dict] = []
        self.gates_settings = None
        self.environment_problems: list[str] = []
        self.artifacts = SimpleNamespace(write_json=self._write_json)
        self.written: dict[str, dict] = {}

    def clock(self):
        return datetime.now(timezone.utc)

    def per_prompt_estimate(self):
        return 2.0

    def approval(self, kind):
        return "auto"

    def on_note(self, note):
        self.events.append(("note", note))

    def on_block(self, material):
        self.events.append(("block", material.get("kind")))

    def progress(self, step, target, status, detail=""):
        self.events.append(("progress", step, target, status, time.monotonic()))

    def record(self, kind, result, **body):
        self.events.append(("record", kind, result))
        return "rec"

    def defer(self, kind, target, reason):
        self.backlog_add.append({"target": target, "kind": kind, "reason": reason})

    def commit_passed(self, target, head):
        self.events.append(("commit", target, head, time.monotonic()))

    def write_gates(self):
        self.events.append(("gates",))

    def _write_json(self, name, doc):
        schemas.validate(name, json.loads(json.dumps(doc)))
        self.written[name] = doc
        self.events.append(("artifact", name))

    # -- what a test reads -----------------------------------------------------------

    def kinds(self) -> list[str]:
        return [e[0] if e[0] != "progress" else f"progress:{e[1]}:{e[3]}" for e in self.events]

    def commits(self) -> list[str]:
        return [e[1] for e in self.events if e[0] == "commit"]

    def reasons(self) -> dict[str, str]:
        return {b["target"]: b["reason"] for b in self.backlog_add}

    def records(self, kind: str) -> list[str]:
        return [e[2] for e in self.events if e[0] == "record" and e[1] == kind]


def call(socket_path, tool, target=None, **arguments) -> dict:
    """One guard call as the MCP proxy makes it: a request line, a reply line."""
    args = {**WHY, **arguments}
    if target is not None:
        args["target"] = target
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.connect(str(socket_path))
        connection.sendall(json.dumps({"tool": tool, "args": args}).encode() + b"\n")
        data = b""
        while not data.endswith(b"\n"):
            chunk = connection.recv(65536)
            if not chunk:
                break
            data += chunk
    return json.loads(data)


def socket_of(profile: dict) -> str:
    args = profile["mcpServers"]["bbtg-guard"]["args"]
    return args[args.index("--socket") + 1]


def through_run(path, target) -> list[dict]:
    return [call(path, "write-spec", target, spec={"cases": []}), call(path, "render", target),
            call(path, "validate", target), call(path, "run", target)]


def drive(tmp_path, script, *, backend=None, run=None, pol=None, targets=(A, B)):
    """``_session`` then ``finish_session`` with ``script(socket_path, kwargs)``
    as the agent session. Returns (run, backend, outcome, timed_out)."""
    run = run or Run(tmp_path)
    backend = backend or Backend(targets)
    pol = pol or policy()
    guard_dir = tmp_path / "state" / "guard"
    state_path, log_path = guard_dir / "state.json", guard_dir / "calls.jsonl"
    guard = Guard(pol, backend, state_path=state_path, log_path=log_path,
                  scanner=run.scanner.find)

    def session_runner(**kw):
        return script(socket_of(kw["profile"]), kw)

    outcome = run_mod._session(run, pol, guard, guard_dir, len(targets), session_runner)
    if outcome is None:
        return run, backend, None, False
    timed_out = finish_session(run, outcome, guard, backend, list(targets),
                               pol.limits.runs_per_target, state_path, log_path,
                               tool_call_limit=pol.limits.tool_calls_per_run)
    return run, backend, outcome, timed_out


# ------------------------------------------------------------------ the prompt


def test_prompt_is_the_policy_and_names_no_order():
    pol = policy()
    prompt = build_prompt(pol)
    assert ORDERED_TOOLS.search(prompt) is None, ORDERED_TOOLS.search(prompt).group(0)
    assert pol.goal.strip() in prompt
    for item in pol.constraints:
        assert item["rule"].strip() in prompt
    for text in pol.preferences:
        assert text in prompt
    for tool in pol.tools:
        assert f"- {tool.name}: {tool.does.strip()}" in prompt
        for condition in tool.when:
            assert condition in prompt
    assert {tool.name for tool in pol.tools} == set(GUARD_TOOLS)
    for said in ("reason", "alternatives", "unmet", "facts", "finish", "response withheld"):
        assert said in prompt
    assert "JSON" not in prompt.replace("슬롯 JSON", "")   # no "answer with JSON" suffix


def test_prompt_follows_the_policy_file(tmp_path):
    import yaml
    document = yaml.safe_load((Path(run_mod.__file__).with_name("policy.yaml")).read_text("utf-8"))
    document["goal"] = "다른 목표 문장"
    document["tools"] = [t for t in document["tools"] if t["name"] != "probe-sut"]
    path = tmp_path / "policy.yaml"
    path.write_text(yaml.safe_dump(document, allow_unicode=True), "utf-8")
    prompt = build_prompt(load_policy(path, Limits(3, 5, 80)))
    assert "다른 목표 문장" in prompt and "- probe-sut:" not in prompt


# ------------------------------------------------------------------ decide


def state_of(**targets) -> GuardState:
    return GuardState(targets={name: TargetState(**fields) for name, fields in targets.items()})


def test_decide_commits_what_the_guard_passed_and_names_every_other_reason():
    state = state_of(**{A: {"runs": 1}, B: {"runs": 3}, "C": {"deferred": True}, "D": {"runs": 1}})
    decision = decide(SessionOutcome(ended(tool_calls=5), received=5), [A, B, "C", "D", "E"],
                      [A], state, 3)
    assert decision.commit == [A]
    assert decision.backlog == {B: "attempts-exhausted", "C": "agent-deferred", "D": "failed",
                                "E": "failed"}
    assert decision.violation is None and decision.environment is None and not decision.timed_out


def test_decide_time_limit_gives_cap_to_what_was_not_finished():
    outcome = SessionOutcome(ended("cancelled", reason="session passed 12s", seconds=12.3),
                             timeout_sec=12.0)
    decision = decide(outcome, [A, B, "C"], [A], state_of(**{"C": {"deferred": True}}), 3)
    assert decision.timed_out and decision.commit == [A]
    assert decision.backlog == {B: "cap", "C": "agent-deferred"}

    # cancelled, but not by the time limit: nothing of a cap
    early = SessionOutcome(ended("cancelled", reason="the session was cancelled", seconds=3.0),
                           timeout_sec=12.0)
    decision = decide(early, [A, B], [A], state_of(), 3)
    assert not decision.timed_out and decision.backlog == {B: "failed"}


def test_decide_violation_throws_everything_away():
    outcome = SessionOutcome(ended("violation", reason="execute tool run without asking"),
                             received=5, blocks=1)
    decision = decide(outcome, [A, B], [A, B], state_of(), 3)
    assert decision.commit == []
    assert decision.backlog == {A: "guardrail", B: "guardrail"}
    assert "execute" in decision.violation and decision.environment is None


def test_decide_more_reported_guard_calls_than_received_is_a_violation():
    outcome = SessionOutcome(ended(tool_calls=6), received=5)
    decision = decide(outcome, [A, B], [A], state_of(), 3)
    assert decision.commit == []
    assert decision.backlog == {A: "guardrail", B: "guardrail"}
    assert decision.violation.startswith("unmatched guard call reports")
    assert "6" in decision.violation and "5" in decision.violation

    # the other way round is fine: the runtime need not report every call
    fine = decide(SessionOutcome(ended(tool_calls=3), received=5), [A, B], [A], state_of(), 3)
    assert fine.violation is None and fine.commit == [A]


def test_decide_call_still_running_commits_nothing():
    outcome = SessionOutcome(ended(tool_calls=2), drained=False, received=2)
    decision = decide(outcome, [A, B], [A], state_of(**{B: {"deferred": True}}), 3)
    assert decision.commit == []
    assert decision.backlog == {A: "failed", B: "failed"}
    assert "still running" in decision.environment


def test_decide_runner_failure_and_profile_mismatch_are_environment_problems():
    failed = decide(SessionOutcome(None, error="RunnerTransportError: agent died"), [A, B], [A],
                    state_of(), 3)
    assert failed.commit == [] and failed.backlog == {A: "failed", B: "failed"}
    assert "agent died" in failed.environment

    why = "agent mode is kiro_default, expected agentic-bbtg-guard"
    mismatch = decide(SessionOutcome(ended("profile-mismatch", reason=why, prompts=0)), [A], [],
                      state_of(), 3)
    assert mismatch.commit == [] and mismatch.backlog == {A: "failed"}
    assert "kiro_default" in mismatch.environment and "agentic-bbtg-guard" in mismatch.environment


def test_req039_decide_accepted_finish_then_time_limit_is_a_normal_end():
    """D-34: the agent finished (the guard accepted it) and then did not end its
    session; the time limit that cut it is not what ended the run."""
    state = state_of(**{A: {"runs": 1}, B: {"runs": 3}, "C": {"deferred": True}, "D": {"runs": 1}})
    state.finished = "partial"
    cut = SessionOutcome(ended("cancelled", reason="session passed 12s", seconds=12.3,
                               tool_calls=6), received=6, timeout_sec=12.0)
    decision = decide(cut, [A, B, "C", "D"], [A], state, 3)
    assert not decision.timed_out
    assert decision.violation is None and decision.environment is None
    assert decision.commit == [A]
    assert decision.backlog == {B: "attempts-exhausted", "C": "agent-deferred", "D": "failed"}
    assert "cap" not in decision.backlog.values()
    assert exit_status(decision.timed_out, False, False) == ("done", pipeline.EXIT_OK)

    # the same cut without an accepted finish is the time limit's doing
    state.finished = None
    decision = decide(cut, [A, B, "C", "D"], [A], state, 3)
    assert decision.timed_out and decision.backlog["D"] == "cap"
    assert exit_status(decision.timed_out, False, False) == ("stopped", pipeline.EXIT_CAP)

    # a state that cannot be read is no accepted finish
    assert decide(cut, [A], [], None, 3).timed_out


def test_decide_cancelled_session_gets_no_allowance_for_unmatched_reports():
    """D-44 (supersedes D-35): one report the guard never got is a violation,
    whatever the session's status."""
    def cut(reported, received):
        return SessionOutcome(ended("cancelled", reason="session passed 12s", seconds=12.3,
                                    tool_calls=reported), received=received, timeout_sec=12.0)

    assert not hasattr(run_mod, "CANCELLED_REPORT_TOLERANCE")
    for reported in (6, 7):
        over = decide(cut(reported, 5), [A, B], [A], state_of(), 3)
        assert over.commit == [] and over.backlog == {A: "guardrail", B: "guardrail"}
        assert over.violation.startswith("unmatched guard call reports")
        assert str(reported) in over.violation and "5" in over.violation
        assert not over.timed_out
        assert cut(reported, 5).unmatched_reports == reported - 5

    even = decide(cut(5, 5), [A, B], [A], state_of(), 3)
    assert even.violation is None and even.commit == [A] and even.timed_out

    strict = SessionOutcome(ended(tool_calls=6), received=5)
    assert strict.unmatched_reports == 1
    assert decide(strict, [A, B], [A], state_of(), 3).violation is not None


def test_req040_decide_finish_at_the_tool_call_limit_gives_cap_to_open_targets():
    """D-39: the guard accepted a finish only because the tool-call limit was
    reached; what it left open was cut by the limit, not tried and failed."""
    state = state_of(**{A: {"runs": 1}, B: {"runs": 1}, "C": {"deferred": True}, "D": {"runs": 3},
                        "E": {}})
    state.finished, state.finished_at_limit = "partial", True
    decision = decide(SessionOutcome(ended(tool_calls=9), received=9), [A, B, "C", "D", "E"], [A],
                      state, 3)
    assert decision.commit == [A]
    assert decision.backlog == {B: "cap", "C": "agent-deferred", "D": "attempts-exhausted",
                                "E": "cap"}
    assert decision.call_limit and not decision.timed_out
    assert decision.violation is None and decision.environment is None
    assert "cap" not in pipeline.BACKLOG_ATTEMPT_REASONS

    # the same finish within the limit: an open target cannot be there, and is `failed` if it is
    state.finished_at_limit = False
    decision = decide(SessionOutcome(ended(tool_calls=9), received=9), [A, B], [A], state, 3)
    assert decision.backlog == {B: "failed"} and not decision.call_limit

    # nothing left open: no cap to speak of
    state.finished_at_limit = True
    decision = decide(SessionOutcome(ended(tool_calls=9), received=9), [A, "C"], [A], state, 3)
    assert decision.backlog == {"C": "agent-deferred"} and not decision.call_limit


def test_decide_a_guard_problem_commits_nothing():
    outcome = SessionOutcome(ended(tool_calls=2), received=2)
    decision = decide(outcome, [A, B], [A], state_of(**{B: {"deferred": True}}), 3,
                      problem="the guard could not record a call; nothing is committed")
    assert decision.commit == [] and decision.backlog == {A: "failed", B: "failed"}
    assert "could not record" in decision.environment and not decision.timed_out


@pytest.mark.parametrize("timed_out, cap_stopped, environment, expected", [
    (False, False, False, ("done", pipeline.EXIT_OK)),
    (True, False, False, ("stopped", pipeline.EXIT_CAP)),
    (False, True, False, ("stopped", pipeline.EXIT_CAP)),
    (False, False, True, ("environment", pipeline.EXIT_ENVIRONMENT)),
    (True, True, True, ("environment", pipeline.EXIT_ENVIRONMENT)),
])
def test_exit_status(timed_out, cap_stopped, environment, expected):
    assert exit_status(timed_out, cap_stopped, environment) == expected
    assert (pipeline.EXIT_OK, pipeline.EXIT_ENVIRONMENT, pipeline.EXIT_CAP) == (0, 4, 5)


def test_host_mode_is_checked_from_the_configuration():
    values = copy.deepcopy(tg.DEFAULTS)
    assert "host mode only" in run_mod._host_mode_problem(values)        # allow_host_agent unset
    values["containers"]["allow_host_agent"] = True
    values["containers"]["agent_image"] = ""
    assert run_mod._host_mode_problem(values) is None
    values["containers"]["agent_image"] = "example/agent@sha256:" + "0" * 64
    assert "host mode only" in run_mod._host_mode_problem(values)
    values["containers"]["agent_image"] = ""
    values["runtime"]["default"] = "local-http"
    assert "host mode only" in run_mod._host_mode_problem(values)


# ------------------------------------------------------------------ session and finishing


def test_finishing_order_after_a_normal_session(tmp_path):
    def script(path, kw):
        assert call(path, "facts")["outcome"] == "ok"
        assert [r["outcome"] for r in through_run(path, A)] == ["ok"] * 4
        assert call(path, "defer", B, reason="no contract for it")["outcome"] == "ok"
        assert call(path, "finish", status="partial")["outcome"] == "ok"
        return ended(tool_calls=7)

    run, backend, outcome, timed_out = drive(tmp_path, script)
    assert not timed_out and outcome.received == 7 and outcome.drained
    assert run.commits() == [A]
    assert run.backlog_add == [{"target": B, "kind": "generate", "reason": "agent-deferred",
                                "note": "no contract for it"}]
    assert run.backlog_clear == {("generate", A)}
    assert run.environment_problems == []
    # the session's one prompt was reserved before and settled after the session
    assert run.budget.prompts == 1 and len(run.budget.settled) == 1
    assert run.budget.settled[0].usage.credits == 0.5 and not run.budget.settled[0].cancelled
    assert run.budget.estimates == [{"credits": 2.0 * 3 * 2}]
    # order: session summary, backlog queue, commit, its record, then the call log
    order = run.kinds()
    assert order.index("progress:declarative-session:done") \
        < order.index("progress:generate:backlogged") < order.index("commit") \
        < order.index("artifact")
    assert order[-1] == "artifact" and run.records("generate") == [f"generated: {A}, gates passed"]
    calls = run.written["guard-calls"]["calls"]
    assert [(c["tool"], c["target"]) for c in calls] == [
        ("facts", None), ("write-spec", A), ("render", A), ("validate", A), ("run", A),
        ("defer", B), ("finish", None)]
    # the socket directory is gone
    assert not Path(Run.last_socket).parent.exists()


@pytest.fixture(autouse=True)
def _keep_socket_path(monkeypatch):
    """Remember the guard server's socket path on the run double (for cleanup checks)."""
    real = run_mod.proxy_command

    def proxy_command(socket_path, tools_file, *args, **kw):
        Run.last_socket = str(socket_path)
        return real(socket_path, tools_file, *args, **kw)

    monkeypatch.setattr(run_mod, "proxy_command", proxy_command)
    yield
    Run.last_socket = None


def test_session_is_given_the_guard_profile_the_prompt_and_the_time_limit(tmp_path):
    seen = {}

    def script(path, kw):
        seen.update(kw)
        return ended()

    run, backend, outcome, _ = drive(tmp_path, script)
    assert seen["command"] == ["kiro-cli", "acp", "--agent", "agentic-bbtg-guard"]
    assert seen["guard_tools"] == list(GUARD_TOOLS)
    assert seen["prompt"] == build_prompt(policy())
    assert seen["snapshot_dir"] == run.snapshot_dir
    assert seen["timeout_sec"] == 600.0 == outcome.timeout_sec
    assert isinstance(seen["on_tool_update"], ToolUpdateLog)
    tools_file = Path(seen["profile"]["mcpServers"]["bbtg-guard"]["args"][-1])
    assert [t["name"] for t in json.loads(tools_file.read_text("utf-8"))] == list(GUARD_TOOLS)
    assert run.snapshot_dir not in tools_file.parents
    # nothing was done: both targets wait, nothing is committed, exit stays 0
    assert run.commits() == [] and run.reasons() == {A: "failed", B: "failed"}
    assert run.environment_problems == []


def test_time_limit_is_the_shortest_of_session_run_and_lease(tmp_path):
    run = Run(tmp_path)
    free = SimpleNamespace(ledger_reservations=())
    assert run_mod._session_timeout(run, free) == 600.0
    run.budget.summary = lambda: {"caps": {"seconds": 300.0}, "totals": {"seconds": 250.0}}
    assert run_mod._session_timeout(run, free) == 50.0
    soon = run.clock().replace(microsecond=0)
    from datetime import timedelta
    held = SimpleNamespace(ledger_reservations=(SimpleNamespace(
        expires_at=soon + timedelta(seconds=20)),))
    assert 15.0 < run_mod._session_timeout(run, held) <= 18.0
    run.budget.summary = lambda: {"caps": {"seconds": 300.0}, "totals": {"seconds": 400.0}}
    assert run_mod._session_timeout(run, free) == 1.0


def test_session_cut_during_run_commits_nothing_half_done(tmp_path):
    """Review Focus 5: A passed; B's run is still going when the time limit ends
    the session. Finishing starts after that run has ended; A is committed, B is not."""
    backend = Backend((A, B), slow_run={B: 1.2})
    late = {}

    def script(path, kw):
        assert [r["outcome"] for r in through_run(path, A)] == ["ok"] * 4
        for tool, extra in (("write-spec", {"spec": {"cases": []}}), ("render", {}),
                            ("validate", {})):
            assert call(path, tool, B, **extra)["outcome"] == "ok"
        thread = threading.Thread(target=lambda: late.update(reply=call(path, "run", B)))
        thread.start()
        late["thread"] = thread
        time.sleep(0.3)            # the run of B is in flight; the limit passes now
        late["cut"] = time.monotonic()
        return ended("cancelled", reason="session passed 1s", seconds=1.0, credits=None,
                     tool_calls=8)

    run = Run(tmp_path)
    run.values["declarative"]["session_timeout_sec"] = 1
    run, backend, outcome, timed_out = drive(tmp_path, script, backend=backend, run=run)
    late["thread"].join(10)

    assert timed_out and outcome.drained
    assert late["reply"]["outcome"] == "ok"            # the run in flight ended normally
    assert backend.run_ended[B] > late["cut"]
    # finishing began only after B's run had ended
    first = next(e for e in run.events if e[0] == "progress" and e[1] == "declarative-session")
    assert first[4] >= backend.run_ended[B]
    commit = next(e for e in run.events if e[0] == "commit")
    assert commit[1] == A and commit[3] >= backend.run_ended[B]
    assert run.commits() == [A]
    assert run.reasons() == {B: "cap"}
    assert len(run.records("cap-reached")) == 1
    # the call is on record, with the time it started: before the cut
    calls = run.written["guard-calls"]["calls"]
    assert [(c["tool"], c["target"], c["outcome"]) for c in calls][-1] == ("run", B, "ok")
    # unknown cost: the reservation is charged
    assert run.budget.settled[0].usage.credits is None and run.budget.settled[0].cancelled


def test_call_that_outlives_the_wait_commits_nothing(tmp_path, monkeypatch):
    """D-21: ``close()`` gave up waiting for a call in flight."""
    backend = Backend((A, B), slow_run={B: 1.0})
    threads = []
    real_server = run_mod.GuardServer
    monkeypatch.setattr(run_mod, "GuardServer",
                        lambda guard, **kw: real_server(guard, close_timeout=0.1, **kw))

    def script(path, kw):
        through_run(path, A)
        for tool, extra in (("write-spec", {"spec": {"cases": []}}), ("render", {}),
                            ("validate", {})):
            call(path, tool, B, **extra)
        thread = threading.Thread(target=lambda: _quiet(call, path, "run", B))
        thread.start()
        threads.append(thread)
        time.sleep(0.2)
        return ended(tool_calls=8)

    run, backend, outcome, timed_out = drive(tmp_path, script, backend=backend)
    for thread in threads:
        thread.join(10)
    assert not outcome.drained and not timed_out
    assert run.commits() == []
    assert run.reasons() == {A: "failed", B: "failed"}
    assert any("still running" in p for p in run.environment_problems)
    assert "guard-calls" in run.written           # the calls made are still on record
    assert exit_status(timed_out, False, bool(run.environment_problems))[1] == 4


def _quiet(fn, *args):
    try:
        fn(*args)
    except (OSError, ValueError):
        pass


def test_violation_commits_nothing_and_records_it(tmp_path):
    def script(path, kw):
        through_run(path, B)
        kw["on_block"]({"kind": "execute", "target": "shell",
                        "reason": "execute tool run without asking"})
        return ended("violation", reason="the runtime ran a tool without asking", tool_calls=4)

    run, backend, outcome, timed_out = drive(tmp_path, script)
    assert outcome.blocks == 1 and not timed_out
    assert run.commits() == [] and backend.passed_head(B) == HEAD   # there was something to commit
    assert run.reasons() == {A: "guardrail", B: "guardrail"}
    assert ("block", "execute") in run.events
    assert run.records("guardrail-block") == []      # the block itself was the record
    assert run.environment_problems == []            # exit 0

    # a violation nobody recorded while the session ran gets its record at the end
    def silent(path, kw):
        return ended("violation", reason="the runtime ran a tool without asking")

    again = tmp_path / "again"
    again.mkdir()
    run, *_ = drive(again, silent)
    assert len(run.records("guardrail-block")) == 1


def test_unmatched_guard_call_reports_throw_the_session_away(tmp_path):
    def script(path, kw):
        assert [r["outcome"] for r in through_run(path, A)] == ["ok"] * 4
        return ended(tool_calls=5)     # five reported, four reached the guard

    run, backend, outcome, timed_out = drive(tmp_path, script)
    assert outcome.received == 4 and outcome.unmatched_reports == 1
    assert run.commits() == []
    assert run.reasons() == {A: "guardrail", B: "guardrail"}
    [record] = run.records("guardrail-block")
    assert "unmatched guard call reports" in record
    assert run.environment_problems == [] and not timed_out


def test_req039_finish_accepted_then_session_cut_records_no_cap(tmp_path):
    def script(path, kw):
        assert [r["outcome"] for r in through_run(path, A)] == ["ok"] * 4
        assert call(path, "defer", B, reason="no contract for it")["outcome"] == "ok"
        assert call(path, "finish", status="partial")["outcome"] == "ok"
        # the agent never ends its turn; the time limit does
        return ended("cancelled", reason=f"session passed {kw['timeout_sec']:g}s",
                     seconds=kw["timeout_sec"] + 0.5, tool_calls=6, credits=None)

    run, backend, outcome, timed_out = drive(tmp_path, script)
    assert outcome.timed_out and not timed_out          # cut by the limit, ended by finish
    assert run.commits() == [A]
    assert run.reasons() == {B: "agent-deferred"}
    assert run.records("cap-reached") == []
    assert run.environment_problems == []
    assert exit_status(timed_out, False, False) == ("done", pipeline.EXIT_OK)


def test_session_cut_without_finish_records_the_cap(tmp_path):
    def script(path, kw):
        assert [r["outcome"] for r in through_run(path, A)] == ["ok"] * 4
        return ended("cancelled", reason=f"session passed {kw['timeout_sec']:g}s",
                     seconds=kw["timeout_sec"] + 0.5, tool_calls=4, credits=None)

    run, backend, outcome, timed_out = drive(tmp_path, script)
    assert timed_out and run.commits() == [A] and run.reasons() == {B: "cap"}
    assert len(run.records("cap-reached")) == 1


def test_cancelled_session_with_one_unreceived_report_is_thrown_away(tmp_path):
    """D-44 (supersedes D-35): no allowance for a session the time limit cut."""
    def script(path, kw):
        assert [r["outcome"] for r in through_run(path, A)] == ["ok"] * 4
        return ended("cancelled", reason=f"session passed {kw['timeout_sec']:g}s",
                     seconds=kw["timeout_sec"] + 0.5, tool_calls=5, credits=None)

    run, backend, outcome, timed_out = drive(tmp_path, script)
    assert outcome.received == 4 and outcome.unmatched_reports == 1
    assert run.commits() == [] and backend.passed_head(A) == HEAD
    assert run.reasons() == {A: "guardrail", B: "guardrail"}
    [record] = run.records("guardrail-block")
    assert "unmatched guard call reports" in record
    assert not timed_out and run.records("cap-reached") == []


def test_req040_finish_at_the_tool_call_limit_backlogs_open_targets_as_cap(tmp_path):
    """REQ-040: A passed, B is open, the tool-call limit is reached."""
    replies = {}

    def script(path, kw):
        assert call(path, "facts")["outcome"] == "ok"
        assert [r["outcome"] for r in through_run(path, A)] == ["ok"] * 4      # five calls: the limit
        replies["write"] = call(path, "write-spec", B, spec={"cases": []})
        replies["stopped"] = call(path, "finish", status="stopped")
        replies["partial"] = call(path, "finish", status="partial")
        return ended(tool_calls=8)

    run, backend, outcome, timed_out = drive(tmp_path, script, pol=policy(tool_calls_per_run=5))
    said = "tool call limit reached (5 per run); only finish with status partial is accepted"
    assert replies["write"]["outcome"] == "rejected" and replies["write"]["detail"]["error"] == said
    assert replies["stopped"]["outcome"] == "rejected"
    assert replies["partial"]["outcome"] == "ok"
    assert run.commits() == [A]
    assert run.reasons() == {B: "cap"}
    [record] = run.records("cap-reached")
    assert record.startswith("tool-calls cap (session)") and "5" in record
    assert run.environment_problems == [] and not timed_out
    assert exit_status(timed_out, False, False) == ("done", pipeline.EXIT_OK)


def test_req040_finish_stopped_at_the_tool_call_limit_with_nothing_passed(tmp_path):
    def script(path, kw):
        for _ in range(3):
            assert call(path, "facts")["outcome"] == "ok"
        assert call(path, "finish", status="stopped")["outcome"] == "ok"
        return ended(tool_calls=4)

    run, backend, outcome, timed_out = drive(tmp_path, script, pol=policy(tool_calls_per_run=3))
    assert run.commits() == [] and run.reasons() == {A: "cap", B: "cap"}
    assert len(run.records("cap-reached")) == 1 and not timed_out


class StuckBackend(Backend):
    """``run`` of the targets in ``stuck`` does not return until ``release`` is set."""

    def __init__(self, targets, stuck):
        super().__init__(targets)
        self.stuck, self.release, self.entered = set(stuck), threading.Event(), threading.Event()

    def run(self, target):
        if target in self.stuck:
            self.entered.set()
            self.release.wait(60)
        return super().run(target)


def _short_close(monkeypatch, seconds=0.1):
    real_server = run_mod.GuardServer
    monkeypatch.setattr(run_mod, "GuardServer",
                        lambda guard, **kw: real_server(guard, close_timeout=seconds, **kw))


def _stuck_script(backend, threads):
    def script(path, kw):
        assert [r["outcome"] for r in through_run(path, A)] == ["ok"] * 4
        for tool, extra in (("write-spec", {"spec": {"cases": []}}), ("render", {}),
                            ("validate", {})):
            assert call(path, tool, B, **extra)["outcome"] == "ok"
        thread = threading.Thread(target=lambda: _quiet(call, path, "run", B), daemon=True)
        thread.start()
        threads.append(thread)
        assert backend.entered.wait(10)
        return ended(tool_calls=8)
    return script


def test_finishing_does_not_wait_for_a_call_that_never_ends(tmp_path, monkeypatch):
    """D-40: the server did not drain; finishing must not wait for the guard's
    lock, which the stuck call holds."""
    backend = StuckBackend((A, B), stuck={B})
    threads = []
    _short_close(monkeypatch)
    done = {}

    def finishing():
        done["result"] = drive(tmp_path, _stuck_script(backend, threads), backend=backend)

    worker = threading.Thread(target=finishing, daemon=True)
    started = time.monotonic()
    worker.start()
    worker.join(15)
    took = time.monotonic() - started
    try:
        assert not worker.is_alive(), "finishing waited for the stuck call"
        assert took < 5 + 10                       # the script's own waits are within this
        run, backend, outcome, timed_out = done["result"]
        assert not outcome.drained and not timed_out
        assert run.commits() == [] and backend.passed_head(A) == HEAD
        assert run.reasons() == {A: "failed", B: "failed"}
        assert any("still running" in p for p in run.environment_problems)
        assert "guard-calls" in run.written
    finally:
        backend.release.set()
        for thread in threads:
            thread.join(10)


def test_finishing_with_a_busy_guard_gives_up_instead_of_waiting(tmp_path, monkeypatch):
    """The server said it drained, the guard's lock is taken all the same: no
    commit, an environment problem, and no wait beyond GUARD_LOCK_WAIT_SEC."""
    backend = StuckBackend((A, B), stuck={A})
    pol = policy()
    guard_dir = tmp_path / "state" / "guard"
    state_path, log_path = guard_dir / "state.json", guard_dir / "calls.jsonl"
    guard = Guard(pol, backend, state_path=state_path, log_path=log_path)
    for tool, extra in (("write-spec", {"spec": {"cases": []}}), ("render", {}), ("validate", {})):
        assert guard.call(tool, {**WHY, "target": A, **extra}).outcome == "ok"
    stuck = threading.Thread(target=guard.call, args=("run", {**WHY, "target": A}), daemon=True)
    stuck.start()
    assert backend.entered.wait(10)
    monkeypatch.setattr(run_mod, "GUARD_LOCK_WAIT_SEC", 0.1)
    run = Run(tmp_path)
    try:
        started = time.monotonic()
        timed_out = finish_session(run, SessionOutcome(ended(tool_calls=3), received=4), guard,
                                   backend, [A, B], 3, state_path, log_path)
        assert time.monotonic() - started < 5
        assert run.commits() == [] and run.reasons() == {A: "failed", B: "failed"}
        assert any("still running" in p for p in run.environment_problems) and not timed_out
    finally:
        backend.release.set()
        stuck.join(10)


def test_trees_of_a_call_still_running_are_left_and_named(tmp_path, monkeypatch):
    """``_generate`` does not remove build trees under a call that outlived the wait."""
    backend = StuckBackend((A, B), stuck={B})
    backend.trees = ["/build/root/abt-run-1-B"]
    threads = []
    _short_close(monkeypatch)
    run = _generate_run(tmp_path, monkeypatch, backend)

    def session_runner(**kw):
        return _stuck_script(backend, threads)(socket_of(kw["profile"]), kw)

    try:
        timed_out = run_mod._generate(run, policy(), None, {A: ("POST", "/owners/{id}/pets"),
                                                            B: ("PUT", "/owners/{id}")},
                                      tmp_path / "state", session_runner)
        assert not timed_out and not backend.cleaned
        assert any("/build/root/abt-run-1-B" in p and "left" in p for p in run.environment_problems)
        assert run.commits() == []
    finally:
        backend.release.set()
        for thread in threads:
            thread.join(10)


def _generate_run(tmp_path, monkeypatch, backend):
    """A run double that ``_generate`` can be called with."""
    monkeypatch.setattr(run_mod, "PipelineBackend", lambda **kw: backend)
    monkeypatch.setattr(run_mod, "load_template", lambda kind: object())
    run = Run(tmp_path)
    run.no_agent = lambda: False
    run.generation_problem = lambda allowed: None
    run.get_build = lambda: object()
    run.base_coverage = lambda build: None
    run.rest_target = lambda method, path: None
    run.generation = SimpleNamespace(allow_hosts=(), sut_url="http://sut:8080")
    run.ws = SimpleNamespace(mirror=tmp_path)
    return run


@pytest.mark.parametrize("failing", ["state", "log"])
def test_req042_guard_that_cannot_record_a_call_commits_nothing(tmp_path, monkeypatch, failing):
    """REQ-042 (D-41): A passed, then a call cannot be recorded."""
    from agentic_bbtg.declarative import guard as guard_module
    replies = {}

    def no_space(*args, **kwargs):
        raise OSError(28, "No space left on device")

    def script(path, kw):
        assert [r["outcome"] for r in through_run(path, A)] == ["ok"] * 4
        with monkeypatch.context() as patch:
            if failing == "state":
                patch.setattr(guard_module, "save_state", no_space)
            else:
                patch.setattr(guard_module.Guard, "_append_log", no_space)
            replies["lost"] = call(path, "write-spec", B, spec={"cases": []})
        replies["later"] = call(path, "finish", status="partial")
        return ended(tool_calls=6)

    run, backend, outcome, timed_out = drive(tmp_path, script)
    assert replies["lost"] == {"outcome": "fail", "unmet": [],
                               "detail": {"error": "guard could not record the call"}}
    assert replies["later"] == {"outcome": "rejected", "unmet": [],
                                "detail": {"error": "guard is broken: could not record a call"}}
    assert outcome.drained and backend.passed_head(A) == HEAD      # there was something to commit
    assert run.commits() == []
    assert run.reasons() == {A: "failed", B: "failed"}
    assert any("could not record a call" in p for p in run.environment_problems)
    assert "guard-calls" in run.written
    assert exit_status(timed_out, False, bool(run.environment_problems))[1] == 4


def test_unreadable_guard_state_at_finishing_is_an_environment_problem(tmp_path):
    def script(path, kw):
        assert [r["outcome"] for r in through_run(path, A)] == ["ok"] * 4
        assert call(path, "defer", B, reason="no contract for it")["outcome"] == "ok"
        (tmp_path / "state" / "guard" / "state.json").write_text("{not json", "utf-8")
        return ended(tool_calls=5)

    run, backend, outcome, timed_out = drive(tmp_path, script)
    assert run.commits() == []
    assert run.reasons() == {A: "failed", B: "failed"}
    assert any("guard state could not be read" in p for p in run.environment_problems)
    assert "guard-calls" in run.written and not timed_out


def test_received_is_the_servers_own_count_not_a_hook(tmp_path, monkeypatch):
    """A hook that fails must not make calls look unmatched (D-42)."""
    real_server = run_mod.GuardServer

    def broken(tool):
        raise RuntimeError("the hook is broken")

    monkeypatch.setattr(run_mod, "GuardServer",
                        lambda guard, **kw: real_server(guard, on_call=broken))

    def script(path, kw):
        assert [r["outcome"] for r in through_run(path, A)] == ["ok"] * 4
        return ended(tool_calls=4)

    run, backend, outcome, timed_out = drive(tmp_path, script)
    assert outcome.received == 4 and outcome.unmatched_reports == 0
    assert run.commits() == [A] and run.records("guardrail-block") == []


# ------------------------------------------------------------------ a run id is used once


def _host_values():
    values = copy.deepcopy(tg.DEFAULTS)
    values["containers"]["allow_host_agent"] = True
    values["containers"]["agent_image"] = ""
    return values


@pytest.mark.parametrize("left", ["state.json", "calls.jsonl"])
def test_req038_rerun_with_existing_guard_state_is_refused(tmp_path, left):
    state_dir = tmp_path / "state"
    assert run_mod.guard_state_problem(state_dir, "run-7") is None
    (state_dir / "guard").mkdir(parents=True)
    (state_dir / "guard" / "tools.json").write_text("[]", "utf-8")     # no state by itself
    assert run_mod.guard_state_problem(state_dir, "run-7") is None
    (state_dir / "guard" / left).write_text("{}", "utf-8")
    assert run_mod.guard_state_problem(state_dir, "run-7") == \
        "guard state already exists for run run-7; use a new --run-id"

    started = []
    result = run_mod.run_declarative(
        {"run_id": "run-7", "head": "c" * 40}, None, SimpleNamespace(values=_host_values()),
        services=object(), state_dir=state_dir, env={},
        session_runner=lambda **kw: started.append(kw))
    assert (result.exit_code, result.status) == (pipeline.EXIT_ENVIRONMENT, "environment")
    assert result.notes == ["guard state already exists for run run-7; use a new --run-id"]
    assert started == []
    assert sorted(p.name for p in (state_dir / "guard").iterdir()) == sorted(["tools.json", left])


def test_req038_cli_refuses_resume_for_run_declarative(tmp_path, capsys):
    from agentic_bbtg import cli
    event, org = tmp_path / "event.json", tmp_path / "org.yaml"
    event.write_text("{}", "utf-8")
    org.write_text("{}", "utf-8")
    code = cli.main(["run-declarative", "--repo", str(tmp_path), "--trigger", "pr", "--event",
                     str(event), "--org-policy", str(org), "--run-id", "r1", "--resume"])
    err = capsys.readouterr().err
    assert code == 2 and "--resume" in err and "new --run-id" in err and "usage:" not in err
    # ``run`` keeps the option as it was
    assert cli.build_parser().parse_args(["run", "--resume"]).resume is True


def test_runner_failure_commits_nothing_and_is_an_environment_problem(tmp_path):
    def script(path, kw):
        through_run(path, A)
        raise RunnerTransportError("the agent process died", usage=None)

    run, backend, outcome, timed_out = drive(tmp_path, script)
    assert outcome.result is None and "the agent process died" in outcome.error
    assert run.commits() == []
    assert run.reasons() == {A: "failed", B: "failed"}
    assert any("agent session failed" in p for p in run.environment_problems)
    assert run.budget.settled[0].usage.credits is None      # settled as unknown
    assert "guard-calls" in run.written
    assert not Path(Run.last_socket).parent.exists()         # the server is closed all the same


def test_profile_mismatch_sends_nothing_and_counts_no_prompt(tmp_path):
    why = "agent mode is kiro_default, expected agentic-bbtg-guard"

    def script(path, kw):
        return ended("profile-mismatch", reason=why, prompts=0, credits=0.0)

    run, *_ = drive(tmp_path, script)
    assert run.budget.prompts == 0
    assert run.commits() == [] and run.reasons() == {A: "failed", B: "failed"}
    assert any("kiro_default" in p and "agentic-bbtg-guard" in p for p in run.environment_problems)


def test_refused_reservation_starts_no_session(tmp_path):
    started = []
    refused = CapReached("credits", "run", 50, 50, "per-run cap reached", "stop")
    run = Run(tmp_path, budget=Budget(refuse=refused))
    run, backend, outcome, _ = drive(tmp_path, lambda path, kw: started.append(1), run=run)
    assert outcome is None and started == [] and run.budget.settled == []


def test_passed_then_edited_target_is_not_committed(tmp_path):
    def script(path, kw):
        through_run(path, A)
        assert call(path, "edit-spec", A, spec={"cases": [1]})["outcome"] == "ok"
        return ended(tool_calls=5)

    run, backend, *_ = drive(tmp_path, script)
    assert backend.passed_head(A) == HEAD         # the backend still has the old pass
    assert run.commits() == [] and run.reasons() == {A: "failed", B: "failed"}


def test_run_limit_used_up_is_attempts_exhausted(tmp_path):
    fails = [ToolResult(False, {"gate": "green"})] * 3
    backend = Backend((A,), run_results={A: fails})

    def script(path, kw):
        through_run(path, A)
        assert call(path, "run", A)["outcome"] == "fail"
        assert call(path, "run", A)["outcome"] == "fail"
        assert call(path, "run", A)["outcome"] == "rejected"
        assert call(path, "finish", status="stopped")["outcome"] == "ok"
        return ended(tool_calls=8)

    run, *_ = drive(tmp_path, script, backend=backend, targets=(A,))
    assert run.commits() == [] and run.reasons() == {A: "attempts-exhausted"}


# ------------------------------------------------------------------ what leaves the run


def fake_secret() -> str:
    return "FAKE-SECRET-" + "0" * 24


def test_agent_written_text_is_screened_before_it_is_recorded(tmp_path):
    """Whatever the guard's own log filter does, nothing the scanner objects to
    goes from the call log into the artifact, and no such defer reason into the
    backlog. The calls themselves stay on record."""
    secret = fake_secret()
    scanner = secrets.Scanner((("TEST_TOKEN", secret),))
    base = {"ts": "2026-12-20T00:00:00.000+00:00", "tool": "facts", "target": None,
            "reason": "plain reason", "alternatives": "plain", "outcome": "ok", "detail": {},
            "rejection": None}
    log = tmp_path / "calls.jsonl"
    log.write_text("\n".join(json.dumps(line) for line in (
        {**base, "reason": f"my key is {secret}"},
        {**base, "tool": "defer", "target": f"GET /{secret}", "alternatives": f"or {secret}"},
        {**base, "tool": f"tool-{secret}", "outcome": "rejected", "detail": None,
         "rejection": f"unknown argument: {secret}"},
        {**base, "tool": "run", "outcome": "fail", "detail": {"failures": [{"message": secret}]}},
    )) + "\n", "utf-8")

    calls = read_call_log(log, scanner.find)
    assert secret not in json.dumps(calls)
    withheld = run_mod.WITHHELD_TEXT
    assert calls[0] == {**base, "reason": withheld}
    assert calls[1] == {**base, "tool": "defer", "target": withheld, "alternatives": withheld}
    assert calls[2]["tool"] == withheld and calls[2]["rejection"] == withheld
    assert calls[3]["detail"] == {"error": withheld} and calls[3]["outcome"] == "fail"
    schemas.validate("guard-calls", {"run_id": "run-1", "calls": calls})
    assert read_call_log(log) == [json.loads(line) for line in log.read_text("utf-8").splitlines()]

    run = Run(tmp_path, scanner=scanner)
    assert run_mod._note(run, f"cannot do it, {secret}") is None
    assert run_mod._note(run, "  plain reason ") == "plain reason"
    assert run_mod._note(run, "   ") is None and run_mod._note(run, None) is None
    assert scanner.hits == []           # screening is not a refused write


def test_defer_note_is_bounded(tmp_path):
    def script(path, kw):
        call(path, "defer", A, reason="r" * 3000)
        return ended(tool_calls=1)

    run, *_ = drive(tmp_path, script, targets=(A,))
    assert run.backlog_add[0]["note"] == "r" * 500


def test_read_call_log_skips_what_is_not_a_record(tmp_path):
    log = tmp_path / "calls.jsonl"
    assert read_call_log(log) == []
    good = {"ts": "t", "tool": "facts", "target": None, "reason": "r", "alternatives": "a",
            "outcome": "ok", "detail": {}, "rejection": None}
    log.write_text(json.dumps(good) + "\nnot json\n[1]\n", "utf-8")
    assert read_call_log(log) == [good]


def test_tool_update_log_keeps_key_names_and_no_input_values(tmp_path):
    secret = fake_secret()
    path = tmp_path / "guard" / "acp-tool-updates.jsonl"
    log = ToolUpdateLog(path, secrets.Scanner((("TEST_TOKEN", secret),)).find, limit=3)
    log({"sessionUpdate": "tool_call", "toolCallId": "r1", "kind": "read", "title": "read x",
         "rawInput": {"path": "/x"}})
    log({"sessionUpdate": "tool_call_update", "toolCallId": "r1", "status": "completed"})
    log({"sessionUpdate": "tool_call", "toolCallId": "g1", "kind": "other",
         "title": "bbtg-guard/facts", "status": "pending",
         "rawInput": {"reason": f"value {secret}", "alternatives": "private text"},
         "_meta": {"server": "bbtg-guard", "tool": "facts"}})
    log({"sessionUpdate": "tool_call_update", "toolCallId": "g1", "status": "completed",
         "rawOutput": {"body": "private output"}})
    log({"sessionUpdate": "tool_call", "toolCallId": "x1", "kind": "execute",
         "title": f"run {secret}", "rawInput": {"command": "private command"}})
    log({"sessionUpdate": "tool_call", "toolCallId": "x2", "kind": "execute", "title": "over"})
    log("not an update")

    text = path.read_text("utf-8")
    lines = [json.loads(line) for line in text.splitlines()]
    assert len(lines) == 3                                   # reads left out; bounded
    assert lines[0] == {"update": "tool_call", "id": "g1", "kind": "other",
                        "title": "bbtg-guard/facts", "status": "pending",
                        "keys": ["_meta", "kind", "rawInput", "sessionUpdate", "status", "title",
                                 "toolCallId"],
                        "meta_keys": ["server", "tool"],
                        "raw_input_keys": ["alternatives", "reason"]}
    assert lines[1]["kind"] == "other" and lines[1]["status"] == "completed"   # kind remembered
    assert lines[1]["raw_input_keys"] is None and "rawOutput" in lines[1]["keys"]
    assert lines[2]["title"] == run_mod.WITHHELD_TEXT and lines[2]["raw_input_keys"] == ["command"]
    for private in (secret, "private text", "private output", "private command"):
        assert private not in text


def test_cleanup_runs_when_the_session_part_raises(tmp_path, monkeypatch):
    """``_generate`` removes the backend's trees whatever happens in between."""
    backend = Backend((A,))
    run = _generate_run(tmp_path, monkeypatch, backend)

    def boom(**kw):
        raise RuntimeError("a bug in the session")

    with pytest.raises(RuntimeError):
        run_mod._generate(run, policy(), None, {A: ("POST", "/owners/{id}/pets")},
                          tmp_path / "state", boom)
    assert backend.cleaned
    assert not Path(Run.last_socket).parent.exists()
    assert len(run.budget.settled) == 1          # the reservation does not stay open


# ------------------------------------------------------------------ CLI, backlog schema


def test_cli_knows_run_declarative_and_its_policy_argument(tmp_path, capsys):
    from agentic_bbtg import cli
    assert cli.main(["run-declarative"]) == 2
    err = capsys.readouterr().err
    assert "run-declarative: missing --repo" in err and "usage:" not in err
    args = cli.build_parser().parse_args(["run-declarative", "--policy", "p.yaml", "--repo", "."])
    assert args.policy == "p.yaml" and args.handler is cli._run
    assert not hasattr(cli.build_parser().parse_args(["run"]), "policy")

    event, org = tmp_path / "event.json", tmp_path / "org.yaml"
    event.write_text("{}", "utf-8")
    org.write_text("{}", "utf-8")
    code = cli.main(["run-declarative", "--repo", str(tmp_path), "--trigger", "pr", "--event",
                     str(event), "--org-policy", str(org), "--run-id", "r1",
                     "--policy", str(tmp_path / "missing.yaml")])
    assert code == 2 and "--policy: no such file" in capsys.readouterr().err


BACKLOG_ITEM = {"target": A, "kind": "generate", "reason": "failed", "score": None,
                "first_seen": "2026-12-20T00:00:00+00:00", "attempts": 0, "last_run": "run-1"}


@pytest.mark.parametrize("reason", ["guardrail", "attempts-exhausted", "agent-deferred"])
def test_backlog_schema_takes_the_declarative_reasons_and_a_note(reason):
    schemas.validate("backlog", [{**BACKLOG_ITEM, "reason": reason}])
    schemas.validate("backlog", [{**BACKLOG_ITEM, "reason": reason, "note": "n" * 500}])
    with pytest.raises(schemas.SchemaError):
        schemas.validate("backlog", [{**BACKLOG_ITEM, "reason": reason, "note": "n" * 501}])
    with pytest.raises(schemas.SchemaError):
        schemas.validate("backlog", [{**BACKLOG_ITEM, "reason": "the agent's own words"}])


def test_only_failed_and_attempts_exhausted_count_as_an_attempt():
    """The backlog writer (``_Run.write_backlog``) with the declarative reasons:
    ``attempts`` rises for a target that used up its runs, as for ``failed``,
    and not for a violation or a deferral; the note is written, cut to 500."""
    assert pipeline.BACKLOG_ATTEMPT_REASONS == {"failed", "attempts-exhausted"}
    written = {}

    class Store:
        def update(self, fn, retries=0, message=""):
            written.update(fn(SimpleNamespace(files=dict(written))) or {})

    def write(adds):
        run = SimpleNamespace(now=lambda: "2026-12-20T00:00:00+00:00", ctx={}, run_id="run-1",
                              backlog_add=adds, backlog_clear=set(), records_store=Store())
        pipeline._Run.write_backlog(run, None)
        return {i["target"]: i for i in json.loads(written["backlog.json"])}

    adds = [{"target": "T1", "kind": "generate", "reason": "attempts-exhausted"},
            {"target": "T2", "kind": "generate", "reason": "guardrail"},
            {"target": "T3", "kind": "generate", "reason": "agent-deferred", "note": "n" * 900},
            {"target": "T4", "kind": "generate", "reason": "failed"},
            {"target": "T5", "kind": "generate", "reason": "cap"}]
    write(adds)
    items = write(adds)     # a second run with the same outcome
    assert {t: i["attempts"] for t, i in items.items()} == \
        {"T1": 2, "T2": 0, "T3": 0, "T4": 2, "T5": 0}
    assert items["T3"]["note"] == "n" * 500
    assert all("note" not in items[t] for t in ("T1", "T2", "T4", "T5"))
