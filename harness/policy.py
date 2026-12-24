"""Reads the policy file. Nothing here decides what the agent does."""
from __future__ import annotations

import os
import posixpath
from dataclasses import dataclass, field
from pathlib import Path

import yaml

ACTION_MODES = ("execute", "notify_only")
EVALUATION_SCOPES = ("full", "format")
SKILL_EXPOSURES = ("delegate", "skill_tool", "native_skill", "preload")
OLD_EXPOSURE_KEY = "module_exposure"   # still read, so that a policy written before the rename keeps working
MAIN_ROLES = ("judge_only", "judge_and_work")


@dataclass(frozen=True)
class Limits:
    max_cost: float | None = None
    max_sessions: int | None = None
    max_delegate_depth: int | None = None
    max_wall_minutes: float | None = None


@dataclass(frozen=True)
class Mount:
    """A host folder attached to the container besides the working folder."""
    host: Path
    container: str
    read_only: bool = False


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
    skill_exposure: str = "delegate"
    evaluation_before_commit: str = "full"
    evaluation_repeats: int = 2
    mounts: list[Mount] = field(default_factory=list)
    main_role: str = "judge_only"
    final_check_clean_run: bool = True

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
            f"깨끗한 컨테이너에서 한 번 더 확인 (final_check.clean_run): {self.final_check_clean_run}",
            f"메인 에이전트의 역할 (agent.main_role): {self.main_role}",
            f"호스트 명령 실행 (execution.host_commands): {self.host_commands}",
            "커밋 전 평가 (evaluation, 이벤트 기반 동작 테스트에만 해당한다): "
            f"before_commit={self.evaluation_before_commit}, repeats={self.evaluation_repeats}",
            "상한 (limits, 비어 있으면 제한 없음): "
            f"max_cost={self.limits.max_cost}, max_sessions={self.limits.max_sessions}, "
            f"max_delegate_depth={self.limits.max_delegate_depth}, "
            f"max_wall_minutes={self.limits.max_wall_minutes}",
        ]
        if self.mounts:   # the agent is told where they are in the container, not where they come from
            places = ", ".join(f"{mount.container} ({'읽기 전용' if mount.read_only else '쓰기 가능'})"
                               for mount in self.mounts)
            lines.append(f"컨테이너에 더 붙인 폴더 (execution.mounts): {places}")
        return "\n".join(lines)


# Places in the container a mount may not take, hide or sit under: the working folder, where the
# harness keeps each command's output, the static checkers the agent is told to use, and the
# kernel's own folders (a container with one of those replaced does not start).
RESERVED_PLACES = ("/work", "/run", "/opt/quality-skills", "/proc", "/sys", "/dev")
MOUNT_KEYS = {"host", "container", "read_only"}


def _overlaps(one: str, other: str) -> bool:
    return one == other or one.startswith(other + "/") or other.startswith(one + "/")


def _nested(one: Path, other: Path) -> bool:
    return one == other or one in other.parents or other in one.parents


def _read_mounts(entries) -> list[Mount]:
    """Refuses anything that is not a plain folder-to-folder mount clear of the reserved places."""
    mounts: list[Mount] = []
    if entries is not None and not isinstance(entries, list):
        raise ValueError(f"execution.mounts must be a list, got {type(entries).__name__}")
    for entry in entries or []:
        if not isinstance(entry, dict) or "host" not in entry:
            raise ValueError(f"execution.mounts entries need host and container, got {entry!r}")
        unknown = set(entry) - MOUNT_KEYS   # "readonly: true" must not quietly become a writable mount
        if unknown:
            raise ValueError(f"execution.mounts entry has unknown keys {sorted(unknown)}; "
                             f"the keys are {sorted(MOUNT_KEYS)}")
        container = entry.get("container")
        if not isinstance(container, str) or not container:
            raise ValueError(f"execution.mounts entry has no container path: {entry!r}")
        read_only = entry.get("read_only", False)
        if not isinstance(read_only, bool):
            raise ValueError(f"execution.mounts read_only must be true or false, got {read_only!r}")
        host = Path(str(entry["host"])).expanduser()
        if not host.is_absolute() or not container.startswith("/"):
            raise ValueError(f"execution.mounts paths must be absolute: {entry!r}")
        for mark, name in ((",", "comma"), ('"', "quote")):   # either would break the --mount argument
            if mark in str(host) or mark in container:
                raise ValueError(f"execution.mounts paths cannot hold a {name}: {entry!r}")
        # docker reads --mount as one CSV record: a line break would cut the rest off, read-only included
        if any(ord(char) < 32 or ord(char) == 127 for char in str(host) + container):
            raise ValueError(f"execution.mounts paths cannot hold a control character: {entry!r}")
        # judged as Docker will place it: ".." resolved, repeated slashes folded ("//work" is "/work")
        place = posixpath.normpath("/" + container.lstrip("/"))
        if place == "/":
            raise ValueError("execution.mounts cannot replace the root of the container")
        for reserved in RESERVED_PLACES:
            if _overlaps(place, reserved):
                raise ValueError(f"execution.mounts cannot be placed at, under or over {reserved}: {container}")
        if not host.is_dir():   # a socket or a file is not a folder; a missing folder is a mistake
            raise ValueError(f"execution.mounts host must be an existing folder: {host}")
        host = host.resolve()   # links are followed here; what is checked and attached is the real folder
        for earlier in mounts:
            if _overlaps(place, earlier.container):
                raise ValueError(f"execution.mounts places overlap: {earlier.container} and {place}")
            if _nested(host, earlier.host):
                raise ValueError(f"execution.mounts host folders overlap: {earlier.host} and {host}")
        mounts.append(Mount(host, place, read_only))
    return mounts


def _docker_sockets() -> list[Path]:
    """Where the Docker daemon listens on this host. Reaching it from the container is host access."""
    named = [Path("/var/run/docker.sock"), Path("/run/docker.sock"), Path.home() / ".docker/run/docker.sock"]
    if os.environ.get("XDG_RUNTIME_DIR"):   # rootless Docker
        named.append(Path(os.environ["XDG_RUNTIME_DIR"]) / "docker.sock")
    address = os.environ.get("DOCKER_HOST", "")
    if address.startswith("unix://"):
        named.append(Path(address[len("unix://"):]))
    found = []
    for path in named:
        found.append(path)
        try:   # the socket may be a link: both the folder the link is in and the folder it points into count
            found.append(path.parent.resolve() / path.name)
            found.append(path.resolve())
        except OSError:
            pass
    return found


def refuse_unsafe_mounts(policy: "Policy", ctx) -> None:
    """Checked wherever a container may be made, not only when the run starts: the tools run in a
    process of their own that reads the policy again, and a link may have been moved in between."""
    code_root = Path(__file__).resolve().parents[1]
    refuse_mounts_over(
        policy.mounts,
        holds={"project root": ctx.project_root, "policy file": ctx.policy_path, "harness repository": code_root},
        overlaps={"working folder": ctx.workdir, "run state": ctx.state_dir,
                  "harness code": code_root / "harness", "agent declarations": ctx.project_root / "agent",
                  "skills": ctx.project_root / "skills",
                  "policy folder": ctx.policy_path.parent, "harness repository data": code_root / ".git",
                  "harness environment": code_root / ".venv"})


def refuse_mounts_over(mounts: list[Mount], holds: dict[str, Path], overlaps: dict[str, Path]) -> None:
    """A mounted folder is the agent's to read and, unless read-only, to write.

    holds: what no mounted folder may contain (the project, the policy file, the harness repository).
    overlaps: what no mounted folder may contain or lie inside. The harness package, the agent
    declarations and the run state are these: a mount inside them reaches them just as well. So is
    the working folder: a folder inside it is the agent's to replace with a link to anywhere, and
    the next run would attach where the link points.
    A folder that holds the Docker socket would hand over the host.
    """
    for mount in mounts:
        for socket_path in _docker_sockets():
            if mount.host == socket_path or mount.host in socket_path.parents:
                raise ValueError(f"the mounted folder ({mount.host}) holds the Docker socket ({socket_path})")
        for name, path in holds.items():
            path = Path(path).resolve()
            if path == mount.host or mount.host in path.parents:
                raise ValueError(f"the {name} ({path}) must lie outside the mounted folder ({mount.host})")
        for name, path in overlaps.items():
            path = Path(path).resolve()
            if _nested(path, mount.host):
                raise ValueError(f"the mounted folder ({mount.host}) overlaps the {name} ({path})")


def load_policy(path: Path) -> Policy:
    data = yaml.safe_load(Path(path).read_text()) or {}
    actions = dict(data.get("actions") or {})
    actions.setdefault("default", "execute")
    for kind, mode in actions.items():
        if mode not in ACTION_MODES:
            raise ValueError(f"actions.{kind} must be one of {ACTION_MODES}, got {mode!r}")
    notify = data.get("notify") or {}
    agent = data.get("agent") or {}
    if "skill_exposure" in agent and OLD_EXPOSURE_KEY in agent:
        raise ValueError(f"agent.{OLD_EXPOSURE_KEY} is the earlier name of agent.skill_exposure: give only one of them")
    key = OLD_EXPOSURE_KEY if OLD_EXPOSURE_KEY in agent else "skill_exposure"   # named as the policy wrote it
    exposure = agent.get(key, "delegate")
    if exposure not in SKILL_EXPOSURES:
        raise ValueError(f"agent.{key} must be one of {SKILL_EXPOSURES}, got {exposure!r}")
    main_role = agent.get("main_role", "judge_only")
    if main_role not in MAIN_ROLES:
        raise ValueError(f"agent.main_role must be one of {MAIN_ROLES}, got {main_role!r}")
    if main_role == "judge_only" and exposure != "delegate":
        # the other ways hand a skill's body to the main session, which then carries it out itself
        raise ValueError(f"agent.{key} must be 'delegate' while agent.main_role is 'judge_only', "
                         f"got {exposure!r}")
    limits = Limits(**(data.get("limits") or {}))
    if main_role == "judge_only":
        # the main agent does no work itself: with no second session nothing could be done at all
        if limits.max_sessions is not None and limits.max_sessions < 2:
            raise ValueError("limits.max_sessions must be at least 2 while agent.main_role is 'judge_only'")
        if limits.max_delegate_depth is not None and limits.max_delegate_depth < 1:
            raise ValueError("limits.max_delegate_depth must be at least 1 while agent.main_role is 'judge_only'")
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
        final_check_clean_run=bool((data.get("final_check") or {}).get("clean_run", True)),
        host_commands=bool(execution.get("host_commands", False)),
        image=execution.get("image", "bbtg-sandbox:local"),
        limits=limits,
        format_rules=list(data.get("format_rules") or []),
        skill_exposure=exposure,
        evaluation_before_commit=before_commit,
        evaluation_repeats=repeats,
        secret_env_names=list((data.get("secrets") or {}).get("env_names") or []),
        mounts=_read_mounts(execution.get("mounts")),
        main_role=main_role,
    )
