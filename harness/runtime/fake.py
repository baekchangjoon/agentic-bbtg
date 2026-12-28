"""A scripted runtime for testing the harness without a model.

Each session consumes the next script. A script receives the session's tool
executor and the message it was sent, calls tools, and returns the final text.
"""
from __future__ import annotations

from typing import Callable

from harness.runtime.base import SessionResult, SessionSpec, Usage
from harness.tools.executor import ToolExecutor, build_executor

Script = Callable[[ToolExecutor, str], str]


class FakeRuntime:
    def __init__(self, scripts: list[Script], notifier=None, costs: list[float] | None = None,
                 supports_native_skills: bool = False, cost_unit: str = "usd",
                 credits: list[float | None] | None = None):
        self.scripts = list(scripts)
        self.notifier = notifier
        self.supports_native_skills = supports_native_skills
        self.costs = list(costs or [])
        self.cost_unit = cost_unit
        self.credits = list(credits or [])
        self.specs: list[SessionSpec] = []
        self.messages: list[str] = []

    def start_session(self, spec: SessionSpec) -> "FakeSession":
        index = len(self.specs)
        if index >= len(self.scripts):
            raise RuntimeError(f"no script for session #{index + 1}")
        self.specs.append(spec)
        cost = self.costs[index] if index < len(self.costs) else 0.0
        credits = self.credits[index] if index < len(self.credits) else 0.0
        return FakeSession(self, spec, self.scripts[index], cost, credits)


class FakeSession:
    def __init__(self, runtime: FakeRuntime, spec: SessionSpec, script: Script, cost: float,
                 credits: float | None):
        self.runtime, self.spec, self.script, self.cost = runtime, spec, script, cost
        self.credits = credits

    def send(self, message: str) -> SessionResult:
        self.runtime.messages.append(message)
        tools = build_executor(self.spec.ctx, self.spec.agent, self.runtime, self.runtime.notifier)
        final_text = self.script(tools, message)
        return SessionResult(final_text, "completed", Usage(
            cost_usd=self.cost, credits=self.credits, cost_unit=self.runtime.cost_unit))
