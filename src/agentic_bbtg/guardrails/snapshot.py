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
- ``dest`` may not be inside the repository: not its top level, a worktree, its
  git directory or common directory, nor under any of them (compared after
  ``realpath``). Runtimes walk up from their working directory for configs
  (``CLAUDE.md``, ``GEMINI.md``, ``.gemini/`` ...), so a snapshot there would
  put the removed configs back in reach.
- ``dest`` is either made fresh (``mkdir`` mode ``0700``, fails if it exists)
  or is an existing empty directory owned by this user, which is locked to
  ``0700`` before anything is written. An entry the build did not create itself
  (a concurrent writer) fails the build closed; ``name-collision`` is only for
  two entries of the same tree that land on one name.
- Names longer than 255 bytes are skipped as ``unsafe-name`` (no file system
  takes them; skipping one file is safe since it only removes). Blob sizes are
  checked with ``cat-file --batch-check`` before ``dest`` is touched, against a
  per-file and a total cap; going over fails closed. ``GIT_NO_LAZY_FETCH=1``
  keeps a partial clone from fetching missing blobs from its promisor remote.

What was left out comes back in ``Snapshot.removed`` (and ``manifest()``) for
the guardrail-block record. Paths the include globs do not select are simply
not copied and not reported. The globs follow ``context.digest`` rules.
"""

from __future__ import annotations

import os
import stat
import subprocess
import tempfile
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

# Size caps (bytes). Going over fails the snapshot closed; callers pass their
# own through build_snapshot's keyword arguments.
DEFAULT_MAX_FILE_BYTES = 16 * 1024 * 1024
DEFAULT_MAX_TOTAL_BYTES = 512 * 1024 * 1024
_NAME_MAX = 255  # bytes per path component (NAME_MAX on Linux, macOS, Windows)

# Folded names (see _fold). A component equal to one of these, file or
# directory, takes everything under it out.
AGENT_DIRS = frozenset({
    ".kiro", ".claude", ".cursor", ".gemini", ".codex", ".opencode", ".goose",
    ".qwen", ".amazonq", ".windsurf", ".roo", ".clinerules", ".continue",
    ".junie", ".augment", ".crush", ".aider", ".agents",
})
# Matched on the last component only: a directory that happens to be called
# ``CLAUDE.md/`` is not loaded by any runtime, so its files are kept.
AGENT_FILES = frozenset({
    "agents.md", "claude.md", "claude.local.md", "gemini.md", "qwen.md",
    ".mcp.json", "mcp.json", "opencode.json", "opencode.jsonc", ".goosehints",
    ".cursorrules", ".windsurfrules", ".clinerules", ".aider.conf.yml",
    ".aiderignore", "crush.json", ".crush.json", "agent.md", ".roomodes",
    ".rules",
})
# A component starting with one of these, at any depth (Aider keeps
# ``.aider.conf.yml``, ``.aider.chat.history.md``, ``.aider.tags.cache.v3/`` ...).
AGENT_PREFIXES = (".aider",)
# Under a ``.github`` directory (Copilot).
GITHUB_AGENT_ENTRIES = frozenset({
    "copilot-instructions.md", "instructions", "prompts", "chatmodes", "agents",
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
    if any(len(os.fsencode(p)) > _NAME_MAX for p in parts):
        return UNSAFE_NAME  # no file system takes it; skip it, don't fail the run
    if any(f in GIT_NAMES for f in folded):
        return GIT_DIR
    if any(f in AGENT_DIRS or f.startswith(AGENT_PREFIXES) for f in folded) \
            or folded[-1] in AGENT_FILES:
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


def _env() -> dict[str, str]:
    # A partial clone must not fetch missing blobs (network in a read-only step).
    return {**_git_env(), "GIT_NO_LAZY_FETCH": "1"}


def _git(repo: Path, *args: str, data: bytes | None = None) -> bytes:
    res = subprocess.run(_git_cmd(repo, *args), input=data, capture_output=True,
                         env=_env())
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


def _sizes(repo: Path, selected: list[tuple[str, str]], max_file: int,
           max_total: int) -> dict[str, int]:
    """Size of each selected blob, checked against the caps before any write."""
    if not selected:
        return {}
    shas = list(dict.fromkeys(sha for sha, _path in selected))
    out = _git(repo, "cat-file", "--batch-check",
               data="".join(f"{sha}\n" for sha in shas).encode())
    sizes: dict[str, int] = {}
    for line in out.decode(errors="replace").splitlines():
        fields = line.split()
        if len(fields) != 3 or fields[1] != "blob" or not fields[2].isdigit():
            raise SnapshotError(f"git cat-file: no blob: {line}")
        sizes[fields[0]] = int(fields[2])
    missing = [sha for sha in shas if sha not in sizes]
    if missing:
        raise SnapshotError(f"git cat-file: no answer for blob {missing[0]}")
    total = 0
    for sha, path in selected:
        if sizes[sha] > max_file:
            raise SnapshotError(f"file too large for the snapshot: {_printable(path)} "
                                f"is {sizes[sha]} bytes, cap {max_file}")
        total += sizes[sha]
    if total > max_total:
        raise SnapshotError(f"snapshot too large: {total} bytes selected, cap {max_total}")
    return sizes


class _Blobs:
    """One ``git cat-file --batch`` process, asked one blob at a time."""

    def __init__(self, repo: Path) -> None:
        self.stderr = tempfile.TemporaryFile()
        self.proc = subprocess.Popen(_git_cmd(repo, "cat-file", "--batch"),
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=self.stderr, env=_env())

    def _fail(self, what: str) -> SnapshotError:
        """``what``, with whatever git said on stderr."""
        try:
            if self.proc.stdin is not None:
                self.proc.stdin.close()
            self.proc.wait(timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            pass
        self.stderr.seek(0)
        said = self.stderr.read().decode(errors="replace").strip()
        return SnapshotError(f"{what}: {said}" if said else what)

    def read(self, sha: str, size: int) -> bytes:
        assert self.proc.stdin is not None and self.proc.stdout is not None
        try:
            self.proc.stdin.write(sha.encode() + b"\n")
            self.proc.stdin.flush()
        except OSError as exc:
            raise self._fail(f"git cat-file stopped: {exc}") from exc
        header = self.proc.stdout.readline().split()
        if len(header) != 3 or header[0].decode() != sha or header[1] != b"blob":
            said = b" ".join(header).decode(errors="replace")
            raise self._fail(f"git cat-file: no blob {sha}" + (f" ({said})" if said else ""))
        if int(header[2]) != size:  # checked against the caps before
            raise self._fail(f"git cat-file: size of {sha} changed")
        data = self.proc.stdout.read(size)
        if len(data) != size or self.proc.stdout.read(1) != b"\n":
            raise self._fail(f"git cat-file: short read for {sha}")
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
        self.stderr.close()


# ---------------------------------------------------------------------- dest

def _dest_location(dest: str | os.PathLike) -> Path:
    """Where ``dest`` itself sits: the parent resolved, the last name kept."""
    d = Path(dest).absolute()
    if d.name in ("", ".", ".."):
        return Path(os.path.realpath(d))
    return Path(os.path.realpath(d.parent)) / d.name


def _repo_places(repo: Path) -> set[Path]:
    """The repository's top level, worktrees, git dir and common dir (resolved)."""
    places = {Path(os.path.realpath(repo))}
    for flag in ("--absolute-git-dir", "--git-common-dir", "--show-toplevel"):
        try:
            out = _git(repo, "rev-parse", "--path-format=absolute", flag)
        except SnapshotError:
            if flag == "--show-toplevel":
                continue  # a bare repository has no work tree
            raise
        places.add(Path(os.path.realpath(out.decode("utf-8", "surrogateescape").strip())))
    for record in _git(repo, "worktree", "list", "--porcelain", "-z").split(b"\0"):
        if record.startswith(b"worktree "):
            places.add(Path(os.path.realpath(
                record[len(b"worktree "):].decode("utf-8", "surrogateescape"))))
    return places


def _check_outside_repo(repo: Path, dest: Path) -> None:
    for place in _repo_places(repo):
        if dest == place or place in dest.parents:
            raise SnapshotError(f"snapshot directory {dest} is inside the repository "
                                f"({place}); runtimes would find its agent configs")


def _open_dest(dest: Path) -> tuple[int, bool]:
    """A handle on the empty directory ``dest``, locked to 0700, and whether
    this call made it."""
    flags = os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW | _O_CLOEXEC
    try:
        os.mkdir(dest, 0o700)  # fails if anything is there
        created = True
    except FileExistsError:
        created = False
        st = os.lstat(dest)
        if stat.S_ISLNK(st.st_mode):
            raise SnapshotError(f"snapshot directory is a symbolic link: {dest}")
        if not stat.S_ISDIR(st.st_mode):
            raise SnapshotError(f"snapshot directory is not a directory: {dest}")
    except OSError as exc:
        raise SnapshotError(f"cannot create snapshot directory {dest}: {exc}") from exc
    try:
        fd = os.open(dest, flags)
    except OSError as exc:  # swapped for a link or a file since
        raise SnapshotError(f"cannot open snapshot directory {dest}: {exc}") from exc
    try:
        st = os.fstat(fd)
        if hasattr(os, "geteuid") and st.st_uid != os.geteuid():
            raise SnapshotError(f"snapshot directory is not owned by this user: {dest}")
        if os.listdir(fd):
            raise SnapshotError(f"snapshot directory is not empty: {dest}")
        os.fchmod(fd, 0o700)  # nobody else may add entries while it is built
        if os.listdir(fd):  # something got in before the lock
            os.fchmod(fd, stat.S_IMODE(st.st_mode))
            raise SnapshotError(f"snapshot directory is not empty: {dest}")
    except BaseException:
        os.close(fd)
        if created:
            os.rmdir(dest)
        raise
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
    name collision. An existing entry this build did not create (identified by
    device and inode) is an error: something else writes into the snapshot.
    """

    def __init__(self, root_fd: int) -> None:
        self.stack: list[tuple[str, int]] = [("", root_fd)]
        self.made: set[tuple[int, int]] = set()

    def _mine(self, name: str, dir_fd: int) -> bool:
        st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
        if (st.st_dev, st.st_ino) in self.made:
            return True
        raise SnapshotError(f"snapshot directory changed during the build: "
                            f"{_printable(name)} was not written by it")

    def _record(self, fd: int) -> None:
        st = os.fstat(fd)
        self.made.add((st.st_dev, st.st_ino))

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
            except FileExistsError:
                return not self._mine(name, parent)
            fd = os.open(name, os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW | _O_CLOEXEC,
                         dir_fd=parent)
            self.stack.append((name, fd))
            self._record(fd)
        try:
            fd = os.open(leaf, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW | _O_CLOEXEC,
                         0o600, dir_fd=self.stack[-1][1])
        except FileExistsError:
            return not self._mine(leaf, self.stack[-1][1])
        self._record(fd)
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
                   dest: str | os.PathLike, *,
                   max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
                   max_total_bytes: int = DEFAULT_MAX_TOTAL_BYTES) -> Snapshot:
    """Copy the files of ``rev`` that match ``include_globs`` into ``dest``.

    ``dest`` must not exist (its parent must) or be an empty directory owned
    by this user, must not be a symbolic link, and must lie outside the
    repository and its git directories. Agent configs, ``.git`` entries,
    symbolic links, submodules and over-long names are left out and listed in
    the result. A selected file over ``max_file_bytes``, or a selection over
    ``max_total_bytes``, fails before ``dest`` is touched. On any error
    ``SnapshotError`` is raised and ``dest`` is removed if this call made it,
    emptied otherwise.
    """
    repo = Path(repo)
    patterns = _patterns(include_globs)
    commit = _resolve(repo, rev)
    dest = _dest_location(dest)
    _check_outside_repo(repo, dest)
    removed: list[Removed] = []
    keep: list[tuple[str, list[str], str]] = []  # (sha, parts, path)
    for mode, sha, path in _entries(repo, commit):
        if not any(p.fullmatch(path) for p in patterns):
            continue
        parts = path.split("/")
        reason = _reason(parts, mode)
        if reason is None and mode not in ("100644", "100755"):
            reason = UNSAFE_NAME  # no other blob mode exists; refuse, don't guess
        if reason is not None:
            removed.append(Removed(path, reason))
        else:
            keep.append((sha, parts, path))
    sizes = _sizes(repo, [(sha, path) for sha, _parts, path in keep],
                   max_file_bytes, max_total_bytes)
    root_fd, created = _open_dest(dest)
    writer = _Writer(root_fd)
    blobs: _Blobs | None = None
    try:
        for sha, parts, path in keep:
            if blobs is None:
                blobs = _Blobs(repo)
            if not writer.write(parts, blobs.read(sha, sizes[sha])):
                removed.append(Removed(path, NAME_COLLISION))
        writer.finish()
        st, now = os.fstat(root_fd), os.lstat(dest)
        if (st.st_dev, st.st_ino) != (now.st_dev, now.st_ino):
            raise SnapshotError(f"snapshot directory was replaced during the build: {dest}")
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
