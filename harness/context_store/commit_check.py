"""The check before a commit: what changed under .bbtg/ is checked in the tree that is about to be committed.

A shell command in the sandbox can write anything under .bbtg/, past context_write. So before a commit every path
under the traces folder that the staged tree changes against HEAD is checked (design 4.4):

- manifest.json and notes/<name>.json: with context.format_check enforce, the newest format exactly (format and
  format_version of the current version, the Schema), written_by.run_id of this run, and a manifest's service the
  policy's context.service when one is set. A removal is accepted.
- runs/<id>.json and decisions/<id>.jsonl: only those of this run may change; another run's may not be changed or
  removed.
- any other place under the folder, a name that folds to .bbtg but is not literally .bbtg, and anything that is not a
  regular file: a problem, also with the format check off.

The check reads the tree, not the working folder; the caller commits that same tree. It decides nothing about what
to do with a problem: the policy's on_invalid_traces does, in the caller.
"""
from __future__ import annotations

import json
import tarfile
from dataclasses import dataclass
from typing import Callable

from harness.context_store import formats
from harness.context_store.limits import READ_LIMIT
from harness.context_store.paths import TRACES_FOLDER, _fold

FILE_READ_LIMIT = (READ_LIMIT + 1) * 4   # bytes of one file that are read; more is "too large to check"
TOTAL_READ_LIMIT = 64 * 1024 * 1024      # bytes of the whole traces folder that are read
ALL_PATHS = "(all changed paths)"         # the path of a problem that is about the listing, not one file
_REGULAR_MODES = ("100644", "100755")
_AGREED = "agreed places: manifest.json, notes/<name>.json, and this run's runs/<id>.json and decisions/<id>.jsonl"
_MAX_PROBLEMS_PER_FILE = 10


@dataclass(frozen=True)
class TracesProblem:
    path: str
    problem: str


class TreeTooLarge(Exception):
    """The traces folder of the tree holds more than TOTAL_READ_LIMIT bytes."""


def read_traces_archive(fileobj, prefix: str = TRACES_FOLDER) -> dict[str, bytes | None]:
    """Reads a tar stream of the traces folder in memory: never extracted to disk.

    Returns {prefix/<path>: bytes} for regular files (at most FILE_READ_LIMIT + 1 bytes of each, so a longer one
    shows as too large) and {prefix/<path>: None} for a member that is not a regular file (a link, a hard link, a
    device, a fifo). Folders are left out. Raises TreeTooLarge past TOTAL_READ_LIMIT bytes read in all.
    """
    files: dict[str, bytes | None] = {}
    total = 0
    with tarfile.open(fileobj=fileobj, mode="r:") as archive:
        for member in archive:
            name = member.name
            while name.startswith("./"):
                name = name[2:]
            name = name.rstrip("/")
            if not name or name == "." or member.isdir():
                continue
            path = f"{prefix}/{name}"
            if not member.isreg():
                files[path] = None
                continue
            handle = archive.extractfile(member)
            data = handle.read(FILE_READ_LIMIT + 1) if handle is not None else b""
            total += len(data)
            if total > TOTAL_READ_LIMIT:
                raise TreeTooLarge(f"the traces folder holds more than {TOTAL_READ_LIMIT} bytes")
            files[path] = data
    return files


def _is_hex_id(text: str) -> bool:
    return len(text) in (40, 64) and all(char in "0123456789abcdef" for char in text)


def _last_line(output: str) -> str:
    lines = output.strip().splitlines()
    return lines[-1].strip() if lines else ""


def names_traces(node: str) -> bool:
    """Whether one top-level name of the tree is the traces folder, read as hosts read it: folded as
    paths.names_traces_folder folds, and with a backslash read as a separator too. Only the first node counts."""
    for reading in (node.replace("\\", "/"), node):
        nodes = [part for part in reading.split("/") if part not in ("", ".")]
        if nodes and _fold(nodes[0]) == TRACES_FOLDER:
            return True
    return False


def _failed(done) -> bool:
    return done.exit_code != 0 or done.timed_out


def check_staged_traces(run: Callable[..., object], read_tree: Callable[[str], dict[str, bytes | None]],
                        policy, run_id: str) -> tuple[str | None, list[TracesProblem]]:
    """Checks what the staged tree changes under the traces folder. Returns (the tree checked, the problems).

    `run(*git_args)` runs git in the sandbox and returns a CommandResult (exit_code, output, timed_out, truncated).
    `read_tree(tree)` returns the traces folder of that tree as read_traces_archive does. The tree is None when it
    could not be made; then the problems say why.
    """
    made = run("write-tree")
    tree = _last_line(made.output)
    if _failed(made) or not _is_hex_id(tree):
        return None, [TracesProblem(ALL_PATHS, "the tree to commit could not be made, so it could not be checked")]
    found = run("rev-parse", "-q", "--verify", "HEAD^{commit}")
    base = _last_line(found.output) if not _failed(found) else ""
    if not _is_hex_id(base):
        empty = run("hash-object", "-t", "tree", "/dev/null")   # the first commit: everything is new
        base = _last_line(empty.output)
        if _failed(empty) or not _is_hex_id(base):
            return tree, [TracesProblem(ALL_PATHS, "the changed paths could not be listed")]
    # The top level only, whatever its names: a variant of the folder's name must be seen, and the list stays short.
    top = run("diff-tree", "--no-renames", "--name-status", "-z", base, tree)
    if _failed(top):
        return tree, [TracesProblem(ALL_PATHS, "the changed paths could not be listed")]
    if top.truncated:
        return tree, [TracesProblem(ALL_PATHS, "too many changed paths to check")]
    fields = top.output.split("\0")
    names = [fields[index + 1] for index in range(0, len(fields) - 1, 2) if fields[index]]
    problems: list[TracesProblem] = []
    changed: list[tuple[str, str, str]] = []   # (status, new mode, path)
    for name in names:
        if not names_traces(name):
            continue
        if name != TRACES_FOLDER:
            problems.append(TracesProblem(name, f"the name is a variant of {TRACES_FOLDER}: the traces folder is "
                                                f"{TRACES_FOLDER} exactly (on some hosts the two are one folder)"))
            continue
        listed = run("diff-tree", "-r", "--no-renames", "--abbrev", "-z", base, tree, "--", f":(literal){name}")
        if _failed(listed):
            problems.append(TracesProblem(name, "the changed paths under it could not be listed"))
            continue
        if listed.truncated:
            problems.append(TracesProblem(name, "too many changed paths under it to check"))
            continue
        parts = listed.output.split("\0")
        for index in range(0, len(parts) - 1, 2):
            header = parts[index].split()
            if len(header) < 5 or not header[0].startswith(":"):
                continue
            changed.append((header[4][:1], header[1], parts[index + 1]))
    files: dict[str, bytes | None] | None = None
    for status, mode, path in changed:
        kind, problem = _place(path, status, run_id)
        if problem:
            problems.append(TracesProblem(path, problem))
            continue
        if status == "D":
            continue
        if mode not in _REGULAR_MODES:
            problems.append(TracesProblem(path, "not a regular file (a link, a submodule or another kind of entry)"))
            continue
        if kind is None or policy.context.format_check != "enforce":
            continue
        if files is None:
            try:
                files = read_tree(tree)
            except TreeTooLarge as error:
                return tree, problems + [TracesProblem(TRACES_FOLDER, f"too large to check: {error}")]
            except Exception as error:   # it cannot be told: not a pass
                return tree, problems + [TracesProblem(TRACES_FOLDER, f"could not be read to check: "
                                                                      f"{type(error).__name__}: {error}")]
        problems += [TracesProblem(path, text) for text in _content_problems(kind, files.get(path, None), policy,
                                                                             run_id, path in files)]
    return tree, problems


def _place(path: str, status: str, run_id: str) -> tuple[str | None, str | None]:
    """(the format kind of the place or None, a problem with the place or None)."""
    rest = path[len(TRACES_FOLDER) + 1:] if path.startswith(TRACES_FOLDER + "/") else ""
    nodes = rest.split("/") if rest else []
    if rest == "manifest.json":
        return "manifest", None
    if len(nodes) == 2 and nodes[0] == "notes" and nodes[1].endswith(".json") and len(nodes[1]) > len(".json"):
        return "note", None
    for folder, suffix in (("runs", ".json"), ("decisions", ".jsonl")):
        if len(nodes) == 2 and nodes[0] == folder and nodes[1].endswith(suffix) and len(nodes[1]) > len(suffix):
            if nodes[1][:-len(suffix)] == run_id:
                return None, None
            what = "removed" if status == "D" else "changed"
            return None, f"another run's record was {what}: {folder}/ holds what the code wrote for each run"
    if not rest:
        return None, f"{TRACES_FOLDER} must be a folder"
    if status == "D":
        return None, None   # nothing is left at a place not agreed; the history keeps it
    return None, f"not an agreed place under {TRACES_FOLDER}/ ({_AGREED})"


def _content_problems(kind: str, data: bytes | None, policy, run_id: str, present: bool) -> list[str]:
    if not present or data is None:
        return ["not a regular file in the tree to commit"]
    if len(data) > FILE_READ_LIMIT:
        return [f"too large to check (more than {FILE_READ_LIMIT} bytes)"]
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return ["not UTF-8 text"]
    try:
        parsed = json.loads(text)
    except (ValueError, RecursionError) as failure:
        return [f"not JSON: {failure}"]
    if not isinstance(parsed, dict):
        return ["must be a JSON object"]
    name, version = formats.CURRENT[kind]
    if "format" not in parsed:
        return [f"the format is not marked (an earlier, unmarked form): a changed file must be {name} "
                f"version {version}"]
    given = parsed.get("format_version")
    if parsed.get("format") != name or isinstance(given, bool) or not isinstance(given, int):
        return [f"format must be {name} with format_version {version}"]
    if given > version:
        return [f"format_version {given} is newer than this harness knows ({version})"]
    if given != version:
        return [f"format_version {given} is not the current version ({version}): a changed file must be the "
                "current version"]
    found = [f"{error.at}: {error.problem}" if error.at else error.problem
             for error in formats.validate(kind, parsed)]
    written_by = parsed.get("written_by")
    if not isinstance(written_by, dict) or written_by.get("run_id") != run_id:
        found.append("written_by.run_id is not this run's: a changed file must be written in this run "
                     "(context_write stamps it)")
    expected = policy.context.service
    if kind == "manifest" and expected and parsed.get("service") != expected:
        found.append(f"service: must be the policy's context.service: {expected}")
    return found[:_MAX_PROBLEMS_PER_FILE]
