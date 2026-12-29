"""Which files a run started with, and which new files lie outside the configured test folder.

The files are recorded once, before the first session starts, in the run's state folder, which no agent can write to.
When they could not be listed, the reason is recorded instead: a list that is not whole is never recorded.
"""
from __future__ import annotations

import json
import os
import shlex
import tempfile
from collections.abc import Iterable
from pathlib import Path

from harness.sandbox import GIT_BASE, Sandbox

BUILD_FILES = frozenset({"pom.xml", "build.gradle", "build.gradle.kts", "build.xml", ".project", ".classpath"})
"""A folder that held one of these when the run started is a module."""
RECORD_NAME = "start-files.json"   # {"files": [...]} or {"error": "..."}

_GIT = " ".join(shlex.quote(part) for part in GIT_BASE)
# The files of the last commit, then what a commit made now would hold. The last commit is passed over only when the
# branch is unborn: HEAD names a branch, and no ref of that name exists, neither as a file (one that is empty, broken or
# a dangling link counts as existing) nor in what git lists. rev-parse alone cannot tell: it ends the same way for a
# branch that is broken. What git only warns about fails the listing as well (Sandbox.paths).
_LIST_START = f"""set -e; cd /work
if {_GIT} rev-parse -q --verify HEAD >/dev/null; then
  {_GIT} ls-tree -r -z --name-only HEAD
else
  branch=$({_GIT} symbolic-ref -q HEAD) ||
     {{ echo "git could not tell which commit or branch HEAD names" >&2; exit 1; }}
  file=$({_GIT} rev-parse --git-path "$branch")
  listed=$({_GIT} for-each-ref --format="%(refname)" "$branch")
  if [ -L "$file" ] || {{ [ -e "$file" ] && [ ! -d "$file" ]; }} ||
     printf "%s\\n" "$listed" | grep -qxF -e "$branch"; then
    echo "$branch exists but names no commit that can be read" >&2; exit 1
  fi
fi
{_GIT} ls-files -z --cached --others --exclude-standard"""


class NoStartRecord(RuntimeError):
    """The files the run started with are not known. The message says why."""


def record_start(state_dir: Path, sandbox: Sandbox) -> str | None:
    """Records the files that are there now: in the last commit, in the index, or untracked and not ignored.

    sandbox is a container the harness runs git in. Neither the index nor the working folder is changed, and no
    submodule is entered. Raises nothing: what went wrong is recorded as the reason and returned; None when the files
    were recorded. A stop (KeyboardInterrupt, Terminated) passes through and leaves no record.
    """
    state_dir = Path(state_dir)
    try:
        state_dir.mkdir(parents=True, exist_ok=True)
        (state_dir / RECORD_NAME).unlink(missing_ok=True)   # an earlier record does not stand in for a failed one
        _write(state_dir, {"files": _files_there(sandbox)})
    except Exception as failure:
        reason = f"{type(failure).__name__}: {failure}"
        try:
            _write(state_dir, {"error": reason})
        except Exception:
            pass   # with no record at all, read_start refuses as well
        return reason
    return None


def _files_there(sandbox: Sandbox) -> list[str]:
    looked = sandbox.exec(f"{_GIT} rev-parse --is-inside-work-tree", 120)
    if looked.exit_code != 0:
        raise NoStartRecord(looked.output.strip() or f"git did not answer (exit code {looked.exit_code})")
    # An untracked nested repository is listed as "old/", but a commit names it "old".
    return sorted({path.rstrip("/") for path in sandbox.paths(_LIST_START)})


def _write(state_dir: Path, record: dict) -> None:
    """Whole or not at all. ASCII only: a name that is not UTF-8 cannot be written as UTF-8 text."""
    handle, temporary = tempfile.mkstemp(dir=state_dir, prefix=f".{RECORD_NAME}.", suffix=".tmp")
    try:
        with os.fdopen(handle, "w", encoding="ascii") as stream:
            json.dump(record, stream, ensure_ascii=True)
        os.replace(temporary, state_dir / RECORD_NAME)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def read_start(state_dir: Path) -> frozenset[str]:
    """The files the run started with. Raises NoStartRecord when they are not known; never makes a record."""
    try:
        record = json.loads((Path(state_dir) / RECORD_NAME).read_text(encoding="ascii"))
    except FileNotFoundError:
        raise NoStartRecord("the files the run started with were not recorded") from None
    except (OSError, ValueError) as failure:
        raise NoStartRecord("the record of the files the run started with could not be read: "
                            f"{type(failure).__name__}: {failure}") from None
    if isinstance(record, dict) and "error" in record:
        raise NoStartRecord(f"the files the run started with could not be listed: {record['error']}")
    files = record.get("files") if isinstance(record, dict) else None
    if not isinstance(files, list) or not all(isinstance(path, str) for path in files):
        raise NoStartRecord("the record of the files the run started with is broken")
    return frozenset(files)


def misplaced(new_files: Iterable[str], start: frozenset[str], tests_dir: str) -> list[str]:
    """The new files that are not where a run may put them, sorted. Paths are relative to the repository's root.

    A new file may be under tests_dir of the root or of a module, under .bbtg/ of the root, or be a .gitignore. A
    module is a folder that held a build file when the run started: one made during the run does not count.
    """
    modules = {folder for folder, _, name in (path.rpartition("/") for path in start) if name in BUILD_FILES}

    def in_place(path: str) -> bool:
        if path in start or path.startswith((f"{tests_dir}/", ".bbtg/")) or path.rpartition("/")[2] == ".gitignore":
            return True
        parts = path.split("/")
        return any("/".join(parts[:depth]) in modules and "/".join(parts[depth:]).startswith(f"{tests_dir}/")
                   for depth in range(1, len(parts)))

    return sorted(path for path in set(new_files) if not in_place(path))
