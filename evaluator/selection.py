"""Chooses the Java files to evaluate, by `--files` patterns or by `--base` commit."""
from __future__ import annotations

import glob
import subprocess
from dataclasses import dataclass
from pathlib import Path

from evaluator.java_source import JavaFile, parse_java

PRODUCTION_CODE = "src/main/"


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
    parsed = [parse_java(cwd / path, cwd) for path in paths]
    return Selection(tests=[java for java in parsed if java.is_test],
                     helpers=[java for java in parsed if not java.is_test])


def _by_patterns(cwd: Path, patterns: list[str]) -> list[str]:
    root = cwd.resolve()
    chosen = set()
    for pattern in patterns:
        matched = set()
        for match in glob.glob(pattern, root_dir=root, recursive=True):
            path = (root / match).resolve()
            if path.suffix != ".java" or not path.is_file():
                continue
            if not path.is_relative_to(root):
                raise SelectionError(f"작업 폴더 밖의 파일은 평가하지 않는다: {match}")
            matched.add(path.relative_to(root).as_posix())
        if not matched:
            raise SelectionError(f"맞는 Java 파일이 없는 경로나 패턴: {pattern}")
        chosen |= matched
    return sorted(chosen)


def _by_base(cwd: Path, base: str) -> list[str]:
    if _git(cwd, "rev-parse", "--verify", "--quiet", f"{base}^{{commit}}") is None:
        raise SelectionError(f"없는 커밋: {base}")
    changed = _git(cwd, "diff", "--name-only", "--relative", "--diff-filter=d", "-z", base)
    untracked = _git(cwd, "ls-files", "--others", "--exclude-standard", "-z")
    if changed is None or untracked is None:
        raise SelectionError(f"git으로 바뀐 파일을 읽지 못했다: {cwd}")
    paths = {path for path in (changed + untracked).split("\0") if path}
    return sorted(path for path in paths if path.endswith(".java") and PRODUCTION_CODE not in path)


def _git(cwd: Path, *args: str) -> str | None:
    """The command's output, or None when git fails."""
    completed = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True)
    return completed.stdout if completed.returncode == 0 else None
