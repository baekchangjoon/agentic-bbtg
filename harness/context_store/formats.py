"""Formats of what the agent leaves: the JSON Schema files, checking, version detection and the reading of the
earlier free form (v0). Format logic only: it does not decide what is read or written, or when."""
import copy
import json
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from jsonschema import Draft202012Validator

CURRENT: dict[str, tuple[str, int]] = {
    "manifest": ("bbtg.manifest", 1),
    "note": ("bbtg.note", 1),
    "run": ("bbtg.run", 1),
    "decisions": ("bbtg.decisions", 1),
}
AGENT_KINDS = ("manifest", "note")

_FORMATS_DIR = Path(__file__).parent / "formats"
_MAX_PROBLEM_LENGTH = 300


@dataclass(frozen=True)
class FormatError:
    at: str
    problem: str


@dataclass(frozen=True)
class Reading:
    name: str | None
    version: int | None
    read_as: int | None
    data: dict | None
    text: str | None
    incomplete: bool
    newer_than_known: bool
    errors: list[FormatError]


@lru_cache(maxsize=None)
def _schema(kind: str) -> dict:
    name, version = CURRENT[kind]
    path = _FORMATS_DIR / f"{name}.v{version}.json"
    return json.loads(path.read_text(encoding="utf-8"))


def schema_of(kind: str) -> dict:
    """A copy of the current Schema of an agent kind (`manifest`, `note`); the caller may change it freely."""
    if kind not in AGENT_KINDS:
        raise ValueError(f"no Schema is given for kind {kind!r}; the kinds are {', '.join(AGENT_KINDS)}")
    return copy.deepcopy(_schema(kind))


def _path_text(parts) -> str:
    text = ""
    for part in parts:
        if isinstance(part, int):
            text += f"[{part}]"
        else:
            text += f".{part}" if text else str(part)
    return text


def _shorten(message: str) -> str:
    return message if len(message) <= _MAX_PROBLEM_LENGTH else message[:_MAX_PROBLEM_LENGTH] + "..."


def _errors_of(schema: dict, data: object) -> list[FormatError]:
    found: list[FormatError] = []
    for error in Draft202012Validator(schema).iter_errors(data):
        base = list(error.absolute_path)
        if error.validator == "additionalProperties" and isinstance(error.instance, dict):
            # jsonschema reports this at the parent; name each offending key itself.
            known = set(error.schema.get("properties", {}))
            for key in error.instance:
                if key not in known:
                    found.append(FormatError(_path_text(base + [key]), f"unknown key '{key}'"))
        else:
            found.append(FormatError(_path_text(base), _shorten(error.message)))
    return sorted(found, key=lambda item: (item.at, item.problem))


def validate(kind: str, data: object) -> list[FormatError]:
    """Checks data against the newest version of the kind's Schema."""
    if kind == "decisions":
        return [FormatError("", "decisions are JSON Lines, not one JSON object, so they are not validated this way")]
    if not isinstance(data, dict):
        return [FormatError("", "must be a JSON object")]
    return _errors_of(_schema(kind), data)


def stamp(kind: str, data: dict, run_id: str, agent_id: str, now: str) -> dict:
    """A copy with format, format_version, written_by and written_at overwritten: the format and version the code
    writes, and who wrote it, are facts the code knows. So a written item never names a version this harness did not
    write (with format_check off as well), and is never refused afterwards as newer than known."""
    name, version = CURRENT[kind]
    stamped = {"format": name, "format_version": version,
               **{key: copy.deepcopy(value) for key, value in data.items() if key not in ("format", "format_version")}}
    stamped["written_by"] = {"run_id": run_id, "agent_id": agent_id}
    stamped["written_at"] = now
    return stamped


def _upgrade_manifest_v0(old: dict) -> tuple[dict, bool]:
    """v0 -> v1: named keys stay where they are, a value of the wrong type goes to extra.unreadable, other keys go
    to extra, an existing extra goes to extra.extra. Missing required keys are not invented: incomplete."""
    schema = _schema("manifest")
    named = schema["properties"]
    upgraded: dict = {"format": CURRENT["manifest"][0], "format_version": CURRENT["manifest"][1]}
    extra: dict = {}
    unreadable: dict = {}
    for key, value in old.items():
        if key == "extra":
            extra["extra"] = copy.deepcopy(value)
        elif key in named and key not in ("format", "format_version"):
            if _errors_of({**named[key], "$schema": schema["$schema"]}, value):
                unreadable[key] = copy.deepcopy(value)
            else:
                upgraded[key] = copy.deepcopy(value)
        else:
            extra[key] = copy.deepcopy(value)
    if unreadable:
        extra["unreadable"] = unreadable
    if extra:
        upgraded["extra"] = extra
    incomplete = any(key not in upgraded for key in schema["required"])
    return upgraded, incomplete


def _as_text(raw: str, errors: list[FormatError], name=None, version=None, read_as=None) -> Reading:
    return Reading(name, version, read_as, None, raw, False, False, errors)


def read(kind: str, raw: str) -> Reading:
    """Stored text as it is now. Never changes the store; what cannot be read as data comes back as text."""
    name, current = CURRENT[kind]
    if kind == "decisions":   # JSON Lines: no Schema; the run record of the same id names the version
        return Reading(name, None, None, None, raw, False, False, [])
    try:
        parsed = json.loads(raw)
    except (ValueError, RecursionError) as failure:
        return _as_text(raw, [FormatError("", f"not JSON: {failure}")])
    if not isinstance(parsed, dict):
        return _as_text(raw, [FormatError("", "must be a JSON object")])
    if "format" not in parsed:
        # v0: written before formats were marked.
        if kind == "manifest":
            upgraded, incomplete = _upgrade_manifest_v0(parsed)
            return Reading(name, 0, current, upgraded, None, incomplete, False, [])
        if kind == "run":
            return Reading(name, 0, 0, parsed, None, False, False, [])
        return _as_text(raw, [FormatError("format", "the format is not marked")], None, None, None)
    version = parsed.get("format_version")
    if parsed["format"] != name or isinstance(version, bool) or not isinstance(version, int):
        return _as_text(raw, [FormatError("format", f"expected format '{name}' with an integer format_version")])
    if version > current:
        return Reading(name, version, None, None, raw, False, True, [])
    if version < current:
        return _as_text(raw, [FormatError("format_version", f"version {version} is not a known version")], name, version)
    errors = validate(kind, parsed)
    if errors:
        return _as_text(raw, errors, name, version, current)
    return Reading(name, version, current, parsed, None, False, False, [])
