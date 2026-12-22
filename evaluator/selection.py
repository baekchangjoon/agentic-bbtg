"""Chooses the Java files to evaluate, by `--files` patterns or by `--base` commit."""
from __future__ import annotations

import glob
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

from evaluator.java_source import JavaFile, SourceError, parse_java

PRODUCTION_CODE = "src/main/"
SAFE_GIT_OPTIONS = ("-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null")
REPO_SCOPES = ("local", "worktree")
# Repository config keys that name a command git may run (matched case-insensitively, whole key).
COMMAND_CONFIG_KEYS = (
    r"filter\..+\.clean",
    r"filter\..+\.smudge",
    r"filter\..+\.process",
    r"diff\..+\.command",
    r"diff\..+\.textconv",
    r"diff\.external",
    r"core\.fsmonitor",
    r"core\.sshcommand",
    r"core\.gitproxy",
    r"core\.pager",
    r"core\.editor",
    r"core\.hookspath",
)
FSMONITOR_OFF = ("false", "0", "")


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
    resolved = (root / relative).resolve()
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
    _refuse_commands_in_repo_config(cwd)
    if _git(cwd, "rev-parse", "--verify", "--quiet", f"{base}^{{commit}}") is None:
        raise SelectionError(f"없는 커밋: {base}")
    changed = _git(cwd, "diff", "--no-ext-diff", "--no-textconv", "--name-only", "--relative",
                   "--diff-filter=d", "-z", base)
    untracked = _git(cwd, "ls-files", "--others", "--exclude-standard", "-z")
    if changed is None or untracked is None:
        raise SelectionError(f"git으로 바뀐 파일을 읽지 못했다: {cwd}")
    paths = {path for path in (changed + untracked).split("\0") if path}
    return sorted(path for path in paths if path.endswith(".java") and PRODUCTION_CODE not in path)


def _refuse_commands_in_repo_config(cwd: Path) -> None:
    """The working folder is written by an agent; its git config must not name commands git runs."""
    listing = _git(cwd, "config", "--list", "--show-scope", "-z")
    if listing is None:
        raise SelectionError(f"git 저장소의 설정을 읽지 못했다: {cwd}")
    fields = listing.split("\0")
    for scope, entry in zip(fields[0::2], fields[1::2]):
        if scope not in REPO_SCOPES:
            continue
        key, _, value = entry.partition("\n")
        if any(re.fullmatch(pattern, key, re.IGNORECASE) for pattern in COMMAND_CONFIG_KEYS):
            if key.lower() == "core.fsmonitor" and value.strip().lower() in FSMONITOR_OFF:
                continue
            raise SelectionError(
                f"저장소의 git 설정 {key}가 git이 실행할 명령을 정할 수 있어 --base로 평가하지 않는다. "
                "--files <경로나 패턴>...으로 평가할 파일을 넘겨라"
            )


def _git(cwd: Path, *args: str) -> str | None:
    """The command's output, or None when git fails or cannot be started."""
    environment = {key: value for key, value in os.environ.items() if key != "GIT_EXTERNAL_DIFF"}
    environment.update(GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0", GIT_PAGER="cat")
    try:
        completed = subprocess.run(["git", "-C", str(cwd), *SAFE_GIT_OPTIONS, *args], capture_output=True,
                                   encoding="utf-8", errors="surrogateescape", env=environment)
    except OSError:
        return None
    return completed.stdout if completed.returncode == 0 else None
