"""The boundary between the harness and an agent runtime.

An adapter does two things: expose the harness tools to its runtime, and hand the
runtime's tool calls to the harness tool executor. Nothing else may depend on a
specific runtime.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Protocol

from harness.context import AgentRef, RunContext


@dataclass
class Usage:
    cost_usd: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0
    credits: float | None = None   # None: the runtime could not tell what the session cost
    cost_unit: str = "usd"         # "usd" or "credits"

    def to_dict(self) -> dict:
        data = asdict(self)
        del data["cost_unit"]
        if self.cost_unit != "credits":
            del data["credits"]
        return data


@dataclass
class SessionSpec:
    system_prompt: str
    workdir: Path
    agent: AgentRef
    ctx: RunContext


@dataclass
class SessionResult:
    final_text: str
    stop_reason: str
    usage: Usage


class Session(Protocol):
    def send(self, message: str) -> SessionResult: ...


class Runtime(Protocol):
    supports_native_skills: bool
    cost_unit: str   # the unit its sessions report their cost in; "usd" when an adapter does not say

    def start_session(self, spec: SessionSpec) -> Session: ...
