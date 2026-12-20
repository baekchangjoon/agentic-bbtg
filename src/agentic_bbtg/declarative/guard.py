"""The guard: every action of the agent comes through :meth:`Guard.call`.

A call is checked in a fixed order and rejected at the first check it fails:
run finished, tool name, argument shape, reason and alternatives, secret-like
text in what the agent wrote, tool-call limit (``finish`` is exempt), target,
``finish`` status rule, the tool's conditions (its mandatory ones and the
policy's ``when``, :func:`~agentic_bbtg.declarative.policy.effective_conditions`).
Only then does the backend run. Allowed or not, the call is counted, the state
file is rewritten and one line goes to the call log.

``call`` never raises: a rejection is a reply with outcome ``rejected``, a
tool that failed or a backend that raised is a reply with outcome ``fail``.
One lock is held for the whole call, so calls are handled one at a time.

**The tool-call limit** (decision D-39). Once ``tool_calls_per_run`` calls have
been made, only ``finish`` is accepted, and it is accepted whatever targets are
still open: ``partial`` when at least one target passed, ``stopped`` when none
did (``success`` keeps its rule: every target passed). The rejection of any
other call names the statuses that would be accepted. The state then says
``finished_at_limit``. Of the rejections after the limit the first
:data:`MAX_LOGGED_OVER_LIMIT` have a log line each and the next one has a line
that ends with :data:`NOT_RECORDED_NOTE`; later ones are rejected and counted
but have no log line. An accepted ``finish`` always has its line.

**The session is over** (D-40). After :meth:`Guard.shut` a call that was
waiting for the lock is rejected (:data:`SESSION_OVER`) without reaching the
backend; it is neither counted nor logged. The call that was already running
ends normally.

**A call that cannot be recorded** (D-41). The log line is written first, the
state after it. When either write fails the guard is *broken*: that call
answers ``fail`` (:data:`NOT_RECORDED`), every later call is rejected
(:data:`BROKEN_REJECTION`) without being counted or logged, and
:meth:`Guard.passed_targets` is empty, so nothing of the run is committed.

The state is the one truth about what is rendered, validated and passed.
``render`` and ``validate`` clear what came after them before the backend is
called: a ``render`` (ok, failed or raised) leaves nothing validated and no
passed run, and nothing rendered unless it succeeded; a ``validate`` leaves no
passed run, and nothing validated unless it succeeded. A target has passed only
while its latest ``render``, ``validate`` and ``run`` succeeded in that order
on the current spec.

Whatever a tool answers passes the secret scanner in one place
(:meth:`Guard._screened`) before it is returned or logged. On a hit the answer
is replaced by :data:`WITHHELD`; for ``run`` and ``validate`` the case names
and status numbers of ``failures`` are kept. The outcome stays the backend's,
so reply, log and state agree; only ``facts`` and ``probe-sut``, which change
no state by succeeding, turn into ``fail``.

What the agent writes is scanned as well, before it can be kept anywhere:
``reason``, ``alternatives`` and the spec of ``write-spec`` / ``edit-spec``. On
a hit the call is rejected with the name of the field (never its text) and
nothing but the call counter changes. The log line is filtered on its own, for
every call: a ``reason`` or ``alternatives`` the scanner objects to is stored
as ``null``, ``target`` is stored only when it names a known target, and a
tool name or rejection text the scanner objects to is replaced. A spec is
never part of a log line.
"""
from __future__ import annotations

import copy
import json
import os
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Literal

from jsonschema import Draft202012Validator

from .backend import SpecError, ToolBackend
from .conditions import unmet
from .policy import FINISH_STATUSES, MAX_TEXT_CHARS, Policy, ToolSpec, effective_conditions
from .probe import MAX_BODY_CHARS
from .state import GuardState, TargetState, load_state, save_state

MAX_SPEC_BYTES = 256 * 1024
# Rejections after the tool-call limit that still get a line in the call log.
MAX_LOGGED_OVER_LIMIT = 20
NOT_RECORDED_NOTE = "; further calls over the tool call limit are not recorded"
SESSION_OVER = "session is over"
BROKEN_REASON = "could not record a call"
BROKEN_REJECTION = f"guard is broken: {BROKEN_REASON}"
NOT_RECORDED = "guard could not record the call"
WITHHELD = {"error": "response withheld: secret-like content"}
_WHY = ("reason", "alternatives")
# Agent-written arguments that are scanned before the call is let through.
_SCANNED = (*_WHY, "spec")
SECRET_REJECTION = "call rejected: secret-like content"
# On a scanner hit these tools answer ``fail``: nothing useful is left of the
# answer and their success changes no state. Every other tool keeps its outcome.
_FAIL_WHEN_WITHHELD = frozenset({"facts", "probe-sut"})
# Tools whose withheld answer keeps the structure of its ``failures`` list.
_KEEPS_FAILURES = frozenset({"run", "validate"})
_CASE_NAME = re.compile(r"[A-Za-z0-9_.$#\[\]-]{1,200}")
_STATUS_KEYS = ("expected_status", "actual_status")
_MAX_FAILURES = 200


@dataclass(frozen=True)
class GuardReply:
    outcome: Literal["ok", "fail", "rejected"]
    detail: dict = field(default_factory=dict)
    unmet: tuple[str, ...] = ()


class GuardBusy(Exception):
    """The guard's lock was not free within the time given: a call is running."""


class _Rejection(Exception):
    """Raised by a check, caught in ``call``; never leaves the guard."""

    def __init__(self, message: str, unmet: tuple[str, ...] = ()) -> None:
        super().__init__(message)
        self.message = message
        self.unmet = unmet


class Guard:
    def __init__(self, policy: Policy, backend: ToolBackend, *, state_path: Path, log_path: Path,
                 scanner: Callable[[str], str | None] = lambda text: None,
                 clock: Callable[[], float] = time.time) -> None:
        """Reads the target list once from ``backend.facts()["targets"]`` and
        picks up the state at ``state_path`` when the file exists."""
        self._policy = policy
        self._limits = policy.limits
        self._backend = backend
        self._state_path = Path(state_path)
        self._log_path = Path(log_path)
        self._scanner = scanner
        self._clock = clock
        self._lock = threading.Lock()
        self._shut = threading.Event()
        self._broken: str | None = None
        self._tools = {tool.name: tool for tool in policy.tools}
        self._validators = {definition["name"]: _shape_validator(definition["inputSchema"])
                            for definition in policy.tool_definitions()}
        self._handlers = {
            "facts": self._facts, "probe-sut": self._probe,
            "write-spec": self._store_spec, "edit-spec": self._store_spec,
            "render": self._render, "validate": self._validate, "run": self._run,
            "defer": self._defer, "finish": self._finish,
        }
        self._targets = _target_names(backend.facts())
        self._state_path.parent.mkdir(parents=True, exist_ok=True)
        self._log_path.parent.mkdir(parents=True, exist_ok=True)
        self._state = load_state(self._state_path)
        for name in self._targets:
            self._state.targets.setdefault(name, TargetState())

    # ------------------------------------------------------------- public

    def call(self, tool: str, args: dict) -> GuardReply:
        with self._lock:
            # Checked with the lock held: a call that waited behind a running
            # one sees what happened while it waited.
            if self._shut.is_set():
                return GuardReply("rejected", {"error": SESSION_OVER})
            if self._broken is not None:
                return GuardReply("rejected", {"error": BROKEN_REJECTION})
            started = self._clock()
            self._state.tool_calls += 1
            rejection = None
            try:
                reply, logged = self._handle(tool, args)
            except _Rejection as refused:
                rejection = refused.message
                # A rejection may quote the agent (an argument name, say). The
                # one for secret-like text holds fixed field names only.
                if not rejection.startswith(SECRET_REJECTION) and self._secret_like(rejection):
                    rejection = SECRET_REJECTION
                reply, logged = GuardReply("rejected", {"error": rejection}, refused.unmet), None
            except Exception as error:  # noqa: BLE001 - a guard bug must not take the session down
                reply = GuardReply("fail", {"error": f"guard error: {self._error_text(error)}"})
                logged = reply.detail
            try:
                # The log line (the evidence) first, the state after it: the
                # state never says more than the log shows.
                self._record(started, tool, args, reply.outcome, logged, rejection)
                save_state(self._state_path, self._state)
            except Exception:  # noqa: BLE001 - memory and disk no longer agree
                self._broken = BROKEN_REASON
                return GuardReply("fail", {"error": NOT_RECORDED})
            return reply

    def shut(self) -> None:
        """The session is over: from now on every call is rejected
        (:data:`SESSION_OVER`) before it is counted, logged or passed to the
        backend. A call that is inside the backend right now ends normally;
        calls waiting behind it are rejected when their turn comes."""
        self._shut.set()

    @property
    def broken(self) -> str | None:
        """Why the guard stopped working (a call could not be recorded), or
        None. Read without the lock."""
        return self._broken

    def allowed_tools(self, target: str | None) -> frozenset[str]:
        """The tools a well-formed call could use right now, for ``target``
        (``None``: tools that take no target). ``finish`` is in the set when
        some status would be accepted. Empty once the guard is shut or broken.

        No production code calls this: it is here for the acceptance test of
        REQ-005 and for the tests that compare two guards on the same state."""
        with self._lock:
            if self._shut.is_set() or self._broken is not None:
                return frozenset()
            allowed = set()
            for tool in self._policy.tools:
                statuses = FINISH_STATUSES if tool.name == "finish" else (None,)
                for status in statuses:
                    try:
                        self._check_state(tool, target, status, self._state.tool_calls + 1)
                    except _Rejection:
                        continue
                    allowed.add(tool.name)
                    break
            return frozenset(allowed)

    def passed_targets(self, timeout: float | None = None) -> list[str]:
        """Targets whose latest run passed on their current, validated spec and
        that were not deferred. Only these may be committed. Empty when the
        guard is broken.

        Waits for a call in flight; with ``timeout`` (seconds) it waits no
        longer than that and raises :class:`GuardBusy`."""
        if not self._lock.acquire(timeout=-1 if timeout is None else max(0.0, timeout)):
            raise GuardBusy("a guard call is still running")
        try:
            return [] if self._broken is not None else self._passed()
        finally:
            self._lock.release()

    # ------------------------------------------------------------- checks

    def _handle(self, tool, args) -> tuple[GuardReply, dict | None]:
        """Check the call, then run the tool. Returns the reply and what the log keeps of it."""
        if self._state.finished:
            raise _Rejection(f"the run has finished ({self._state.finished}); no more calls are accepted")
        spec = self._tools.get(tool) if isinstance(tool, str) else None
        if spec is None:
            raise _Rejection(f"unknown tool; the tools are: {', '.join(self._tools)}")
        args = self._check_arguments(spec, args)
        self._check_state(spec, args.get("target"), args.get("status"), self._state.tool_calls)
        target = self._state.targets[args["target"]] if spec.takes_target else None
        try:
            reply, logged = self._handlers[spec.name](spec, args, target)
        except SpecError as error:
            pointer, message = str(error.pointer), str(error.message)
            # Scanned whole: the length limit must not cut a secret into a part that passes.
            if self._secret_like({"pointer": pointer, "message": message}):
                reply = GuardReply("fail", dict(WITHHELD))
            else:
                reply = GuardReply("fail", {"pointer": pointer[:MAX_TEXT_CHARS],
                                            "message": message[:MAX_TEXT_CHARS]})
            logged = reply.detail
        except Exception as error:  # noqa: BLE001 - whatever the backend raised is a tool failure
            reply = GuardReply("fail", {"error": f"tool failed unexpectedly: {self._error_text(error)}"})
            logged = reply.detail
        return self._screened(spec.name, reply, logged)

    # ------------------------------------------------------------ secrets

    def _screened(self, tool: str, reply: GuardReply, logged: dict) -> tuple[GuardReply, dict]:
        """The one place every tool answer passes before it is returned and
        logged. Without a scanner hit: unchanged. With one: the detail, for the
        agent and for the log alike, becomes :data:`WITHHELD` (plus, for
        ``run`` and ``validate``, the bare structure of ``failures``). The
        outcome stays what the tool said, because the state was already
        updated from it; ``facts`` and ``probe-sut`` answer ``fail``."""
        if not self._secret_like(reply.detail) and (logged is reply.detail or not self._secret_like(logged)):
            return reply, logged
        reduced = dict(WITHHELD)
        if tool in _KEEPS_FAILURES:
            failures = self._bare_failures(reply.detail.get("failures"))
            if failures and not self._secret_like({"failures": failures}):
                reduced["failures"] = failures
        outcome = "fail" if tool in _FAIL_WHEN_WITHHELD else reply.outcome
        return GuardReply(outcome, reduced, reply.unmet), dict(reduced)

    def _bare_failures(self, failures) -> list[dict]:
        """Of each failure only what cannot carry free text: a ``case`` that
        looks like a test name (and that the scanner lets by) and whole-number
        statuses. Entries with nothing left are dropped."""
        kept = []
        for entry in failures[:_MAX_FAILURES] if isinstance(failures, list) else ():
            if not isinstance(entry, dict):
                continue
            bare = {}
            case = entry.get("case")
            if isinstance(case, str) and _CASE_NAME.fullmatch(case) and not self._secret_like(case):
                bare["case"] = case
            for key in _STATUS_KEYS:
                if type(entry.get(key)) is int:  # not bool, not a number written as text
                    bare[key] = entry[key]
            if bare:
                kept.append(bare)
        return kept

    def _secret_like(self, value) -> bool:
        """Whether the scanner objects to ``value`` (text, or JSON data): to its
        JSON form, or to its strings and keys as they are (JSON escapes quotes
        and backslashes, which could hide a match). A scanner that raises
        counts as a hit."""
        try:
            if isinstance(value, str):
                return self._scanner(value) is not None
            if self._scanner(json.dumps(value, ensure_ascii=False)) is not None:
                return True
            return self._scanner("\n".join(_strings(value))) is not None
        except Exception:  # noqa: BLE001 - when in doubt, withhold
            return True

    def _check_arguments(self, tool: ToolSpec, args) -> dict:
        if not isinstance(args, dict):
            raise _Rejection("arguments must be an object")
        errors = sorted(self._validators[tool.name].iter_errors(args),
                        key=lambda error: [str(part) for part in error.absolute_path])
        if errors:
            raise _Rejection("bad arguments: " + _describe(errors[0]))
        if "spec" in args:
            try:
                encoded = json.dumps(args["spec"], ensure_ascii=False).encode("utf-8")
            except (TypeError, ValueError, RecursionError):
                raise _Rejection("bad arguments: /spec: must be JSON data") from None
            if len(encoded) > MAX_SPEC_BYTES:
                raise _Rejection(f"bad arguments: /spec: larger than {MAX_SPEC_BYTES} bytes")
            args = {**args, "spec": json.loads(encoded)}  # the guard's own copy
        for name in _WHY:
            if not isinstance(args.get(name), str) or not args[name].strip():
                raise _Rejection("reason and alternatives are required and must not be blank")
        hits = [name for name in _SCANNED if name in args and self._secret_like(args[name])]
        if hits:
            raise _Rejection(f"{SECRET_REJECTION} in {', '.join(hits)}")
        return args

    def _check_state(self, tool: ToolSpec, target: str | None, status: str | None, call_number: int) -> None:
        """The checks that depend on state, not on how the call is written.
        ``call_number`` is the position of the call in the run, starting at 1."""
        if self._state.finished:
            raise _Rejection("the run has finished")
        at_limit = call_number > self._limits.tool_calls_per_run
        if at_limit and tool.name != "finish":
            raise _Rejection(self._limit_message())
        state = self._state.targets.get(target) if target in self._targets else None
        if tool.takes_target:
            if state is None:
                raise _Rejection("unmet conditions: target_selected (the target is not in the facts)",
                                 ("target_selected",))
            if state.deferred:
                raise _Rejection("unmet conditions: target_selected (the target was deferred)",
                                 ("target_selected",))
        if tool.name == "finish":
            problem = self._finish_problem(status, at_limit)
            if problem is not None:
                raise _Rejection(f"{problem}; {self._limit_message()}" if at_limit else problem)
        # the tool's own conditions whatever the policy lists, then the policy's
        failed = unmet(effective_conditions(tool), state, self._limits)
        if failed:
            raise _Rejection("unmet conditions: " + ", ".join(failed), failed)

    def _finish_problem(self, status: str | None, at_limit: bool) -> str | None:
        """Why ``finish`` with ``status`` is not accepted now, or None.
        ``at_limit``: the tool-call limit is reached, so open targets no longer
        stand in the way of ``partial`` and ``stopped`` (D-39)."""
        states = {name: self._state.targets[name] for name in self._targets}
        passed = [name for name, state in states.items() if state.passed]
        still_open = [name for name, state in states.items()
                      if not state.passed and not state.deferred and state.runs < self._limits.runs_per_target]
        if status == "success":
            missing = [name for name in states if name not in passed]
            if missing:
                return ("success needs every target to have passed run on its current spec; "
                        f"not passed: {_names(missing)}")
            return None
        if still_open and not at_limit:
            return (f"{status} needs every target that has not passed to be deferred or out of "
                    f"runs; still open: {_names(still_open)}")
        if status == "partial" and not passed:
            return "partial needs at least one passed target"
        if status == "stopped" and passed:
            return f"stopped needs no passed target; passed: {_names(passed)}"
        return None

    def _limit_message(self) -> str:
        """What every call but an acceptable ``finish`` is told once the limit
        is reached: exactly the statuses that would be accepted now."""
        accepted = [status for status in FINISH_STATUSES if self._finish_problem(status, True) is None]
        return (f"tool call limit reached ({self._limits.tool_calls_per_run} per run); "
                f"only finish with status {' or '.join(accepted)} is accepted")

    def _passed(self) -> list[str]:
        return [name for name in self._targets if self._state.targets[name].passed]

    # -------------------------------------------------------------- tools

    def _facts(self, tool, args, target) -> tuple[GuardReply, dict]:
        facts = _json_object(self._backend.facts())
        facts["remaining"] = {
            "tool_calls": max(0, self._limits.tool_calls_per_run - self._state.tool_calls),
            "targets": {name: {"runs": max(0, self._limits.runs_per_target - state.runs),
                               "probes": max(0, self._limits.probes_per_target - state.probes)}
                        for name, state in ((name, self._state.targets[name]) for name in self._targets)},
        }
        reply = GuardReply("ok", facts)
        return reply, reply.detail

    def _probe(self, tool, args, target: TargetState) -> tuple[GuardReply, dict]:
        target.probes += 1  # the request counts even when it fails
        result = self._backend.probe(args["target"], args["method"], args["path"], dict(args.get("headers") or {}))
        ok, detail = bool(result.ok), _json_object(result.detail)
        body = detail.pop("body", None)
        body = "" if body is None else body if isinstance(body, str) else json.dumps(body, ensure_ascii=False)
        shown = {key: detail[key] for key in ("status", "headers", "error") if key in detail}
        # The whole answer is scanned here, not only the part that is passed on
        # (what is passed on is scanned again with every other answer).
        if self._secret_like(body) or self._secret_like(detail):
            return GuardReply("fail", dict(WITHHELD)), dict(WITHHELD)
        body = body[:MAX_BODY_CHARS]
        logged = {key: shown[key] for key in ("status", "error") if key in shown}
        return GuardReply("ok" if ok else "fail", {**shown, "body": body}), {**logged, "body_chars": len(body)}

    def _store_spec(self, tool, args, target: TargetState) -> tuple[GuardReply, dict]:
        self._backend.check_spec(args["target"], copy.deepcopy(args["spec"]))
        target.spec = args["spec"]
        target.spec_version += 1
        reply = GuardReply("ok", {"spec_version": target.spec_version})
        return reply, reply.detail

    def _render(self, tool, args, target: TargetState) -> tuple[GuardReply, dict]:
        # A render starts the target over: whatever was rendered, validated or
        # passed before belongs to files the backend no longer holds. Cleared
        # before the backend is called, so a render that fails or raises leaves
        # nothing that could be validated, run or committed.
        version = target.spec_version
        target.rendered_version = target.validated_version = 0
        target.last_run = None
        reply = _reply(self._backend.render(args["target"], copy.deepcopy(target.spec)))
        if reply.outcome == "ok":
            target.rendered_version = version
        return reply, reply.detail

    def _validate(self, tool, args, target: TargetState) -> tuple[GuardReply, dict]:
        # A validation, passed or failed, replaces the one a run could have
        # used: an earlier pass is not a pass of what is validated now.
        target.validated_version = 0
        target.last_run = None
        reply = _reply(self._backend.validate(args["target"]))
        if reply.outcome == "ok":
            target.validated_version = target.rendered_version
        return reply, reply.detail

    def _run(self, tool, args, target: TargetState) -> tuple[GuardReply, dict]:
        # Counted before the gates start: a run that blows up has still been spent.
        target.runs += 1
        target.last_run = {"spec_version": target.spec_version, "passed": False}
        reply = _reply(self._backend.run(args["target"]))
        target.last_run["passed"] = reply.outcome == "ok"
        return reply, reply.detail

    def _defer(self, tool, args, target: TargetState) -> tuple[GuardReply, dict]:
        self._backend.defer(args["target"], args["reason"])
        target.deferred = True
        reply = GuardReply("ok", {"deferred": args["target"]})
        return reply, reply.detail

    def _finish(self, tool, args, target) -> tuple[GuardReply, dict]:
        self._state.finished = args["status"]
        self._state.finished_at_limit = self._state.tool_calls > self._limits.tool_calls_per_run
        reply = GuardReply("ok", {"status": args["status"], "passed": self._passed()})
        return reply, reply.detail

    # ---------------------------------------------------------------- log

    def _record(self, started: float, tool, args, outcome: str, detail: dict | None,
                rejection: str | None) -> None:
        """The call's log line, unless it is one of the rejections after the
        tool-call limit that are no longer logged (module notes, D-39)."""
        over = self._state.tool_calls - self._limits.tool_calls_per_run
        if rejection is not None and over > MAX_LOGGED_OVER_LIMIT:
            if over > MAX_LOGGED_OVER_LIMIT + 1:
                return
            rejection += NOT_RECORDED_NOTE
        self._append_log(started, tool, args, outcome, detail, rejection)

    def _append_log(self, started: float, tool, args, outcome: str, detail: dict | None,
                    rejection: str | None) -> None:
        """One line for the call. Of the agent's own text only this is kept:
        the tool name, a ``target`` that is a known target, and ``reason`` and
        ``alternatives`` when the scanner lets the whole of each by."""
        given = args if isinstance(args, dict) else {}
        name = tool if isinstance(tool, str) else type(tool).__name__
        target = given.get("target")
        record = {
            "ts": datetime.fromtimestamp(started, timezone.utc).isoformat(timespec="milliseconds"),
            "tool": "?" if not name or (name not in self._tools and self._secret_like(name)) else name[:100],
            "target": target if isinstance(target, str) and target in self._targets else None,
            "reason": self._loggable(given.get("reason")),
            "alternatives": self._loggable(given.get("alternatives")),
            "outcome": outcome,
            "detail": detail,
            "rejection": rejection,
        }
        line = (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8")
        handle = os.open(self._log_path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(handle, line)
        finally:
            os.close(handle)

    def _loggable(self, value) -> str | None:
        """``value`` cut to the log's length; None when it is no text or the
        scanner objects to it (to the whole of it, before it is cut short)."""
        if not isinstance(value, str) or self._secret_like(value):
            return None
        return value[:MAX_TEXT_CHARS]

    def _error_text(self, error: Exception) -> str:
        """Class name and a short message; the message is dropped when the
        scanner objects to it (to the whole of it, before it is cut short)."""
        name = type(error).__name__
        try:
            message = " ".join(str(error).split())
            if message and not self._secret_like(str(error)) and not self._secret_like(message):
                return f"{name}: {message[:200]}"
        except Exception:  # noqa: BLE001
            pass
        return name


# ------------------------------------------------------------------ helpers

def _target_names(facts) -> tuple[str, ...]:
    targets = facts.get("targets") if isinstance(facts, dict) else None
    if (not isinstance(targets, list) or len(set(map(str, targets))) != len(targets)
            or not all(isinstance(name, str) and name for name in targets)):
        raise ValueError("backend.facts()['targets'] must be a list of distinct, non-empty target names")
    return tuple(targets)


def _shape_validator(input_schema: dict) -> Draft202012Validator:
    """The tool's input schema without the reason/alternatives presence rules,
    which are a check of their own with their own answer."""
    schema = copy.deepcopy(input_schema)
    schema["required"] = [name for name in schema["required"] if name not in _WHY]
    for name in _WHY:
        schema["properties"][name].pop("pattern", None)
    return Draft202012Validator(schema)


def _describe(error) -> str:
    """One schema error as text. Never quotes the offending value."""
    where = "/" + "/".join(str(part) for part in error.absolute_path)
    if error.validator == "required":
        missing = [name for name in error.validator_value if name not in error.instance]
        text = f"missing: {', '.join(missing)}"
    elif error.validator == "additionalProperties" and error.validator_value is False:
        unknown = sorted(set(error.instance) - set(error.schema.get("properties", {})))
        text = f"unknown argument: {', '.join(map(str, unknown))}"
    else:
        text = f"{where}: must satisfy {error.validator}: {json.dumps(error.validator_value)}"
    return text[:300]


def _json_object(value) -> dict:
    """A JSON-only deep copy of ``value``; anything else in it becomes a string."""
    if not isinstance(value, dict):
        raise TypeError(f"backend returned {type(value).__name__}, not an object")
    return json.loads(json.dumps(value, default=str))


def _strings(value, depth: int = 0):
    """Every string in JSON data, keys included."""
    if isinstance(value, str):
        yield value
    elif depth > 50:
        return
    elif isinstance(value, dict):
        for key, item in value.items():
            yield str(key)
            yield from _strings(item, depth + 1)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _strings(item, depth + 1)


def _reply(result) -> GuardReply:
    return GuardReply("ok" if result.ok else "fail", _json_object(result.detail))


def _names(names: list[str]) -> str:
    return "; ".join(names)
