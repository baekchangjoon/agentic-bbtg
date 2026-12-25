"""Chooses the Java files to evaluate, by `--files` patterns or by `--base` commit."""
from __future__ import annotations

import glob
import hashlib
import os
import subprocess
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from evaluator.environment import in_sandbox
from evaluator.java_source import JavaFile, SourceError, parse_java
from evaluator.repo_files import UnsafePath, contained

PRODUCTION_CODE = "/src/main/"
"""Product code is a path with the components `src` and `main` in a row: tested on `/` + the path, so that
`mysrc/main/...` is not product code and `src/main/...` at the top is."""
# Replace refs (`refs/replace/`) would let the repository swap the base commit's tree; both the
# option and the variable turn them off. Grafts only change parent lists, never a commit's tree,
# so they cannot change what `ls-tree <base>` reads.
SAFE_GIT_OPTIONS = ("--no-replace-objects", "-c", "core.fsmonitor=false",
                    "-c", "core.hooksPath=/dev/null")
GIT_ENVIRONMENT = {"GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0", "GIT_PAGER": "cat",
                   "GIT_NO_LAZY_FETCH": "1", "GIT_NO_REPLACE_OBJECTS": "1"}
DEFAULT_SANDBOX_IMAGE = "bbtg-sandbox:local"
TOOL_LABEL = "bbtg-eval-tool"
GIT_TIMEOUT_SECONDS = 300
REMOVAL_SETTLE_S = 2.0
"""After a `docker run` client was ended (time limit, interruption) or something carrying the label was found, the
label's list must stay empty this long before the containers count as gone: the daemon may still be creating the
container when the client is ended, and it then appears in the list a moment later."""
REMOVAL_LOOK_INTERVAL_S = 0.5
REMOVAL_DEADLINE_S = 30.0
"""How long the removal keeps looking and removing before it reports what is still there."""
REMOVAL_CALL_TIMEOUT_S = 10.0
DOCKER_FAILURES = (125, 126, 127)
"""Exit statuses of `docker run` (or `sh`) meaning the command itself could not run."""
NO_SUCH_COMMIT = 3
NOT_A_REPOSITORY = 5
UNMOUNTABLE_CHARACTERS = (",", '"', "\n", "\r")
"""Characters that break the CSV value of `docker run --mount`."""
# Reads what a `--base` selection needs from git in one shell, so that one container serves it.
# Usage: sh -c BASE_FACTS_SCRIPT sh <base> <git options>... The base and the options are positional
# arguments only, never part of the script text. None of these commands applies repository filters.
# Exit 5: git cannot open the repository; exit 3: it has no such commit.
# Output, NUL-separated: the commit id; `ls-tree -r -z` entries; one empty entry; `ls-files -z`
# entries (tracked files and untracked files that are not ignored). Entries are never empty.
BASE_FACTS_SCRIPT = (
    'base="$1"; shift; '
    'git "$@" rev-parse --git-dir >/dev/null || exit 5; '
    'commit=$(git "$@" rev-parse --verify --quiet --end-of-options "$base^{commit}") || exit 3; '
    "printf '%s\\0' \"$commit\"; "
    'git "$@" ls-tree -r -z "$commit" || exit 4; '
    "printf '\\0'; "
    'git "$@" ls-files -z --cached --others --exclude-standard || exit 4'
)
SHA256_HEX_LENGTH = 64
PASSED_ENVIRONMENT = ("PATH", "HOME", "LANG", "LC_ALL")
NEEDS_DOCKER = ("--base는 호스트에서 Docker와 샌드박스 이미지({image})가 있어야 한다. "
                "--files <경로나 패턴>...은 그것 없이도 된다")


class SelectionError(Exception):
    """The arguments do not choose any files to evaluate."""


@dataclass(frozen=True)
class Selection:
    tests: list[JavaFile]
    helpers: list[JavaFile]


def select(cwd: Path, files: list[str] | None, base: str | None) -> Selection:
    if files and base:
        raise SelectionError("--files와 --base는 함께 줄 수 없다")
    if files:
        paths = _by_patterns(cwd, files)
    elif base:
        paths = _by_base(cwd, base)
    else:
        raise SelectionError("평가할 파일을 고르는 인자가 없다: --files <경로나 패턴>... 또는 --base <커밋>")
    root = cwd.resolve()
    try:
        parsed = [parse_java(root / _contained(root, path), root) for path in paths]
    except SourceError as error:
        raise SelectionError(str(error)) from error
    return Selection(tests=[java for java in parsed if java.is_test],
                     helpers=[java for java in parsed if not java.is_test])


def _contained(root: Path, relative: str) -> str:
    """The path itself when it names a regular file inside `root` once links are followed."""
    try:
        contained(root, relative)
    except UnsafePath as error:
        raise SelectionError(str(error)) from error
    return relative


def _by_patterns(cwd: Path, patterns: list[str]) -> list[str]:
    root = cwd.resolve()
    chosen = set()
    for pattern in patterns:
        matched = set()
        for match in glob.glob(pattern, root_dir=root, recursive=True):
            relative = os.path.normpath(match)
            if not relative.endswith(".java") or (root / relative).is_dir():
                continue
            matched.add(Path(_contained(root, relative)).as_posix())
        if not matched:
            raise SelectionError(f"맞는 Java 파일이 없는 경로나 패턴: {pattern}")
        chosen |= matched
    return sorted(chosen)


def _by_base(cwd: Path, base: str) -> list[str]:
    """Java files whose raw bytes differ from the base commit's, or that it does not have."""
    completed = _base_facts(cwd, base)
    git_error = " ".join(completed.stderr.split())
    if completed.returncode == NOT_A_REPOSITORY:
        raise SelectionError(f"git 저장소로 열 수 없어 --base를 쓸 수 없다: {cwd}: {git_error}. "
                             "--files <경로나 패턴>...은 된다")
    if completed.returncode == NO_SUCH_COMMIT:
        raise SelectionError(f"없는 커밋: {base}")
    if completed.returncode != 0:
        raise SelectionError(f"git으로 기준 커밋을 읽지 못했다: {cwd}: {git_error}")
    commit, base_blobs, listed = parse_base_facts(completed.stdout)
    root = cwd.resolve()
    chosen = []
    # A base path is compared even when the index no longer lists it and .gitignore hides it.
    for path in sorted(set(base_blobs) | listed):
        if PRODUCTION_CODE in f"/{path}":
            continue
        if _is_real_directory(root / path):
            _refuse_java_in_nested_repository(root, path)
            continue
        if not path.endswith(".java") or not os.path.lexists(root / path):
            continue
        _contained(root, path)
        if base_blobs.get(path) != _blob_id(root / path, sha256=len(commit) == SHA256_HEX_LENGTH):
            chosen.append(path)
    return chosen


def parse_base_facts(output: str) -> tuple[str, dict[str, str], set[str]]:
    """The commit id, the base tree's blob ids by path, and the paths `ls-files` listed."""
    try:
        commit, *entries = output.split("\0")
        separator = entries.index("")
        base_blobs = {}
        for entry in entries[:separator]:
            meta, tab, path = entry.partition("\t")
            _mode, kind, object_id = meta.split(" ")
            if not commit or not tab or not path:
                raise ValueError(entry)
            if kind == "blob":
                base_blobs[path] = object_id
    except ValueError as error:
        raise SelectionError(f"git의 출력을 읽을 수 없다: {error}") from error
    return commit, base_blobs, {entry for entry in entries[separator + 1:] if entry}


def _is_real_directory(path: Path) -> bool:
    return path.is_dir() and not path.is_symlink()


def _refuse_java_in_nested_repository(root: Path, path: str) -> None:
    """Refuses a nested git repository that holds Java files: git does not list files inside it.

    Without `--directory`, `ls-files --others` expands a wholly untracked plain directory into
    its files (so their `.java` files are compared as usual) and reports a directory entry
    (`dir/`) only for a nested repository, which it does not enter. A nested repository that was
    added to the index is listed as one gitlink path without the slash. Both arrive here as
    directories; only one that is a git repository (has `.git`) and holds a `*.java` file, found
    on the host without following links, is refused.
    """
    directory = (root / path).resolve()
    if not directory.is_relative_to(root):
        raise SelectionError(f"작업 폴더 안의 폴더가 아니라 평가하지 않는다: {path}")
    if not os.path.lexists(directory / ".git"):
        return
    def unreadable(error: OSError) -> None:
        raise SelectionError(f"안쪽 git 저장소의 폴더를 읽을 수 없어 평가하지 않는다: {path.rstrip('/')}: {error.strerror}")

    for _folder, subfolders, names in os.walk(directory, followlinks=False, onerror=unreadable):
        subfolders[:] = [name for name in subfolders if name != ".git"]
        if any(name.endswith(".java") for name in names):
            raise SelectionError(f"안쪽 git 저장소의 파일은 --base로 고를 수 없다: {path.rstrip('/')}. "
                                 "--files <경로나 패턴>...으로 그 파일을 넘기면 된다")


def _blob_id(path: Path, sha256: bool) -> str:
    """The git object id of the file's raw bytes, as `git hash-object --no-filters` gives it."""
    try:
        content = path.read_bytes()
    except OSError as error:
        raise SelectionError(f"파일을 읽을 수 없다: {path}: {error.strerror}") from error
    digest = hashlib.sha256() if sha256 else hashlib.sha1()
    digest.update(b"blob %d\0" % len(content))
    digest.update(content)
    return digest.hexdigest()


def _base_facts(cwd: Path, base: str) -> subprocess.CompletedProcess:
    """Runs BASE_FACTS_SCRIPT.

    The working folder is written by an agent, and its git config can name commands git runs.
    Only in the sandbox image, where that folder is already the agent's own, does git run
    directly. Everywhere else (the host, a CI job, any other container) it runs in a throwaway
    container with no network and a read-only mount.
    """
    if not in_sandbox():
        return _base_facts_in_throwaway_container(cwd, base)
    environment = {key: os.environ[key] for key in PASSED_ENVIRONMENT if key in os.environ}
    environment.update(GIT_ENVIRONMENT)
    argv = ["sh", "-c", BASE_FACTS_SCRIPT, "sh", base,
            "-c", f"safe.directory={cwd.resolve()}", *SAFE_GIT_OPTIONS, "-C", str(cwd)]
    try:
        return subprocess.run(argv, capture_output=True, encoding="utf-8", errors="surrogateescape",
                              env=environment, timeout=GIT_TIMEOUT_SECONDS)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise SelectionError(f"git을 돌리지 못했다: {error}") from error


def _base_facts_in_throwaway_container(cwd: Path, base: str) -> subprocess.CompletedProcess:
    image = os.environ.get("BBTG_SANDBOX_IMAGE", DEFAULT_SANDBOX_IMAGE)
    needs_docker = NEEDS_DOCKER.format(image=image)
    source = cwd.resolve()
    if any(character in str(source) for character in UNMOUNTABLE_CHARACTERS):
        raise SelectionError(f"쉼표, 큰따옴표, 줄바꿈이 든 작업 폴더는 컨테이너에 붙일 수 없다: {source}. "
                             "--files <경로나 패턴>...은 된다")
    if (source / ".git").is_file():
        raise SelectionError(f"작업 폴더의 .git이 파일이다(연결된 worktree나 submodule): {source}. "
                             "그 git 자료는 작업 폴더 밖에 있어 호스트에서는 --base를 쓸 수 없다. "
                             "--files <경로나 패턴>...은 된다")
    require_image(image, needs_docker)
    label = f"{TOOL_LABEL}={uuid.uuid4().hex}"
    environment_args = [arg for key, value in GIT_ENVIRONMENT.items() for arg in ("-e", f"{key}={value}")]
    argv = ["docker", "run", "--rm", "--pull", "never", "--network", "none", "--label", label,
            *environment_args, "--mount", f"type=bind,source={source},target=/work,readonly", image,
            "sh", "-c", BASE_FACTS_SCRIPT, "sh", base,
            "-c", "safe.directory=/work", *SAFE_GIT_OPTIONS, "-C", "/work"]
    try:
        completed = subprocess.run(argv, capture_output=True, encoding="utf-8",
                                   errors="surrogateescape", timeout=GIT_TIMEOUT_SECONDS)
    except OSError as error:
        raise SelectionError(needs_docker) from error
    except BaseException as error:   # the client was ended (time limit, interruption): the container may stay
        left = remove_containers(label, client_ended=True)
        if isinstance(error, subprocess.TimeoutExpired):
            message = f"git이 {GIT_TIMEOUT_SECONDS}초 안에 끝나지 않았다"
            raise SelectionError(message + (f"; {left_containers_message(left)}" if left else "")) from error
        if left:
            error.add_note(left_containers_message(left))
        raise
    if completed.returncode in DOCKER_FAILURES:   # a container may have been made before the start failed
        left = remove_containers(label, client_ended=False)
        raise SelectionError(f"{needs_docker} ({' '.join(completed.stderr.split())})"
                             + (f"; {left_containers_message(left)}" if left else ""))
    return completed


def require_image(image: str, needs_docker: str) -> None:
    try:
        inspected = subprocess.run(["docker", "image", "inspect", image], capture_output=True,
                                   text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise SelectionError(needs_docker) from error
    if inspected.returncode != 0:
        raise SelectionError(f"{needs_docker} ({' '.join(inspected.stderr.split())})")


def remove_containers(label: str, *, client_ended: bool) -> list[str]:
    """Removes the containers that carry `label` until none is left; returns those a look after the last removal still
    lists at the deadline (or a note that the label could not be listed), empty when all are gone.

    `client_ended`: the `docker run` client was ended (time limit, interruption) rather than returning by itself.
    When it returned by itself (`--rm`), one empty look is enough. Otherwise, and whenever a look finds a container,
    the list must stay empty over REMOVAL_SETTLE_S, looked at every REMOVAL_LOOK_INTERVAL_S, because the daemon may
    still be creating the container. Gives up after REMOVAL_DEADLINE_S."""
    deadline = time.monotonic() + REMOVAL_DEADLINE_S
    settle = client_ended
    empty_since = None
    while True:
        listed = _labelled_containers(label, deadline)
        now = time.monotonic()
        if listed:
            empty_since, settle = None, True
            _remove_listed(listed, deadline)
        elif listed is not None:
            if not settle:
                return []
            empty_since = now if empty_since is None else empty_since
            if now - empty_since >= REMOVAL_SETTLE_S:
                return []
        if now >= deadline:
            if listed:   # one more look after the last removal: only what is still there is reported
                listed = _labelled_containers(label, time.monotonic() + REMOVAL_CALL_TIMEOUT_S)
            if listed is None:
                return [f"(라벨 {label}의 컨테이너 목록을 얻지 못했다)"]
            return listed
        time.sleep(REMOVAL_LOOK_INTERVAL_S)


def left_containers_message(left: list[str]) -> str:
    return f"평가 도구가 띄운 컨테이너를 {REMOVAL_DEADLINE_S:g}초 안에 지우지 못했다: {', '.join(left)}"


def _labelled_containers(label: str, deadline: float) -> list[str] | None:
    """The ids of the containers that carry the label; None when Docker could not be asked."""
    try:
        listed = subprocess.run(["docker", "ps", "-aq", "--filter", f"label={label}"], capture_output=True,
                                text=True, timeout=_call_timeout(deadline))
    except (OSError, subprocess.TimeoutExpired):
        return None
    return listed.stdout.split() if listed.returncode == 0 else None


def _remove_listed(ids: list[str], deadline: float) -> None:
    try:
        subprocess.run(["docker", "rm", "-f", *ids], capture_output=True, timeout=_call_timeout(deadline))
    except (OSError, subprocess.TimeoutExpired):
        pass


def _call_timeout(deadline: float) -> float:
    return max(1.0, min(REMOVAL_CALL_TIMEOUT_S, deadline - time.monotonic()))
