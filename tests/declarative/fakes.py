"""Deterministic test doubles for the declarative guard.

``FakeBackend`` implements the ``ToolBackend`` protocol without rendering,
building or touching a network. Tests configure, per target, a queue of
results for ``validate`` and ``run`` and a queue of spec errors; each call
consumes one entry and an empty queue means success. Every backend method
that is invoked is appended to ``calls`` as ``(method_name, target)``.
"""
from __future__ import annotations

import threading
import time
from contextlib import contextmanager
from typing import Iterator, Mapping, Sequence

from agentic_bbtg.declarative.backend import SpecError, ToolResult

DEFAULT_PROBE_DETAIL = {"status": 200, "headers": {"Content-Type": "application/json"}, "body": "{}"}


class FakeBackend:
    def __init__(
        self,
        targets: Sequence[str],
        *,
        run_results: Mapping[str, Sequence[ToolResult]] | None = None,
        validate_results: Mapping[str, Sequence[ToolResult]] | None = None,
        probe_response: ToolResult | None = None,
        spec_errors: Mapping[str, Sequence[SpecError | None]] | None = None,
        delay: float = 0.0,
    ) -> None:
        self.targets = list(targets)
        self.probe_response = probe_response or ToolResult(True, dict(DEFAULT_PROBE_DETAIL))
        self.delay = delay
        self._run_results = {key: list(value) for key, value in (run_results or {}).items()}
        self._validate_results = {key: list(value) for key, value in (validate_results or {}).items()}
        self._spec_errors = {key: list(value) for key, value in (spec_errors or {}).items()}
        # Observations for assertions.
        self.calls: list[tuple[str, str | None]] = []
        self.probes: list[tuple[str, str, str, dict]] = []
        self.rendered: list[tuple[str, dict]] = []
        self.deferred: list[tuple[str, str]] = []
        self.max_in_flight = 0
        self._in_flight = 0
        self._lock = threading.Lock()

    def count(self, method: str, target: str | None = None) -> int:
        """How many times ``method`` was invoked (for ``target`` when given)."""
        with self._lock:
            return sum(1 for name, seen in self.calls
                       if name == method and (target is None or seen == target))

    @contextmanager
    def _invoked(self, method: str, target: str | None) -> Iterator[None]:
        with self._lock:
            self.calls.append((method, target))
            self._in_flight += 1
            self.max_in_flight = max(self.max_in_flight, self._in_flight)
        try:
            if self.delay:
                time.sleep(self.delay)
            yield
        finally:
            with self._lock:
                self._in_flight -= 1

    @staticmethod
    def _next(queues: dict, target: str, default):
        queue = queues.get(target)
        return queue.pop(0) if queue else default

    # ------------------------------------------------------------ ToolBackend

    def facts(self) -> dict:
        with self._invoked("facts", None):
            return {"targets": list(self.targets)}

    def probe(self, target: str, method: str, path: str, headers: Mapping[str, str]) -> ToolResult:
        with self._invoked("probe", target):
            self.probes.append((target, method, path, dict(headers or {})))
            return ToolResult(self.probe_response.ok, dict(self.probe_response.detail))

    def check_spec(self, target: str, spec: dict) -> None:
        with self._invoked("check_spec", target):
            error = self._next(self._spec_errors, target, None)
            if error is not None:
                raise error

    def render(self, target: str, spec: dict) -> ToolResult:
        with self._invoked("render", target):
            self.rendered.append((target, spec))
            return ToolResult(True, {"files": [f"src/test/java/Fake{len(self.rendered)}Test.java"]})

    def validate(self, target: str) -> ToolResult:
        with self._invoked("validate", target):
            return self._next(self._validate_results, target, ToolResult(True, {"gates": "validated"}))

    def run(self, target: str) -> ToolResult:
        with self._invoked("run", target):
            return self._next(self._run_results, target, ToolResult(True, {"gates": "passed"}))

    def defer(self, target: str, reason: str) -> None:
        with self._invoked("defer", target):
            self.deferred.append((target, reason))
