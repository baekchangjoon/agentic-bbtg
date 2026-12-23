"""Reads the table of test targets for the event contexts (REQ-095).

The runner reads targets only from this table. Nothing about a target's repository, commit or
request text is written in code. Every problem names the context and the field.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

import yaml

FIXTURES = Path(__file__).resolve().parent / "fixtures"
TARGETS = FIXTURES / "event-targets.yaml"
EVENT_TAGS = ("event-api", "event-message", "event-process", "event-time")
COMMIT_PATTERN = re.compile(r"^[0-9a-f]{40}$")
REPO_PATTERN = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")
NAME_PATTERN = re.compile(r"^[a-z0-9_-]+$")
REQ_PATTERN = re.compile(r"^REQ-\d{3}$")
REQUIRED = ("req", "repo", "commit", "module", "request_file", "start", "host_commands", "host_ports",
            "event_tag", "fault", "classes", "confirmed_by_user")
OPTIONAL = ("patches",)


class TargetError(ValueError):
    """The table, or one of its entries, cannot be used."""


@dataclass(frozen=True)
class Target:
    name: str
    req: str
    repo: str
    commit: str
    module: str
    request: str
    start: str
    host_commands: bool
    host_ports: list[int]
    event_tag: str
    fault: dict[str, str] | None
    classes: list[str]
    patches: list[str]
    confirmed_by_user: bool


def _text(name: str, field: str, value) -> str:
    if not isinstance(value, str) or not value.strip():
        raise TargetError(f"{name}: {field} must be a non-empty string, got {value!r}")
    return value


def _flag(name: str, field: str, value) -> bool:
    if not isinstance(value, bool):
        raise TargetError(f"{name}: {field} must be true or false, got {value!r}")
    return value


def _relative_path(name: str, field: str, value) -> str:
    text = _text(name, field, value)
    path = PurePosixPath(text)
    if path.is_absolute() or ".." in path.parts or "\\" in text:
        raise TargetError(f"{name}: {field} must be a relative path without '..', got {value!r}")
    return text


def _ports(name: str, value) -> list[int]:
    if not isinstance(value, list) or any(
            isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535 for port in value):
        raise TargetError(f"{name}: host_ports must be a list of integers from 1 to 65535, got {value!r}")
    return list(value)


def _fault(name: str, value) -> dict[str, str] | None:
    if value is None:
        return None
    if not isinstance(value, dict) or not value or any(
            not isinstance(key, str) or not key or not isinstance(item, str) for key, item in value.items()):
        raise TargetError(f"{name}: fault must be null or a mapping of variable names to strings, got {value!r}")
    return dict(value)


def _list_of_paths(name: str, field: str, value) -> list[str]:
    if not isinstance(value, list):
        raise TargetError(f"{name}: {field} must be a list, got {value!r}")
    return [_relative_path(name, field, item) for item in value]


def _patches(name: str, value, fixtures: Path) -> list[str]:
    if not isinstance(value, list):
        raise TargetError(f"{name}: patches must be a list, got {value!r}")
    for patch in value:
        _text(name, "patches", patch)
        if "/" in patch or "\\" in patch or ".." in patch:
            raise TargetError(f"{name}: patches names a file, not a path: {patch!r}")
        if not (fixtures / "patches" / patch).is_file():
            raise TargetError(f"{name}: patches names {patch!r}, which is not in {fixtures / 'patches'}")
    return list(value)


def _read_request(name: str, value, fixtures: Path) -> str:
    relative = _relative_path(name, "request_file", value)
    path = fixtures / relative
    if not path.is_file():
        raise TargetError(f"{name}: request_file {relative!r} does not exist under {fixtures}")
    request = path.read_text(encoding="utf-8")
    if not request.strip():
        raise TargetError(f"{name}: request_file {relative!r} is empty")
    return request


def _target(name: str, entry, fixtures: Path) -> Target:
    if not isinstance(entry, dict):
        raise TargetError(f"{name}: the entry must be a mapping of fields")
    missing = [field for field in REQUIRED if field not in entry]
    if missing:
        raise TargetError(f"{name}: missing {', '.join(missing)}")
    unknown = sorted(set(entry) - set(REQUIRED) - set(OPTIONAL))
    if unknown:
        raise TargetError(f"{name}: unknown field {', '.join(unknown)} (known: {', '.join(REQUIRED + OPTIONAL)})")
    req = _text(name, "req", entry["req"])
    if not REQ_PATTERN.match(req):
        raise TargetError(f"{name}: req must look like REQ-079, got {req!r}")
    repo = _text(name, "repo", entry["repo"])
    if not REPO_PATTERN.match(repo):
        raise TargetError(f"{name}: repo must be <owner>/<name>, got {repo!r}")
    commit = _text(name, "commit", entry["commit"])
    if not COMMIT_PATTERN.match(commit):
        raise TargetError(f"{name}: commit must be 40 lowercase hex characters (not a branch name or a short hash), "
                          f"got {commit!r}")
    event_tag = _text(name, "event_tag", entry["event_tag"])
    if event_tag not in EVENT_TAGS:
        raise TargetError(f"{name}: event_tag must be one of {', '.join(EVENT_TAGS)}, got {event_tag!r}")
    return Target(
        name=name, req=req, repo=repo, commit=commit,
        module=_text(name, "module", entry["module"]),
        request=_read_request(name, entry["request_file"], fixtures),
        start=_text(name, "start", entry["start"]),
        host_commands=_flag(name, "host_commands", entry["host_commands"]),
        host_ports=_ports(name, entry["host_ports"]),
        event_tag=event_tag,
        fault=_fault(name, entry["fault"]),
        classes=_list_of_paths(name, "classes", entry["classes"]),
        patches=_patches(name, entry.get("patches", []), fixtures),
        confirmed_by_user=_flag(name, "confirmed_by_user", entry["confirmed_by_user"]),
    )


def load_targets(path: Path = TARGETS) -> dict[str, Target]:
    """The table's entries by context name. Request files and patches are looked up next to the table."""
    path = Path(path)
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as failure:
        raise TargetError(f"the table of test targets cannot be read ({path}): {failure}") from failure
    contexts = data.get("contexts") if isinstance(data, dict) else None
    if not isinstance(contexts, dict) or not contexts:
        raise TargetError(f"{path}: the table needs a non-empty 'contexts' mapping")
    for name in contexts:
        if not isinstance(name, str) or not NAME_PATTERN.match(name):
            raise TargetError(f"context name must match {NAME_PATTERN.pattern}, got {name!r}")
    return {name: _target(name, entry, path.parent) for name, entry in contexts.items()}
