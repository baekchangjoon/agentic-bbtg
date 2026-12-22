"""Reads the policy file. Nothing here decides what the agent does."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

import yaml

ACTION_MODES = ("execute", "notify_only")
EVALUATION_SCOPES = ("full", "format")
MODULE_EXPOSURES = ("delegate", "skill_tool", "native_skill", "preload")


@dataclass(frozen=True)
class Limits:
    max_cost: float | None = None
    max_sessions: int | None = None
    max_delegate_depth: int | None = None
    max_wall_minutes: float | None = None


@dataclass(frozen=True)
class Policy:
    actions: dict[str, str]
    notify_channel: str
    notify_options: dict
    final_check_enabled: bool
    host_commands: bool
    image: str
    limits: Limits
    format_rules: list[str] = field(default_factory=list)
    secret_env_names: list[str] = field(default_factory=list)
    module_exposure: str = "native_skill"
    evaluation_before_commit: str = "full"
    evaluation_repeats: int = 2

    def action_mode(self, kind: str) -> str:
        return self.actions.get(kind, self.actions.get("default", "execute"))

    def secret_values(self) -> list[str]:
        values = [os.environ.get(name, "") for name in self.secret_env_names]
        return [value for value in values if value]

    def summary(self) -> str:
        lines = [
            "되돌리기 어려운 행위 (execute = 실행, notify_only = 알림만):",
            *[f"  - {kind}: {mode}" for kind, mode in self.actions.items()],
            f"알림 통로 (notify.channel): {self.notify_channel}",
            f"커밋 전 최종 확인 (final_check.enabled): {self.final_check_enabled}",
            f"호스트 명령 실행 (execution.host_commands): {self.host_commands}",
            "커밋 전 평가 (evaluation, 이벤트 기반 동작 테스트에만 해당한다): "
            f"before_commit={self.evaluation_before_commit}, repeats={self.evaluation_repeats}",
            "상한 (limits, 비어 있으면 제한 없음): "
            f"max_cost={self.limits.max_cost}, max_sessions={self.limits.max_sessions}, "
            f"max_delegate_depth={self.limits.max_delegate_depth}, "
            f"max_wall_minutes={self.limits.max_wall_minutes}",
        ]
        return "\n".join(lines)


def load_policy(path: Path) -> Policy:
    data = yaml.safe_load(Path(path).read_text()) or {}
    actions = dict(data.get("actions") or {})
    actions.setdefault("default", "execute")
    for kind, mode in actions.items():
        if mode not in ACTION_MODES:
            raise ValueError(f"actions.{kind} must be one of {ACTION_MODES}, got {mode!r}")
    notify = data.get("notify") or {}
    exposure = (data.get("agent") or {}).get("module_exposure", "native_skill")
    if exposure not in MODULE_EXPOSURES:
        raise ValueError(f"agent.module_exposure must be one of {MODULE_EXPOSURES}, got {exposure!r}")
    evaluation = data.get("evaluation") or {}
    before_commit = evaluation.get("before_commit", "full")
    if before_commit not in EVALUATION_SCOPES:
        raise ValueError(f"evaluation.before_commit must be one of {EVALUATION_SCOPES}, got {before_commit!r}")
    repeats = evaluation.get("repeats", 2)
    if isinstance(repeats, bool) or not isinstance(repeats, int) or repeats < 1:
        raise ValueError(f"evaluation.repeats must be an integer of at least 1, got {repeats!r}")
    execution = data.get("execution") or {}
    return Policy(
        actions=actions,
        notify_channel=notify.get("channel", "github_comment"),
        notify_options=dict(notify.get("options") or {}),
        final_check_enabled=bool((data.get("final_check") or {}).get("enabled", True)),
        host_commands=bool(execution.get("host_commands", False)),
        image=execution.get("image", "bbtg-sandbox:local"),
        limits=Limits(**(data.get("limits") or {})),
        format_rules=list(data.get("format_rules") or []),
        module_exposure=exposure,
        evaluation_before_commit=before_commit,
        evaluation_repeats=repeats,
        secret_env_names=list((data.get("secrets") or {}).get("env_names") or []),
    )
