"""What the file-based adapters (repo_folder, folder) share: the walk over a folder that neither follows nor lists a
link, and the glob over ids. The leading underscore keeps the registry from taking this module for an adapter."""
from __future__ import annotations

import fnmatch
import errno
import functools
import os
import re
import stat

from harness import safe_fs
from harness.context_store.limits import WALK_MAX_DEPTH, WALK_MAX_FILES
from harness.context_store.paths import check_item_id

# The names safe_fs.replace_text gives its temporary files: .<name>.<16 hex>.tmp
_TEMPORARY = re.compile(r"^\..+\.[0-9a-f]{16}\.tmp$")

_MAX_QUERY_CHARS = 1000
_MAX_QUERY_NODES = 64


def segments_match(pattern: list[str], nodes: list[str]) -> bool:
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


def check_query(query: str) -> None:
    if len(query) > _MAX_QUERY_CHARS or query.count("/") + 1 > _MAX_QUERY_NODES:
        raise ValueError(f"the query is too long (at most {_MAX_QUERY_CHARS} characters and "
                         f"{_MAX_QUERY_NODES} path nodes)")


def glob_matches(query: str, item_id: str) -> bool:
    """`*` and `?` stay inside one path node; `**` as a whole node crosses nodes (also none)."""
    return segments_match(query.split("/"), item_id.split("/"))


def walk_ids(folder_fd: int, prefix: str, skip_hidden: bool = False, _depth: int = 0,
             _found: list[str] | None = None) -> list[str]:
    """Ids of the regular files under an open folder. Links are neither followed nor listed; an id that read would
    refuse and a folder git takes for .git are left out; with `skip_hidden`, so is every name starting with a dot.
    A listing that cannot be complete is an error, never a partial list: more than WALK_MAX_FILES files, folders
    nested deeper than WALK_MAX_DEPTH, or a subfolder that cannot be opened."""
    found = [] if _found is None else _found
    with os.scandir(folder_fd) as entries:
        names = [entry.name for entry in entries]
    for name in names:
        if skip_hidden and name.startswith("."):
            continue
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
            if len(found) > WALK_MAX_FILES:
                raise ValueError(f"the store holds more than {WALK_MAX_FILES} files; narrow the folder")
        elif stat.S_ISDIR(mode):
            if safe_fs.names_git_folder(name):
                continue
            if _depth + 1 > WALK_MAX_DEPTH:
                raise ValueError(f"the store is nested deeper than {WALK_MAX_DEPTH} folders; narrow the folder")
            try:
                child = os.open(name, safe_fs._DIR_FLAGS, dir_fd=folder_fd)
            except OSError as failure:
                if failure.errno in (errno.ELOOP, errno.ENOTDIR, errno.ENOENT):
                    continue   # a link, or gone / replaced meanwhile
                raise ValueError(f"a folder in the store cannot be opened ({failure.strerror}); "
                                 "the listing would be incomplete") from failure
            try:
                walk_ids(child, f"{prefix}{name}/", skip_hidden, _depth + 1, found)
            finally:
                os.close(child)
    return found
