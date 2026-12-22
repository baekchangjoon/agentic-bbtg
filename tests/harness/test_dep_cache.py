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
    assert dep_cache.mount_args("evaluator") == []
    dep_cache.prepare("evaluator", source)
    assert dep_cache.mount_args("evaluator") == ["-v", f"{(cache_root / 'evaluator').resolve()}/m2:/root/.m2"]


def test_the_image_cache_is_never_mounted(source, cache_root):
    dep_cache.prepare("image", source)
    with pytest.raises(ValueError):
        dep_cache.mount_args("image")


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


def fetch_status(url: str) -> int:
    try:
        return urllib.request.urlopen(url, timeout=5).status
    except urllib.error.HTTPError as error:
        return error.code


def test_serve_with_an_allow_list_answers_only_the_listed_files(source, cache_root):
    dep_cache.prepare("image", source)
    listed = "org/example/lib/1.0/lib-1.0.jar"
    with dep_cache.serve("image", only=[listed]) as port:
        base = f"http://127.0.0.1:{port}/"
        assert fetch_status(base + listed) == 200
        assert fetch_status(base + "org/example/lib/1.0/lib-1.0.pom") == 404
        assert fetch_status(base + "org/example/lib/1.0/") == 404
        assert fetch_status(base) == 404
        assert fetch_status(base + "org/example/lib/1.0/../1.0/lib-1.0.pom") == 404


def test_serve_without_an_allow_list_still_lists_no_directories(source, cache_root):
    dep_cache.prepare("image", source)
    with dep_cache.serve("image") as port:
        assert fetch_status(f"http://127.0.0.1:{port}/org/example/lib/1.0/") == 404
        assert fetch_status(f"http://127.0.0.1:{port}/org/example/lib/1.0/lib-1.0.pom") == 200


def test_serve_never_follows_a_symlink_out_of_the_cache(source, cache_root, tmp_path):
    repository = dep_cache.prepare("image", source)
    secret = tmp_path / "secret.txt"
    secret.write_text("outside the cache")
    (repository / "linked-file.txt").symlink_to(secret)
    (repository / "linked-folder").symlink_to(tmp_path)
    with dep_cache.serve("image") as port:
        assert fetch_status(f"http://127.0.0.1:{port}/linked-file.txt") == 404
        assert fetch_status(f"http://127.0.0.1:{port}/linked-folder/secret.txt") == 404


def non_loopback_address() -> str | None:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect(("192.0.2.1", 9))
            address = probe.getsockname()[0]
    except OSError:
        return None
    return None if address.startswith("127.") else address


def test_serve_listens_on_the_loopback_address_only(source, cache_root):
    address = non_loopback_address()
    if address is None:
        pytest.skip("no non-loopback address on this machine")
    dep_cache.prepare("image", source)
    with dep_cache.serve("image") as port:
        assert fetch_status(f"http://127.0.0.1:{port}/org/example/lib/1.0/lib-1.0.jar") == 200
        with pytest.raises(OSError):
            socket.create_connection((address, port), timeout=2)


def test_prepare_refuses_to_write_through_a_symlinked_destination(source, cache_root, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (cache_root).mkdir()
    (cache_root / "image").symlink_to(outside)
    with pytest.raises(ValueError, match="image"):
        dep_cache.prepare("image", source)
    assert list(outside.iterdir()) == []


def test_prepare_refuses_a_symlinked_folder_below_the_repository(source, cache_root, tmp_path):
    repository = dep_cache.prepare("image", source)
    outside = tmp_path / "outside"
    outside.mkdir()
    (repository / "org/example/lib/1.0/lib-1.0.pom").unlink()
    (repository / "org/example/lib/1.0").rename(repository / "org/example/lib/moved")
    (repository / "org/example/lib/1.0").symlink_to(outside)
    with pytest.raises(ValueError, match="1.0"):
        dep_cache.prepare("image", source)
    assert list(outside.iterdir()) == []


def test_symlinked_source_entries_are_skipped(source, cache_root, tmp_path):
    real = make_version(tmp_path / "elsewhere", "org/example/real/1.0", "real-1.0.jar>central=\n", "real-1.0")
    (source / "org/example/linked").mkdir(parents=True)
    (source / "org/example/linked/1.0").symlink_to(real)
    other = make_version(source, "org/example/withlink/1.0", "withlink-1.0.jar>central=\n", "withlink-1.0")
    (other / "withlink-1.0.pom").unlink()
    (other / "withlink-1.0.pom").symlink_to(real / "real-1.0.pom")
    repository = dep_cache.prepare("image", source)
    assert not (repository / "org/example/linked").exists()
    assert (repository / "org/example/withlink/1.0/withlink-1.0.jar").is_file()
    assert not (repository / "org/example/withlink/1.0/withlink-1.0.pom").exists()


def test_only_the_repository_id_central_counts_as_central(tmp_path, cache_root):
    root = tmp_path / "host-m2"
    make_version(root, "org/example/near/1.0", "near-1.0.jar>central-mirror=\nnear-1.0.pom>central=\n", "near-1.0")
    make_version(root, "org/example/commented/1.0", "# central=\ncommented-1.0.jar>central=\ncommented-1.0.pom>central=\n",
                 "commented-1.0")
    repository = dep_cache.prepare("image", root)
    assert not (repository / "org/example/near").exists()
    assert (repository / "org/example/commented/1.0/commented-1.0.jar").is_file()


def test_cli_serve_of_another_purpose_needs_all(source, cache_root, capsys):
    dep_cache.prepare("evaluator", source)
    with pytest.raises(SystemExit) as refused:
        dep_cache.main(["serve", "evaluator"])
    assert refused.value.code == 2
    assert "--all" in capsys.readouterr().err
