import pytest


# write_file refuses a path with a ".." node before it looks further: it could land in .bbtg/ (REQ-188)
@pytest.mark.parametrize("path, refusal", [("/etc/passwd", "outside"),
                                           ("../outside.txt", "write_file does not write under .bbtg/"),
                                           ("link-to-outside/x.txt", "outside")])
def test_req007_outside_workdir_rejected(executor, tmp_path, path, refusal):
    workdir = executor.ctx.workdir
    outside = tmp_path / "outside-dir"
    outside.mkdir()
    (workdir / "link-to-outside").symlink_to(outside)
    out = executor.call("write_file", {"path": path, "content": "x"})
    assert out["ok"] is False and refusal in out["error"]
    assert not (outside / "x.txt").exists() and not (tmp_path / "outside.txt").exists()
    assert executor.call("read_file", {"path": path})["ok"] is False
    assert executor.call("list_files", {"path": path})["ok"] is False


def test_write_then_read_inside_workdir(executor):
    out = executor.call("write_file", {"path": "src/test/java/FooIT.java", "content": "class FooIT {}"})
    assert out["ok"] is True
    assert (executor.ctx.workdir / "src/test/java/FooIT.java").read_text() == "class FooIT {}"
    assert executor.call("read_file", {"path": "src/test/java/FooIT.java"})["content"] == "class FooIT {}"
    listed = executor.call("list_files", {"path": ".", "pattern": "**/*.java"})
    assert listed["files"] == ["src/test/java/FooIT.java"]
    assert executor.call("read_file", {"path": "missing.txt"})["ok"] is False


def test_req007_symlink_inside_workdir_is_not_followed(executor):
    workdir = executor.ctx.workdir
    (workdir / "real-dir").mkdir()
    (workdir / "real-dir/a.txt").write_text("content")
    (workdir / "alias").symlink_to(workdir / "real-dir", target_is_directory=True)
    (workdir / "alias-file.txt").symlink_to(workdir / "real-dir/a.txt")
    assert executor.call("read_file", {"path": "alias/a.txt"})["ok"] is False
    assert executor.call("read_file", {"path": "alias-file.txt"})["ok"] is False
    out = executor.call("write_file", {"path": "alias-file.txt", "content": "changed"})
    assert out["ok"] is False and (workdir / "real-dir/a.txt").read_text() == "content"
    assert executor.call("read_file", {"path": "real-dir/a.txt"})["content"] == "content"


def test_req007_list_pattern_cannot_reach_outside(executor, tmp_path):
    workdir = executor.ctx.workdir
    (tmp_path / "secret-sibling.txt").write_text("x")
    out = executor.call("list_files", {"path": ".", "pattern": "../*"})
    assert out["ok"] is False and "outside" in out["error"]
    outside = tmp_path / "outside-dir2"
    outside.mkdir()
    (outside / "leak.txt").write_text("x")
    (workdir / "link").symlink_to(outside, target_is_directory=True)
    listed = executor.call("list_files", {"path": ".", "pattern": "**/*"})
    assert listed["ok"] is True and not any("leak.txt" in name for name in listed["files"])


def test_special_files_are_refused_without_blocking(executor):
    import os

    workdir = executor.ctx.workdir
    os.mkfifo(workdir / "pipe")
    assert executor.call("read_file", {"path": "pipe"})["ok"] is False
    assert executor.call("write_file", {"path": "pipe", "content": "x"})["ok"] is False
    (workdir / "a-folder").mkdir()
    assert executor.call("read_file", {"path": "a-folder"})["ok"] is False


def test_write_file_accepts_empty_content(executor):
    out = executor.call("write_file", {"path": "empty.txt", "content": ""})
    assert out["ok"] is True
    assert (executor.ctx.workdir / "empty.txt").read_text() == ""


# --- replace_text: whole-file replacing write ---

def _temporaries(folder):
    return [entry.name for entry in folder.iterdir() if entry.name.endswith(".tmp")]


def test_req195_replace_text_creates_and_replaces(tmp_path):
    from harness import safe_fs
    safe_fs.replace_text(tmp_path, "a/b/x.json", "one")
    safe_fs.replace_text(tmp_path, "a/b/x.json", "두 번째")
    assert (tmp_path / "a/b/x.json").read_text(encoding="utf-8") == "두 번째"
    assert _temporaries(tmp_path / "a/b") == []


def test_req195_replace_text_refuses_a_link_as_target(tmp_path):
    from harness import safe_fs
    outside = tmp_path / "outside.txt"
    outside.write_text("keep")
    work = tmp_path / "work"
    work.mkdir()
    (work / "t.json").symlink_to(outside)
    with pytest.raises(PermissionError):
        safe_fs.replace_text(work, "t.json", "changed")
    assert outside.read_text() == "keep" and (work / "t.json").is_symlink()
    assert _temporaries(work) == []


def test_req195_replace_text_refuses_a_link_as_parent(tmp_path):
    from harness import safe_fs
    outside = tmp_path / "outside"
    outside.mkdir()
    work = tmp_path / "work"
    work.mkdir()
    (work / "notes").symlink_to(outside, target_is_directory=True)
    with pytest.raises(PermissionError):
        safe_fs.replace_text(work, "notes/x.json", "changed")
    assert list(outside.iterdir()) == []


@pytest.mark.parametrize("failing", ["fsync", "rename"])
def test_req194_replace_text_failure_leaves_target_and_no_temporary(tmp_path, monkeypatch, failing):
    from harness import safe_fs
    (tmp_path / "t.json").write_text("before")

    def boom(*args, **kwargs):
        raise OSError("disk trouble")

    monkeypatch.setattr(safe_fs.os, failing, boom)
    with pytest.raises(OSError):
        safe_fs.replace_text(tmp_path, "t.json", "after")
    monkeypatch.undo()
    assert (tmp_path / "t.json").read_text() == "before"
    assert _temporaries(tmp_path) == []


def test_req194_sha256_of_hashes_the_whole_bytes_and_refuses_links(tmp_path):
    import hashlib
    from harness import safe_fs
    (tmp_path / "f.bin").write_bytes(b"\xff" * 100_000)
    assert safe_fs.sha256_of(tmp_path, "f.bin") == hashlib.sha256(b"\xff" * 100_000).hexdigest()
    (tmp_path / "l").symlink_to(tmp_path / "f.bin")
    with pytest.raises(PermissionError):
        safe_fs.sha256_of(tmp_path, "l")
    with pytest.raises(FileNotFoundError):
        safe_fs.sha256_of(tmp_path, "none")


def test_req194_read_text_and_digest_opens_the_file_once_and_pairs_text_with_digest(tmp_path, monkeypatch):
    import hashlib
    from harness import safe_fs
    data = b"abc" * 1000 + b"\xff"
    (tmp_path / "f.bin").write_bytes(data)
    opened = []
    real_open = safe_fs.os.open

    def counting_open(name, *args, **kwargs):
        opened.append(name)
        return real_open(name, *args, **kwargs)

    monkeypatch.setattr(safe_fs.os, "open", counting_open)
    text, digest = safe_fs.read_text_and_digest(tmp_path, "f.bin", limit=100)
    assert opened.count("f.bin") == 1
    assert text == data[:100].decode() and digest == hashlib.sha256(data).hexdigest()


def test_req194_hashing_has_a_size_limit_that_names_path_and_cap(tmp_path):
    from harness import safe_fs
    (tmp_path / "big.bin").write_bytes(b"x" * 20)
    with pytest.raises(ValueError) as raised:
        safe_fs.read_text_and_digest(tmp_path, "big.bin", limit=5, max_size=10)
    assert "big.bin" in str(raised.value) and "10" in str(raised.value)
    with pytest.raises(ValueError):
        safe_fs.sha256_of(tmp_path, "big.bin", max_size=10)
    assert safe_fs.sha256_of(tmp_path, "big.bin", max_size=20)


def test_req194_a_file_that_grows_while_read_is_stopped_at_the_cap(tmp_path, monkeypatch):
    from harness import safe_fs
    (tmp_path / "g.bin").write_bytes(b"x" * 5)
    monkeypatch.setattr(safe_fs.os, "fstat", lambda fd: type("S", (), {"st_size": 1, "st_mode": 0o100644})())
    with pytest.raises(ValueError):
        safe_fs.sha256_of(tmp_path, "g.bin", max_size=3)
