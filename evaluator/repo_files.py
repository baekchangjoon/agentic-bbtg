"""Reading files of the evaluated repository: only regular files inside the working folder, bounded in size."""
from __future__ import annotations

from pathlib import Path

MAX_SETTINGS_BYTES = 5 * 1024 * 1024
"""The largest build or settings file the structure rules read."""


class UnsafePath(Exception):
    """The path does not name a regular file inside the working folder once links are followed."""


def contained(root: Path, relative: str | Path) -> Path:
    """The resolved path when `relative` names a regular file inside `root` once links are followed."""
    try:
        resolved = (root / relative).resolve()
    except (OSError, RuntimeError) as error:
        raise UnsafePath(f"링크를 따라갈 수 없어 평가하지 않는다: {relative}: {error}") from error
    if not resolved.is_relative_to(root) or not resolved.is_file():
        raise UnsafePath(f"작업 폴더 안의 일반 파일이 아니라 평가하지 않는다: {relative}")
    return resolved


def read_bounded(root: Path, relative: str | Path, limit: int = MAX_SETTINGS_BYTES) -> bytes:
    """The bytes of a contained regular file no larger than `limit`."""
    resolved = contained(root, relative)
    try:
        with resolved.open("rb") as handle:
            content = handle.read(limit + 1)
    except OSError as error:
        raise UnsafePath(f"파일을 읽을 수 없다: {relative}: {error.strerror}") from error
    if len(content) > limit:
        raise UnsafePath(f"{limit // (1024 * 1024)}MB보다 커서 읽지 않는다: {relative}")
    return content
