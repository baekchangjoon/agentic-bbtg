"""``agentic-bbtg run-declarative``: preparation, one agent session, finishing.

Preparation and finishing are the ``run`` pipeline's own steps
(:class:`agentic_bbtg.pipeline._Run`): workspace, configuration, ledger,
snapshot, context, the rule table, the build environment with the SUT, base
coverage; then the work branch, backlog, cost and records. Between the two there
is one agent session with one prompt. What the agent does in it, and in which
order, is the agent's: every action is a call of a guard tool
(:class:`~agentic_bbtg.declarative.guard.Guard` behind
:class:`~agentic_bbtg.declarative.server.GuardServer` and the MCP proxy), and
the guard runs the real tools (:class:`~agentic_bbtg.declarative.pipeline_backend.PipelineBackend`).
No tool order is written here or in the prompt.

**Targets** are the rule table's ``generate`` targets (decision D-04). The
planner is not asked. Other actions of the table (suite runs, triage) are not
carried out by this command.

**Host mode only** (D-03): with an agent image, or without
``containers.allow_host_agent``, nothing is started (exit 4).

**A run id is used once** (D-30, D-33): when the state directory already holds
guard state of this run id (a state file or a call log), nothing is started
(exit 4). The backend's side of that state was in memory and is gone, so going
on from it would let the guard and the backend disagree.

**Budget** (D-08): the whole session is one prompt on the budget, reserved
before it starts and settled when it ends. The session's time limit is
``declarative.session_timeout_sec``, the run's remaining time or the
reservation's lease, whichever is shortest.

**Finishing**, however the session ended: the guard server stops accepting and
shuts the guard, so a call that was waiting for its turn is refused and only
the one inside a tool is waited for (D-40); the guard's state is read; only
targets the guard reports as passed are committed
(:meth:`Guard.passed_targets`), and none at all after a violation (D-05), a
runner failure, a call that was still running when the wait ended (D-21), a
guard that could not record a call (D-41) or a guard state that cannot be read;
a target whose passing run ended only after the session had (a call the agent
never saw the end of) is not committed either; every other target goes to the
backlog; the guard's call log becomes ``runs/<run-id>/guard-calls.json``; then
gates, caps, backlog, pull request, cost and secret records as ``run`` writes
them.

**A call that outlived the wait** (D-21, D-40) holds the guard's lock and may
hold it for good. Finishing then asks the guard nothing: nothing is committed,
every target is ``failed``, and the backend's trees are left where they are (a
running call may be using them), named in an environment problem.

**Violation.** The session reports a tool outside the guard and the snapshot
(``SessionResult.status == "violation"``), or the agent reported more guard
calls than the guard server received: something claimed to be a guard call and
never reached the guard. This holds for every session status; a session the
time limit cut gets no allowance (D-44, which supersedes D-35). The count of
received calls is the guard server's own (D-42).

**Finish, then the time limit** (D-34): when the guard accepted a ``finish`` and
the session then ran into its time limit instead of ending, the run ended with
that ``finish``: no cap record, no ``cap`` backlog reason, exit 0.

**Finish at the tool-call limit** (D-39): once the limit is reached the guard
accepts ``finish`` with targets still open. Those targets were cut by the
limit: backlog reason ``cap`` (no attempt is counted), one ``cap-reached``
record. The run ended with a ``finish``: exit 0.

**Backlog reasons** (D-22): ``guardrail`` (violation), ``agent-deferred`` (the
agent called ``defer``; its reason goes to ``note``), ``attempts-exhausted``
(the runs of the target are used up), ``cap`` (the session's time limit or the
tool-call limit cut it), ``failed`` (anything else, environment problems
included).

**Exit codes**: 0 done (also after a violation, a session that ended without
``finish``, ``finish`` with ``partial`` or ``stopped``); 2 bad arguments or
policy; 4 environment problem (profile mismatch, container mode, guard state of
an earlier run with this id, runner failure, a refused write, a guard call that
outlived the wait, a guard that could not record a call, a guard state that
cannot be read); 5 the session's time limit (without an accepted ``finish``) or
a budget cap.

**Cleanup** on every path: the guard server and its socket directory, the
backend's trees in the build root (unless a call is still running, see above),
and (the run's exit stack) the snapshot and the build environment. The agent process, its MCP proxy and its profile
directory are :func:`~agentic_bbtg.declarative.session.run_session`'s.
"""
from __future__ import annotations

import json
import os
import tempfile
import threading
import time
from dataclasses import dataclass, field
from datetime import timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from agentic_bbtg import pipeline
from agentic_bbtg.budget import CapReached
from agentic_bbtg.config.load import ConfigError, LoadedConfig, load_config
from agentic_bbtg.declarative.guard import Guard, GuardBusy
from agentic_bbtg.declarative.pipeline_backend import PipelineBackend
from agentic_bbtg.declarative.policy import (Limits, Policy, PolicyError, effective_conditions,
                                             load_policy)
from agentic_bbtg.declarative.server import GuardServer, proxy_command, write_tools_file
from agentic_bbtg.declarative.session import SessionResult, run_session
from agentic_bbtg.declarative.state import GuardState, StateError, load_state
from agentic_bbtg.generate.render import load_template
from agentic_bbtg.guardrails import containers as containers_mod
from agentic_bbtg.guardrails import credentials, secrets
from agentic_bbtg.ledger import LedgerUnavailable
from agentic_bbtg.records import CODE, OBSERVED, check_run_id
from agentic_bbtg.rules import allowed_actions
from agentic_bbtg.runners import kiro
from agentic_bbtg.runners.base import RunnerError, RunnerTurn, Usage
from agentic_bbtg.schemas import SchemaError

__all__ = ["run_declarative", "run_declarative_trigger", "build_prompt", "decide", "exit_status",
           "guard_state_problem", "SessionOutcome", "Decision", "HOST_MODE_ONLY",
           "UNMATCHED_REPORTS"]

HOST_MODE_ONLY = "run-declarative supports host mode only"
UNMATCHED_REPORTS = "unmatched guard call reports"
WITHHELD_TEXT = "[withheld: secret-like content]"
GUARD_DIR = "guard"                       # under the state directory, never in the snapshot
STATE_FILE = "state.json"
CALL_LOG_FILE = "calls.jsonl"
TOOLS_FILE = "tools.json"
TOOL_UPDATES_FILE = "acp-tool-updates.jsonl"
MAX_TOOL_UPDATES = 200
MAX_NOTE_CHARS = 500
# How long finishing waits for the guard's lock after the server said that no
# call is in flight. Nothing should hold it then; if something does, nothing
# is committed rather than waiting for it.
GUARD_LOCK_WAIT_SEC = 5.0
STILL_RUNNING = "a guard call was still running when the session was closed; nothing is committed"
KIND = "generate"

REASON_GUARDRAIL = "guardrail"
REASON_DEFERRED = "agent-deferred"
REASON_EXHAUSTED = "attempts-exhausted"
REASON_CAP = "cap"
REASON_FAILED = "failed"


# ------------------------------------------------------------------ prompt


def build_prompt(policy: Policy) -> str:
    """The session's one prompt: the policy as it is (goal, constraints,
    preferences, the tools with what each does and when it is accepted) and a
    fixed frame. It names no order of tools; the order is the agent's."""
    lines = ["이 실행에서 할 일과 지킬 것은 아래 정책이 전부다.", "", "[목표]", policy.goal.strip(), "",
             "[제약]"]
    lines += [f"- ({item.get('id')}) {str(item.get('rule', '')).strip()}"
              for item in policy.constraints]
    lines += ["", "[선호]"]
    lines += [f"- {text.strip()}" for text in policy.preferences]
    lines += ["", "[가드 도구]"]
    for tool in policy.tools:
        conditions = effective_conditions(tool)
        when = ", ".join(conditions) if conditions else "없음"
        lines.append(f"- {tool.name}: {tool.does.strip()} (조건: {when})")
    lines += [
        "", "[일하는 방식]",
        "- 할 수 있는 행동은 MCP 서버 bbtg-guard의 가드 도구를 부르는 것과 스냅샷 안의 파일을 읽고 "
        "검색하는 것뿐이다. 파일을 쓰거나 명령을 실행하는 다른 길은 없다.",
        "- 가드 도구를 부를 때마다 reason(왜 지금 이 호출인지)과 alternatives(고르지 않은 대안)를 "
        "적는다. 비어 있으면 그 호출은 거부된다.",
        "- 조건이 채워지지 않은 호출은 거부되고, 응답의 unmet에 채워지지 않은 조건 이름이 온다. "
        "그 이름을 보고 무엇을 할지 스스로 정한다.",
        "- 대상 목록, 슬롯 스키마, 남은 횟수는 facts가 알려 준다.",
        "- 도구를 쓰는 차례는 어디에도 정해져 있지 않다. 도구 결과를 읽고 스스로 정한다.",
        "- outcome이 ok인데 detail이 response withheld라고 하면, 그 단계는 성공했고 출력만 "
        "가려진 것이다.",
        "- 일을 마칠 때는 finish를 호출해 실행을 끝낸다.",
    ]
    return "\n".join(lines) + "\n"


# ------------------------------------------------------------------ what a session left


@dataclass
class SessionOutcome:
    """How the session ended, as the finishing code needs it.

    ``result`` is None when the runner failed (``error`` says how) or when no
    session was started. ``drained`` is false when a guard call was still
    running at the end of the wait. ``received`` is the guard server's own
    count of the calls it passed to the guard; ``blocks`` the violations
    reported while the session ran. ``ended_at`` is when the session returned: a run that
    passed later belongs to a call the agent never saw the end of."""

    result: SessionResult | None
    error: str | None = None
    drained: bool = True
    received: int = 0
    blocks: int = 0
    timeout_sec: float = 0.0
    ended_at: float = float("inf")   # time.monotonic() when the session returned

    @property
    def unmatched_reports(self) -> int:
        """Guard calls the agent reported beyond those the server received.
        Whatever the session's status, more than 0 is a violation (D-44)."""
        if self.result is None:
            return 0
        return max(0, self.result.tool_calls - self.received)

    @property
    def timed_out(self) -> bool:
        return (self.result is not None and self.result.status == "cancelled"
                and self.result.seconds >= self.timeout_sec)


@dataclass
class Decision:
    """What finishing does with the targets, and how the run ends."""

    commit: list[str] = field(default_factory=list)
    backlog: dict[str, str] = field(default_factory=dict)   # target -> reason
    violation: str | None = None       # why everything of the session is thrown away
    environment: str | None = None     # why the run ends as an environment problem
    timed_out: bool = False
    call_limit: bool = False           # a finish at the tool-call limit left targets open


def decide(outcome: SessionOutcome, targets: Sequence[str], passed: Sequence[str],
           state: GuardState | None, runs_per_target: int, *,
           problem: str | None = None) -> Decision:
    """Which targets are committed and why each other one goes to the backlog.

    ``passed`` is :meth:`Guard.passed_targets` (deferred targets are not in it,
    D-12); ``state`` is the guard's state read from its file (None when it
    cannot be read). ``problem``: why the guard's word cannot be taken (it could
    not record a call, its state file cannot be read, its lock is held); an
    environment problem like a call that outlived the wait: nothing is
    committed, every target is ``failed``.

    A session the time limit cut after the guard had accepted a ``finish`` is
    not ``timed_out``: the run ended with the finish (D-34). A target left open
    by a ``finish`` that was accepted at the tool-call limit is ``cap`` (D-39)."""
    decision = Decision()
    result = outcome.result
    if outcome.error is not None or result is None:
        decision.environment = f"agent session failed: {outcome.error or 'not started'}"
    elif result.status == "profile-mismatch":
        decision.environment = f"profile mismatch, no prompt sent: {result.reason}"
    elif result.status == "violation":
        decision.violation = result.reason or "a tool outside the guard ran"
    elif outcome.unmatched_reports:
        decision.violation = (f"{UNMATCHED_REPORTS}: the agent reported {result.tool_calls} "
                              f"guard call(s), the guard server received {outcome.received}")
    if decision.violation is None and not outcome.drained:
        # D-21: a call that outlived the wait may still be changing its target
        decision.environment = decision.environment or STILL_RUNNING
    if decision.violation is None and problem is not None:
        decision.environment = decision.environment or problem
    finished = state is not None and bool(state.finished)
    decision.timed_out = decision.violation is None and decision.environment is None \
        and outcome.timed_out and not finished

    if decision.violation is not None:
        decision.backlog = {target: REASON_GUARDRAIL for target in targets}
        return decision
    if decision.environment is not None:
        decision.backlog = {target: REASON_FAILED for target in targets}
        return decision
    states = state.targets if state is not None else {}
    at_limit = state is not None and bool(state.finished) and state.finished_at_limit
    for target in targets:
        if target in passed:
            decision.commit.append(target)
            continue
        target_state = states.get(target)
        if target_state is not None and target_state.deferred:
            decision.backlog[target] = REASON_DEFERRED
        elif target_state is not None and target_state.runs >= runs_per_target:
            decision.backlog[target] = REASON_EXHAUSTED
        elif at_limit:
            decision.backlog[target] = REASON_CAP
            decision.call_limit = True
        elif decision.timed_out:
            decision.backlog[target] = REASON_CAP
        else:
            decision.backlog[target] = REASON_FAILED
    return decision


# ------------------------------------------------------------------ diagnostics


class ToolUpdateLog:
    """The shape of the first ``MAX_TOOL_UPDATES`` tool call notifications that
    are not reads or searches, one JSON line each: kind, title, status and key
    names only (top level, ``_meta``, ``rawInput``), never a value of the
    input. For the first real session: how the runtime shows an MCP tool call
    is not measured yet (:func:`~agentic_bbtg.declarative.session.is_guard_call`)."""

    def __init__(self, path: Path, scanner: Callable[[str], str | None] = lambda text: None,
                 limit: int = MAX_TOOL_UPDATES) -> None:
        self.path = Path(path)
        self._scanner = scanner
        self._left = limit
        self._kinds: dict[Any, Any] = {}
        self._lock = threading.Lock()

    def __call__(self, update: Mapping) -> None:
        if not isinstance(update, Mapping):
            return
        with self._lock:
            call_id = update.get("toolCallId")
            call_id = call_id if isinstance(call_id, (str, int)) else None
            if isinstance(update.get("kind"), str):
                self._kinds[call_id] = update["kind"]
            kind = self._kinds.get(call_id)
            if kind in ("read", "search") or self._left <= 0:
                return
            self._left -= 1
            line = {"update": _name(update.get("sessionUpdate")), "id": _name(call_id),
                    "kind": _name(kind), "title": self._title(update.get("title")),
                    "status": _name(update.get("status")), "keys": _keys(update),
                    "meta_keys": _keys(update.get("_meta")),
                    "raw_input_keys": _keys(update.get("rawInput"))}
            self.path.parent.mkdir(parents=True, exist_ok=True)
            handle = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            try:
                os.write(handle, (json.dumps(line, ensure_ascii=False) + "\n").encode("utf-8"))
            finally:
                os.close(handle)

    def _title(self, title: Any) -> str | None:
        if not isinstance(title, str):
            return None
        try:
            hit = self._scanner(title) is not None
        except Exception:  # noqa: BLE001 - when in doubt, withhold
            hit = True
        return WITHHELD_TEXT if hit else title[:200]


def _name(value: Any) -> str | None:
    return None if value is None else str(value)[:100]


def _keys(value: Any) -> list[str] | None:
    if not isinstance(value, Mapping):
        return None
    return sorted(str(key)[:60] for key in list(value)[:50])


# ------------------------------------------------------------------ the run


def _host_mode_problem(values: Mapping[str, Any]) -> str | None:
    runtime = values["runtime"]["default"]
    if runtime != "kiro":
        return f"{HOST_MODE_ONLY} with the kiro runtime; runtime.default is {runtime}"
    settings = containers_mod.ContainerSettings.from_config(values)
    if settings.agent_image:
        return (f"{HOST_MODE_ONLY}: containers.agent_image is set, and the guard cannot be "
                "reached from the agent container")
    if not settings.allow_host_agent:
        return (f"{HOST_MODE_ONLY}: the organisation policy does not set "
                "containers.allow_host_agent")
    return None


def guard_state_problem(state_dir: Path | str, run_id: str) -> str | None:
    """Why this run id cannot be run (again) with ``state_dir``: the guard of an
    earlier run left state there (D-33). None when there is none."""
    guard_dir = Path(state_dir) / GUARD_DIR
    if any(os.path.lexists(guard_dir / name) for name in (STATE_FILE, CALL_LOG_FILE)):
        return f"guard state already exists for run {run_id}; use a new --run-id"
    return None


def org_limits(values: Mapping[str, Any]) -> Limits:
    declarative = values["declarative"]
    return Limits(runs_per_target=int(values["limits"]["regenerate_loop"]),
                  probes_per_target=int(declarative["probes_per_target"]),
                  tool_calls_per_run=int(declarative["tool_calls_per_run"]))


def run_declarative(trigger_event: Mapping[str, Any], ws: pipeline.Workspace, cfg: LoadedConfig, *,
                    services: pipeline.Services | None = None, state_dir: Path,
                    env: Mapping[str, str] | None = None,
                    policy_path: Path | str | None = None,
                    session_runner: Callable[..., SessionResult] = run_session
                    ) -> pipeline.RunResult:
    """Run one trigger with the policy at ``policy_path`` (the packaged one when
    None) on a prepared workspace. See the module notes.

    Raises :class:`pipeline.UsageError` for a policy that cannot be used,
    before anything is started."""
    services = services or pipeline.Services()
    state_dir = Path(state_dir)
    env = dict(os.environ if env is None else env)
    event = dict(trigger_event)
    try:
        policy = load_policy(None if policy_path is None else Path(policy_path),
                             org_limits(cfg.values))
    except PolicyError as exc:
        raise pipeline.UsageError(f"policy: {exc}") from None
    problem = _host_mode_problem(cfg.values) or guard_state_problem(state_dir, event["run_id"])
    if problem is not None:  # before any agent process, any snapshot, any reservation
        return pipeline.RunResult(event["run_id"], pipeline.EXIT_ENVIRONMENT, "environment",
                                  event.get("head"), notes=[problem])

    r = pipeline._Run(event, ws, cfg, services, state_dir, env)
    plan_doc: dict | None = None
    finished = False
    try:
        with secrets.active(r.scanner), r.exit_stack:
            r.done = r.artifacts.resume_point(r.run_id, r.head) or set()
            r.seed_budget()
            try:
                r.ledger.reclaim_expired()
            except LedgerUnavailable as exc:
                r.notes.append(f"ledger reclaim: {exc}")
            r.config_changes()
            r.ensure_ledger_ref()
            r.make_snapshot()
            saved = r.context_reuse()
            r.ctx = r.collect_context(saved)
            allowed = allowed_actions(r.ctx, r.values)
            r.allowed = allowed
            r.rejected_record(allowed)
            r.unjudged_record({}, allowed)
            plan_doc = _plan_doc(allowed)
            targets = _targets(r, allowed)
            r.load_gates()
            r.load_work_branch()
            timed_out = False
            if targets:
                timed_out = _generate(r, policy, allowed, targets, state_dir, session_runner)
            r.cap_records()
            r.write_backlog(plan_doc if not r.is_done("backlog") else {"backlog": []})
            if not r.is_done("backlog"):
                r.progress("backlog", "", "done")
            pr = r.pull_request()
            r.write_cost()
            r.secret_records()
            if r.scanner.hits:
                r.environment_problems.append("secret scan refused a write")
            finished = True
            status, code = exit_status(timed_out, pipeline._cap_stopped(r.budget),
                                       bool(r.environment_problems))
            r.notes += r.environment_problems
            return pipeline.RunResult(r.run_id, code, status, r.head, r.work_branch, pr, r.notes)
    except (pipeline.EnvironmentProblem, pipeline.GitStoreError, pipeline.ArtifactWriteError,
            pipeline.RecordWriteError, LedgerUnavailable, pipeline.SnapshotError,
            pipeline.CollectError, pipeline.RulesError, RunnerError,
            containers_mod.ContainerError, pipeline.ContextStoreError, StateError, OSError,
            secrets.SecretFound) as exc:
        r.notes.append(secrets.redact_urls(f"{type(exc).__name__}: {exc}"))
        r.notes += [p for p in r.environment_problems if p not in r.notes]
        with secrets.active(r.scanner):
            pipeline._salvage(r, plan_doc)
        return pipeline.RunResult(r.run_id, pipeline.EXIT_ENVIRONMENT, "environment", r.head,
                                  r.work_branch, None, r.notes)
    except BaseException:
        if not finished:  # a bug or an interrupt: keep the backlog and the spend
            with secrets.active(r.scanner):
                pipeline._salvage(r, plan_doc)
        raise


def exit_status(timed_out: bool, cap_stopped: bool, environment: bool) -> tuple[str, int]:
    """The run's status and exit code. An environment problem outranks a cap;
    a violation, a session that ended without ``finish`` and ``finish`` with
    ``partial`` or ``stopped`` are all a run that is done."""
    if environment:
        return "environment", pipeline.EXIT_ENVIRONMENT
    if timed_out or cap_stopped:
        return "stopped", pipeline.EXIT_CAP
    return "done", pipeline.EXIT_OK


def _plan_doc(allowed) -> dict:
    """The rule table's result in the shape the backlog writer and the salvage
    path read a plan in. The planner is not asked (D-04)."""
    backlog = []
    for b in allowed.backlog:
        entry = {"target": b.target, "kind": b.kind, "reason": b.reason}
        if b.origin is not None:
            entry["origin"] = b.origin
        backlog.append(entry)
    return {"actions": [{"kind": rank.kind, "targets": list(rank.targets)}
                        for rank in allowed.ranks], "backlog": backlog}


def _targets(r, allowed) -> dict[str, tuple[str, str]]:
    """The rule table's generate targets that are REST targets and not done yet:
    name -> (method, path), in the table's order."""
    targets: dict[str, tuple[str, str]] = {}
    for rank in allowed.ranks:
        if rank.kind not in pipeline.GENERATION_KINDS:
            if not r.is_done(rank.kind):
                r.progress(rank.kind, "", "skipped", "run-declarative carries out generation only")
            continue
        for target in rank.targets:
            if r.is_done(rank.kind, target) or target in targets:
                continue
            match = pipeline._REST_TARGET.fullmatch(target)
            if match is None:
                r.progress(rank.kind, target, "skipped", "no template for this target kind yet")
                continue
            targets[target] = (match.group(1), match.group(2))
    return targets


def _generate(r, policy: Policy, allowed, targets: Mapping[str, tuple[str, str]],
              state_dir: Path, session_runner: Callable[..., SessionResult]) -> bool:
    """The build environment, the session and what follows from it. True when
    the session's time limit ended it."""
    names = list(targets)
    if r.no_agent():   # the rule table gives such a run no generate target; never a model
        for target in names:
            r.defer(KIND, target, "budget")
        return False
    problem = r.generation_problem(allowed)
    if problem is not None:   # as ``run`` does: no prompt, the targets wait for a run that can
        r.generation_refused = problem
        r.environment_problems.append(f"generation refused: {problem}")
        for target in names:
            r.defer(KIND, target, "budget")
        return False
    build = r.get_build()
    template = load_template("rest")
    backend = PipelineBackend(
        run_id=r.run_id, trigger=r.trigger, targets=targets, template=template,
        rest_target=r.rest_target, allow_hosts=r.generation.allow_hosts, build=build,
        values=r.values, repo=r.ws.mirror, base=r.head, base_coverage=r.base_coverage(build),
        sut_url=r.generation.sut_url,
        probe_timeout=float(r.values["declarative"]["probe_timeout_sec"]),
        remove_tree=pipeline._rmtree_writable)
    guard_dir = state_dir / GUARD_DIR
    state_path, log_path = guard_dir / STATE_FILE, guard_dir / CALL_LOG_FILE
    outcome: SessionOutcome | None = None
    try:
        guard = Guard(policy, backend, state_path=state_path, log_path=log_path,
                      scanner=r.scanner.find)
        outcome = _session(r, policy, guard, guard_dir, len(names), session_runner)
        if outcome is None:   # a cap refused the reservation: nothing was started
            for target in names:
                r.defer(KIND, target, REASON_CAP)
            return False
        return finish_session(r, outcome, guard, backend, names, policy.limits.runs_per_target,
                              state_path, log_path,
                              tool_call_limit=policy.limits.tool_calls_per_run)
    finally:
        _release(r, backend, outcome)


def _release(r, backend: PipelineBackend, outcome: SessionOutcome | None) -> None:
    """Remove the backend's trees from the build root, unless a guard call
    outlived the wait: that call may be building in them, so they are left and
    named in an environment problem (the build environment is the run's to
    remove)."""
    if outcome is None or outcome.drained:
        backend.cleanup()
        return
    left = backend.leftover_trees()
    if left:
        r.environment_problems.append(
            "build trees left in place, a guard call that was still running may be using "
            "them: " + ", ".join(left))


def _session(r, policy: Policy, guard: Guard, guard_dir: Path, target_count: int,
             session_runner: Callable[..., SessionResult]) -> SessionOutcome | None:
    """Reserve, serve the guard, run the session, close the server, settle.
    None when the budget refused the reservation."""
    spec = (r.values["runtime"].get("runners") or {}).get("kiro") or {}
    command = kiro.kiro_command(spec, profile=kiro.GUARD_PROFILE_NAME)
    tool_names = [tool.name for tool in policy.tools]
    tools_file = guard_dir / TOOLS_FILE
    write_tools_file(policy, tools_file)

    per_target = r.per_prompt_estimate() * (r.retries + 1)   # what the rule table kept room for
    reservation = r.budget.before_prompt({r.unit: per_target * max(1, target_count)})
    if isinstance(reservation, CapReached):
        return None
    timeout = _session_timeout(r, reservation)
    r.on_note("kiro runs on the host without a container: run-declarative supports host mode "
              "only (containers.allow_host_agent)")

    lock = threading.Lock()
    counts = {"blocks": 0}

    def on_block(material: dict) -> None:
        with lock:
            counts["blocks"] += 1
        r.on_block(material)

    result: SessionResult | None = None
    error: str | None = None
    server = GuardServer(guard)
    drained = True
    ended_at = float("inf")
    try:
        server.start()
        profile = kiro.guard_profile(tool_names, proxy_command(server.socket_path, tools_file))
        try:
            result = session_runner(
                command=command, profile=profile, snapshot_dir=r.snapshot_dir,
                prompt=build_prompt(policy), guard_tools=tool_names, timeout_sec=timeout,
                on_block=on_block,
                env=credentials.env_for("runner", r.values, environ=r.env),
                on_tool_update=ToolUpdateLog(guard_dir / TOOL_UPDATES_FILE, r.scanner.find))
        except RunnerError as exc:   # raised after the session's own cleanup
            error = secrets.redact_urls(f"{type(exc).__name__}: {exc}")[:500]
        ended_at = time.monotonic()
    finally:
        try:
            server.stop_accepting()   # also shuts the guard: queued calls are refused (D-40)
            drained = server.close()  # waits for the call in flight, removes the socket directory
        finally:
            _settle(r, result)
    # The server's own count, taken before any hook: nothing outside the server
    # can make a received call look unreceived (D-42).
    return SessionOutcome(result, error, drained, server.received, counts["blocks"], timeout,
                          ended_at)


def _session_timeout(r, reservation) -> float:
    """``declarative.session_timeout_sec``, the run's remaining time or what the
    reservation's lease leaves, whichever is shortest."""
    limit = float(r.values["declarative"]["session_timeout_sec"])
    cost = r.budget.summary()
    limit = min(limit, float(cost["caps"]["seconds"]) - float(cost["totals"]["seconds"]))
    now = r.clock().astimezone(timezone.utc)
    for held in reservation.ledger_reservations:
        limit = min(limit, (held.expires_at - now).total_seconds() * 0.9)
    return max(1.0, limit)


def _settle(r, result: SessionResult | None) -> None:
    """Settle the session's one prompt (D-08). Unknown cost charges the reservation."""
    seconds = result.seconds if result is not None else 0.0
    if result is not None and result.credits is not None:
        usage = Usage(float(result.credits), None, None, seconds)
    else:
        usage = Usage.unknown(seconds)
    r.budget.after_prompt(RunnerTurn(text="", usage=usage,
                                     cancelled=result is None or result.status != "ended"))
    if result is not None and result.prompts_sent == 0:
        r.budget.prompts = max(0, r.budget.prompts - 1)   # reserved, never sent


def finish_session(r, outcome: SessionOutcome, guard: Guard, backend: PipelineBackend,
                   targets: Sequence[str], runs_per_target: int, state_path: Path,
                   log_path: Path, *, tool_call_limit: int | None = None) -> bool:
    """Everything after the guard server has closed (module notes, "Finishing").
    True when the session's time limit ended it.

    Never waits for a guard call: when the server did not drain, the guard is
    not asked at all (the running call holds its lock); when it did, the guard
    is asked with a time limit (:data:`GUARD_LOCK_WAIT_SEC`). The state is read
    from its file, which needs no lock (it is replaced in one step)."""
    problem: str | None = None
    try:
        state: GuardState | None = load_state(state_path)
    except StateError:
        state = None
        problem = "guard state could not be read when the session was closed; nothing is committed"
    names: list[str] = []
    if guard.broken is not None:
        problem = f"the guard {guard.broken}; nothing is committed"
    elif outcome.drained and problem is None:
        try:
            names = guard.passed_targets(timeout=GUARD_LOCK_WAIT_SEC)
        except GuardBusy:
            problem = STILL_RUNNING
    # Passed for the guard, with a commit to take, and not from a call that was
    # still running when the session ended (Review Focus 5: such a target is not
    # committed; it goes to the backlog like any target that did not pass).
    passed = [t for t in names
              if backend.passed_head(t) is not None
              and (backend.passed_time(t) or 0.0) <= outcome.ended_at]
    decision = decide(outcome, targets, passed, state, runs_per_target, problem=problem)
    result = outcome.result
    r.progress("declarative-session", "", "done", _session_summary(outcome, decision))

    if decision.violation is not None and (outcome.blocks == 0 or outcome.unmatched_reports):
        r.record(
            "guardrail-block", f"agent session thrown away: {decision.violation[:200]}",
            background="In run-declarative the agent may only call the guard's tools and read "
                       "or search the snapshot.",
            context=f"Agent session of run {r.run_id} on {r.head}.",
            evidence=f"{decision.violation[:300]}.",
            outcome="Nothing of the session is committed; every target goes to the backlog "
                    "(reason guardrail).",
            rejected="Keeping what passed before the violation: what the agent learned outside "
                     "the guard may have shaped any of it.")
    if decision.environment is not None:
        r.environment_problems.append(decision.environment)
    if decision.timed_out and r.budget.check_time() is None:
        r.record(
            "cap-reached", f"seconds cap (session): the agent session was cut after "
                           f"{outcome.timeout_sec:g}s",
            background="An agent session of run-declarative has a time limit "
                       "(declarative.session_timeout_sec, or what is left of the run's time).",
            context=f"Run {r.run_id}, {r.trigger}; limit {outcome.timeout_sec:g}s, used "
                    f"{result.seconds:.1f}s.",
            evidence=f"The session reported: {result.reason[:200]}.",
            outcome="The session was cancelled; what had passed its gates is kept, the rest "
                    "is backlog.",
            rejected="Letting the session go on: its cost is only known when it ends.")

    if decision.call_limit:
        limit = "the limit" if tool_call_limit is None else f"the limit of {tool_call_limit}"
        calls = state.tool_calls if state is not None else 0
        left = [t for t, reason in decision.backlog.items() if reason == REASON_CAP]
        r.record(
            "cap-reached", f"tool-calls cap (session): {limit} guard tool calls was reached "
                           f"with {len(left)} target(s) still open",
            background="A run-declarative session may make a limited number of guard tool "
                       "calls (declarative.tool_calls_per_run, or the policy's lower limit). "
                       "Once it is reached the guard accepts only finish.",
            context=f"Run {r.run_id}, {r.trigger}; {calls} guard tool call(s) made.",
            evidence=f"The guard accepted finish with status {state.finished} at the limit.",
            outcome="What had passed its gates is kept; the targets still open are backlog "
                    "(reason cap, no attempt counted).",
            rejected="Counting the open targets as failed: they were cut by the limit, not "
                     "tried and found too hard.")

    # Every target that is not committed is queued first, so nothing is lost if a
    # commit fails; the passed ones are queued by the salvage path in that case.
    for target, reason in decision.backlog.items():
        entry = {"target": target, "kind": KIND, "reason": reason}
        note = _note(r, backend.deferred.get(target)) if reason == REASON_DEFERRED else None
        if note:
            entry["note"] = note
        r.backlog_add.append(entry)
        r.progress(KIND, target, "backlogged", reason)

    settings, entries = backend.gate_entries()
    if entries:
        judged = {entry["target"] for entry in entries}
        r.gates_settings = settings
        r.gates_entries = [e for e in r.gates_entries if e["target"] not in judged] + entries

    # The call log and the gate results are written whether or not a commit fails.
    commit_error: BaseException | None = None
    try:
        for target in decision.commit:
            _commit(r, backend, target, state)
    except Exception as exc:  # noqa: BLE001 - raised again below, after the artifacts
        commit_error = exc
    try:
        r.artifacts.write_json("guard-calls", {"run_id": r.run_id,
                                               "calls": read_call_log(log_path, r.scanner.find)})
        if entries:
            r.write_gates()
    except Exception:
        if commit_error is None:
            raise
    if commit_error is not None:
        raise commit_error
    return decision.timed_out


def _commit(r, backend: PipelineBackend, target: str, state: GuardState | None) -> None:
    """Put one passed target on the work branch and record it."""
    head = backend.passed_head(target)
    r.commit_passed(target, head)
    runs = state.targets[target].runs if state is not None and target in state.targets else None
    r.record(
        KIND, f"generated: {target}, gates passed", approval=r.approval(KIND),
        iterations=runs, basis=frozenset({CODE, OBSERVED}),
        background=f"{target} had no black-box test.",
        context=f"run-declarative: the agent chose its own tool calls under the guard; "
                f"base {r.head}.",
        evidence="The guard reports the latest run of the target's current spec as passed "
                 "on every gate.",
        outcome=f"Committed to {pipeline.WORK_PREFIX}{r.run_id} as {head}.",
        rejected="Committing what the agent says is done: only what the guard saw pass is "
                 "committed.")
    r.backlog_clear.add((KIND, target))
    r.progress(KIND, target, "done", f"head {head}")


def _session_summary(outcome: SessionOutcome, decision: Decision) -> str:
    result = outcome.result
    status = result.status if result is not None else "failed"
    reported = result.tool_calls if result is not None else 0
    return (f"session {status}; guard calls received {outcome.received}, reported {reported}; "
            f"committed {len(decision.commit)}, backlog {len(decision.backlog)}")


def _note(r, text: str | None) -> str | None:
    """The agent's defer reason for the backlog: bounded, and dropped when the
    scanner objects to it."""
    if not text or not text.strip():
        return None
    if _secret_like(r.scanner.find, text):
        return None
    return text.strip()[:MAX_NOTE_CHARS]


def _secret_like(find: Callable[[str], str | None], text: str) -> bool:
    try:
        return find(text) is not None
    except Exception:  # noqa: BLE001 - when in doubt, withhold
        return True


def read_call_log(log_path: Path, find: Callable[[str], str | None] = lambda text: None
                  ) -> list[dict]:
    """The guard's call log as the ``guard-calls`` artifact's entries.

    The guard screens what its tools answer; what the agent wrote itself (tool
    name, target, reason, alternatives) is screened here, field by field, with
    the run's scanner: a field it objects to is replaced, the call stays on
    record. A line that is not a call record is left out."""
    try:
        text = Path(log_path).read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    calls = []
    for line in text.splitlines():
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if not isinstance(record, dict):
            continue
        for key in ("tool", "target", "reason", "alternatives", "rejection"):
            value = record.get(key)
            if isinstance(value, str) and _secret_like(find, value):
                record[key] = WITHHELD_TEXT
        detail = record.get("detail")
        if detail is not None and _secret_like(find, json.dumps(detail, ensure_ascii=False)):
            record["detail"] = {"error": WITHHELD_TEXT}
        calls.append(record)
    return calls


# ------------------------------------------------------------------ the CLI's entry


def run_declarative_trigger(*, repo: Path | str, remote: str | None, trigger: str,
                            event: Mapping[str, Any], org_policy: Path | str, run_id: str,
                            state_dir: Path | str | None = None,
                            services: pipeline.Services | None = None,
                            policy_path: Path | str | None = None,
                            env: Mapping[str, str] | None = None) -> pipeline.RunResult:
    """The CLI's ``run-declarative``: workspace and configuration as
    :func:`pipeline.run_trigger` prepares them, then :func:`run_declarative`."""
    services = services or pipeline.Services()
    env = dict(os.environ if env is None else env)
    try:
        run_id = check_run_id(run_id)
    except ValueError as exc:
        raise pipeline.UsageError(str(exc)) from None
    if trigger not in pipeline.TRIGGERS:
        raise pipeline.UsageError(f"--trigger: one of {', '.join(pipeline.TRIGGERS)}")
    if remote is None:
        remote = pipeline._git(Path(repo), "config", "--get", "remote.origin.url", check=False)
        if not remote:
            raise pipeline.UsageError("--remote is needed: the checkout has no origin")
    if state_dir is None:
        root = env.get("AGENTIC_BBTG_STATE_DIR") or os.path.join(tempfile.gettempdir(),
                                                                  "agentic-bbtg-state")
        state_dir = Path(root) / run_id
    state_dir = Path(state_dir)
    lock = pipeline._state_lock(state_dir)
    try:
        ws = pipeline.prepare_workspace(remote, state_dir, (event or {}).get("base"))
        now = services.clock()
        tev = pipeline.trigger_event(event, trigger, run_id, ws,
                                     pipeline.repo_name_of(remote, event), now)
        pr_head = tev["head"] if trigger == "pr" else None
        try:
            cfg = load_config(Path(org_policy), ws.mirror, ws.default_branch, env, {}, pr_head)
        except (ConfigError, SchemaError) as exc:
            raise pipeline.UsageError(f"configuration: {exc}") from None
        return run_declarative(tev, ws, cfg, services=services, state_dir=state_dir, env=env,
                               policy_path=policy_path)
    finally:
        os.close(lock)
