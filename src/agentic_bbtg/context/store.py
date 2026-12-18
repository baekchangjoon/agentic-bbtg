"""Where saved context lives (spec '맥락 저장과 재사용 > 저장 위치').

Every store keeps one repository's context under ``<root>/<repo>/``: the
manifest ``context-manifest.json`` and the item files beside it. Only
``<root>`` differs per store:

- ``git`` (default): the root of the context ref (``records.refs.context``,
  ``agentic-bbtg/context``), written by compare-and-swap push through
  :class:`~agentic_bbtg.gitstore.RefStore`. Item files and manifest go in one
  commit, so a reader never sees a manifest whose files are missing; on a lost
  race the store re-reads the ref and calls the caller's function again on the
  new snapshot.
- ``path``: ``context.path`` (an absolute path, e.g. a shared volume). Each file
  is written to a temporary file in its own directory, fsynced and renamed over
  the old one (``os.replace``), and the directory is fsynced after the rename.
  Item files go first (the manifest layer puts each save in a fresh folder, so
  they never overwrite files an entry points to), then their directories are
  fsynced, then the manifest: its replace is the commit point. When the change
  includes the manifest, the files it deletes (superseded save folders) are
  removed after it, best-effort: a failure there leaves only unreferenced files,
  which the next save of the item removes; emptied directories and temporary
  files left by a crashed writer in them are removed too. Writers hold an exclusive
  ``flock`` on ``<root>/<repo>/.lock`` for the whole read-compute-write, readers
  a shared one, so runners sharing the path do not interleave. (``flock`` needs
  a local or lock-capable shared filesystem.)
- ``s3``: not implemented in phase 1; the config check rejects it.

A store exposes ``read()`` (all files under ``<root>/<repo>/``, keyed by path
relative to it) and ``update(fn, message)``: ``fn(files)`` returns the changes
(relative path -> bytes, or None to delete), or None for no write.
"""

from __future__ import annotations

import fcntl
import os
import re
import tempfile
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping

from agentic_bbtg.gitstore import (
    GitStoreError,
    GitStoreOutcomeUnknown,
    RefStore,
)

MANIFEST = "context-manifest.json"
LOCK_FILE = ".lock"
_TMP = re.compile(r"\..+\.tmp-[0-9a-f]{32}")

Files = dict[str, bytes]
Changes = Mapping[str, "bytes | None"]
UpdateFn = Callable[[Files], "Changes | None"]

S3_NOT_IMPLEMENTED = (
    "context.store: s3 is not implemented yet (phase 1 supports git and path); "
    "use store: git (the context ref) or store: path with an absolute context.path")


class ContextStoreError(RuntimeError):
    """The context store could not be read or written.

    ``maybe_written`` is True when a git push failed and whether it landed is unknown.
    """

    def __init__(self, message: str, *, maybe_written: bool = False):
        super().__init__(message)
        self.maybe_written = maybe_written


def context_config_error(values: Mapping[str, Any]) -> str | None:
    """Why the ``context`` section cannot be used, or None. Used by the config check."""
    ctx = values.get("context") or {}
    store = ctx.get("store", "git")
    if store == "s3":
        return S3_NOT_IMPLEMENTED
    if store == "path":
        path = ctx.get("path") or ""
        if not path or not Path(path).is_absolute():
            return f"context.path must be an absolute path when context.store is path (got {path!r})"
    return None


# ------------------------------------------------------------------ names
_REPO_PART = re.compile(r"^[A-Za-z0-9_.-]+$")
_DOTGIT = re.compile(r"\.git[. ]*", re.IGNORECASE)


def check_repo(repo: str) -> tuple[str, str]:
    """``<owner>/<name>`` -> (owner, name); raise ValueError for anything else."""
    parts = repo.split("/") if isinstance(repo, str) else []
    if len(parts) != 2 or any(
            not _REPO_PART.fullmatch(p) or p in (".", "..") or _DOTGIT.fullmatch(p) for p in parts):
        raise ValueError(f"invalid repository name (want <owner>/<name>): {repo!r}")
    return parts[0], parts[1]


def check_rel_path(path: str) -> str:
    """A path relative to ``<root>/<repo>/``: no absolute paths, ``..``, empty or dot
    segments, hidden (``.``-prefixed) segments, backslashes or control characters."""
    if (not isinstance(path, str) or not path or path.startswith("/") or "\\" in path
            or any(ord(c) < 0x20 or ord(c) == 0x7f for c in path)
            or any(not seg or seg.startswith(".") for seg in path.split("/"))):
        raise ValueError(f"invalid context file path: {path!r}")
    return path


def _check_changes(changes: Changes) -> None:
    for path, data in changes.items():
        check_rel_path(path)
        if data is not None and not isinstance(data, bytes):
            raise TypeError(f"{path}: content must be bytes, got {type(data).__name__}")


# -------------------------------------------------------------------- git
class GitContextStore:
    """``<root>`` is the root of the context ref."""

    def __init__(self, refstore: RefStore, repo: str, *, retries: int = 20):
        check_repo(repo)
        self.refstore = refstore
        self.repo = repo
        self.retries = retries
        self._prefix = f"{repo}/"

    def _view(self, files: Mapping[str, bytes]) -> Files:
        n = len(self._prefix)
        return {p[n:]: c for p, c in files.items() if p.startswith(self._prefix)}

    def read(self) -> Files:
        try:
            return self._view(self.refstore.read().files)
        except GitStoreError as exc:
            raise ContextStoreError(f"context ref unavailable: {exc}") from exc

    def update(self, fn: UpdateFn, message: str = "context") -> Files:
        def compute(snap):
            # Called again on every lost race, with the re-read snapshot.
            changes = fn(self._view(snap.files))
            if not changes:
                return None
            _check_changes(changes)
            return {self._prefix + p: c for p, c in changes.items()}

        try:
            snap = self.refstore.update(compute, retries=self.retries, message=message)
        except GitStoreOutcomeUnknown as exc:
            raise ContextStoreError(f"context ref write outcome unknown: {exc}",
                                    maybe_written=True) from exc
        except GitStoreError as exc:  # RefConflictError included
            raise ContextStoreError(f"context ref write failed: {exc}") from exc
        return self._view(snap.files)


# ------------------------------------------------------------------- path
class PathContextStore:
    """``<root>`` is a directory (``context.path``)."""

    def __init__(self, root: Path | str, repo: str):
        owner, name = check_repo(repo)
        root = Path(root)
        if not root.is_absolute():
            raise ValueError(f"context path must be absolute: {str(root)!r}")
        self.root = root
        self.repo = repo
        self.base = root / owner / name
        self._parts = (owner, name)

    @contextmanager
    def _locked(self, mode: int) -> Iterator[None]:
        self._check_no_symlink(())
        self.base.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.base / LOCK_FILE, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o644)
        try:
            fcntl.flock(fd, mode)
            yield
        finally:
            os.close(fd)  # releases the lock

    def _check_no_symlink(self, rel_parts: tuple[str, ...]) -> None:
        """Refuse to go through a symlink anywhere below ``<root>``."""
        p = self.root
        for part in (*self._parts, *rel_parts):
            p = p / part
            if p.is_symlink():
                raise ContextStoreError(f"refusing to use symlink in the context path: {p}")

    def _read_all(self) -> Files:
        files: Files = {}
        if not self.base.is_dir():
            return files
        for dirpath, dirnames, filenames in os.walk(self.base):  # does not follow symlinks
            dirnames[:] = [d for d in dirnames if not d.startswith(".")]
            for fname in filenames:
                full = Path(dirpath) / fname
                if fname.startswith(".") or full.is_symlink():
                    continue
                files[full.relative_to(self.base).as_posix()] = full.read_bytes()
        return files

    def read(self) -> Files:
        try:
            if not self.base.is_dir():
                self._check_no_symlink(())
                return {}  # nothing saved yet; a read creates nothing
            with self._locked(fcntl.LOCK_SH):
                return self._read_all()
        except OSError as exc:
            raise ContextStoreError(f"context path unavailable: {exc}") from exc

    def _write(self, rel: str, data: bytes) -> None:
        parts = tuple(rel.split("/"))
        self._check_no_symlink(parts)
        target = self.base.joinpath(*parts)
        target.parent.mkdir(parents=True, exist_ok=True)
        self._check_no_symlink(parts)  # mkdir does not create symlinks; re-check the race
        tmp = target.parent / f".{target.name}.tmp-{uuid.uuid4().hex}"
        try:
            with open(tmp, "xb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, target)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
        _fsync_dir(target.parent)

    def _delete(self, rel: str) -> None:
        parts = tuple(rel.split("/"))
        self._check_no_symlink(parts[:-1])
        self.base.joinpath(*parts).unlink(missing_ok=True)

    def _parent_dirs(self, rels) -> list[Path]:
        """Every directory from ``<base>`` down to each file's parent, deepest first."""
        dirs = {self.base}
        for rel in rels:
            parts = rel.split("/")[:-1]
            dirs.update(self.base.joinpath(*parts[:i]) for i in range(1, len(parts) + 1))
        return sorted(dirs, key=lambda d: len(d.parts), reverse=True)

    def _cleanup(self, deletes: list[str]) -> None:
        """Remove superseded files after the manifest landed; best-effort."""
        for rel in deletes:
            try:
                self._delete(rel)
            except OSError:
                pass  # unreferenced now; the next save of the item retries
        for d in self._parent_dirs(deletes):
            if d == self.base:
                continue
            try:
                for leftover in d.iterdir():  # temp files of a crashed writer (we hold the lock)
                    if _TMP.fullmatch(leftover.name) and not leftover.is_symlink():
                        leftover.unlink()
                os.rmdir(d)  # only if empty
            except OSError:
                pass
        for d in self._parent_dirs(deletes):
            if d.is_dir():
                _fsync_dir(d)

    def update(self, fn: UpdateFn, message: str = "context") -> Files:
        del message  # git commit message only
        try:
            with self._locked(fcntl.LOCK_EX):
                files = self._read_all()
                changes = fn(dict(files))
                if not changes:
                    return files
                _check_changes(changes)
                writes = [(p, c) for p, c in changes.items() if c is not None and p != MANIFEST]
                for path, content in writes:
                    self._write(path, content)
                for d in self._parent_dirs(p for p, _ in writes):
                    _fsync_dir(d)  # new folders are durable before the manifest names them
                deletes = [p for p, c in changes.items() if c is None]
                if changes.get(MANIFEST) is not None:
                    self._write(MANIFEST, changes[MANIFEST])  # the commit point
                    self._cleanup(deletes)
                else:
                    for path in deletes:
                        self._delete(path)
                return self._read_all()
        except OSError as exc:
            raise ContextStoreError(f"context path write failed: {exc}") from exc


def _fsync_dir(path: Path) -> None:
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass  # some filesystems cannot fsync a directory; the rename itself is done
    finally:
        os.close(fd)


# ---------------------------------------------------------------- factory
def open_store(values: Mapping[str, Any], repo: str, *, remote: str | None = None,
               workdir: Path | None = None) -> GitContextStore | PathContextStore:
    """The store ``context.store`` names, for repository ``repo`` (``<owner>/<name>``).

    ``remote`` is the git remote holding the context ref (git store only);
    ``workdir`` its private object store (a temporary one when None).
    """
    store = values["context"]["store"]
    if store == "s3":
        raise NotImplementedError(S3_NOT_IMPLEMENTED)
    error = context_config_error(values)
    if error:
        raise ValueError(error)
    if store == "git":
        if not remote:
            raise ValueError("context.store git needs the remote that holds the context ref")
        workdir = Path(workdir) if workdir else Path(tempfile.mkdtemp(prefix="agentic-bbtg-context-"))
        return GitContextStore(RefStore(remote, values["records"]["refs"]["context"], workdir), repo)
    if store == "path":
        return PathContextStore(Path(values["context"]["path"]), repo)
    raise ValueError(f"unknown context.store: {store!r}")
