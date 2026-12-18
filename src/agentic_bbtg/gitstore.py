"""Files kept in the tree of one git ref, written by compare-and-swap push.

The records, ledger and context of a run live on refs of the target
repository (``agentic-bbtg/ledger``, ``agentic-bbtg/records``,
``agentic-bbtg/context``), never on a working branch. A ``RefStore`` reads the
ref's tree into memory and writes a new commit on top of the commit it read,
pushed with ``--force-with-lease=<ref>:<parent>``: the push only lands while
the remote ref still points at that parent (or, for a first write, while the
ref does not exist). A writer that lost the race gets ``False`` and the remote
is left as the winner wrote it.

Generalised from the 0단계 PoC cas_ledger.py (hash-object, mktree, commit-tree,
force-with-lease push, jittered retries): any number of files, nested
directories, deletions, and a generic ``update(fn)`` loop that Task 5's ledger
builds on.

The ``workdir`` is a private bare repository used only as an object store; it
holds no checkout. Commits are authored as ``agentic-bbtg <bbtg@localhost>``
through the environment, so no global git config is needed.
"""

from __future__ import annotations

import os
import random
import re
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Mapping

from agentic_bbtg.guardrails import secrets

AUTHOR_NAME = "agentic-bbtg"
AUTHOR_EMAIL = "bbtg@localhost"

Changes = Mapping[str, "bytes | None"]


class GitStoreError(RuntimeError):
    """A git command failed for a reason other than losing a write race."""


class RefConflictError(GitStoreError):
    """update() lost the compare-and-swap race on every try."""


class SecretRefused(GitStoreError):
    """The secret scan refused the write (:mod:`agentic_bbtg.guardrails.secrets`):
    nothing was written. ``kind`` names the kind of secret, never its value."""

    def __init__(self, message: str, kind: str) -> None:
        super().__init__(message)
        self.kind = kind


class GitStoreOutcomeUnknown(GitStoreError):
    """A push failed and whether it landed could not be verified.

    The write may still be on the remote, or land later. Callers must not read it
    as "not written": a ledger counts such a reservation as possibly made.
    """


@dataclass(frozen=True)
class Snapshot:
    """The ref's commit (None if the ref does not exist) and its files."""

    sha: str | None
    files: dict[str, bytes] = field(default_factory=dict)


def full_ref(ref: str) -> str:
    """Short names are branches: ``agentic-bbtg/ledger`` -> ``refs/heads/agentic-bbtg/ledger``."""
    return ref if ref.startswith("refs/") else f"refs/heads/{ref}"


# ".git" in any case, also followed by dots or spaces (NTFS/HFS treat ".git." and
# ".git " as ".git"; a strict remote's fsck rejects them).
_DOTGIT = re.compile(r"\.git[. ]*", re.IGNORECASE)

# Push refusals that mean the lease lost (ref moved, or another push held the ref
# lock). Anything else, such as a hook or a hosting rule refusing the push, is a
# GitStoreError, not a race.
_LEASE_LOST = re.compile(
    rb"cannot lock ref|failed to lock|\(stale info\)|\(fetch first\)|incorrect old value"
)


def _check_path(path: str) -> list[str]:
    parts = path.split("/")
    if not path or any(ord(c) < 0x20 for c in path) or any(
        p in ("", ".", "..") or _DOTGIT.fullmatch(p) for p in parts
    ):
        raise ValueError(f"invalid store path: {path!r}")
    return parts


# Trailer that makes every commit unique per write. Without it, two writers that
# compute the same change from the same parent in the same second build the very
# same commit (same author, message, tree, parent, 1-second timestamps), and one of
# them could take the other's commit for its own write.
WRITE_TRAILER = "Agentic-Bbtg-Write"

_init_lock = threading.Lock()


class RefStore:
    def __init__(self, remote: str, ref: str, workdir: Path, jitter_ms: int = 200):
        self.remote = remote
        self.ref = full_ref(ref)
        self.workdir = Path(workdir)
        self.jitter_ms = jitter_ms
        self._env = {
            **os.environ,
            "GIT_AUTHOR_NAME": AUTHOR_NAME,
            "GIT_AUTHOR_EMAIL": AUTHOR_EMAIL,
            "GIT_COMMITTER_NAME": AUTHOR_NAME,
            "GIT_COMMITTER_EMAIL": AUTHOR_EMAIL,
            "GIT_TERMINAL_PROMPT": "0",
        }
        with _init_lock:
            if not (self.workdir / "HEAD").exists():
                self.workdir.mkdir(parents=True, exist_ok=True)
                self._run("init", "-q", "--bare")
                # Objects fetched or written here are often unreferenced; never collect them
                # while another thread is between read and push.
                self._run("config", "gc.auto", "0")

    # ------------------------------------------------------------------ git
    def _git(self, *args: str, data: bytes | None = None) -> subprocess.CompletedProcess:
        return subprocess.run(["git", "-C", str(self.workdir), *args], input=data,
                              capture_output=True, env=self._env)

    def _run(self, *args: str, data: bytes | None = None) -> bytes:
        res = self._git(*args, data=data)
        if res.returncode != 0:
            raise GitStoreError(f"git {args[0]} failed: {secrets.redact_urls(res.stderr.decode(errors='replace').strip())}")
        return res.stdout

    def _remote_sha(self, ref: str) -> str | None:
        out = self._run("ls-remote", self.remote, ref).decode()
        for line in out.splitlines():
            sha, name = line.split("\t", 1)
            if name == ref:
                return sha
        return None

    def _fetch(self, ref: str) -> str | None:
        """Fetch ``ref`` into the object store and return its sha, or None if it does not exist."""
        tmp = f"refs/gitstore/fetch/{uuid.uuid4().hex}"
        res = self._git("fetch", "-q", "--no-tags", "--no-write-fetch-head", self.remote,
                        f"+{ref}:{tmp}")
        if res.returncode != 0:
            if self._remote_sha(ref) is None:  # raises if the remote itself is unreachable
                return None
            raise GitStoreError(f"git fetch failed: {secrets.redact_urls(res.stderr.decode(errors='replace').strip())}")
        sha = self._run("rev-parse", tmp).decode().strip()
        self._run("update-ref", "-d", tmp)
        return sha

    def _has_commit(self, sha: str) -> bool:
        return self._git("cat-file", "-e", f"{sha}^{{commit}}").returncode == 0

    def _blob_ids(self, commit: str) -> dict[str, str]:
        out = self._run("ls-tree", "-r", "-z", "--full-tree", commit)
        entries: dict[str, str] = {}
        for item in out.split(b"\0"):
            if not item:
                continue
            meta, path = item.split(b"\t", 1)
            _mode, kind, sha = meta.split(b" ")
            if kind != b"blob":
                raise GitStoreError(f"unexpected {kind.decode()} at {path.decode()} in {commit}")
            entries[path.decode()] = sha.decode()
        return entries

    def _read_blobs(self, ids: dict[str, str]) -> dict[str, bytes]:
        if not ids:
            return {}
        out = self._run("cat-file", "--batch", data="".join(f"{s}\n" for s in ids.values()).encode())
        contents, pos = [], 0
        for _ in ids:
            header_end = out.index(b"\n", pos)
            size = int(out[pos:header_end].split(b" ")[2])
            contents.append(out[header_end + 1:header_end + 1 + size])
            pos = header_end + 1 + size + 1
        return dict(zip(ids, contents))

    def _mktree(self, node: dict) -> str:
        lines = []
        for name, value in node.items():
            if isinstance(value, dict):
                lines.append(f"040000 tree {self._mktree(value)}\t{name}")
            else:
                lines.append(f"100644 blob {value}\t{name}")
        return self._run("mktree", "-z", data="".join(f"{l}\0" for l in lines).encode()).decode().strip()

    # --------------------------------------------------------------- public
    def read(self) -> Snapshot:
        sha = self._fetch(self.ref)
        if sha is None:
            return Snapshot(None, {})
        return Snapshot(sha, self._read_blobs(self._blob_ids(sha)))

    def commit_and_push(self, parent_sha: str | None, changes: Changes, message: str) -> bool:
        """Write ``changes`` (path -> bytes, or None to delete) on top of ``parent_sha``.

        Returns False, leaving the remote untouched, when the remote ref no longer
        points at ``parent_sha`` (or exists when ``parent_sha`` is None). Raises
        GitStoreError when ``parent_sha`` is not a commit known here or on the remote
        ref, and when the remote refuses the push for a reason other than the lease.
        GitStoreOutcomeUnknown from the push means the outcome is unknown, not
        "not written".
        Returns True for a push that reported failure but whose commit is in the
        remote ref's history (it landed, maybe with other writes on top since).
        """
        return self._commit_and_push(parent_sha, changes, message) is not None

    def _commit_and_push(self, parent: str | None, changes: Changes,
                         message: str) -> str | None:
        for path in changes:
            _check_path(path)
        try:
            secrets.check(f"ref {self.ref}", [*changes.items(), ("commit message", message)])
        except secrets.SecretFound as exc:
            raise SecretRefused(str(exc), exc.kind) from None
        if parent and not self._has_commit(parent):
            # Read through another store: fetch the tip (and so its history). A parent
            # still unknown is a caller error (typo, wrong ref), not a lost race.
            self._fetch(self.ref)
            if not self._has_commit(parent):
                raise GitStoreError(f"{self.ref}: unknown parent commit {parent}")
        ids = self._blob_ids(parent) if parent else {}
        for path, content in changes.items():
            if content is None:
                ids.pop(path, None)
            else:
                ids[path] = self._run("hash-object", "-w", "--stdin", data=bytes(content)).decode().strip()

        root: dict = {}
        for path in sorted(ids):
            *dirs, name = _check_path(path)
            node = root
            for d in dirs:
                node = node.setdefault(d, {})
                if not isinstance(node, dict):
                    raise ValueError(f"path {path!r} goes through a file")
            if name in node:
                raise ValueError(f"path {path!r} is a directory")
            node[name] = ids[path]

        args = ["commit-tree", self._mktree(root), "-m", message,
                "-m", f"{WRITE_TRAILER}: {uuid.uuid4()}"]
        if parent:
            args += ["-p", parent]
        commit = self._run(*args).decode().strip()

        # The commit is unique to this write (trailer above), so a push that git reports
        # as successful, "up to date" included, can only have landed our own write.
        res = self._git("push", "-q", f"--force-with-lease={self.ref}:{parent or ''}",
                        self.remote, f"{commit}:{self.ref}")
        if res.returncode == 0:
            return commit
        try:
            tip = self._fetch(self.ref)
        except GitStoreError as exc:
            raise GitStoreOutcomeUnknown(
                f"git push failed and the remote could not be read back: {exc}") from exc
        if tip is not None and self._is_ancestor(commit, tip):
            # The push landed but reported failure (connection dropped after the server
            # updated the ref), maybe with other writes on top since: our write is in.
            return commit
        # Lost the race: the ref moved (client-side lease check), or another push held the
        # remote ref's lock at the same moment and may not have landed yet.
        if tip != parent or _LEASE_LOST.search(res.stderr):
            return None
        # Note: a push whose connection dropped before the server applied it, but that
        # lands after the fetch above, also ends here, as does a remote that refuses
        # the push (hook, hosting rule). Callers must not read it as "not written".
        raise GitStoreOutcomeUnknown(
            f"git push failed: {secrets.redact_urls(res.stderr.decode(errors='replace').strip())}")

    def _is_ancestor(self, commit: str, tip: str) -> bool:
        """True when ``commit`` is ``tip`` or in its history."""
        res = self._git("merge-base", "--is-ancestor", commit, tip)
        if res.returncode in (0, 1):
            return res.returncode == 0
        raise GitStoreError(f"git merge-base failed: {secrets.redact_urls(res.stderr.decode(errors='replace').strip())}")

    def update(self, fn: Callable[[Snapshot], Changes | None], retries: int = 5,
               message: str = "update") -> Snapshot:
        """Read, let ``fn`` compute changes, push; on a lost race re-read and call ``fn`` again.

        ``fn`` returns the changes, or None (or an empty mapping) for no write; then the
        snapshot it saw is returned. Returns the snapshot as written, which may already
        lag the remote tip when another writer pushed since; ``fn`` is not
        called again for a write that landed but whose push reported failure. Raises
        RefConflictError after ``retries`` further tries all lost the race, so callers
        never act on stale data (fail-closed).
        """
        for attempt in range(retries + 1):
            snap = self.read()
            changes = fn(snap)
            if not changes:
                return snap
            commit = self._commit_and_push(snap.sha, changes, message)
            if commit is not None:
                files = {**snap.files, **{p: bytes(c) for p, c in changes.items() if c is not None}}
                for path, content in changes.items():
                    if content is None:
                        files.pop(path, None)
                return Snapshot(commit, files)
            if attempt < retries:
                time.sleep(random.uniform(0, self.jitter_ms * (attempt + 1)) / 1000)
        raise RefConflictError(
            f"{self.ref}: compare-and-swap push lost {retries + 1} times in a row")

    def list_refs(self, prefix: str) -> dict[str, str]:
        """Remote refs whose full name starts with ``prefix`` (short prefixes mean branches)."""
        prefix = full_ref(prefix)
        out = self._run("ls-remote", "--refs", self.remote).decode()
        refs = {}
        for line in out.splitlines():
            sha, name = line.split("\t", 1)
            if name.startswith(prefix):
                refs[name] = sha
        return refs

    def delete_ref(self, ref: str, expect: str | None = None) -> bool:
        """Delete a remote ref. Deleting a ref that does not exist is a no-op (True).

        Without ``expect`` the delete is unleased: meant for per-run refs, which have a
        single writer (the run that owns them). With ``expect`` the ref is deleted only
        while it still points at that commit; returns False, leaving it, when it moved.
        """
        ref = full_ref(ref)
        lease = [f"--force-with-lease={ref}:{expect}"] if expect else []
        res = self._git("push", "-q", *lease, self.remote, f":{ref}")
        if res.returncode == 0:
            return True
        now = self._remote_sha(ref)
        if now is None:
            return True
        if expect and now != expect:
            return False
        raise GitStoreError(f"git push (delete) failed: {secrets.redact_urls(res.stderr.decode(errors='replace').strip())}")

    def fetch_prefix(self, prefix: str) -> dict[str, str]:
        """Fetch every remote ref under ``prefix`` in one round trip.

        Returns full ref name -> commit sha; the commits are then readable here
        (``read_file``). Scratch refs used for the fetch are removed again.
        """
        prefix = full_ref(prefix)
        if not prefix.endswith("/"):
            raise ValueError(f"prefix must end with '/': {prefix!r}")
        scratch = f"refs/gitstore/scan/{uuid.uuid4().hex}/"
        res = self._git("fetch", "-q", "--no-tags", "--no-write-fetch-head", self.remote,
                        f"+{prefix}*:{scratch}*")
        if res.returncode != 0:
            raise GitStoreError(f"git fetch failed: {secrets.redact_urls(res.stderr.decode(errors='replace').strip())}")
        out = self._run("for-each-ref", "--format=%(objectname) %(refname)", scratch).decode()
        refs: dict[str, str] = {}
        for line in out.splitlines():
            sha, name = line.split(" ", 1)
            refs[prefix + name[len(scratch):]] = sha
        if refs:
            self._run("update-ref", "--stdin",
                      data="".join(f"delete {scratch}{r[len(prefix):]}\n" for r in refs).encode())
        return refs

    def read_file(self, commit: str, path: str) -> bytes | None:
        """Contents of ``path`` in ``commit`` (already in the object store), or None."""
        _check_path(path)
        res = self._git("cat-file", "blob", f"{commit}:{path}")
        if res.returncode == 0:
            return res.stdout
        if not self._has_commit(commit):
            raise GitStoreError(f"unknown commit {commit}")
        return None
