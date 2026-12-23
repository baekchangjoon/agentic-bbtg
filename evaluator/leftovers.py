"""Docker resources a run left behind. Only reads: nothing is ever removed here.

A run's own resources carry its id: as the label `bbtg-eval-run`, or as the compose project name
(`COMPOSE_PROJECT_NAME` is the run id, so compose labels what it starts). Resources that appeared during
the run without either are only reported ("unmarked"): whose they are is not known.

Inside a container the processes are compared too: those that appeared during the run (by pid and start
time), are not zombies and are not the evaluator or its ancestors. `/proc` is data: entries that vanish
while being read are skipped, names are only printed.

Run ids are made by the evaluator and passed to docker as one argument each; the names docker returns are
data, never executed or used as paths.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from evaluator.errors import ToolError

DOCKER_TIMEOUT_S = 30
"""One docker call."""
DOCKER_BUDGET_S = 60
"""All the calls of one listing (before a run, or after it) together."""
MAX_NAMES = 200
"""Names kept per kind; the rest is only counted, so a command creating thousands of resources cannot blow up the result."""
MAX_NAME_CHARS = 200
RUN_LABEL = "bbtg-eval-run"
COMPOSE_LABEL = "com.docker.compose.project"
SEPARATOR = "\t"
LISTINGS = {
    "containers": ["ps", "-a", "--no-trunc", "--format", "{{.ID}}\t{{.Names}}"],
    "networks": ["network", "ls", "--no-trunc", "--format", "{{.ID}}\t{{.Name}}"],
    "volumes": ["volume", "ls", "--format", "{{.Name}}\t{{.Name}}"],
}
SINGULAR = {"containers": "container", "networks": "network", "volumes": "volume"}

Resource = tuple[str, str, str]
"""(kind, id, name)"""


class DockerUnavailable(ToolError):
    """`docker` is missing, its daemon cannot be reached, or a call failed or took too long."""


@dataclass(frozen=True)
class AfterRun:
    marked: dict[str, list[str]]
    """Names of the resources carrying the run's marker, at most MAX_NAMES per kind."""
    unmarked: list[str]
    """`<kind>:<name>` of resources that appeared during the run without a marker, at most MAX_NAMES."""
    omitted: dict[str, int]
    """How many more than MAX_NAMES there were, for each kind (and `unmarked`) where that happened."""


def marked(run_id: str) -> dict[str, list[str]]:
    """Names, by kind, of the containers (stopped ones too), networks and volumes carrying the run's marker."""
    names: dict[str, list[str]] = {kind: [] for kind in LISTINGS}
    for kind, _identifier, name in _marked_resources(run_id, _Budget()):
        names[kind].append(name)
    return names


def docker_ids() -> set[tuple[str, str]]:
    """(kind, id) of every container, network and volume now present."""
    return {(kind, identifier) for kind, identifier, _name in _resources([], _Budget())}


def after_run(run_id: str, before: set[tuple[str, str]]) -> AfterRun:
    """The run's marked resources and those that appeared since `before` (from docker_ids) without a marker."""
    budget = _Budget()
    own = _marked_resources(run_id, budget)
    own_ids = {(kind, identifier) for kind, identifier, _name in own}
    appeared = [f"{SINGULAR[kind]}:{name}" for kind, identifier, name in _resources([], budget)
                if (kind, identifier) not in before and (kind, identifier) not in own_ids]
    kept: dict[str, list[str]] = {kind: [] for kind in LISTINGS}
    for kind, _identifier, name in own:
        kept[kind].append(name)
    omitted = {kind: len(names) - MAX_NAMES for kind, names in kept.items() if len(names) > MAX_NAMES}
    if len(appeared) > MAX_NAMES:
        omitted["unmarked"] = len(appeared) - MAX_NAMES
    return AfterRun({kind: names[:MAX_NAMES] for kind, names in kept.items()}, appeared[:MAX_NAMES], omitted)


class _Budget:
    """The time one listing may take in all; a call that would run past it is a failure."""

    def __init__(self) -> None:
        self.deadline = time.monotonic() + DOCKER_BUDGET_S

    def call_timeout(self) -> float:
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise DockerUnavailable(f"docker의 호출들이 {DOCKER_BUDGET_S}초 안에 끝나지 않았다")
        return min(DOCKER_TIMEOUT_S, remaining)


def _marked_resources(run_id: str, budget: _Budget) -> list[Resource]:
    found: dict[tuple[str, str], Resource] = {}
    for label in (RUN_LABEL, COMPOSE_LABEL):
        for resource in _resources(["--filter", f"label={label}={run_id}"], budget):
            found[resource[:2]] = resource
    return list(found.values())


def _resources(filters: list[str], budget: _Budget) -> list[Resource]:
    resources = []
    for kind, command in LISTINGS.items():
        for line in _docker([*command, *filters], budget).splitlines():
            identifier, _separator, name = line.partition(SEPARATOR)
            if identifier:
                resources.append((kind, identifier, name[:MAX_NAME_CHARS]))
    return resources


def _docker(arguments: list[str], budget: _Budget) -> str:
    if shutil.which("docker") is None:
        raise DockerUnavailable("docker를 찾을 수 없다")
    try:
        completed = subprocess.run(["docker", *arguments], capture_output=True, stdin=subprocess.DEVNULL,
                                   timeout=budget.call_timeout(), check=False)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise DockerUnavailable(f"docker {arguments[0]}를 부르지 못했다: {type(error).__name__}") from error
    if completed.returncode != 0:
        raise DockerUnavailable(f"docker {arguments[0]}가 실패했다(종료 코드 {completed.returncode})")
    return completed.stdout.decode("utf-8", errors="replace")


PROC = Path("/proc")
ZOMBIE = "Z"
STAT_AFTER_COMMAND_START = 19
"""Index of the start time (field 22 of /proc/<pid>/stat) among the fields after the command name."""
STAT_AFTER_COMMAND_PARENT = 1
MAX_PROCESS_NAME_CHARS = 100
VANISHED = (FileNotFoundError, ProcessLookupError, NotADirectoryError)
"""A process that ended between listing /proc and reading its entry."""


@dataclass(frozen=True)
class Scan:
    """What one pass over /proc found."""
    processes: dict[int, tuple[int, str]]
    """`pid -> (start time, state)`."""
    unreadable: frozenset[int]
    """Pids that were listed and still existed but whose stat could not be read or understood."""


def scan() -> Scan:
    """Every process in /proc. Raises OSError when /proc cannot be listed. A pid that vanishes between the
    listing and the read is ignored; one that cannot be read (permission, malformed) is kept in `unreadable`."""
    found: dict[int, tuple[int, str]] = {}
    unreadable: set[int] = set()
    for entry in os.listdir(PROC):
        if not (entry.isascii() and entry.isdigit()):
            continue
        pid = int(entry)
        try:
            state, start, _parent = _read_stat(pid)
        except VANISHED:
            continue
        except (OSError, IndexError, ValueError):
            unreadable.add(pid)
        else:
            found[pid] = (start, state)
    return Scan(found, frozenset(unreadable))


def processes() -> dict[int, tuple[int, str]]:
    """`pid -> (start time, state)` of every process in /proc that could be read."""
    return scan().processes


@dataclass(frozen=True)
class NewProcesses:
    names: list[str]
    """`<pid> <name>` of at most MAX_NAMES of them."""
    omitted: int
    """How many more there were."""
    unreadable: int
    """Pids that are new and could not be read: they may be leftovers, so the run cannot be judged."""


def new_processes(before: Scan) -> NewProcesses:
    """The processes now running that were not in `before` (same pid and start time), are not zombies and are
    not this process or one of its ancestors. Names are read only for the first MAX_NAMES; the rest is counted."""
    now = scan()
    ancestors = _self_and_ancestors()
    names: list[str] = []
    omitted = 0
    for pid, (start, state) in sorted(now.processes.items()):
        if state == ZOMBIE or pid in ancestors or before.processes.get(pid, (None, ""))[0] == start:
            continue
        if len(names) < MAX_NAMES:
            names.append(f"{pid} {_command_name(pid)}")
        else:
            omitted += 1
    unreadable = len((now.unreadable - before.unreadable) - ancestors)
    return NewProcesses(names, omitted, unreadable)


def _read_stat(pid: int) -> tuple[str, int, int]:
    """(state, start time, parent pid). Raises OSError, or IndexError/ValueError for a malformed entry."""
    text = (PROC / str(pid) / "stat").read_bytes().decode("utf-8", errors="replace")
    fields = text.rpartition(")")[2].split()
    return fields[0], int(fields[STAT_AFTER_COMMAND_START]), int(fields[STAT_AFTER_COMMAND_PARENT])


def _self_and_ancestors() -> set[int]:
    found: set[int] = set()
    pid = os.getpid()
    while pid > 0 and pid not in found:
        found.add(pid)
        try:
            pid = _read_stat(pid)[2]
        except (OSError, IndexError, ValueError):
            break
    return found


def _command_name(pid: int) -> str:
    try:
        name = (PROC / str(pid) / "comm").read_bytes().decode("utf-8", errors="replace").strip()
    except OSError:
        return "?"
    return "".join(character if character.isprintable() else "?" for character in name[:MAX_PROCESS_NAME_CHARS])
