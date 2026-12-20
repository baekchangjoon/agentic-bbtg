"""The real tools behind the guard: renderer, gates, one request to the SUT.

:class:`PipelineBackend` implements :class:`~agentic_bbtg.declarative.backend.ToolBackend`
with the pipeline's own parts. It decides nothing about whether a call may
happen (the guard did, before it got here) and it writes nothing that leaves the
run: no record, no ref, no work branch. What it keeps, the finishing code of
``run_declarative`` reads once the session is over (:meth:`passed_head`,
:meth:`passed_time`, :meth:`gate_entries`, :attr:`deferred`).

Per target it holds the files of the latest ``render``, what the latest
``validate`` left for ``run`` (:class:`~agentic_bbtg.gates.ValidatedAttempt`) and
every attempt the gates judged. A ``render``, whether it succeeds or not, throws
away the files, the validation and the passed result that were there before it,
and removes their trees from the build root; :meth:`cleanup` removes what is left
at the end. The gates clean nothing themselves.

The guard's state says what has passed; this backend never holds a passed result
the guard no longer counts (decision D-31). A passed result is dropped by every
call that makes the guard drop it: a spec that is accepted (``check_spec``), a
``render``, a ``validate`` (a new validation has not been run yet), a ``run`` that
does not pass, a ``defer``.

What goes back to the agent (``detail``) is small and structured. Generated file
contents, build output beyond a bounded tail and the SUT's response beyond what
:mod:`~agentic_bbtg.declarative.probe` returns are never in it; the guard scans
all of it once more before it is returned.
"""
from __future__ import annotations

import dataclasses
import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from agentic_bbtg import gates
from agentic_bbtg.declarative.backend import SpecError, ToolResult
from agentic_bbtg.declarative.probe import METHODS as PROBE_METHODS
from agentic_bbtg.declarative.probe import ProbeError
from agentic_bbtg.generate.render import (GeneratedFile, RenderError, RestTarget, SlotError,
                                          Template, render)
from agentic_bbtg.guardrails import secrets

MAX_MESSAGE_CHARS = 1500      # a gate's own message in a failure detail
MAX_FAILURE_MESSAGE_CHARS = 300
MAX_FAILURES = 50
MAX_LISTED = 30               # paths, findings, test ids in one detail
MAX_DEFER_NOTE_CHARS = 500
ACTION = "generate"


@dataclass
class _Work:
    """What the backend knows of one target."""

    method: str
    path: str
    files: tuple[GeneratedFile, ...] | None = None
    validated: gates.ValidatedAttempt | None = None
    attempts: list[gates.AttemptResult] = field(default_factory=list)
    passed_head: str | None = None
    passed_at: float | None = None   # clock() when the passing run ended
    trees: list[str] = field(default_factory=list)  # build root directories of this target


class PipelineBackend:
    def __init__(self, *, run_id: str, trigger: str, targets: Mapping[str, tuple[str, str]],
                 template: Template, rest_target: Callable[[str, str], RestTarget],
                 allow_hosts: Sequence[str], build: Any, values: Mapping[str, Any],
                 repo: Path | str, base: str, base_coverage: gates.Coverage | None,
                 sut_url: str, probe_timeout: float,
                 remove_tree: Callable[[Path], None] | None = None,
                 clock: Callable[[], float] = time.monotonic) -> None:
        """``targets``: target name -> (method, path), in the rule table's order.
        ``build``: the run's build environment (``workdir``, ``runner``,
        ``coverage_reader``, ``probe``). ``rest_target(method, path)`` gives what
        the renderer needs to know of a target. ``remove_tree`` removes one
        directory of the build root (default: :func:`shutil.rmtree`, errors ignored)."""
        self.run_id = run_id
        self.trigger = trigger
        self.template = template
        self.build = build
        self.values = values
        self.sut_url = sut_url
        self.probe_timeout = float(probe_timeout)
        self._rest_target = rest_target
        self._allow_hosts = tuple(allow_hosts)
        self._work = {name: _Work(method, path) for name, (method, path) in targets.items()}
        self._ctx = gates.make_gate_context(
            build.workdir, values, build.runner, repo=repo, base=base,
            coverage_reader=build.coverage_reader, base_coverage=base_coverage)
        self._remove_tree = remove_tree or _rmtree
        self._clock = clock
        self.deferred: dict[str, str] = {}   # target -> the agent's reason

    # ------------------------------------------------------------ ToolBackend

    def facts(self) -> dict:
        """Trigger, targets, the slot schema and where the SUT is. No secret, no
        path of this machine, nothing the SUT or the environment said."""
        return {
            "trigger": self.trigger,
            "targets": list(self._work),
            "target_details": [{"target": name, "method": work.method, "path": work.path}
                               for name, work in self._work.items()],
            "template": {"kind": self.template.kind, "version": self.template.version},
            "slot_schema": self.template.descriptor.get("slots"),
            "sut": {"base_url": self.sut_url, "probe_methods": list(PROBE_METHODS)},
        }

    def probe(self, target: str, method: str, path: str, headers: Mapping[str, str]) -> ToolResult:
        try:
            response = self.build.probe(method, path, dict(headers or {}), self.probe_timeout)
        except ValueError as error:   # not a plain read request; nothing was sent
            return ToolResult(False, {"error": f"request refused: {_cut(str(error), 300)}"})
        except ProbeError as error:   # no HTTP response at all
            return ToolResult(False, {"error": f"no response: {_cut(str(error), 300)}"})
        return ToolResult(True, {"status": response.status, "headers": dict(response.headers),
                                 "body": response.body})

    def check_spec(self, target: str, spec: dict) -> None:
        self._rendered(target, spec)
        # The guard stores a spec that fits: what passed was of the spec before.
        self._drop_passed(self._work[target])

    def render(self, target: str, spec: dict) -> ToolResult:
        work = self._work[target]
        # Before anything can fail: a render that does not succeed leaves no
        # files, no validation and no passed result of an earlier one.
        self._forget(work)
        try:
            files = self._rendered(target, spec)
            # before anything reaches a tree or a commit
            secrets.check(f"generated files for {target}", [(f.path, f.content) for f in files])
        except SpecError as error:
            return ToolResult(False, {"error": "the spec does not fit the slot schema",
                                      "pointer": error.pointer, "message": error.message})
        except secrets.SecretFound:
            return ToolResult(False, {"error": "render refused: the rendered files would hold "
                                               "secret-like content"})
        work.files = tuple(files)
        return ToolResult(True, {"files": [f.path for f in files][:MAX_LISTED],
                                 "file_count": len(files)})

    def validate(self, target: str) -> ToolResult:
        work = self._work[target]
        if work.files is None:
            return ToolResult(False, {"error": "nothing is rendered for this target"})
        self._drop_validation(work)
        self._drop_passed(work)   # what passed was run on the validation before
        gate_target = self._gate_target(target, work)
        validated = gates.validate_attempt(gate_target, work.files, len(work.attempts) + 1,
                                           self._ctx)
        work.trees.append(validated.target_dir)
        if validated.ok:
            work.validated = validated
            return ToolResult(True, {"gates": _statuses(validated.gates)})
        # A failed validation is an attempt the gates judged: gates.json keeps it
        # (green and coverage are not-run; nothing is built for this).
        work.attempts.append(gates.run_attempt(validated, self._ctx))
        self._remove(work, validated.target_dir)
        return ToolResult(False, _failure_detail(validated.gates))

    def run(self, target: str) -> ToolResult:
        work = self._work[target]
        if work.validated is None:
            return ToolResult(False, {"error": "nothing is validated for this target"})
        self._drop_passed(work)
        result = gates.run_attempt(work.validated, self._ctx)
        result = dataclasses.replace(result, attempt=len(work.attempts) + 1)
        work.attempts.append(result)
        if result.passed and result.head:
            work.passed_head, work.passed_at = result.head, self._clock()
            return ToolResult(True, {"attempt": result.attempt, "gates": _statuses(result.gates)})
        detail = _failure_detail(result.gates)
        detail["attempt"] = result.attempt
        return ToolResult(False, detail)

    def defer(self, target: str, reason: str) -> None:
        self.deferred[target] = str(reason)[:MAX_DEFER_NOTE_CHARS]
        work = self._work.get(target)
        if work is not None:   # D-12: a deferred target is not committed
            self._drop_passed(work)

    # --------------------------------------------------------- for finishing

    def passed_head(self, target: str) -> str | None:
        """The commit holding the files whose latest run passed every gate, or
        None (never run, failed, or since then given a new spec, rendered or
        validated again, or deferred)."""
        work = self._work.get(target)
        return None if work is None else work.passed_head

    def passed_time(self, target: str) -> float | None:
        """When (``clock``, monotonic by default) the passing run of
        :meth:`passed_head` ended; None when there is none."""
        work = self._work.get(target)
        return None if work is None or work.passed_head is None else work.passed_at

    def gate_entries(self) -> tuple[dict | None, list[dict]]:
        """``(settings, entries)`` for ``gates.json``: every attempt the gates
        judged in this session, per target in the targets' order."""
        outcomes = []
        for name, work in self._work.items():
            if not work.attempts:
                continue
            last = work.attempts[-1]
            passed = work.passed_head is not None and last.passed
            outcomes.append(gates.TargetOutcome(
                self._gate_target(name, work), list(work.attempts),
                max_attempts=gates._max_attempts(self.values), passed=passed,
                abandoned=not passed, reason="" if passed else last.reason))
        if not outcomes:
            return None, []
        document = gates.GatesResult(self.run_id, outcomes, self._ctx.green_runs,
                                     gates._max_attempts(self.values),
                                     self._ctx.static_engine).document()
        return document["settings"], document["targets"]

    def leftover_trees(self) -> list[str]:
        """The paths of the trees this backend still has in the build root.
        Takes no lock and removes nothing: for when a call may still be running."""
        root = Path(self._ctx.root)
        return [str(root / tree) for work in list(self._work.values()) for tree in list(work.trees)]

    def cleanup(self) -> None:
        """Remove every tree this backend left in the build root."""
        for work in self._work.values():
            for tree in list(work.trees):
                self._remove(work, tree)
            work.validated = None

    # ---------------------------------------------------------------- inside

    def _rendered(self, target: str, spec: dict) -> list[GeneratedFile]:
        work = self._work[target]
        try:
            return render(self.template, spec, self._rest_target(work.method, work.path))
        except SlotError as error:
            raise SpecError(error.pointer, error.message) from None
        except RenderError as error:
            raise SpecError("", str(error)) from None

    def _gate_target(self, target: str, work: _Work) -> gates.GateTarget:
        return gates.GateTarget(target=target, action=ACTION, template=self.template,
                                render_target=self._rest_target(work.method, work.path),
                                allow_hosts=self._allow_hosts, files=work.files or ())

    def _forget(self, work: _Work) -> None:
        """New files: what was validated and what passed belong to the old ones."""
        self._drop_validation(work)
        self._drop_passed(work)
        work.files = None

    @staticmethod
    def _drop_passed(work: _Work) -> None:
        work.passed_head = work.passed_at = None

    def _drop_validation(self, work: _Work) -> None:
        if work.validated is not None:
            self._remove(work, work.validated.target_dir)
            work.validated = None

    def _remove(self, work: _Work, tree: str) -> None:
        if tree in work.trees:
            work.trees.remove(tree)
        root = Path(self._ctx.root)
        path = root / tree
        if tree and path.parent == root:  # one directory of the build root, nothing else
            self._remove_tree(path)


# ------------------------------------------------------------------ helpers

def _rmtree(path: Path) -> None:
    import shutil
    shutil.rmtree(path, ignore_errors=True)


def _cut(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit] + "…"


def _statuses(results: Sequence[gates.GateResult]) -> list[dict]:
    return [{"name": g.name, "status": g.status} for g in results
            if g.name in gates.BUILD_GATES]


def _failure_detail(results: Sequence[gates.GateResult]) -> dict:
    """The failing gate, why, and what the agent can act on: the failed cases
    with expected and actual status (green), the cases that added no coverage
    (coverage), a bounded message (the rest)."""
    failed = next((g for g in results if g.status == "fail"), None)
    if failed is None:
        return {"error": "the gates did not pass", "gates": _statuses(results)}
    detail: dict[str, Any] = {"gate": failed.name, "reason": failed.reason,
                              "gates": _statuses(results)}
    inner = failed.detail
    if failed.name == "green" and isinstance(inner, Mapping):
        detail["failures"] = [_case_failure(f) for f in
                              (inner.get("failures") or [])[:MAX_FAILURES]
                              if isinstance(f, Mapping)]
        return detail
    if failed.name == "coverage" and isinstance(inner, Mapping):
        per_test = inner.get("per_test") if isinstance(inner.get("per_test"), Mapping) else {}
        detail["new_lines_per_case"] = {_case_name(test): int((gain or {}).get("new_lines", 0))
                                        for test, gain in list(per_test.items())[:MAX_LISTED]}
        for key in ("no_increase", "missing"):
            names = inner.get(key)
            if names:
                detail[key] = [_case_name(name) for name in list(names)[:MAX_LISTED]]
        return detail
    detail["message"] = _message(failed.name, inner)
    return detail


def _case_failure(failure: Mapping) -> dict:
    return {"case": str(failure.get("case") or ""),
            "message": _cut(str(failure.get("message") or ""), MAX_FAILURE_MESSAGE_CHARS),
            "expected_status": failure.get("expected_status"),
            "actual_status": failure.get("actual_status")}


def _case_name(test_id: Any) -> str:
    """``<class>#<case>`` -> ``<case>``."""
    return str(test_id).rsplit("#", 1)[-1]


def _message(gate: str, inner: Any) -> str:
    if isinstance(inner, str):
        return _cut(inner, MAX_MESSAGE_CHARS)
    if not isinstance(inner, Mapping):
        return ""
    if gate == "compile":
        output = str(inner.get("output") or "")
        return output[-MAX_MESSAGE_CHARS:]
    if gate == "static":
        findings = [{key: f.get(key) for key in ("rule", "path", "line", "message") if key in f}
                    for f in (inner.get("findings") or [])[:MAX_LISTED] if isinstance(f, Mapping)]
        return _cut(json.dumps(findings, ensure_ascii=False), MAX_MESSAGE_CHARS)
    if gate == "paths":
        bad = [{key: v.get(key) for key in ("path", "reason") if key in v}
               for v in (inner.get("violations") or [])[:MAX_LISTED] if isinstance(v, Mapping)]
        return _cut(json.dumps(bad, ensure_ascii=False), MAX_MESSAGE_CHARS)
    return _cut(json.dumps(inner, ensure_ascii=False, default=str), MAX_MESSAGE_CHARS)
