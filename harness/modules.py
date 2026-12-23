"""Lists lower-action modules. A module is one folder with one module.md."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import yaml


@dataclass(frozen=True)
class ModuleInfo:
    name: str
    summary: str
    body: str
    use_when: str = ""
    own_session: bool = False   # never taken into another session: always a session of its own
    read_only: bool = False     # its session reads; it has no tool that changes the working folder


def _parse(path: Path) -> ModuleInfo | None:
    text = path.read_text(encoding="utf-8")
    if not text.startswith("---"):
        return None
    parts = text.split("---", 2)
    if len(parts) < 3:
        return None
    meta = yaml.safe_load(parts[1]) or {}
    if not meta.get("name"):
        return None
    return ModuleInfo(str(meta["name"]), str(meta.get("summary", "")), parts[2].lstrip("\n"),
                      str(meta.get("use_when", "")), meta.get("own_session") is True,
                      meta.get("read_only") is True)


def describe(module: ModuleInfo) -> str:
    """One line for a skill listing: what it does and when to use it."""
    return f"{module.summary}. 쓸 때: {module.use_when}" if module.use_when else module.summary


def list_modules(project_root: Path) -> list[ModuleInfo]:
    folder = Path(project_root) / "agent" / "modules"
    found = [_parse(path) for path in sorted(folder.glob("*/module.md"))]
    return [module for module in found if module is not None]


def get_module(project_root: Path, name: str) -> ModuleInfo | None:
    for module in list_modules(project_root):
        if module.name == name:
            return module
    return None
