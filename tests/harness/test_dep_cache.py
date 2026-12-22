"""The dependency cache tool: Central-only copy, idempotence and a read-only server."""
import socket
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from tests.support import dep_cache

CENTRAL = "lib-1.0.jar>central=\nlib-1.0.pom>central=\n"


def make_version(source: Path, relative: str, origin: str | None, name: str = "lib-1.0") -> Path:
    folder = source / relative
    folder.mkdir(parents=True)
    (folder / f"{name}.jar").write_bytes(b"jar bytes")
    (folder / f"{name}.pom").write_text("<project/>")
    if origin is not None:
        (folder / "_remote.repositories").write_text("#NOTE: generated\n" + origin)
    return folder


@pytest.fixture
def source(tmp_path: Path) -> Path:
    root = tmp_path / "host-m2"
    make_version(root, "org/example/lib/1.0", CENTRAL)
    (root / "org/example/lib/maven-metadata-central.xml").write_text("<metadata/>")
    make_version(root, "org/example/mixed/1.0", "mixed-1.0.jar>central=\nmixed-1.0.pom>internal=\n", "mixed-1.0")
    make_version(root, "org/example/local/1.0", "local-1.0.jar>=\n", "local-1.0")
    make_version(root, "org/example/untracked/1.0", None, "untracked-1.0")
    return root


@pytest.fixture(autouse=True)
def cache_root(tmp_path: Path, monkeypatch) -> Path:
    monkeypatch.setattr(dep_cache, "CACHE_ROOT", tmp_path / "cache")
    return tmp_path / "cache"


def test_central_only_folder_is_copied_with_its_metadata(source, cache_root, capsys):
    repository = dep_cache.prepare("image", source)
    assert repository == cache_root / "image/m2/repository"
    copied = repository / "org/example/lib/1.0"
    assert (copied / "lib-1.0.jar").read_bytes() == b"jar bytes"
    assert (copied / "_remote.repositories").is_file()
    assert (repository / "org/example/lib/maven-metadata-central.xml").is_file()
    assert "copied: 1, skipped: 3" in capsys.readouterr().out


def test_folders_with_other_origins_or_no_origin_file_are_skipped(source, cache_root):
    repository = dep_cache.prepare("image", source)
    for skipped in ("mixed", "local", "untracked"):
        assert not (repository / "org/example" / skipped).exists()


def test_prepare_is_idempotent_adds_what_is_missing_and_never_writes_to_the_source(source, cache_root):
    repository = dep_cache.prepare("image", source)
    (repository / "org/example/lib/1.0/lib-1.0.pom").unlink()
    extra = (repository / "extra-kept.txt")
    extra.write_text("not from the source")
    before = sorted(path.relative_to(source) for path in source.rglob("*"))
    dep_cache.prepare("image", source)
    assert (repository / "org/example/lib/1.0/lib-1.0.pom").is_file()
    assert extra.read_text() == "not from the source"
    assert sorted(path.relative_to(source) for path in source.rglob("*")) == before


def test_copies_are_independent_files(source, cache_root):
    repository = dep_cache.prepare("image", source)
    copied = repository / "org/example/lib/1.0/lib-1.0.jar"
    original = source / "org/example/lib/1.0/lib-1.0.jar"
    assert not copied.is_symlink()
    assert copied.stat().st_nlink == 1
    copied.write_bytes(b"changed in the cache")
    assert original.read_bytes() == b"jar bytes"


@pytest.mark.parametrize("purpose", ["", "Image", "-image", "a/b", "a b", "../x", "image_1"])
def test_purpose_is_validated(purpose, source):
    with pytest.raises(ValueError):
        dep_cache.prepare(purpose, source)
    with pytest.raises(ValueError):
        dep_cache.mount_args(purpose)


def test_mount_args_exist_only_when_the_cache_does(source, cache_root):
    assert dep_cache.mount_args("image") == []
    dep_cache.prepare("image", source)
    assert dep_cache.mount_args("image") == ["-v", f"{(cache_root / 'image').resolve()}/m2:/root/.m2"]


def test_serve_answers_a_get_for_a_copied_file_and_stops_afterwards(source, cache_root):
    dep_cache.prepare("image", source)
    with dep_cache.serve("image") as port:
        url = f"http://127.0.0.1:{port}/org/example/lib/1.0/lib-1.0.jar"
        assert urllib.request.urlopen(url, timeout=5).read() == b"jar bytes"
        with pytest.raises(urllib.error.HTTPError) as missing:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/org/example/mixed/1.0/mixed-1.0.jar", timeout=5)
        assert missing.value.code == 404
        refused = urllib.request.Request(url, data=b"overwrite", method="PUT")
        with pytest.raises(urllib.error.HTTPError) as put:
            urllib.request.urlopen(refused, timeout=5)
        assert put.value.code >= 400
    with pytest.raises(OSError):
        socket.create_connection(("127.0.0.1", port), timeout=2)
    assert (cache_root / "image/m2/repository/org/example/lib/1.0/lib-1.0.jar").read_bytes() == b"jar bytes"


def test_serve_stops_when_the_block_fails(source, cache_root):
    dep_cache.prepare("image", source)
    with pytest.raises(RuntimeError):
        with dep_cache.serve("image") as port:
            raise RuntimeError("build failed")
    with pytest.raises(OSError):
        socket.create_connection(("127.0.0.1", port), timeout=2)
