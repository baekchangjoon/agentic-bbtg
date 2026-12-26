"""What the measuring tools need to know about one target service, read from a file.

One JSON file per target in tests/judgement/targets/. The comparison tool, the maker of the places
to change and the check of the targets all take what differs between services from here: where
the source lies, which files are left out, where a build puts the class files, which packages
count for coverage, and which folders of a container hold downloaded dependencies.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

TARGETS = Path(__file__).resolve().parent / "targets"
REQUIRED = ("name", "source", "source_root", "left_out", "class_files", "coverage_includes", "dependency_caches")
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
INCLUDES = re.compile(r"[A-Za-z0-9_.*:]+")   # goes into a -javaagent option: nothing that starts another option


class TargetError(ValueError):
    """A description that cannot be used. The message names the target and what is wrong."""


@dataclass(frozen=True)
class Target:
    name: str
    source: dict              # {"repo", "commit", "folder": None | a folder of the repository that is the target}
    source_root: str          # inside the copy
    left_out: dict            # {path under source_root: why no place of it is changed}
    class_files: str          # inside the copy, after a build
    coverage_includes: str
    dependency_caches: tuple  # absolute paths in a container
    jdk: int | None = None
    build: str | None = None
    compile: str | None = None
    start: dict | None = None   # {"prepare", "command", "port"}


def _inside(path: object) -> bool:
    """A relative path that stays inside the folder it is read against."""
    if not isinstance(path, str) or not path or path.startswith("/") or "\\" in path:
        return False
    return ".." not in PurePosixPath(path).parts


def _absolute(path: object) -> bool:
    return isinstance(path, str) and path.startswith("/") and ".." not in PurePosixPath(path).parts and path != "/"


def load(name: str, folder: Path = TARGETS) -> Target:
    if not isinstance(name, str) or not NAME.fullmatch(name) or name.endswith(".json"):
        raise TargetError(f"{name!r}: not the name of a target")
    try:
        data = json.loads((folder / f"{name}.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise TargetError(f"{name}: no description in {folder}") from None
    except (json.JSONDecodeError, UnicodeDecodeError) as broken:
        raise TargetError(f"{name}: the description cannot be read: {broken}") from None
    if not isinstance(data, dict):
        raise TargetError(f"{name}: the description is not an object")
    missing = [key for key in REQUIRED if key not in data]
    if missing:
        raise TargetError(f"{name}: missing {', '.join(missing)}")
    if data["name"] != name:
        raise TargetError(f"{name}: the description names {data['name']!r}")
    source = data["source"]
    if (not isinstance(source, dict) or not isinstance(source.get("repo"), str) or not NAME.fullmatch(source["repo"])
            or not re.fullmatch(r"[0-9a-f]{7,40}", str(source.get("commit", "")))
            or not (source.get("folder") is None or (_inside(source["folder"]) and NAME.fullmatch(source["folder"])))):
        raise TargetError(f"{name}: source must give repo, commit and folder")
    for key in ("source_root", "class_files"):
        if not _inside(data[key]):
            raise TargetError(f"{name}: {key} must stay inside the copy")
    left_out = data["left_out"]
    if not isinstance(left_out, dict) or not all(_inside(path) for path in left_out):
        raise TargetError(f"{name}: left_out must map paths inside source_root to reasons")
    caches = data["dependency_caches"]
    if not isinstance(caches, list) or not caches or not all(_absolute(path) for path in caches):
        raise TargetError(f"{name}: dependency_caches must be absolute paths in a container")
    if not isinstance(data["coverage_includes"], str) or not INCLUDES.fullmatch(data["coverage_includes"]):
        raise TargetError(f"{name}: coverage_includes must be package patterns")
    if data.get("jdk") is not None and (not isinstance(data["jdk"], int) or isinstance(data["jdk"], bool)):
        raise TargetError(f"{name}: jdk must be a number")
    start = data.get("start")
    if start is not None and not (isinstance(start, dict) and isinstance(start.get("command"), str)
                                  and isinstance(start.get("port"), int)
                                  and re.fullmatch(r"/[A-Za-z0-9/_.{}-]*", start.get("probe") or "/")):
        raise TargetError(f"{name}: start must give command and port, and a probe that is a plain path")
    return Target(name=name, source=source, source_root=data["source_root"], left_out=dict(left_out),
                  class_files=data["class_files"], coverage_includes=data["coverage_includes"],
                  dependency_caches=tuple(caches), jdk=data.get("jdk"), build=data.get("build"),
                  compile=data.get("compile"), start=start)


def names(folder: Path = TARGETS) -> list[str]:
    return sorted(path.stem for path in folder.glob("*.json"))
