"""Guard state: what has happened to each target, and to the run.

Only the guard writes the state file. Every save goes to a temporary file in
the same directory and replaces the old file in one step, so a reader never
sees half a file.
"""
from __future__ import annotations

import json
import os
import tempfile
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path


class StateError(Exception):
    """The state file exists but cannot be used."""


@dataclass
class TargetState:
    spec_version: int = 0
    rendered_version: int = 0
    validated_version: int = 0
    runs: int = 0
    probes: int = 0
    last_run: dict | None = None  # {"spec_version": int, "passed": bool}
    deferred: bool = False
    spec: dict | None = None

    @property
    def passed(self) -> bool:
        """The latest run passed, and it ran the current, validated spec."""
        last = self.last_run
        return (not self.deferred and last is not None and last["passed"] is True
                and last["spec_version"] == self.spec_version == self.validated_version)


@dataclass
class GuardState:
    tool_calls: int = 0
    finished: str | None = None  # the accepted finish status
    # The finish was accepted after the tool-call limit was reached: targets it
    # left open were cut by the limit (decision D-39).
    finished_at_limit: bool = False
    targets: dict[str, TargetState] = field(default_factory=dict)


def load_state(path: Path) -> GuardState:
    """The saved state, or a new one when ``path`` does not exist."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return GuardState()
    try:
        data = json.loads(text)
        known = {item.name for item in fields(TargetState)}
        targets = {name: TargetState(**{key: value for key, value in saved.items() if key in known})
                   for name, saved in data["targets"].items()}
        return GuardState(tool_calls=int(data["tool_calls"]), finished=data["finished"],
                          finished_at_limit=data.get("finished_at_limit") is True, targets=targets)
    except (ValueError, KeyError, TypeError, AttributeError) as error:
        raise StateError(f"{path}: not a guard state file: {error}") from error


def save_state(path: Path, state: GuardState) -> None:
    text = json.dumps(asdict(state), ensure_ascii=False)
    handle, temporary = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as file:
            file.write(text)
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise
