"""File access confined to one folder, without following symbolic links.

Every path component is opened relative to its parent's descriptor with O_NOFOLLOW, so a
link swapped in between a check and a write cannot redirect the write elsewhere.
"""
from __future__ import annotations

import errno
import hashlib
import os
import secrets
import stat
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


def _regular_only(fd: int, name: str) -> int:
    """Refuses pipes, devices and folders, which could block or misbehave when read or written."""
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise PermissionError(f"not a regular file: {name}")
    return fd


def read_text(root: Path, path: str, limit: int | None = None) -> str:
    parts = split(path)
    if not parts:
        raise FileNotFoundError(path)
    folder = _open_dir(root, parts[:-1], create=False)
    try:
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        fd = _regular_only(_open_component(parts[-1], flags, folder), parts[-1])
    finally:
        os.close(folder)
    with os.fdopen(fd, "rb") as handle:
        data = handle.read() if limit is None else handle.read(limit)
    return data.decode("utf-8", errors="replace")


MAX_HASH_BYTES = 64 * 1024 * 1024


def _digest_and_head(root: Path, path: str, keep: int, max_size: int) -> tuple[bytes, str]:
    """One open: every byte is hashed, the first `keep` bytes are kept. ValueError over `max_size` bytes."""
    parts = split(path)
    if not parts:
        raise FileNotFoundError(path)
    folder = _open_dir(root, parts[:-1], create=False)
    try:
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        fd = _regular_only(_open_component(parts[-1], flags, folder), parts[-1])
    finally:
        os.close(folder)
    too_big = ValueError(f"the file is larger than {max_size} bytes and is not hashed: {path}")
    digest = hashlib.sha256()
    head = bytearray()
    counted = 0
    with os.fdopen(fd, "rb") as handle:
        if os.fstat(handle.fileno()).st_size > max_size:
            raise too_big
        for block in iter(lambda: handle.read(1 << 20), b""):
            counted += len(block)
            if counted > max_size:   # a file that grew while being read
                raise too_big
            digest.update(block)
            if len(head) < keep:
                head += block[:keep - len(head)]
    return bytes(head), digest.hexdigest()


def read_text_and_digest(root: Path, path: str, limit: int, max_size: int = MAX_HASH_BYTES) -> tuple[str, str]:
    """(the first `limit` bytes as text, SHA-256 hex of the whole file), both from one open of the file."""
    head, digest = _digest_and_head(root, path, limit, max_size)
    return head.decode("utf-8", errors="replace"), digest


def sha256_of(root: Path, path: str, max_size: int = MAX_HASH_BYTES) -> str:
    """SHA-256 (hex) of the whole bytes of a regular file, opened without following links."""
    return _digest_and_head(root, path, 0, max_size)[1]


def write_text(root: Path, path: str, text: str) -> None:
    parts = split(path)
    if not parts:
        raise IsADirectoryError(path)
    folder = _open_dir(root, parts[:-1], create=True)
    try:
        # O_TRUNC is applied only after the descriptor is known to be a regular file.
        flags = os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
        fd = _regular_only(_open_component(parts[-1], flags, folder), parts[-1])
    finally:
        os.close(folder)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:   # owns fd from here, also on error
        handle.truncate(0)
        handle.write(text)


def replace_text(root: Path, path: str, text: str) -> None:
    """Writes the whole file at once: to a new file in the same folder, then renamed over the target.

    A crash or an error leaves the target as it was (never half written) and no temporary file behind. The folder is
    held by descriptor, so the rename cannot be redirected by a link put in place meanwhile; a link as the target is
    refused (the rename would replace the link itself, but a link there is a sign something is wrong).
    """
    parts = split(path)
    if not parts:
        raise IsADirectoryError(path)
    name = parts[-1]
    folder = _open_dir(root, parts[:-1], create=True)
    try:
        try:
            mode = os.stat(name, dir_fd=folder, follow_symlinks=False).st_mode
        except FileNotFoundError:
            mode = None
        if mode is not None and stat.S_ISLNK(mode):
            raise PermissionError(
                f"symbolic link is not followed (it may point outside the working folder): {name}")
        if mode is not None and not stat.S_ISREG(mode):
            raise PermissionError(f"not a regular file: {name}")
        temporary = f".{name}.{secrets.token_hex(8)}.tmp"
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644, dir_fd=folder)
        try:
            with os.fdopen(fd, "wb") as handle:   # owns fd from here, also on error
                handle.write(text.encode("utf-8"))
                handle.flush()
                os.fsync(handle.fileno())
            os.rename(temporary, name, src_dir_fd=folder, dst_dir_fd=folder)
        except BaseException:
            try:
                os.unlink(temporary, dir_fd=folder)
            except FileNotFoundError:
                pass
            raise
    finally:
        os.close(folder)


def check_dir(root: Path, path: str) -> None:
    """Raises unless path is a real folder inside root reached without any link."""
    os.close(_open_dir(root, split(path), create=False))


def names_git_folder(path: str) -> bool:
    """Whether a path goes through a folder git treats as .git.

    The host may fold case (macOS) and ignore some characters: compared the way git's own
    protection does, without case, trailing dots and spaces, and zero-width characters.
    """
    ignorable = dict.fromkeys(map(ord, "\u200c\u200d\u200e\u200f\u202a\u202b\u202c\u202d\u202e"
                                       "\u206a\u206b\u206c\u206d\u206e\u206f\ufeff"))
    for part in Path(str(path).replace("\\", "/")).parts:
        name = part.translate(ignorable).rstrip(" .").casefold()
        if name == ".git" or name.startswith("git~"):
            return True
    return False
