"""A dependency cache for containers, built from the host's Maven repository.

A container must never write into the host's own ``~/.m2``, and the host's repository holds
local installs and artifacts from private repositories. So a container gets a separate copy
that holds only what came from Maven Central:

    uv run python -m tests.support.dep_cache prepare image
    uv run python -m tests.support.dep_cache serve image     # prints the --build-arg to use

Standard library only.
"""
from __future__ import annotations

import argparse
import contextlib
import functools
import http.server
import re
import shutil
import signal
import subprocess
import sys
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

REPO_ROOT = Path(__file__).resolve().parents[2]
CACHE_ROOT = REPO_ROOT / "tests/judgement/work/cache/deps"
DEFAULT_SOURCE = Path.home() / ".m2/repository"
PURPOSE_PATTERN = re.compile(r"^[a-z0-9][a-z0-9-]*$")
ORIGIN_FILE = "_remote.repositories"
CENTRAL_ORIGIN = ">central="
METADATA_FILE = "maven-metadata-central.xml"
METADATA_PREFIX = "maven-metadata-"
CONTAINER_HOST = "host.docker.internal"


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


def _only_from_central(folder: Path) -> bool:
    origin_file = folder / ORIGIN_FILE
    if not origin_file.is_file():
        return False
    lines = _artifact_lines(origin_file)
    return bool(lines) and all(CENTRAL_ORIGIN in line for line in lines)


def _version_folders(source: Path) -> Iterator[Path]:
    """Folders that hold artifact files; folders with only repository metadata are not versions."""
    for folder in sorted(path for path in source.rglob("*") if path.is_dir() and not path.is_symlink()):
        files = [entry for entry in folder.iterdir() if entry.is_file() and not entry.name.startswith(METADATA_PREFIX)]
        if files:
            yield folder


def _copy_files(files: list[Path], destination: Path) -> None:
    destination.mkdir(parents=True, exist_ok=True)
    if not files:
        return
    if sys.platform == "darwin":
        cloned = subprocess.run(["cp", "-c", *map(str, files), str(destination)],
                                capture_output=True, check=False)
        if cloned.returncode == 0:
            return
    for file in files:
        shutil.copy2(file, destination / file.name)


def _copy_missing(folder: Path, destination: Path, names: list[str]) -> int:
    missing = [folder / name for name in names if (folder / name).is_file() and not (destination / name).exists()]
    _copy_files(missing, destination)
    return sum((destination / file.name).stat().st_size for file in missing)


def prepare(purpose: str, source: Path = DEFAULT_SOURCE) -> Path:
    """Copies the Central-only version folders of `source` into the cache of `purpose`; returns its repository."""
    target = _repository_dir(purpose)
    target.mkdir(parents=True, exist_ok=True)
    copied = skipped = copied_bytes = 0
    for folder in _version_folders(source):
        if not _only_from_central(folder):
            skipped += 1
            continue
        relative = folder.relative_to(source)
        names = [entry.name for entry in folder.iterdir() if entry.is_file()]
        copied_bytes += _copy_missing(folder, target / relative, names)
        parent_metadata = [name for name in (METADATA_FILE, METADATA_FILE + ".sha1")
                           if (folder.parent / name).is_file()]
        copied_bytes += _copy_missing(folder.parent, target / relative.parent, parent_metadata)
        copied += 1
    print(Summary(copied, skipped, copied_bytes))
    return target


class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, format: str, *args) -> None:  # noqa: A002 - signature of the base class
        pass


@contextlib.contextmanager
def serve(purpose: str) -> Iterator[int]:
    """Serves the cache's repository read-only on all interfaces for the duration of the block; yields the port."""
    repository = _repository_dir(purpose)
    if not repository.is_dir():
        raise FileNotFoundError(f"no cache for {purpose!r}; run prepare first: {repository}")
    handler = functools.partial(_QuietHandler, directory=str(repository))
    server = http.server.ThreadingHTTPServer(("0.0.0.0", 0), handler)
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
    cache = _cache_dir(purpose).resolve()
    if not (cache / "m2").is_dir():
        return []
    return ["-v", f"{cache}/m2:/root/.m2"]


def _raise_system_exit(signal_number: int, frame) -> None:
    raise SystemExit(128 + signal_number)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="dep_cache", description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("prepare", "serve"):
        commands.add_parser(name).add_argument("purpose")
    args = parser.parse_args(argv)
    if args.command == "prepare":
        prepare(args.purpose)
        return 0
    signal.signal(signal.SIGTERM, _raise_system_exit)
    try:
        with serve(args.purpose) as port:
            print(f"serving {_repository_dir(args.purpose)} on all interfaces, port {port}; stop with Ctrl-C", flush=True)
            print(f"--build-arg MAVEN_REPO=http://{CONTAINER_HOST}:{port}", flush=True)
            signal.pause()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
