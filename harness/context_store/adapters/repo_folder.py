"""The store kept in the target repository's `.bbtg/` folder. Every file is opened through safe_fs (no link is
followed). The common layer takes the store lock around `write`; this class does not."""
from __future__ import annotations

import fnmatch
import functools
import hashlib
import json
import os
import re
import stat
from typing import ClassVar

from harness import safe_fs
from harness.context_store import formats
from harness.context_store.adapter import Item, ItemSummary, StoreConfig, StoreDescription, StoreRuntime, WriteResult
from harness.context_store.limits import READ_LIMIT
from harness.context_store.paths import TRACES_FOLDER, check_item_id

_READ_BYTES = (READ_LIMIT + 1) * 4   # safe_fs counts bytes; a Korean character takes 3


def _kind_of(item_id: str) -> str:
    nodes = item_id.split("/")
    if item_id == "manifest.json":
        return "manifest"
    if len(nodes) == 2 and nodes[0] == "notes" and nodes[1].endswith(".json"):
        return "note"
    if len(nodes) == 2 and nodes[0] == "runs" and nodes[1].endswith(".json"):
        return "run"
    if len(nodes) == 2 and nodes[0] == "decisions" and nodes[1].endswith(".jsonl"):
        return "decisions"
    return "document"


def _written_at_of(raw: str) -> str | None:
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    value = data.get("written_at") if isinstance(data, dict) else None
    return value if isinstance(value, str) else None


def _revision_of(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# The names safe_fs.replace_text gives its temporary files: .<name>.<16 hex>.tmp
_TEMPORARY = re.compile(r"^\..+\.[0-9a-f]{16}\.tmp$")


_MAX_HASH_BYTES = safe_fs.MAX_HASH_BYTES
_MAX_QUERY_CHARS = 1000
_MAX_QUERY_NODES = 64


def _segments_match(pattern: list[str], nodes: list[str]) -> bool:
    collapsed = [node for index, node in enumerate(pattern) if not (node == "**" and index and pattern[index - 1] == "**")]

    @functools.lru_cache(maxsize=None)
    def matches(at_pattern: int, at_node: int) -> bool:   # O(pattern x nodes)
        if at_pattern == len(collapsed):
            return at_node == len(nodes)
        if collapsed[at_pattern] == "**":
            return any(matches(at_pattern + 1, skipped) for skipped in range(at_node, len(nodes) + 1))
        return (at_node < len(nodes) and fnmatch.fnmatchcase(nodes[at_node], collapsed[at_pattern])
                and matches(at_pattern + 1, at_node + 1))

    return matches(0, 0)


def _check_query(query: str) -> None:
    if len(query) > _MAX_QUERY_CHARS or query.count("/") + 1 > _MAX_QUERY_NODES:
        raise ValueError(f"the query is too long (at most {_MAX_QUERY_CHARS} characters and "
                         f"{_MAX_QUERY_NODES} path nodes)")


def _glob_matches(query: str, item_id: str) -> bool:
    """`*` and `?` stay inside one path node; `**` as a whole node crosses nodes (also none)."""
    return _segments_match(query.split("/"), item_id.split("/"))


class RepoFolderAdapter:
    kind: ClassVar[str] = "repo_folder"
    versions: ClassVar[tuple[str, ...]] = ("-",)
    writable: ClassVar[bool] = True
    shared: ClassVar[bool] = False
    secret_options: ClassVar[tuple[str, ...]] = ()
    config_schema: ClassVar[dict] = {"type": "object", "properties": {}, "additionalProperties": False}
    adapter_version: ClassVar[str] = "1"

    def __init__(self, config: StoreConfig, runtime: StoreRuntime) -> None:
        self._config = config
        self._runtime = runtime

    @classmethod
    def detect(cls, config: StoreConfig, runtime: StoreRuntime) -> bool:
        return True

    def describe(self) -> StoreDescription:
        write_formats = [{"kind": kind, "name": formats.CURRENT[kind][0], "version": formats.CURRENT[kind][1]}
                         for kind in formats.AGENT_KINDS]
        return StoreDescription(
            item_kinds=["manifest", "note", "run", "decisions", "document"],
            query_help="질의는 항목 id에 거는 glob이다 (예: notes/*.json). *는 한 폴더 안에서만 맞고, **는 폴더를 넘어 맞는다 (예: notes/**). 비우면 모두.",
            write_formats=write_formats)

    def _path(self, item_id: str) -> str:
        check_item_id(item_id)
        return f"{TRACES_FOLDER}/{item_id}"

    def _read_raw(self, item_id: str) -> str:
        return safe_fs.read_text(self._runtime.workdir, self._path(item_id), _READ_BYTES)

    def list(self, query: str | None) -> list[ItemSummary]:
        if query:
            _check_query(query)
        try:
            base = safe_fs._open_dir(self._runtime.workdir, [TRACES_FOLDER], create=False)
        except FileNotFoundError:
            return []
        try:
            ids = self._walk(base, "")
        finally:
            os.close(base)
        summaries = []
        for item_id in sorted(ids):
            if query and not _glob_matches(query, item_id):
                continue
            try:
                written_at = _written_at_of(self._read_raw(item_id)) if item_id.endswith(".json") else None
            except (OSError, ValueError):
                continue   # went away or turned into a link meanwhile
            summaries.append(ItemSummary(id=item_id, kind=_kind_of(item_id), title=None, author=None,
                                         written_at=written_at))
        return summaries

    def _walk(self, folder_fd: int, prefix: str) -> list[str]:
        found = []
        with os.scandir(folder_fd) as entries:
            names = [entry.name for entry in entries]
        for name in names:
            try:
                mode = os.stat(name, dir_fd=folder_fd, follow_symlinks=False).st_mode
            except OSError:
                continue
            if stat.S_ISREG(mode):
                if _TEMPORARY.match(name):
                    continue
                try:
                    check_item_id(prefix + name)
                except ValueError:
                    continue   # read would refuse it, so it is not an item
                found.append(prefix + name)
            elif stat.S_ISDIR(mode):
                if safe_fs.names_git_folder(name):
                    continue
                try:
                    child = os.open(name, safe_fs._DIR_FLAGS, dir_fd=folder_fd)
                except OSError:
                    continue
                try:
                    found.extend(self._walk(child, f"{prefix}{name}/"))
                finally:
                    os.close(child)
        return found

    def read(self, item_id: str) -> Item:
        raw, revision = safe_fs.read_text_and_digest(self._runtime.workdir, self._path(item_id), _READ_BYTES,
                                                     _MAX_HASH_BYTES)
        return Item(id=item_id, kind=_kind_of(item_id), title=None, author=None, written_at=_written_at_of(raw),
                    revision=revision, raw=raw)

    def write(self, item_id: str, text: str, based_on: str | None) -> WriteResult:
        path = self._path(item_id)
        try:
            current = self.read(item_id)
        except FileNotFoundError:
            current = None
        if based_on is not None:
            differs = current is not None if based_on == "absent" else (current is None
                                                                        or current.revision != based_on)
            if differs:
                return WriteResult(written=False, id=item_id, conflict=True, current=current)
        safe_fs.replace_text(self._runtime.workdir, path, text)
        return WriteResult(written=True, id=item_id, revision=_revision_of(text))

    def baseline(self, item_id: str) -> str | None:
        return None
