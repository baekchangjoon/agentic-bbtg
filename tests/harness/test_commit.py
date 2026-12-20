import pytest

from tests.harness.conftest import git


def head(workdir):
    return git(workdir, "rev-parse", "HEAD")


def committed_files(workdir, sha):
    return git(workdir, "show", "--name-only", "--format=", sha).split()


DECISION = {"subject": "s", "background": "b", "rationale": "r", "chosen": "c"}


@pytest.mark.docker
def test_req013_failed_check_blocks_commit(executor):
    workdir = executor.ctx.workdir
    (workdir / "a.txt").write_text("x")
    before = head(workdir)
    out = executor.call("request_commit", {"verify_command": "echo boom; exit 3", "message": "m"})
    assert out["ok"] is True and out["committed"] is False
    assert out["exit_code"] == 3 and "boom" in out["output"]
    assert head(workdir) == before


@pytest.mark.docker
def test_req014_passed_check_commits_with_traces(executor):
    workdir = executor.ctx.workdir
    executor.call("record_decision", DECISION)
    (workdir / "a.txt").write_text("x")
    out = executor.call(
        "request_commit", {"verify_command": "test -f a.txt", "message": "add tests: 'quoted' \"msg\""}
    )
    assert out["committed"] is True and out["verified"] is True
    assert out["commit"] == head(workdir)
    files = committed_files(workdir, out["commit"])
    assert "a.txt" in files
    assert f".bbtg/decisions/{executor.ctx.run_id}.jsonl" in files
    assert git(workdir, "log", "-1", "--format=%s") == "add tests: 'quoted' \"msg\""
    assert git(workdir, "status", "--porcelain") == ""


@pytest.mark.docker
def test_req014_delete_only_commit_allowed(executor):
    workdir = executor.ctx.workdir
    (workdir / "FooIT.java").write_text("class FooIT {}")
    git(workdir, "add", "-A")
    git(workdir, "commit", "-q", "-m", "tests")
    (workdir / "FooIT.java").unlink()
    out = executor.call("request_commit", {"verify_command": "true", "message": "retire tests"})
    assert out["committed"] is True
    assert "FooIT.java" in committed_files(workdir, out["commit"])
    assert not (workdir / "FooIT.java").exists()


@pytest.mark.docker
def test_req015_disabled_check_commits_directly(executor_with_policy):
    executor = executor_with_policy(final_check_enabled=False)
    workdir = executor.ctx.workdir
    (workdir / "a.txt").write_text("x")
    out = executor.call(
        "request_commit", {"verify_command": "touch /work/verify-ran; exit 1", "message": "m"}
    )
    assert out["committed"] is True and out["verified"] is False
    assert not (workdir / "verify-ran").exists()


@pytest.mark.docker
def test_req039_hooks_do_not_run_on_host(executor, tmp_path):
    workdir = executor.ctx.workdir
    marker = tmp_path / "hook-ran-on-host"
    for name in ("pre-commit", "commit-msg", "post-commit"):
        hook = workdir / ".git/hooks" / name
        hook.write_text(f"#!/bin/sh\ntouch '{marker}'\ntouch /work/hook-ran-in-container\n")
        hook.chmod(0o755)
    git(workdir, "config", "core.fsmonitor", f"touch '{marker}'")
    (workdir / "a.txt").write_text("x")
    out = executor.call("request_commit", {"verify_command": "true", "message": "m"})
    assert out["committed"] is True
    assert not marker.exists()
    assert not (workdir / "hook-ran-in-container").exists()


@pytest.mark.docker
def test_commit_in_a_folder_that_is_not_a_repository_reports(make_ctx, tmp_path):
    from harness.context import AgentRef
    from harness.runtime.fake import FakeRuntime
    from harness.tools.executor import build_executor

    plain = tmp_path / "plain-dir"
    plain.mkdir()
    executor = build_executor(make_ctx(workdir=plain), AgentRef("main", None, 0), FakeRuntime([]))
    out = executor.call("request_commit", {"verify_command": "true", "message": "m"})
    assert out["ok"] is False and "git" in out["error"]


@pytest.mark.docker
def test_commit_with_only_traces_still_commits(executor):
    executor.call("record_decision", DECISION)
    out = executor.call("request_commit", {"verify_command": "true", "message": "traces only"})
    assert out["committed"] is True
    files = committed_files(executor.ctx.workdir, out["commit"])
    assert files and all(name.startswith(".bbtg/") for name in files)
