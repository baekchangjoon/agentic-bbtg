"""Load the policy file and merge it with the organisation's limits.

The policy says what the goal is and which tool may be used under which
conditions; it has no order. Its shape is fixed by the ``declarative-policy``
schema. What a tool takes as arguments is not policy: it is fixed here
(:data:`TOOL_ARGUMENTS`) and is the same table the guard checks calls against.

A policy may add conditions to a tool, never take one away: every tool has
conditions of its own (:data:`MANDATORY_CONDITIONS`) that a policy must list,
and the guard applies them whatever the policy object says
(:func:`effective_conditions`). So the limits and the "current spec, rendered,
validated" chain do not depend on how a policy file was written.
"""
from __future__ import annotations

import copy
from dataclasses import dataclass, fields
from importlib import resources
from pathlib import Path

import yaml

from .. import schemas
from .conditions import CONDITIONS
from .probe import ALLOWED_HEADERS

MAX_TEXT_CHARS = 4000  # reason, alternatives
PROBE_METHODS = ("GET", "HEAD")
FINISH_STATUSES = ("success", "partial", "stopped")

_TEXT = {"type": "string", "pattern": "\\S", "maxLength": MAX_TEXT_CHARS}
_TARGET = {"type": "string", "minLength": 1, "maxLength": 512,
           "description": "A target name from facts, exactly as given there."}
_SPEC = {"type": "object", "description": "The whole spec (slot values) of the target."}
# The allowed probe header names as one pattern that ignores case without a
# regex flag, so any JSON Schema validator reads it the same way. The check in
# ``probe.check_request`` is the one that decides.
_PROBE_HEADER_NAME = "^(?:" + "|".join(
    "".join(f"[{char.upper()}{char}]" if char.isalpha() else char for char in name)
    for name in ALLOWED_HEADERS) + ")(?![\\s\\S])"  # not "$": Python lets that precede a final newline

# Tool name -> (properties, names of the optional ones). Every tool also takes
# ``reason`` and ``alternatives``; nothing else is accepted.
TOOL_ARGUMENTS: dict[str, tuple[dict[str, dict], frozenset[str]]] = {
    "facts": ({}, frozenset()),
    "probe-sut": ({
        "target": _TARGET,
        "method": {"enum": list(PROBE_METHODS)},
        "path": {"type": "string", "pattern": "^/([^/]|$)", "maxLength": 2048,
                 "description": "Path and query on the SUT, starting with one '/'. Not a URL. "
                                "A query parameter whose name contains 'method' (in any "
                                "case, percent-encoded or not) is refused."},
        "headers": {"type": "object", "maxProperties": 20,
                    "propertyNames": {"pattern": _PROBE_HEADER_NAME},
                    "additionalProperties": {"type": "string", "maxLength": 1024},
                    "description": "Request headers. Only these names are accepted, in any case, "
                                   f"each once: {', '.join(ALLOWED_HEADERS)}."},
    }, frozenset({"headers"})),
    "write-spec": ({"target": _TARGET, "spec": _SPEC}, frozenset()),
    "edit-spec": ({"target": _TARGET, "spec": _SPEC}, frozenset()),
    "render": ({"target": _TARGET}, frozenset()),
    "validate": ({"target": _TARGET}, frozenset()),
    "run": ({"target": _TARGET}, frozenset()),
    "defer": ({"target": _TARGET}, frozenset()),
    "finish": ({"status": {"enum": list(FINISH_STATUSES)}}, frozenset()),
}

# Tool name -> the conditions the guard checks for it whatever the policy says
# (design 4.2). A policy file must list them and may add further ones.
MANDATORY_CONDITIONS: dict[str, tuple[str, ...]] = {
    "facts": (),
    "probe-sut": ("target_selected", "under_probe_limit"),
    "write-spec": ("target_selected",),
    "edit-spec": ("has_spec",),
    "render": ("has_spec",),
    "validate": ("rendered_current",),
    "run": ("validated_current", "under_attempt_limit"),
    "defer": ("target_selected",),
    "finish": (),
}


class PolicyError(Exception):
    """The policy file cannot be used. Raised before a run starts."""


@dataclass(frozen=True)
class Limits:
    runs_per_target: int
    probes_per_target: int
    tool_calls_per_run: int


@dataclass(frozen=True)
class ToolSpec:
    name: str
    does: str
    when: tuple[str, ...]
    takes_target: bool


@dataclass(frozen=True)
class Policy:
    goal: str
    constraints: tuple[dict, ...]
    preferences: tuple[str, ...]
    tools: tuple[ToolSpec, ...]
    limits: Limits

    def tool_definitions(self) -> list[dict]:
        """The tools as MCP ``tools/list`` entries: ``name``, ``description``, ``inputSchema``."""
        definitions = []
        for tool in self.tools:
            properties, optional = TOOL_ARGUMENTS[tool.name]
            properties = {
                **copy.deepcopy(properties),
                "reason": {**_TEXT, "description": "Why this call, now."},
                "alternatives": {**_TEXT, "description": "What else was considered and not chosen."},
            }
            description = tool.does
            when = effective_conditions(tool)
            if when:
                description += f" (when: {', '.join(when)})"
            definitions.append({
                "name": tool.name,
                "description": description,
                "inputSchema": {
                    "type": "object",
                    "properties": properties,
                    "required": [name for name in properties if name not in optional],
                    "additionalProperties": False,
                },
            })
        return definitions


def effective_conditions(tool: ToolSpec) -> tuple[str, ...]:
    """The conditions the guard checks for ``tool``: its mandatory ones, then
    whatever else the policy lists for it, each once."""
    mandatory = MANDATORY_CONDITIONS.get(tool.name, ())
    return (*mandatory, *(name for name in dict.fromkeys(tool.when) if name not in mandatory))


def load_policy(path: Path | None, org_limits: Limits) -> Policy:
    """Read the policy at ``path`` (the packaged default when ``None``).

    Raises :class:`PolicyError` when the file does not match the schema, names
    a condition the guard cannot judge, leaves out a mandatory condition of a
    tool, or asks for a limit above ``org_limits``.
    """
    where = str(path) if path is not None else "default policy"
    document = _read(path, where)
    try:
        schemas.validate("declarative-policy", document)
    except schemas.SchemaError as error:
        raise PolicyError(f"{where}: {error.path or '/'}: {error.message}") from error

    tools = []
    for entry in document["tools"]:
        name, when = entry["name"], tuple(entry.get("when", ()))
        if any(tool.name == name for tool in tools):
            raise PolicyError(f"{where}: tool {name!r} is listed twice")
        for condition in when:
            if condition not in CONDITIONS:
                raise PolicyError(
                    f"{where}: tool {name!r}: unknown condition {condition!r} "
                    f"(known: {', '.join(sorted(CONDITIONS))})")
        for condition in MANDATORY_CONDITIONS[name]:
            if condition not in when:
                raise PolicyError(
                    f"{where}: tool {name!r}: mandatory condition {condition!r} is missing from "
                    f"when (needed: {', '.join(MANDATORY_CONDITIONS[name])}); a policy may add "
                    "conditions, not remove them")
        tools.append(ToolSpec(name=name, does=entry["does"], when=when,
                              takes_target="target" in TOOL_ARGUMENTS[name][0]))

    return Policy(
        goal=document["goal"],
        constraints=tuple(dict(item) for item in document["constraints"]),
        preferences=tuple(document["preferences"]),
        tools=tuple(tools),
        limits=_merge_limits(document.get("limits", {}), org_limits, where),
    )


def _read(path: Path | None, where: str) -> dict:
    try:
        if path is None:
            text = (resources.files("agentic_bbtg.declarative") / "policy.yaml").read_text(encoding="utf-8")
        else:
            text = Path(path).read_text(encoding="utf-8")
        document = yaml.safe_load(text)
    except (OSError, UnicodeDecodeError) as error:
        raise PolicyError(f"{where}: cannot read: {error}") from error
    except yaml.YAMLError as error:
        raise PolicyError(f"{where}: not valid YAML: {error}") from error
    if not isinstance(document, dict):
        raise PolicyError(f"{where}: top level must be a mapping")
    return document


def _merge_limits(asked: dict, org_limits: Limits, where: str) -> Limits:
    merged = {}
    for item in fields(Limits):
        ceiling = getattr(org_limits, item.name)
        value = asked.get(item.name, ceiling)
        if value > ceiling:
            raise PolicyError(
                f"{where}: limits.{item.name} is {value}, above the organisation's {ceiling}; "
                "a policy may only lower a limit")
        merged[item.name] = value
    return Limits(**merged)
