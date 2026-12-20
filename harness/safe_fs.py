"""File access confined to one folder, without following symbolic links.

Every path component is opened relative to its parent's descriptor with O_NOFOLLOW, so a
link swapped in between a check and a write cannot redirect the write elsewhere.
"""
from __future__ import annotations

import errno
import os
from pathlib import Path

_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def split(path: str) -> list[str]:
    if os.path.isabs(path):
        raise PermissionError(f"path is outside the working folder: {path}")
    parts = [part for part in Path(path).parts if part not in ("", ".")]
    if ".." in parts:
        raise PermissionError(f"path is outside the working folder: {path}")
    return parts


def _open_component(name: str, flags: int, dir_fd: int, mode: int = 0o644) -> int:
    try:
        return os.open(name, flags, mode, dir_fd=dir_fd)
    except OSError as failure:
        if failure.errno in (errno.ELOOP, errno.EMLINK, errno.ENOTDIR) and _is_link(name, dir_fd):
            raise PermissionError(
                f"symbolic link is not followed (it may point outside the working folder): {name}"
            ) from None
        raise


def _is_link(name: str, dir_fd: int) -> bool:
    try:
        return os.path.islink(name) if dir_fd is None else _lstat_is_link(name, dir_fd)
    except OSError:
        return False


def _lstat_is_link(name: str, dir_fd: int) -> bool:
    import stat

    return stat.S_ISLNK(os.stat(name, dir_fd=dir_fd, follow_symlinks=False).st_mode)


def _open_dir(root: Path, parts: list[str], create: bool) -> int:
    fd = os.open(str(root), os.O_RDONLY | os.O_DIRECTORY)
    try:
        for name in parts:
            if create:
                try:
                    os.mkdir(name, dir_fd=fd)
                except FileExistsError:
                    pass
            next_fd = _open_component(name, _DIR_FLAGS, fd)
            os.close(fd)
            fd = next_fd
        return fd
    except BaseException:
        os.close(fd)
        raise


def read_text(root: Path, path: str) -> str:
    parts = split(path)
    if not parts:
        raise FileNotFoundError(path)
    folder = _open_dir(root, parts[:-1], create=False)
    try:
        fd = _open_component(parts[-1], os.O_RDONLY | os.O_NOFOLLOW, folder)
    finally:
        os.close(folder)
    with os.fdopen(fd, "r", encoding="utf-8", errors="replace") as handle:
        return handle.read()


def write_text(root: Path, path: str, text: str) -> None:
    parts = split(path)
    if not parts:
        raise IsADirectoryError(path)
    folder = _open_dir(root, parts[:-1], create=True)
    try:
        fd = _open_component(parts[-1], os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, folder)
    finally:
        os.close(folder)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(text)


def check_dir(root: Path, path: str) -> None:
    """Raises unless path is a real folder inside root reached without any link."""
    os.close(_open_dir(root, split(path), create=False))
