"""What the guard calls once it has allowed a tool: the backend protocol.

The guard decides whether a call may happen; a ``ToolBackend`` does the work
(render, gates, the request to the SUT). The guard holds one lock for a whole
call, so a backend never sees two calls at once.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Mapping, Protocol


@dataclass(frozen=True)
class ToolResult:
    """``ok``: the tool did what was asked. ``detail``: JSON data for the agent."""

    ok: bool
    detail: dict = field(default_factory=dict)


class SpecError(Exception):
    """A spec does not match the slot schema. ``pointer`` is a JSON Pointer to
    the offending value."""

    def __init__(self, pointer: str, message: str) -> None:
        super().__init__(f"{pointer or '/'}: {message}")
        self.pointer = pointer
        self.message = message


class ToolBackend(Protocol):
    def facts(self) -> dict:
        """Facts of the run. ``targets`` is the list of target names; the guard
        adds the remaining counts itself."""

    def probe(self, target: str, method: str, path: str, headers: Mapping[str, str]) -> ToolResult:
        """One read request to the SUT. ``detail``: ``status``, ``headers``, ``body``."""

    def check_spec(self, target: str, spec: dict) -> None:
        """Raise :class:`SpecError` unless ``spec`` fits the slot schema."""

    def render(self, target: str, spec: dict) -> ToolResult: ...

    def validate(self, target: str) -> ToolResult: ...

    def run(self, target: str) -> ToolResult: ...

    def defer(self, target: str, reason: str) -> None: ...
