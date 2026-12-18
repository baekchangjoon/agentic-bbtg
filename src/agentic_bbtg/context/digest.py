"""inputs_digest: has any input file of a context item changed? (spec '맥락 manifest').

Ported from the 0단계 PoC inputs_digest.py: list the tree of a commit with
``git ls-tree -r -z --full-tree`` (no build, no checkout), keep the blobs whose
path matches one of the input globs, sort by path and take the sha256 of
``path\\0blobsha\\n`` for each. The path is part of the digest, so renaming a
file with unchanged content also counts as a change (the PoC's deviation from
the spec sentence, kept).

Submodules (gitlink entries, mode 160000) under an input glob are inputs too,
hashed the same way as ``path\\0<submodule commit>\\n`` (the PoC skipped them),
so bumping a submodule refreshes the items that read it. A symlink is a blob
whose content is its target string; the target file's content is not followed.

Glob rule (changed from the PoC, which used ``fnmatch`` where ``*`` crosses
``/``): patterns are matched against the whole repository-relative path, one
``/``-separated segment at a time, case-sensitively.

- ``*`` matches any run of characters inside one segment, never ``/``.
- ``?`` matches one character other than ``/``.
- ``[abc]``, ``[a-z]``, ``[!abc]`` match one character of (or not of) the set,
  never ``/``. A ``[`` without a closing ``]`` is a literal.
- ``**`` as a whole segment matches zero or more segments: ``**/pom.xml``
  matches ``pom.xml`` and ``a/b/pom.xml``; ``src/**`` matches every file under
  ``src/`` (not a file named ``src``); ``a/**/b`` matches ``a/b`` and ``a/x/y/b``.
  ``**`` inside a segment (``src/**.java``) is a plain ``*``.
- Everything else is literal.

So ``application*.yml`` under a resources directory does not pick up
``nested/application.yml``; write ``**/application*.yml`` for that. Patterns
must be relative: empty patterns, a leading ``/``, empty, ``.`` or ``..``
segments, backslashes and control characters are rejected.
"""

from __future__ import annotations

import hashlib
import re
import subprocess
from functools import lru_cache
from pathlib import Path
from typing import Iterable

DIGEST_PREFIX = "sha256:"


def _class(body: str) -> str:
    """Regex for the inside of a ``[...]`` glob class (without the brackets)."""
    negate = body.startswith("!")
    if negate:
        body = body[1:]
    chars = "".join(c if c == "-" else re.escape(c) for c in body)
    return f"(?!/)[^{chars}]" if negate else f"[{chars}]"


def _segment(seg: str) -> str:
    out, i, n = [], 0, len(seg)
    while i < n:
        c = seg[i]
        if c == "*":
            while i < n and seg[i] == "*":
                i += 1
            out.append("[^/]*")
            continue
        if c == "?":
            out.append("[^/]")
        elif c == "[":
            j = i + 1
            if j < n and seg[j] == "!":
                j += 1
            if j < n and seg[j] == "]":
                j += 1
            while j < n and seg[j] != "]":
                j += 1
            if j >= n:
                out.append(re.escape(c))
            else:
                out.append(_class(seg[i + 1:j]))
                i = j
        else:
            out.append(re.escape(c))
        i += 1
    return "".join(out)


def check_glob(pattern: str) -> str:
    """Return ``pattern`` if it is a valid relative glob, else raise ValueError."""
    if (not isinstance(pattern, str) or not pattern or pattern.startswith("/")
            or "\\" in pattern or any(ord(c) < 0x20 or ord(c) == 0x7f for c in pattern)
            or any(seg in ("", ".", "..") for seg in pattern.split("/"))):
        raise ValueError(f"invalid input glob: {pattern!r}")
    _compile(pattern)
    return pattern


@lru_cache(maxsize=512)
def _compile(pattern: str) -> re.Pattern:
    segs = pattern.split("/")
    parts = []
    for i, seg in enumerate(segs):
        last = i == len(segs) - 1
        if seg == "**":
            parts.append(".+" if last else "(?:[^/]+/)*")
        else:
            parts.append(_segment(seg) + ("" if last else "/"))
    try:
        return re.compile("".join(parts), re.DOTALL)
    except re.error as exc:
        raise ValueError(f"invalid input glob: {pattern!r}: {exc}") from exc


def glob_matches(pattern: str, path: str) -> bool:
    """True when the repository-relative ``path`` matches ``pattern`` (rule above)."""
    return _compile(check_glob(pattern)).fullmatch(path) is not None


def _commit(repo: Path, rev: str) -> str:
    res = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--verify", "--quiet", "--end-of-options",
         f"{rev}^{{commit}}"], capture_output=True, text=True)
    if res.returncode != 0:
        raise ValueError(f"{repo}: no such commit: {rev!r}")
    return res.stdout.strip()


def _ls_tree(repo: Path, commit: str) -> list[tuple[str, str]]:
    out = subprocess.run(
        ["git", "-C", str(repo), "ls-tree", "-r", "-z", "--full-tree", commit],
        check=True, capture_output=True).stdout
    entries = []
    for record in out.split(b"\0"):
        if not record:
            continue
        meta, path = record.split(b"\t", 1)
        _mode, kind, sha = meta.split(b" ")
        if kind in (b"blob", b"commit"):  # a file, or a submodule at its pinned commit
            entries.append((path.decode("utf-8", "surrogateescape"), sha.decode()))
    return entries


def inputs_digest(repo: Path | str, rev: str, globs: Iterable[str]) -> str:
    """``sha256:<hex>`` over the blobs and submodule commits of commit ``rev`` in
    ``repo`` whose path matches ``globs``.

    The order and repetition of ``globs`` do not matter. Raises ValueError for an
    invalid glob or a ``rev`` that names no commit.
    """
    if isinstance(globs, (str, bytes)):
        raise TypeError("globs must be a list of patterns, not one string")
    patterns = [_compile(check_glob(g)) for g in sorted(set(globs))]
    repo = Path(repo)
    selected = sorted(
        (path, sha) for path, sha in _ls_tree(repo, _commit(repo, rev))
        if any(p.fullmatch(path) for p in patterns))
    hasher = hashlib.sha256()
    for path, sha in selected:
        hasher.update(path.encode("utf-8", "surrogateescape"))
        hasher.update(b"\0")
        hasher.update(sha.encode())
        hasher.update(b"\n")
    return DIGEST_PREFIX + hasher.hexdigest()
