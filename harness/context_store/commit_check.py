"""The check before a commit: what changed under .bbtg/ is checked in the tree that is about to be committed.

A shell command in the sandbox can write anything under .bbtg/, past context_write. So before a commit every path
under the traces folder that the staged tree changes against HEAD is checked (design 4.4):

- manifest.json and notes/<name>.json: with context.format_check enforce, the newest format exactly (format and
  format_version of the current version, the Schema), written_by.run_id of this run, and a manifest's service the
  policy's context.service when one is set. A removal is accepted. written_by.run_id is not proof of who wrote the
  file (a shell can write it too); it keeps an item written by another run, or an old item, from sliding into this
  commit as if this run had written it.
- runs/<id>.json and decisions/<id>.jsonl: another run's may not be changed or removed. This run's own two must be,
  byte for byte, what the harness placed there from its state folder (records.publish): their blob ids are compared,
  in the diff and, for every record the harness placed, in the tree to commit itself (changed or not).
- any other place under the folder, a name that folds to .bbtg but is not literally .bbtg, and anything that is not a
  regular file (a link, a submodule, a file where a folder is expected): a problem.

With context.format_check off the format of manifest.json and notes/*.json is not looked at at all, not even whether
they are JSON (design 4.4). Everything else above still is: the places, the names, other runs' records, this run's
own records and entries that are not regular files.

What is checked are the blobs of the tree to commit, read raw by their ids (no checkout, so no .gitattributes
conversion stands between what is checked and what is committed), and only those of changed paths. The listings are
taken whole, not through a command output that is cut. The caller commits that same tree. Nothing here decides what
to do with a problem: the policy's on_invalid_traces does, in the caller.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Callable, Iterable

from harness.context_store import formats
from harness.context_store.limits import READ_LIMIT
from harness.context_store.paths import TRACES_FOLDER, _fold, check_item_id

FILE_READ_LIMIT = (READ_LIMIT + 1) * 4   # bytes of one file that are read; more is "too large to check"
TOTAL_READ_LIMIT = 64 * 1024 * 1024      # bytes of all the changed files that are read in one check
ALL_PATHS = "(all changed paths)"         # the path of a problem that is about the listing, not one file
OBJECT_ID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_REGULAR_MODES = ("100644", "100755")
_AGREED = "agreed places: manifest.json, notes/<name>.json, and this run's runs/<id>.json and decisions/<id>.jsonl"
_MAX_PROBLEMS_PER_FILE = 10


@dataclass(frozen=True)
class TracesProblem:
    path: str
    problem: str


def shown_text(text: str) -> str:
    """A path or problem as it may be shown or recorded: a file name git gave as bytes that are not UTF-8 is held
    surrogate-escaped (to be passed back to git as it is); shown, those bytes become backslash escapes."""
    return text.encode("utf-8", "surrogateescape").decode("utf-8", "backslashreplace")


def parse_cat_file_batch(stream: bytes) -> dict[str, bytes]:
    """{id: bytes} of the blobs in `git cat-file --batch` output. A missing object or another type is left out
    (the caller tells that as not read); output not in that shape raises ValueError."""
    blobs: dict[str, bytes] = {}
    position = 0
    while position < len(stream):
        end = stream.index(b"\n", position)
        fields = stream[position:end].decode("ascii").split()
        position = end + 1
        if len(fields) == 2 and fields[1] == "missing":
            continue
        if len(fields) != 3 or not fields[2].isdigit():
            raise ValueError("not cat-file --batch output")
        size = int(fields[2])
        data = stream[position:position + size]
        if len(data) != size or stream[position + size:position + size + 1] != b"\n":
            raise ValueError("cat-file --batch output was cut")
        position += size + 1
        if fields[1] == "blob":
            blobs[fields[0]] = data
    return blobs


def blob_id(data: bytes, object_format: str) -> str:
    """The id git gives a blob of these bytes in a repository of that object format (sha1 or sha256)."""
    return hashlib.new(object_format, b"blob %d\0" % len(data) + data).hexdigest()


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


def own_record_paths(run_id: str) -> tuple[str, str]:
    return f"{TRACES_FOLDER}/runs/{run_id}.json", f"{TRACES_FOLDER}/decisions/{run_id}.jsonl"


def why_not_left_out(path: str, run_id: str) -> str | None:
    """Why leaving the path out of the commit does not settle its problem, or None when it does."""
    if path.startswith("("):
        return "the problem is about the listing of what changed under .bbtg/, not about one path"
    if path == TRACES_FOLDER:
        return "it is the .bbtg folder as a whole; leaving it out would leave out this run's records with it"
    if path in own_record_paths(run_id):
        return "it is this run's own record, which the harness writes and every commit of the run holds"
    return None


def can_be_left_out(path: str, run_id: str) -> bool:
    """Whether leaving the path out of the commit settles its problem. Not for a problem about the listing or the
    folder as a whole (that would drop this run's records with it), nor for this run's own records."""
    return why_not_left_out(path, run_id) is None


def _failed(done) -> bool:
    return done.exit_code != 0 or done.timed_out


def _raw_entries(listing: bytes) -> list[tuple[str, str, str, str]] | None:
    """(status, new mode, new object id, path) of each entry of `diff-tree -r --no-abbrev -z` raw output."""
    try:
        parts = listing.decode("utf-8", errors="surrogateescape").split("\0")
    except Exception:
        return None
    entries = []
    index = 0
    while index < len(parts) - 1:
        header = parts[index].split()
        if not parts[index]:
            index += 1
            continue
        if len(header) < 5 or not header[0].startswith(":"):
            return None   # not the shape asked for: do not guess
        entries.append((header[4][:1], header[1], header[3], parts[index + 1]))
        index += 2
    return entries


def _sizes(listing: bytes) -> dict[str, int] | None:
    """{path: size} of the blobs of `ls-tree -r -l -z` output."""
    sizes = {}
    for entry in listing.decode("utf-8", errors="surrogateescape").split("\0"):
        if not entry:
            continue
        info, _, path = entry.partition("\t")
        fields = info.split()
        if len(fields) != 4:
            return None
        if fields[1] == "blob" and fields[3].isdigit():
            sizes[path] = int(fields[3])
    return sizes


def check_staged_traces(run: Callable[..., object], read_output: Callable[..., bytes | None],
                        read_blobs: Callable[[Iterable[str]], dict[str, bytes]], policy, run_id: str,
                        own_records: dict[str, bytes]) -> tuple[str | None, list[TracesProblem]]:
    """Checks what the staged tree changes under the traces folder. Returns (the tree checked, the problems).

    `run(*git_args)` runs git in the sandbox and returns a CommandResult (its output may be cut; used only for one
    short line). `read_output(*git_args)` returns the whole standard output of a git command, or None when it
    failed or could not be taken out whole. `read_blobs(ids)` returns {id: bytes} of those blobs, raw. `own_records`
    holds {path: bytes} of this run's records as the harness placed them under .bbtg/. The tree is None when it could
    not be made; then the problems say why.
    """
    made = run("write-tree")
    tree = _last_line(made.output)
    if _failed(made) or not OBJECT_ID.fullmatch(tree):
        return None, [TracesProblem(ALL_PATHS, "the tree to commit could not be made, so it could not be checked")]
    unlisted = [TracesProblem(ALL_PATHS, "the changed paths could not be listed whole")]
    shown = run("rev-parse", "--show-object-format")
    object_format = _last_line(shown.output)
    if _failed(shown) or object_format not in ("sha1", "sha256"):
        return tree, unlisted
    found = run("rev-parse", "-q", "--verify", "HEAD^{commit}")
    base = _last_line(found.output) if not _failed(found) else ""
    if not OBJECT_ID.fullmatch(base):
        empty = run("hash-object", "-t", "tree", "/dev/null")   # the first commit: everything is new
        base = _last_line(empty.output)
        if _failed(empty) or not OBJECT_ID.fullmatch(base):
            return tree, unlisted
    # The top level only, whatever its names, so that a variant of the folder's name is seen.
    top = read_output("diff-tree", "--ignore-submodules=none", "--no-renames", "--name-status", "-z", base, tree)
    if top is None:
        return tree, unlisted
    fields = top.decode("utf-8", errors="surrogateescape").split("\0")
    changed = [(fields[index], fields[index + 1]) for index in range(0, len(fields) - 1, 2) if fields[index]]
    problems: list[TracesProblem] = []
    entries: list[tuple[str, str, str, str]] = []
    for status, name in changed:
        if not names_traces(name):
            continue
        if name != TRACES_FOLDER:
            if status == "D":
                continue   # nothing is left under that name
            problems.append(TracesProblem(name, f"the name is a variant of {TRACES_FOLDER}: the traces folder is "
                                                f"{TRACES_FOLDER} exactly (on some hosts the two are one folder)"))
            continue
        listing = read_output("diff-tree", "--ignore-submodules=none", "-r", "--no-renames", "--no-abbrev", "-z",
                              base, tree, "--", f":(literal){name}")
        listed = _raw_entries(listing) if listing is not None else None
        if listed is None:
            problems.append(TracesProblem(name, "the changed paths under it could not be listed whole"))
            continue
        entries += listed
    own = dict.fromkeys(own_record_paths(run_id))
    to_read: list[tuple[str, str, str]] = []   # (kind, object id, path)
    for status, mode, oid, path in entries:
        kind, problem = _place(path, status, run_id)
        if problem:
            problems.append(TracesProblem(path, problem))
            continue
        if path in own:
            problem = _own_record_problem(status, mode, oid, own_records.get(path), object_format)
            if problem:
                problems.append(TracesProblem(path, problem))
            continue
        if status == "D":
            continue
        if mode not in _REGULAR_MODES:
            problems.append(TracesProblem(path, "not a regular file (a link, a submodule or another kind of entry)"))
            continue
        if kind is not None and policy.context.format_check == "enforce":
            to_read.append((kind, oid, path))
    if to_read:
        problems += _check_contents(to_read, tree, read_output, read_blobs, policy, run_id, object_format)
    # Every record the harness placed, in the tree itself: a record removed before staging, or put back to an older
    # committed content, is not in the diff at all.
    reported = {found.path for found in problems}
    for path, placed in sorted(own_records.items()):
        if path not in reported:
            problem = _own_record_in_tree(path, placed, tree, read_output, object_format)
            if problem:
                problems.append(TracesProblem(path, problem))
    return tree, problems


def _own_record_in_tree(path: str, placed: bytes, tree: str, read_output, object_format: str) -> str | None:
    listing = read_output("ls-tree", "-z", "--full-tree", tree, "--", path)
    if listing is None:
        return "this run's record could not be looked up in the tree to commit"
    for entry in listing.decode("utf-8", errors="surrogateescape").split("\0"):
        info, _, name = entry.partition("\t")
        fields = info.split()
        if name == path and len(fields) == 3:
            if fields[0] in _REGULAR_MODES and fields[1] == "blob" and fields[2] == blob_id(placed, object_format):
                return None
            break
    return "this run's record is missing from the tree to commit or differs from what the harness placed"


def _own_record_problem(status: str, mode: str, oid: str, placed: bytes | None, object_format: str) -> str | None:
    if status == "D":
        return "this run's record was removed after the harness placed it"
    if mode not in _REGULAR_MODES:
        return "not a regular file (a link, a submodule or another kind of entry)"
    if placed is None:
        return "this run's record is there but the harness did not place it"
    if oid != blob_id(placed, object_format):
        return "this run's record differs from what the harness placed: something wrote it after"
    return None


def _check_contents(to_read, tree, read_output, read_blobs, policy, run_id, object_format) -> list[TracesProblem]:
    problems: list[TracesProblem] = []
    listing = read_output("ls-tree", "-r", "-l", "-z", tree, "--", TRACES_FOLDER)
    sizes = _sizes(listing) if listing is not None else None
    if sizes is None:
        return [TracesProblem(TRACES_FOLDER, "the sizes of the changed files could not be read, so they could not "
                                             "be checked")]
    wanted: list[tuple[str, str, str]] = []
    for kind, oid, path in to_read:
        size = sizes.get(path)
        if size is None or not OBJECT_ID.fullmatch(oid):
            problems.append(TracesProblem(path, "not a regular file in the tree to commit"))
        elif size > FILE_READ_LIMIT:
            problems.append(TracesProblem(path, f"too large to check (more than {FILE_READ_LIMIT} bytes)"))
        else:
            wanted.append((kind, oid, path))
    if sum(sizes[path] for _, _, path in wanted) > TOTAL_READ_LIMIT:
        return problems + [TracesProblem(TRACES_FOLDER, f"too large to check: the changed files hold more than "
                                                        f"{TOTAL_READ_LIMIT} bytes")]
    if not wanted:
        return problems
    try:
        blobs = read_blobs(sorted({oid for _, oid, _ in wanted}))
    except Exception as error:   # it cannot be told: not a pass
        return problems + [TracesProblem(TRACES_FOLDER, f"the changed files could not be read to check: "
                                                        f"{type(error).__name__}")]
    for kind, oid, path in wanted:
        data = blobs.get(oid)
        if data is None or blob_id(data, object_format) != oid:
            problems.append(TracesProblem(path, "could not be read as it is committed"))
            continue
        problems += [TracesProblem(path, text) for text in _content_problems(kind, data, policy, run_id)]
    return problems


def _place(path: str, status: str, run_id: str) -> tuple[str | None, str | None]:
    """(the format kind of the place or None, a problem with the place or None)."""
    rest = path[len(TRACES_FOLDER) + 1:] if path.startswith(TRACES_FOLDER + "/") else ""
    nodes = rest.split("/") if rest else []
    if rest == "manifest.json":
        return "manifest", None
    if len(nodes) == 2 and nodes[0] == "notes" and nodes[1].endswith(".json") and len(nodes[1]) > len(".json"):
        if status != "D":
            try:
                check_item_id(rest)
            except ValueError as problem:   # the store neither lists nor reads an item of that name
                return None, f"not a name an item can have: {problem}"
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


def _content_problems(kind: str, data: bytes, policy, run_id: str) -> list[str]:
    if len(data) > FILE_READ_LIMIT:
        return [f"too large to check (more than {FILE_READ_LIMIT} bytes)"]
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return ["not UTF-8 text"]
    if len(text) > READ_LIMIT:   # context_write never replaces an item it cannot read whole
        return [f"too long: {len(text)} characters, and an item holds at most {READ_LIMIT}"]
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
