"""Chooses the Java files to evaluate, by `--files` patterns or by `--base` commit."""
from __future__ import annotations

import glob
import hashlib
import os
import subprocess
import uuid
from dataclasses import dataclass
from pathlib import Path

from evaluator.environment import in_sandbox
from evaluator.java_source import JavaFile, SourceError, parse_java

PRODUCTION_CODE = "src/main/"
SAFE_GIT_OPTIONS = ("-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null")
GIT_ENVIRONMENT = {"GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0", "GIT_PAGER": "cat",
                   "GIT_NO_LAZY_FETCH": "1"}
DEFAULT_SANDBOX_IMAGE = "bbtg-sandbox:local"
TOOL_LABEL = "bbtg-eval-tool"
GIT_TIMEOUT_SECONDS = 300
DOCKER_FAILURES = (125, 126, 127)
"""Exit statuses of `docker run` (or `sh`) meaning the command itself could not run."""
NO_SUCH_COMMIT = 3
# Reads what a `--base` selection needs from git in one shell, so that one container serves it.
# Usage: sh -c BASE_FACTS_SCRIPT sh <base> <git options>... The base and the options are positional
# arguments only, never part of the script text. None of these commands applies repository filters.
# Output, NUL-separated: the commit id; `ls-tree -r -z` entries; one empty entry; `ls-files -z`
# entries (tracked files and untracked files that are not ignored). Entries are never empty.
BASE_FACTS_SCRIPT = (
    'base="$1"; shift; '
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
        resolved = (root / relative).resolve()
    except (OSError, RuntimeError) as error:
        raise SelectionError(f"링크를 따라갈 수 없어 평가하지 않는다: {relative}: {error}") from error
    if not resolved.is_relative_to(root) or not resolved.is_file():
        raise SelectionError(f"작업 폴더 안의 일반 파일이 아니라 평가하지 않는다: {relative}")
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
    if completed.returncode == NO_SUCH_COMMIT:
        raise SelectionError(f"없는 커밋: {base}")
    if completed.returncode != 0:
        raise SelectionError(f"git으로 기준 커밋을 읽지 못했다: {cwd}: {' '.join(completed.stderr.split())}")
    commit, *entries = completed.stdout.split("\0")
    separator = entries.index("")
    base_blobs = {}
    for entry in entries[:separator]:
        meta, _, path = entry.partition("\t")
        _mode, kind, object_id = meta.split(" ")
        if kind == "blob":
            base_blobs[path] = object_id
    root = cwd.resolve()
    chosen = []
    for path in sorted({entry for entry in entries[separator + 1:] if entry}):
        if not path.endswith(".java") or PRODUCTION_CODE in path or not os.path.lexists(root / path):
            continue
        _contained(root, path)
        if base_blobs.get(path) != _blob_id(root / path, sha256=len(commit) == SHA256_HEX_LENGTH):
            chosen.append(path)
    return chosen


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
    if "," in str(source):
        raise SelectionError(f"쉼표가 든 작업 폴더는 컨테이너에 붙일 수 없다: {source}. "
                             "--files <경로나 패턴>...은 된다")
    _require_image(image, needs_docker)
    label = f"{TOOL_LABEL}={uuid.uuid4().hex}"
    environment_args = [arg for key, value in GIT_ENVIRONMENT.items() for arg in ("-e", f"{key}={value}")]
    argv = ["docker", "run", "--rm", "--pull", "never", "--network", "none", "--label", label,
            *environment_args, "--mount", f"type=bind,source={source},target=/work,readonly", image,
            "sh", "-c", BASE_FACTS_SCRIPT, "sh", base,
            "-c", "safe.directory=/work", *SAFE_GIT_OPTIONS, "-C", "/work"]
    try:
        completed = subprocess.run(argv, capture_output=True, encoding="utf-8",
                                   errors="surrogateescape", timeout=GIT_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired as error:
        _remove_containers(label)
        raise SelectionError(f"git이 {GIT_TIMEOUT_SECONDS}초 안에 끝나지 않았다") from error
    except OSError as error:
        raise SelectionError(needs_docker) from error
    if completed.returncode in DOCKER_FAILURES:
        raise SelectionError(f"{needs_docker} ({' '.join(completed.stderr.split())})")
    return completed


def _require_image(image: str, needs_docker: str) -> None:
    try:
        inspected = subprocess.run(["docker", "image", "inspect", image], capture_output=True,
                                   text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise SelectionError(needs_docker) from error
    if inspected.returncode != 0:
        raise SelectionError(f"{needs_docker} ({' '.join(inspected.stderr.split())})")


def _remove_containers(label: str) -> None:
    try:
        listed = subprocess.run(["docker", "ps", "-aq", "--filter", f"label={label}"],
                                capture_output=True, text=True, timeout=60)
        if listed.stdout.split():
            subprocess.run(["docker", "rm", "-f", *listed.stdout.split()], capture_output=True,
                           timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        pass
