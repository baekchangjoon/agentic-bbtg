"""Reads the table of test targets for the event contexts (REQ-095).

The runner reads targets only from this table. Nothing about a target's repository, commit or
request text is written in code. Every problem names the context and the field.

A context's baseline is one project folder (`subdir`) of its repository. Its fault is either
environment variables (`fault: {env: {...}}`, passed to the tool as `--fault`) or a patch in the
answers repository named at the top of the table (`fault: {patch: <subdir>/patches/<id>.patch}`),
which only the grader applies.

`marked_tests` says whether tests marked as suspected defects are expected in the context (the target has defects
of its own): `none` (the default) or `allowed`. In a `none` context
a marked test (a test the agent marked as failing for a defect of the target) fails the common verdict (REQ-134).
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
SUBDIR_PATTERN = re.compile(r"^[A-Za-z0-9._-]+(/[A-Za-z0-9._-]+)*$")
FAULT_PATCH_PATTERN = re.compile(r"^[A-Za-z0-9._-]+/patches/[A-Za-z0-9._-]+\.patch$")
FAULT_KINDS = ("env", "patch")
REQUIRED = ("req", "repo", "commit", "module", "request_file", "start", "host_commands", "host_ports",
            "event_tag", "fault", "classes", "confirmed_by_user")
OPTIONAL = ("patches", "subdir", "marked_tests")
MARKED_TESTS = ("none", "allowed")


class TargetError(ValueError):
    """The table, or one of its entries, cannot be used."""


@dataclass(frozen=True)
class Answers:
    """The private answers repository the fault patches come from, pinned to one commit, and the related
    repositories (an earlier source that holds the same faults in its code)."""
    repo: str
    commit: str
    related: tuple[str, ...] = ()


@dataclass(frozen=True)
class Target:
    name: str
    req: str
    repo: str
    commit: str
    subdir: str
    module: str
    request: str
    start: str
    host_commands: bool
    host_ports: list[int]
    event_tag: str
    fault_env: dict[str, str] | None
    fault_patch: str | None
    classes: list[str]
    patches: list[str]
    confirmed_by_user: bool
    marked_tests: str = "none"
    """none | allowed"""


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


def valid_subdir(value: str) -> bool:
    """A relative POSIX path of plain names: no leading '/', no empty, '.' or '..' segment. The baseline script
    applies the same rule."""
    return bool(SUBDIR_PATTERN.match(value)) and not any(part in (".", "..") for part in value.split("/"))


def _subdir(name: str, value) -> str:
    if value == "":
        return ""
    if not isinstance(value, str) or not valid_subdir(value):
        raise TargetError(f"{name}: subdir must be a relative path of names made of [A-Za-z0-9._-] "
                          f"(no '..', no leading '/', no empty segment), got {value!r}")
    return value


def _fault(name: str, value, subdir: str) -> tuple[dict[str, str] | None, str | None]:
    """The fault as (environment variables, patch path in the answers repository); at most one is set."""
    if value is None:
        return None, None
    if not isinstance(value, dict) or len(value) != 1 or next(iter(value)) not in FAULT_KINDS:
        raise TargetError(f"{name}: fault must be null or a mapping with exactly one key, env or patch, got {value!r}")
    kind, item = next(iter(value.items()))
    if kind == "env":
        if not isinstance(item, dict) or not item or any(
                not isinstance(key, str) or not key or not isinstance(text, str) for key, text in item.items()):
            raise TargetError(f"{name}: fault env must be a mapping of variable names to strings, got {item!r}")
        return dict(item), None
    if not isinstance(item, str) or not FAULT_PATCH_PATTERN.match(item):
        raise TargetError(f"{name}: fault patch must look like <subdir>/patches/<id>.patch, got {item!r}")
    if item.split("/")[0] != subdir:
        raise TargetError(f"{name}: fault patch {item!r} must lie under the context's subdir {subdir!r}")
    return None, item


def _marked_tests(name: str, value) -> str:
    if not isinstance(value, str) or value not in MARKED_TESTS:
        raise TargetError(f"{name}: marked_tests must be one of {', '.join(MARKED_TESTS)}, got {value!r}")
    return value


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


def _target(name: str, entry, fixtures: Path, answers: Answers | None) -> Target:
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
    subdir = _subdir(name, entry.get("subdir", ""))
    fault_env, fault_patch = _fault(name, entry["fault"], subdir)
    if fault_patch is not None and answers is None:
        raise TargetError(f"{name}: fault patch needs the table's answers (repo and commit)")
    return Target(
        name=name, req=req, repo=repo, commit=commit, subdir=subdir,
        module=_text(name, "module", entry["module"]),
        request=_read_request(name, entry["request_file"], fixtures),
        start=_text(name, "start", entry["start"]),
        host_commands=_flag(name, "host_commands", entry["host_commands"]),
        host_ports=_ports(name, entry["host_ports"]),
        event_tag=event_tag,
        fault_env=fault_env, fault_patch=fault_patch,
        classes=_list_of_paths(name, "classes", entry["classes"]),
        patches=_patches(name, entry.get("patches", []), fixtures),
        confirmed_by_user=_flag(name, "confirmed_by_user", entry["confirmed_by_user"]),
        marked_tests=_marked_tests(name, entry.get("marked_tests", "none")),
    )


def _read_table(path: Path) -> dict:
    try:
        data = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as failure:
        raise TargetError(f"the table of test targets cannot be read ({path}): {failure}") from failure
    return data if isinstance(data, dict) else {}


def _answers(data: dict, path: Path) -> Answers | None:
    if "answers" not in data:
        return None
    value = data["answers"]
    if not isinstance(value, dict) or not {"repo", "commit"} <= set(value) <= {"repo", "commit", "related"}:
        raise TargetError(f"{path}: answers must be a mapping with repo, commit and optionally related, got {value!r}")
    repo, commit = value["repo"], value["commit"]
    if not isinstance(repo, str) or not REPO_PATTERN.match(repo):
        raise TargetError(f"{path}: answers repo must be <owner>/<name>, got {repo!r}")
    if not isinstance(commit, str) or not COMMIT_PATTERN.match(commit):
        raise TargetError(f"{path}: answers commit must be 40 lowercase hex characters, got {commit!r}")
    related = value.get("related", [])
    if not isinstance(related, list) or any(not isinstance(name, str) or not REPO_PATTERN.match(name)
                                            for name in related):
        raise TargetError(f"{path}: answers related must be a list of <owner>/<name>, got {related!r}")
    return Answers(repo, commit, tuple(related))


def load_answers(path: Path = TARGETS) -> Answers | None:
    """The answers repository the table names, or None when it names none."""
    return _answers(_read_table(path), Path(path))


def load_targets(path: Path = TARGETS) -> dict[str, Target]:
    """The table's entries by context name. Request files and patches are looked up next to the table."""
    path = Path(path)
    data = _read_table(path)
    answers = _answers(data, path)
    contexts = data.get("contexts")
    if not isinstance(contexts, dict) or not contexts:
        raise TargetError(f"{path}: the table needs a non-empty 'contexts' mapping")
    for name in contexts:
        if not isinstance(name, str) or not NAME_PATTERN.match(name):
            raise TargetError(f"context name must match {NAME_PATTERN.pattern}, got {name!r}")
    return {name: _target(name, entry, path.parent, answers) for name, entry in contexts.items()}
