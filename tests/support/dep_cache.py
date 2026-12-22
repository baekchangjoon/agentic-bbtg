"""A dependency cache for containers, built from the host's Maven repository.

A container must never write into the host's own ``~/.m2``, and the host's repository holds
local installs and artifacts from private repositories. So a container gets a separate copy
that holds only what came from Maven Central:

    uv run python -m tests.support.dep_cache prepare image
    uv run python -m tests.support.dep_cache serve image     # prints the --build-arg to use

The cache of purpose "image" feeds image builds: it is served over HTTP on the loopback address (the CLI command
``serve image`` serves only the pinned JARs; the function ``serve()`` serves the whole cache unless it is
given ``only``) and is never mounted into a container, so a container cannot rewrite what a
later build downloads (`mount_args("image")` raises). The caches of other purposes are mounted read-write
as the container's ``/root/.m2``, because Maven has to be able to add what is missing.

Standard library only.
"""
from __future__ import annotations

import argparse
import os
import contextlib
import http.server
import re
import urllib.parse
import shutil
import signal
import subprocess
import sys
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Iterator

REPO_ROOT = Path(__file__).resolve().parents[2]
CACHE_ROOT = REPO_ROOT / "tests/judgement/work/cache/deps"
DEFAULT_SOURCE = Path.home() / ".m2/repository"
PURPOSE_PATTERN = re.compile(r"^[a-z0-9][a-z0-9-]*$")
ORIGIN_FILE = "_remote.repositories"
METADATA_FILE = "maven-metadata-central.xml"
METADATA_PREFIX = "maven-metadata-"
CONTAINER_HOST = "host.docker.internal"
DEFAULT_BIND = "127.0.0.1"
IMAGE_PURPOSE = "image"
IMAGE_ARTIFACTS = (
    "org/jacoco/org.jacoco.cli/0.8.12/org.jacoco.cli-0.8.12-nodeps.jar",
    "org/jacoco/org.jacoco.agent/0.8.12/org.jacoco.agent-0.8.12-runtime.jar",
    "org/wiremock/wiremock-standalone/3.13.2/wiremock-standalone-3.13.2.jar",
)
"""The files an image build downloads (repository-relative); `serve image` serves only these by default."""


@dataclass(frozen=True)
class Summary:
    copied: int
    skipped: int
    bytes_copied: int

    def __str__(self) -> str:
        return f"folders copied: {self.copied}, skipped: {self.skipped}, bytes copied: {self.bytes_copied}"


def _check_purpose(purpose: str) -> None:
    if not PURPOSE_PATTERN.match(purpose):
        raise ValueError(f"purpose must match {PURPOSE_PATTERN.pattern}: {purpose!r}")


def _cache_dir(purpose: str) -> Path:
    _check_purpose(purpose)
    return CACHE_ROOT / purpose


def _repository_dir(purpose: str) -> Path:
    return _cache_dir(purpose) / "m2/repository"


def _artifact_lines(origin_file: Path) -> list[str]:
    lines = origin_file.read_text(encoding="utf-8", errors="replace").splitlines()
    return [line for line in lines if line.strip() and not line.startswith("#")]


def _comes_from_central(line: str) -> bool:
    """A line is `<file>><repository id>=`; only the id `central` itself counts."""
    _, separator, origin = line.rpartition(">")
    return bool(separator) and origin.split("=", 1)[0] == "central"


def _only_from_central(folder: Path) -> bool:
    origin_file = folder / ORIGIN_FILE
    if origin_file.is_symlink() or not origin_file.is_file():
        return False
    lines = _artifact_lines(origin_file)
    return bool(lines) and all(_comes_from_central(line) for line in lines)


def _is_plain_file(path: Path) -> bool:
    return path.is_file() and not path.is_symlink()


def _version_folders(source: Path) -> Iterator[Path]:
    """Folders that hold artifact files; folders with only repository metadata are not versions."""
    for folder in sorted(path for path in source.rglob("*") if path.is_dir() and not path.is_symlink()):
        files = [entry for entry in folder.iterdir()
                 if _is_plain_file(entry) and not entry.name.startswith(METADATA_PREFIX)]
        if files:
            yield folder


def _ensure_real_folder(folder: Path, base: Path) -> None:
    """Creates `folder` below `base`; refuses when `base` or any component down to `folder` is a symlink."""
    current = base
    for part in (Path(), *folder.relative_to(base).parts):
        current = current / part
        if os.path.lexists(current):
            if current.is_symlink() or not current.is_dir():
                raise ValueError(f"refusing to write through {current}: not a plain folder")
        else:
            current.mkdir()


def _copy_files(files: list[Path], destination: Path, base: Path) -> None:
    _ensure_real_folder(destination, base)
    if not files:
        return
    if sys.platform == "darwin":
        cloned = subprocess.run(["cp", "-c", *map(str, files), str(destination)],
                                capture_output=True, check=False)
        if cloned.returncode == 0:
            return
    for file in files:
        shutil.copy2(file, destination / file.name)


def _copy_missing(folder: Path, destination: Path, names: list[str], base: Path) -> int:
    missing = [folder / name for name in names
               if _is_plain_file(folder / name) and not os.path.lexists(destination / name)]
    _copy_files(missing, destination, base)
    return sum((destination / file.name).stat().st_size for file in missing)


def prepare(purpose: str, source: Path = DEFAULT_SOURCE) -> Path:
    """Copies the Central-only version folders of `source` into the cache of `purpose`; returns its repository."""
    base = _cache_dir(purpose)
    target = _repository_dir(purpose)
    CACHE_ROOT.mkdir(parents=True, exist_ok=True)
    _ensure_real_folder(base, CACHE_ROOT)
    _ensure_real_folder(target, base)
    copied = skipped = copied_bytes = 0
    for folder in _version_folders(source):
        if not _only_from_central(folder):
            skipped += 1
            continue
        relative = folder.relative_to(source)
        names = [entry.name for entry in folder.iterdir() if _is_plain_file(entry)]
        copied_bytes += _copy_missing(folder, target / relative, names, base)
        parent_metadata = [name for name in (METADATA_FILE, METADATA_FILE + ".sha1")
                           if (folder.parent / name).is_file()]
        copied_bytes += _copy_missing(folder.parent, target / relative.parent, parent_metadata, base)
        copied += 1
    print(Summary(copied, skipped, copied_bytes))
    return target


def _handler_for(repository: Path, only: frozenset[str] | None):
    root = repository.resolve()

    class Handler(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *args, **kwargs) -> None:
            super().__init__(*args, directory=str(root), **kwargs)

        def log_message(self, format: str, *args) -> None:  # noqa: A002 - signature of the base class
            pass

        def send_head(self):
            if not self._is_served():
                self.send_error(404)
                return None
            return super().send_head()

        def _is_served(self) -> bool:
            relative = urllib.parse.unquote(urllib.parse.urlsplit(self.path).path).lstrip("/")
            parts = relative.split("/")
            if not relative or any(part in ("", ".", "..") for part in parts):
                return False
            if only is not None and relative not in only:
                return False
            current = root
            for part in parts:
                current = current / part
                if current.is_symlink():
                    return False
            return current.is_file() and root in current.resolve().parents

    return Handler


@contextlib.contextmanager
def serve(purpose: str, only: Iterable[str] | None = None, bind: str = DEFAULT_BIND) -> Iterator[int]:
    """Serves the cache's repository read-only for the duration of the block; yields the port.

    With `only` (repository-relative file paths) every other path answers 404. Directory listings are
    never served, and neither is anything reached through a symlink or outside the repository folder.
    """
    repository = _repository_dir(purpose)
    if not repository.is_dir():
        raise FileNotFoundError(f"no cache for {purpose!r}; run prepare first: {repository}")
    handler = _handler_for(repository, None if only is None else frozenset(only))
    server = http.server.ThreadingHTTPServer((bind, 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_address[1]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def mount_args(purpose: str) -> list[str]:
    """Arguments for `docker run` that give a container the cache as its Maven repository, if the cache exists."""
    if purpose == IMAGE_PURPOSE:
        raise ValueError("the image cache is never mounted into a container")
    cache = _cache_dir(purpose).resolve()
    if not (cache / "m2").is_dir():
        return []
    return ["-v", f"{cache}/m2:/root/.m2"]


def _raise_system_exit(signal_number: int, frame) -> None:
    raise SystemExit(128 + signal_number)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="dep_cache", description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("prepare").add_argument("purpose")
    serving = commands.add_parser("serve")
    serving.add_argument("purpose")
    serving.add_argument("--all", action="store_true", help="serve the whole cache, not only the pinned image JARs")
    serving.add_argument("--bind", default=DEFAULT_BIND, help="address to listen on (default: %(default)s)")
    args = parser.parse_args(argv)
    if args.command == "serve" and args.purpose != IMAGE_PURPOSE and not args.all:
        parser.error(f"serve {args.purpose} needs --all: only the cache of {IMAGE_PURPOSE!r} has a list of pinned files")
    if args.command == "prepare":
        prepare(args.purpose)
        return 0
    signal.signal(signal.SIGTERM, _raise_system_exit)
    try:
        with serve(args.purpose, None if args.all else IMAGE_ARTIFACTS, args.bind) as port:
            scope = "the whole cache" if args.all else f"{len(IMAGE_ARTIFACTS)} pinned files"
            print(f"serving {scope} of {_repository_dir(args.purpose)} on {args.bind}:{port}; stop with Ctrl-C", flush=True)
            print(f"--build-arg MAVEN_REPO=http://{CONTAINER_HOST}:{port}", flush=True)
            signal.pause()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
