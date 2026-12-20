import pytest


@pytest.mark.parametrize("path", ["/etc/passwd", "../outside.txt", "link-to-outside/x.txt"])
def test_req007_outside_workdir_rejected(executor, tmp_path, path):
    workdir = executor.ctx.workdir
    outside = tmp_path / "outside-dir"
    outside.mkdir()
    (workdir / "link-to-outside").symlink_to(outside)
    out = executor.call("write_file", {"path": path, "content": "x"})
    assert out["ok"] is False and "outside" in out["error"]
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
