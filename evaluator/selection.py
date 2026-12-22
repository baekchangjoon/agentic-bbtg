"""Chooses the Java files to evaluate, by `--files` patterns or by `--base` commit."""
from __future__ import annotations

import glob
import os
import subprocess
import uuid
from dataclasses import dataclass
from pathlib import Path

from evaluator.environment import in_container
from evaluator.java_source import JavaFile, SourceError, parse_java

PRODUCTION_CODE = "src/main/"
SAFE_GIT_OPTIONS = ("-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null")
GIT_ENVIRONMENT = {"GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0", "GIT_PAGER": "cat",
                   "GIT_NO_LAZY_FETCH": "1"}
DEFAULT_SANDBOX_IMAGE = "bbtg-sandbox:local"
TOOL_LABEL = "bbtg-eval-tool"
GIT_TIMEOUT_SECONDS = 300
DOCKER_RUN_FAILED = 125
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
    if _git(cwd, "rev-parse", "--verify", "--quiet", f"{base}^{{commit}}") is None:
        raise SelectionError(f"없는 커밋: {base}")
    changed = _git(cwd, "diff", "--no-ext-diff", "--no-textconv", "--ignore-submodules=all",
                   "--name-only", "--relative", "--diff-filter=d", "-z", base)
    untracked = _git(cwd, "ls-files", "--others", "--exclude-standard", "-z")
    if changed is None or untracked is None:
        raise SelectionError(f"git으로 바뀐 파일을 읽지 못했다: {cwd}")
    paths = {path for path in (changed + untracked).split("\0") if path}
    return sorted(path for path in paths if path.endswith(".java") and PRODUCTION_CODE not in path)


def _git(cwd: Path, *args: str) -> str | None:
    """Runs every git command for `--base`; its output, or None when git itself fails.

    The working folder is written by an agent, and its git config can name commands git runs.
    Inside a container that folder is already the agent's sandbox, so git runs there directly. On
    the host git runs in a throwaway container with no network and a read-only mount.
    """
    if in_container():
        environment = {key: value for key, value in os.environ.items() if key != "GIT_EXTERNAL_DIFF"}
        environment.update(GIT_ENVIRONMENT)
        argv = ["git", "-C", str(cwd), *SAFE_GIT_OPTIONS, *args]
        try:
            completed = subprocess.run(argv, capture_output=True, encoding="utf-8",
                                       errors="surrogateescape", env=environment,
                                       timeout=GIT_TIMEOUT_SECONDS)
        except (OSError, subprocess.TimeoutExpired):
            return None
    else:
        completed = _git_in_throwaway_container(cwd, args)
    return completed.stdout if completed.returncode == 0 else None


def _git_in_throwaway_container(cwd: Path, args: tuple[str, ...]) -> subprocess.CompletedProcess:
    image = os.environ.get("BBTG_SANDBOX_IMAGE", DEFAULT_SANDBOX_IMAGE)
    label = f"{TOOL_LABEL}={uuid.uuid4().hex}"
    environment_args = [arg for key, value in GIT_ENVIRONMENT.items() for arg in ("-e", f"{key}={value}")]
    argv = ["docker", "run", "--rm", "--pull", "never", "--network", "none", "--label", label,
            *environment_args, "-v", f"{cwd.resolve()}:/work:ro", image,
            "git", "-c", "safe.directory=/work", *SAFE_GIT_OPTIONS, "-C", "/work", *args]
    try:
        completed = subprocess.run(argv, capture_output=True, encoding="utf-8",
                                   errors="surrogateescape", timeout=GIT_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired as error:
        _remove_containers(label)
        raise SelectionError(f"git이 {GIT_TIMEOUT_SECONDS}초 안에 끝나지 않았다: git {' '.join(args)}") from error
    except OSError as error:
        raise SelectionError(NEEDS_DOCKER.format(image=image)) from error
    if completed.returncode == DOCKER_RUN_FAILED:
        raise SelectionError(f"{NEEDS_DOCKER.format(image=image)} ({' '.join(completed.stderr.split())})")
    return completed


def _remove_containers(label: str) -> None:
    try:
        listed = subprocess.run(["docker", "ps", "-aq", "--filter", f"label={label}"],
                                capture_output=True, text=True, timeout=60)
        if listed.stdout.split():
            subprocess.run(["docker", "rm", "-f", *listed.stdout.split()], capture_output=True,
                           timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        pass
