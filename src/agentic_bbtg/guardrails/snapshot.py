"""Sanitized, read-only context snapshot (spec '가드레일 다섯 겹' 1, 3).

The agent container gets this directory read-only and may only read inside it
(``runners.acp.PermissionPolicy``). It is built from a stored commit, never a
checkout or a working tree:

- The tree is listed with ``git ls-tree`` and each blob is read with
  ``git cat-file --batch`` exactly as stored. No ``git archive`` and no
  checkout, so ``.gitattributes`` cannot hide (``export-ignore``) or rewrite
  (``export-subst``, ``eol``, ``ident``) a file, and no smudge/clean/process
  filter (LFS included), hook, fsmonitor or diff driver runs. Git sees only an
  allowlisted environment (``collect``'s) and ``--no-replace-objects``, so no
  ``GIT_*`` variable or ``refs/replace/`` object changes what is read.
- Agent configs are left out at any depth, because they can make a runtime run
  the repository author's hooks and MCP servers (spec, paragraph after the stage
  table): directories such as ``.kiro/``, ``.claude/``, ``.cursor/`` and files
  such as ``.mcp.json``, ``AGENTS.md``, ``CLAUDE.md``,
  ``.github/copilot-instructions.md``. Names are compared after folding what a
  file system or tool may fold: Unicode NFKC, case, characters HFS+ ignores
  (zero-width joiners, BOM ...) and trailing dots and spaces (Windows). Folding
  only ever removes more.
- ``.git`` entries (same folding) are left out: a hand-made tree can hold one,
  and a ``.git`` directory in the snapshot could be taken for a repository with
  its own hooks and config.
- Symbolic links are dropped, never followed, and submodules (gitlinks) have no
  content here; both are reported. The snapshot therefore holds no link at all,
  so a link swapped in later cannot exist inside it.
- Files are written with ``O_EXCL | O_NOFOLLOW`` relative to directory handles
  the builder opened itself, then made ``0444``; directories end ``0555``,
  ``dest`` included. Executable bits are not kept.

What was left out comes back in ``Snapshot.removed`` (and ``manifest()``) for
the guardrail-block record. Paths the include globs do not select are simply
not copied and not reported. The globs follow ``context.digest`` rules.
"""

from __future__ import annotations

import os
import stat
import subprocess
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Sequence

from agentic_bbtg.collect import _GIT_SAFE, _git_env
from agentic_bbtg.context.digest import _compile, check_glob

# Reasons in the manifest.
AGENT_CONFIG = "agent-config"
GIT_DIR = "git-dir"
SYMLINK = "symlink"
SUBMODULE = "submodule"
UNSAFE_NAME = "unsafe-name"
NAME_COLLISION = "name-collision"

# Folded names (see _fold). A component equal to one of these, file or
# directory, takes everything under it out.
AGENT_DIRS = frozenset({
    ".kiro", ".claude", ".cursor", ".gemini", ".codex", ".opencode", ".goose",
    ".qwen", ".amazonq", ".windsurf", ".roo", ".clinerules", ".continue",
    ".junie", ".augment", ".crush", ".aider",
})
AGENT_FILES = frozenset({
    "agents.md", "claude.md", "claude.local.md", "gemini.md", "qwen.md",
    ".mcp.json", "mcp.json", "opencode.json", "opencode.jsonc", ".goosehints",
    ".cursorrules", ".windsurfrules", ".clinerules", ".aider.conf.yml",
    ".aiderignore", "crush.json", ".crush.json",
})
# Under a ``.github`` directory (Copilot).
GITHUB_AGENT_ENTRIES = frozenset({
    "copilot-instructions.md", "instructions", "prompts", "chatmodes",
})
GIT_NAMES = frozenset({".git", "git~1"})

# Characters HFS+ ignores when it compares names (git's is_hfs_dotgit list).
_HFS_IGNORED = dict.fromkeys(
    [0x200C, 0x200D, 0x200E, 0x200F, 0x202A, 0x202B, 0x202C, 0x202D, 0x202E,
     0x206A, 0x206B, 0x206C, 0x206D, 0x206E, 0x206F, 0xFEFF])

_FILE_MODE = 0o444
_DIR_MODE = 0o555
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_O_DIRECTORY = getattr(os, "O_DIRECTORY", 0)
_O_CLOEXEC = getattr(os, "O_CLOEXEC", 0)


class SnapshotError(Exception):
    """The snapshot could not be built; nothing usable was left at ``dest``."""


@dataclass(frozen=True)
class Removed:
    """A tree entry left out of the snapshot, and why."""

    path: str
    reason: str


@dataclass(frozen=True)
class Snapshot:
    """The built snapshot: its directory (path-like), commit and manifest."""

    path: Path
    commit: str
    removed: tuple[Removed, ...]

    def __fspath__(self) -> str:
        return os.fspath(self.path)

    def manifest(self) -> dict:
        """What was left out, for the guardrail-block record.

        Paths are text: bytes that are not UTF-8 appear as ``\\xNN``.
        """
        return {"commit": self.commit,
                "removed": [{"path": _printable(r.path), "reason": r.reason}
                            for r in self.removed]}


def _printable(path: str) -> str:
    return path.encode("utf-8", "surrogateescape").decode("utf-8", "backslashreplace")


# --------------------------------------------------------------------- names

def _fold(name: str) -> str:
    """The name a lenient file system or tool may take ``name`` for."""
    name = name.translate(_HFS_IGNORED)
    return unicodedata.normalize("NFKC", name).casefold().rstrip(". ")


def _reason(parts: Sequence[str], mode: str) -> str | None:
    folded = [_fold(p) for p in parts]
    if any(p in ("", ".", "..") for p in parts) or "" in folded:
        return UNSAFE_NAME  # empty, '.', '..' or only dots and spaces once folded
    if any(f in GIT_NAMES for f in folded):
        return GIT_DIR
    if any(f in AGENT_DIRS for f in folded) or folded[-1] in AGENT_FILES:
        return AGENT_CONFIG
    if any(f == ".github" and nxt in GITHUB_AGENT_ENTRIES
           for f, nxt in zip(folded, folded[1:])):
        return AGENT_CONFIG
    if mode == "120000":
        return SYMLINK
    if mode == "160000":
        return SUBMODULE
    return None


# ----------------------------------------------------------------------- git

def _git_cmd(repo: Path, *args: str) -> list[str]:
    return ["git", "--no-replace-objects", *_GIT_SAFE, "-C", str(repo), *args]


def _git(repo: Path, *args: str) -> bytes:
    res = subprocess.run(_git_cmd(repo, *args), capture_output=True, env=_git_env())
    if res.returncode != 0:
        raise SnapshotError(f"git {args[0]} failed: "
                            f"{res.stderr.decode(errors='replace').strip()}")
    return res.stdout


def _resolve(repo: Path, rev: str) -> str:
    if not isinstance(rev, str) or not rev or rev.startswith("-"):
        raise SnapshotError(f"not a revision: {rev!r}")
    return _git(repo, "rev-parse", "--verify", "--end-of-options",
                f"{rev}^{{commit}}").decode().strip()


def _entries(repo: Path, commit: str) -> list[tuple[str, str, str]]:
    """(mode, sha, path) of every tree entry at ``commit``, in tree order."""
    out = []
    for record in _git(repo, "ls-tree", "-r", "-z", "--full-tree", commit).split(b"\0"):
        if not record:
            continue
        meta, path = record.split(b"\t", 1)
        mode, _kind, sha = meta.decode().split()
        out.append((mode, sha, path.decode("utf-8", "surrogateescape")))
    return out


class _Blobs:
    """One ``git cat-file --batch`` process, asked one blob at a time."""

    def __init__(self, repo: Path) -> None:
        self.proc = subprocess.Popen(_git_cmd(repo, "cat-file", "--batch"),
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL, env=_git_env())

    def read(self, sha: str) -> bytes:
        assert self.proc.stdin is not None and self.proc.stdout is not None
        try:
            self.proc.stdin.write(sha.encode() + b"\n")
            self.proc.stdin.flush()
        except OSError as exc:
            raise SnapshotError(f"git cat-file stopped: {exc}") from exc
        header = self.proc.stdout.readline().split()
        if len(header) != 3 or header[0].decode() != sha or header[1] != b"blob":
            raise SnapshotError(f"git cat-file: no blob {sha}: "
                                f"{b' '.join(header).decode(errors='replace')}")
        size = int(header[2])
        data = self.proc.stdout.read(size)
        if len(data) != size or self.proc.stdout.read(1) != b"\n":
            raise SnapshotError(f"git cat-file: short read for {sha}")
        return data

    def close(self) -> None:
        for stream in (self.proc.stdin, self.proc.stdout):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()


# ---------------------------------------------------------------------- dest

def _open_dest(dest: Path) -> tuple[int, bool]:
    """A handle on the empty directory ``dest`` and whether this call made it."""
    try:
        st = os.lstat(dest)
    except FileNotFoundError:
        try:
            os.mkdir(dest, 0o700)
        except OSError as exc:
            raise SnapshotError(f"cannot create snapshot directory {dest}: {exc}") from exc
        created = True
    else:
        if stat.S_ISLNK(st.st_mode):
            raise SnapshotError(f"snapshot directory is a symbolic link: {dest}")
        if not stat.S_ISDIR(st.st_mode):
            raise SnapshotError(f"snapshot directory is not a directory: {dest}")
        created = False
    try:
        fd = os.open(dest, os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW | _O_CLOEXEC)
    except OSError as exc:  # swapped for a link or a file since lstat
        raise SnapshotError(f"cannot open snapshot directory {dest}: {exc}") from exc
    if os.listdir(fd):
        os.close(fd)
        raise SnapshotError(f"snapshot directory is not empty: {dest}")
    return fd, created


def _clear(fd: int) -> None:
    """Delete everything under the directory handle ``fd`` (links not followed)."""
    os.fchmod(fd, 0o700)
    for name in os.listdir(fd):
        st = os.stat(name, dir_fd=fd, follow_symlinks=False)
        if stat.S_ISDIR(st.st_mode):
            sub = os.open(name, os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW | _O_CLOEXEC,
                          dir_fd=fd)
            try:
                _clear(sub)
            finally:
                os.close(sub)
            os.rmdir(name, dir_fd=fd)
        else:
            os.unlink(name, dir_fd=fd)


class _Writer:
    """Writes files under ``root_fd``; a directory is sealed when left.

    ``git ls-tree -r`` lists a directory's entries together, so an open-handle
    stack along the current path is enough; a directory met again after it was
    sealed (only in a hand-made tree, or on a case-folding file system) is a
    name collision.
    """

    def __init__(self, root_fd: int) -> None:
        self.stack: list[tuple[str, int]] = [("", root_fd)]

    def _seal_to(self, depth: int) -> None:
        while len(self.stack) > depth:
            _name, fd = self.stack.pop()
            os.fchmod(fd, _DIR_MODE)
            os.close(fd)

    def write(self, parts: Sequence[str], data: bytes) -> bool:
        """False when the path collides with one already written."""
        dirs, leaf = parts[:-1], parts[-1]
        keep = 1
        while keep <= len(dirs) and keep < len(self.stack) and \
                self.stack[keep][0] == dirs[keep - 1]:
            keep += 1
        self._seal_to(keep)
        for name in dirs[keep - 1:]:
            parent = self.stack[-1][1]
            try:
                os.mkdir(name, 0o700, dir_fd=parent)
                fd = os.open(name, os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW | _O_CLOEXEC,
                             dir_fd=parent)
            except (FileExistsError, NotADirectoryError):
                return False
            self.stack.append((name, fd))
        try:
            fd = os.open(leaf, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW | _O_CLOEXEC,
                         0o600, dir_fd=self.stack[-1][1])
        except (FileExistsError, IsADirectoryError):
            return False
        try:
            view = memoryview(data)
            while view:
                view = view[os.write(fd, view):]
            os.fchmod(fd, _FILE_MODE)
        finally:
            os.close(fd)
        return True

    def finish(self) -> None:
        self._seal_to(1)
        os.fchmod(self.stack[0][1], _DIR_MODE)

    def abandon(self) -> None:
        for _name, fd in self.stack[1:]:
            os.close(fd)
        del self.stack[1:]


# ---------------------------------------------------------------------- main

def _patterns(include_globs: Iterable[str]):
    if isinstance(include_globs, (str, bytes)) or include_globs is None:
        raise TypeError("include_globs must be a list of patterns, not one string")
    globs = list(include_globs)
    if not globs:
        raise SnapshotError("include_globs is empty: the snapshot would hold nothing")
    try:
        return [_compile(check_glob(g)) for g in globs]
    except ValueError as exc:
        raise SnapshotError(str(exc)) from exc


def build_snapshot(repo: str | os.PathLike, rev: str, include_globs: Iterable[str],
                   dest: str | os.PathLike) -> Snapshot:
    """Copy the files of ``rev`` that match ``include_globs`` into ``dest``.

    ``dest`` must not exist (its parent must) or be an empty directory, and
    must not be a symbolic link. Agent configs, ``.git`` entries, symbolic
    links and submodules are left out and listed in the result. On any error
    ``SnapshotError`` is raised and ``dest`` is removed if this call made it,
    emptied otherwise.
    """
    repo = Path(repo)
    patterns = _patterns(include_globs)
    commit = _resolve(repo, rev)
    entries = _entries(repo, commit)
    dest = Path(dest).absolute()
    root_fd, created = _open_dest(dest)
    removed: list[Removed] = []
    writer = _Writer(root_fd)
    blobs: _Blobs | None = None
    try:
        for mode, sha, path in entries:
            if not any(p.fullmatch(path) for p in patterns):
                continue
            parts = path.split("/")
            reason = _reason(parts, mode)
            if reason is None and mode not in ("100644", "100755"):
                reason = UNSAFE_NAME  # no other blob mode exists; refuse, don't guess
            if reason is not None:
                removed.append(Removed(path, reason))
                continue
            if blobs is None:
                blobs = _Blobs(repo)
            if not writer.write(parts, blobs.read(sha)):
                removed.append(Removed(path, NAME_COLLISION))
        writer.finish()
    except BaseException as exc:
        writer.abandon()
        try:
            _clear(root_fd)
        finally:
            os.close(root_fd)
        if created:
            os.rmdir(dest)
        if isinstance(exc, OSError):
            raise SnapshotError(f"cannot write snapshot {dest}: {exc}") from exc
        raise
    finally:
        if blobs is not None:
            blobs.close()
    os.close(root_fd)
    return Snapshot(path=dest, commit=commit, removed=tuple(removed))
