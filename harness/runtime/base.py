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

    def to_dict(self) -> dict:
        return asdict(self)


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

    def start_session(self, spec: SessionSpec) -> Session: ...
