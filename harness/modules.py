"""Lists lower-action modules. A module is an Agent Skill: the folder skills/<name>/ with a SKILL.md.

The form is the one of https://agentskills.io/specification. `name` (the folder's name) and
`description` (what it does and when to use it) are required; `license`, `compatibility`,
`metadata` and `allowed-tools` may follow. What only this tool reads goes under `metadata`,
whose values are strings:

    own-session: "true"   never taken into another session: always a session of its own
    read-only: "true"     its session reads; it has no tool that changes the working folder

A folder under skills/ that does not meet the form is not listed, and a run is refused while
one is there (check_skills): a module that silently went missing would cost a run to find out.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

import yaml

SKILLS_DIR = "skills"
SKILL_FILE = "SKILL.md"
OLD_PLACE = ("agent/modules", "module.md")   # where modules were kept before; nothing is read from there
WHEN = ". 쓸 때: "   # a description reads "<what it does>. 쓸 때: <when to use it>"
FIELDS = {"name", "description", "license", "compatibility", "metadata", "allowed-tools"}
NAME = re.compile(r"[a-z0-9]+(-[a-z0-9]+)*")   # lower-case letters, digits and single hyphens between them
NAME_LIMIT, DESCRIPTION_LIMIT, COMPATIBILITY_LIMIT = 64, 1024, 500
FRONT_MATTER = re.compile(r"---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|$)(.*)", re.S)   # lines that are only ---
FLAGS = ("own-session", "read-only")   # this tool's own marks under metadata: "true" or "false"


@dataclass(frozen=True)
class ModuleInfo:
    name: str
    summary: str
    body: str
    use_when: str = ""
    own_session: bool = False   # never taken into another session: always a session of its own
    read_only: bool = False     # its session reads; it has no tool that changes the working folder
    folder: Path | None = None  # where the skill is kept


def _read(folder: Path) -> tuple[dict, str] | str:
    """The skill's head and body, or the reason it has none."""
    path = folder / SKILL_FILE
    if not path.is_file():
        return f"no {SKILL_FILE}"
    try:
        text = path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return f"{SKILL_FILE} is not UTF-8 text"
    parts = FRONT_MATTER.match(text)
    if parts is None:
        return "no front matter between two lines of ---"
    try:
        head = yaml.safe_load(parts.group(1))
    except yaml.YAMLError as failure:
        return f"front matter is not YAML: {str(failure).splitlines()[0]}"
    if not isinstance(head, dict):
        return "front matter is not a list of fields"
    return head, parts.group(2).lstrip("\n")


def skill_problems(folder: Path) -> list[str]:
    """Where the skill in this folder departs from the specification. Empty when it meets it."""
    read = _read(folder)
    return [read] if isinstance(read, str) else _head_problems(read[0], folder)


def _head_problems(head: dict, folder: Path) -> list[str]:
    found = []
    unknown = sorted(str(key) for key in set(head) - FIELDS)
    if unknown:
        # the specification does not say what a reader does with other fields. This one refuses them:
        # a flag written at the top (own_session: true) would otherwise be dropped without a word
        found.append(f"fields the specification does not have: {', '.join(unknown)} (this tool's own go under metadata)")
    name, description = head.get("name"), head.get("description")
    if not isinstance(name, str) or not NAME.fullmatch(name) or len(name) > NAME_LIMIT:
        found.append(f"name must be 1 to {NAME_LIMIT} lower-case letters, digits and single hyphens")
    elif name != folder.name:
        found.append(f"name ({name}) must be the folder's name ({folder.name})")
    if not isinstance(description, str) or not description.strip() or len(description) > DESCRIPTION_LIMIT:
        found.append(f"description must be 1 to {DESCRIPTION_LIMIT} characters")
    metadata = head.get("metadata", {})
    if not isinstance(metadata, dict) or not all(isinstance(key, str) and isinstance(value, str)
                                                 for key, value in metadata.items()):
        found.append('metadata must map names to strings (write "true" with the quotes)')
    else:   # a mark that is misspelt or given another value would be off without a word
        found += [f'metadata {key} must be "true" or "false"' for key in FLAGS
                  if key in metadata and metadata[key] not in ("true", "false")]
        found += [f"metadata {key} is written {key.replace('_', '-')}" for key in metadata
                  if key != key.replace("_", "-") and key.replace("_", "-") in FLAGS]
    compatibility = head.get("compatibility", "-")
    if not isinstance(compatibility, str) or not 1 <= len(compatibility) <= COMPATIBILITY_LIMIT:
        found.append(f"compatibility must be 1 to {COMPATIBILITY_LIMIT} characters where it is given")
    found += [f"{key} must be text" for key in ("license", "allowed-tools")
              if key in head and not isinstance(head[key], str)]
    return found


def _folders(project_root: Path) -> list[Path]:
    root = Path(project_root) / SKILLS_DIR
    if not root.is_dir():
        return []
    return sorted(path for path in root.iterdir() if path.is_dir() and not path.name.startswith("."))


def problems(project_root: Path) -> list[str]:
    """Every skill folder that would not be listed, and every module left in the earlier place."""
    found = [f"{SKILLS_DIR}/{folder.name}: {problem}"
             for folder in _folders(project_root) for problem in skill_problems(folder)]
    old_folder, old_file = OLD_PLACE
    found += [f"{old_folder}/{path.parent.name}/{old_file}: modules are kept as {SKILLS_DIR}/<name>/{SKILL_FILE} now"
              for path in sorted((Path(project_root) / old_folder).glob(f"*/{old_file}"))]
    return found


def check_skills(project_root: Path) -> None:
    """Refuses a run that would start with a module missing from the list."""
    found = problems(project_root)
    if found:
        raise ValueError("skills that do not meet the Agent Skills form: " + "; ".join(found))


def _parse(folder: Path) -> ModuleInfo | None:
    read = _read(folder)
    if isinstance(read, str) or _head_problems(read[0], folder):
        return None
    head, body = read
    summary, _, use_when = head["description"].partition(WHEN)
    metadata = head.get("metadata", {})
    return ModuleInfo(head["name"], summary, body, use_when,
                      metadata.get(FLAGS[0]) == "true", metadata.get(FLAGS[1]) == "true", folder)


def describe(module: ModuleInfo) -> str:
    """One line for a skill listing: what it does and when to use it."""
    return f"{module.summary}{WHEN}{module.use_when}" if module.use_when else module.summary


def list_modules(project_root: Path) -> list[ModuleInfo]:
    found = [_parse(folder) for folder in _folders(project_root)]
    return [module for module in found if module is not None]


def get_module(project_root: Path, name: str) -> ModuleInfo | None:
    for module in list_modules(project_root):
        if module.name == name:
            return module
    return None
