"""Run-wide and per-agent identity passed to every part of the harness."""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from pathlib import Path


@dataclass(frozen=True)
class AgentRef:
    agent_id: str
    parent_agent_id: str | None
    depth: int

    def to_json(self) -> str:
        return json.dumps(asdict(self))

    @classmethod
    def from_json(cls, text: str) -> "AgentRef":
        return cls(**json.loads(text))


@dataclass(frozen=True)
class RunContext:
    run_id: str
    workdir: Path
    project_root: Path
    policy_path: Path
    runtime_name: str
    request: str
    trigger: dict

    def to_json(self) -> str:
        data = asdict(self)
        for key in ("workdir", "project_root", "policy_path"):
            data[key] = str(data[key])
        return json.dumps(data, ensure_ascii=False)

    @classmethod
    def from_json(cls, text: str) -> "RunContext":
        data = json.loads(text)
        for key in ("workdir", "project_root", "policy_path"):
            data[key] = Path(data[key])
        return cls(**data)
