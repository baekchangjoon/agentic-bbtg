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
def test_req097_index_touched_before_the_ignore_rule_does_not_reach_the_commit(executor):
    """What the agent staged is not what is committed: the working folder at commit time is."""
    workdir = executor.ctx.workdir
    (workdir / "build").mkdir()
    (workdir / "build/app.jar").write_text("binary")
    (workdir / "FooIT.java").write_text("class FooIT {}")
    # the order seen in two real runs: the index first (to show new files to a checker), the rule later
    staged = executor.call("run_command", {"command": "cd /work && git add -A -N && git status --short"})
    assert "build/app.jar" in staged["output"]
    (workdir / ".gitignore").write_text("build/\n")
    out = executor.call("request_commit", {"verify_command": "test -f build/app.jar", "message": "m"})
    assert out["committed"] is True
    files = committed_files(workdir, out["commit"])
    assert "FooIT.java" in files and ".gitignore" in files
    assert "build/app.jar" not in files
    # the agent is told what went in
    assert "FooIT.java" in out["files"] and "build/app.jar" not in out["files"]
    assert out["file_count"] == len(files) and out["files_outside_traces"] == 2
    assert (workdir / "build/app.jar").exists()   # left in the working folder, only not committed


@pytest.mark.docker
def test_req097_file_removed_from_the_index_only_stays_in_the_commit(executor):
    workdir = executor.ctx.workdir
    executor.call("run_command", {"command": "cd /work && git rm -q --cached README.md"})
    (workdir / "a.txt").write_text("x")
    out = executor.call("request_commit", {"verify_command": "true", "message": "m"})
    assert out["committed"] is True
    assert committed_files(workdir, out["commit"]).count("README.md") == 0   # not deleted by the commit
    assert "README.md" in git(workdir, "ls-files").split()


@pytest.mark.docker
def test_req097_committed_output_is_dropped_by_taking_it_out_of_the_index_and_ignoring_it(executor):
    """The way out for a build output an earlier commit already holds."""
    workdir = executor.ctx.workdir
    (workdir / "build").mkdir()
    (workdir / "build/app.jar").write_text("binary")
    git(workdir, "add", "-A")
    git(workdir, "commit", "-q", "-m", "an earlier run committed the jar")
    executor.call("run_command", {"command": "cd /work && git rm -r -q --cached build && echo build/ > .gitignore"})
    out = executor.call("request_commit", {"verify_command": "test -f build/app.jar", "message": "m"})
    assert out["committed"] is True
    assert "build/app.jar" not in git(workdir, "ls-files").split()
    assert (workdir / "build/app.jar").exists()


@pytest.mark.docker
def test_req097_tracked_file_named_by_an_ignore_rule_is_still_committed_when_changed(executor):
    workdir = executor.ctx.workdir
    (workdir / "wrapper.jar").write_text("v1")
    git(workdir, "add", "-A")
    git(workdir, "commit", "-q", "-m", "wrapper")
    (workdir / ".gitignore").write_text("*.jar\n")
    (workdir / "wrapper.jar").write_text("v2")
    out = executor.call("request_commit", {"verify_command": "true", "message": "m"})
    assert out["committed"] is True and "wrapper.jar" in committed_files(workdir, out["commit"])


@pytest.mark.docker
def test_req097_file_forced_into_the_index_is_not_committed(executor):
    workdir = executor.ctx.workdir
    (workdir / ".gitignore").write_text("*.log\n")
    git(workdir, "add", "-A")
    git(workdir, "commit", "-q", "-m", "ignore logs")
    (workdir / "run.log").write_text("noise")
    executor.call("run_command", {"command": "cd /work && git add -f run.log"})
    out = executor.call("request_commit", {"verify_command": "true", "message": "m"})
    # the only thing to commit besides the log is the run's own traces
    files = committed_files(workdir, out["commit"]) if out["committed"] else []
    assert "run.log" not in files and "run.log" not in git(workdir, "ls-files").split()
    assert out["committed"] is True and out["files_outside_traces"] == 0   # the agent can see nothing of its own went in


@pytest.mark.docker
def test_req097_traces_taken_out_of_the_index_still_go_in(executor):
    workdir = executor.ctx.workdir
    executor.call("record_decision", DECISION)
    (workdir / ".gitignore").write_text(".bbtg/\n")
    (workdir / "a.txt").write_text("x")
    first = executor.call("request_commit", {"verify_command": "true", "message": "one"})
    assert first["committed"] is True
    executor.call("run_command", {"command": "cd /work && git rm -r -q --cached .bbtg"})
    (workdir / "b.txt").write_text("y")
    out = executor.call("request_commit", {"verify_command": "true", "message": "two"})
    assert out["committed"] is True
    assert f".bbtg/decisions/{executor.ctx.run_id}.jsonl" in git(workdir, "ls-files").split()


@pytest.mark.docker
def test_req097_merge_in_progress_is_committed_as_a_merge(executor):
    workdir = executor.ctx.workdir
    main_branch = git(workdir, "rev-parse", "--abbrev-ref", "HEAD")
    git(workdir, "checkout", "-q", "-b", "side")
    (workdir / "side.txt").write_text("side")
    git(workdir, "add", "-A")
    git(workdir, "commit", "-q", "-m", "side")
    git(workdir, "checkout", "-q", main_branch)
    (workdir / "main.txt").write_text("main")
    git(workdir, "add", "-A")
    git(workdir, "commit", "-q", "-m", "main")
    git(workdir, "merge", "--no-commit", "--no-ff", "-q", "side")
    out = executor.call("request_commit", {"verify_command": "test -f side.txt", "message": "merge side"})
    assert out["committed"] is True
    assert len(git(workdir, "log", "-1", "--format=%P").split()) == 2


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


@pytest.mark.docker
def test_commit_carries_the_run_record_so_far(make_ctx, fake_runtime):
    """Design 4.4: the next run reads this run's request from the committed traces."""
    import json

    from harness.entry import run

    ctx = make_ctx(request="봐 달라")
    seen = {}

    def main(tools, message):
        (ctx.workdir / "a.txt").write_text("x")
        seen["out"] = tools.call("request_commit", {"verify_command": "true", "message": "m"})
        return "done"

    run(ctx, fake_runtime([main]))
    sha = seen["out"]["commit"]
    path = f".bbtg/runs/{ctx.run_id}.json"
    assert path in committed_files(ctx.workdir, sha)
    committed = json.loads(git(ctx.workdir, "show", f"{sha}:{path}"))
    assert committed["request"] == "봐 달라" and committed["stop_reason"] == "in_progress"
    assert committed["started_at"] and committed["ended_at"] is None
    final = json.loads((ctx.workdir / path).read_text())
    assert final["stop_reason"] == "completed" and final["ended_at"]


@pytest.mark.docker
def test_traces_are_committed_even_when_the_repository_ignores_them(executor):
    workdir = executor.ctx.workdir
    executor.call("record_decision", DECISION)
    (workdir / ".gitignore").write_text(".bbtg/\n")
    out = executor.call("request_commit", {"verify_command": "true", "message": "m"})
    assert out["committed"] is True
    assert f".bbtg/decisions/{executor.ctx.run_id}.jsonl" in committed_files(workdir, out["commit"])


@pytest.mark.docker
def test_commit_is_refused_when_staging_fails(executor):
    workdir = executor.ctx.workdir
    (workdir / "a.txt").write_text("x")
    (workdir / ".git/index.lock").write_text("")
    out = executor.call("request_commit", {"verify_command": "true", "message": "m"})
    assert out["committed"] is False and "git add" in out["error"]


def spy_on_host(monkeypatch):
    """Records every command that is sent to the host; the real call still happens."""
    from harness.tools import executor as executor_module

    sent = []
    real = executor_module.run_on_host

    def recording(command, cwd, timeout_s=600):
        sent.append(command)
        return real(command, cwd, timeout_s)

    monkeypatch.setattr(executor_module, "run_on_host", recording)
    return sent


def commit_rows(workdir, run_id):
    import json

    path = workdir / ".bbtg/decisions" / f"{run_id}.jsonl"
    rows = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
    return [row for row in rows if row["kind"] == "commit"]


def stored_commit_rows(executor):
    """The commit rows of the run's own record (the copy under .bbtg/ is made at the next commit)."""
    import json

    path = executor.records.decisions_path
    rows = [json.loads(line) for line in path.read_text().splitlines() if line.strip()] if path.exists() else []
    return [row for row in rows if row["kind"] == "commit"]


@pytest.mark.docker
def test_req070_final_check_on_host(executor_with_policy):
    executor = executor_with_policy(host_commands=True)
    workdir = executor.ctx.workdir
    (workdir / "a.txt").write_text("x")
    # /.dockerenv exists in the sandbox container and not on the host
    on_host = executor.call("request_commit", {"verify_command": "test ! -e /.dockerenv", "message": "m",
                                               "where": "host"})
    assert on_host["ok"] is True and on_host["committed"] is True and on_host["verified"] is True
    assert on_host["commit"] == head(workdir)
    # without where the same command runs in the container, where it fails
    (workdir / "b.txt").write_text("y")
    before = head(workdir)
    in_container = executor.call("request_commit", {"verify_command": "test ! -e /.dockerenv", "message": "m"})
    assert in_container["committed"] is False and in_container["exit_code"] == 1
    assert head(workdir) == before
    # a verification that fails on the host blocks the commit
    failed = executor.call("request_commit", {"verify_command": "echo boom; exit 3", "message": "m",
                                              "where": "host"})
    assert failed["ok"] is True and failed["committed"] is False
    assert failed["exit_code"] == 3 and "boom" in failed["output"]
    assert head(workdir) == before


@pytest.mark.docker
@pytest.mark.parametrize("final_check_enabled", [True, False])
def test_req071_host_check_refused_when_off(executor_with_policy, monkeypatch, final_check_enabled):
    executor = executor_with_policy(host_commands=False, final_check_enabled=final_check_enabled)
    workdir = executor.ctx.workdir
    sent = spy_on_host(monkeypatch)
    (workdir / "a.txt").write_text("x")
    before = head(workdir)
    refused_run = executor.call("run_command", {"command": "true", "where": "host"})
    out = executor.call("request_commit", {"verify_command": "true", "message": "m", "where": "host"})
    assert out == refused_run and out["ok"] is False and "host_commands" in out["error"]
    assert head(workdir) == before
    assert sent == []
    invalid = executor.call("request_commit", {"verify_command": "true", "message": "m", "where": "HOST"})
    assert invalid["ok"] is False and "where" in invalid["error"]
    assert head(workdir) == before
    assert sent == []


@pytest.mark.docker
def test_req072_git_stays_in_container(executor_with_policy, monkeypatch):
    executor = executor_with_policy(host_commands=True)
    workdir = executor.ctx.workdir
    sent = spy_on_host(monkeypatch)
    (workdir / "a.txt").write_text("x")
    out = executor.call("request_commit", {"verify_command": "test ! -e /.dockerenv", "message": "m",
                                           "where": "host"})
    assert out["committed"] is True
    assert sent == ["test ! -e /.dockerenv"]   # only the verification went to the host
    assert not any(command.lstrip().startswith("git") for command in sent)
    assert git(workdir, "log", "-1", "--format=%an") == "bbtg"
    assert git(workdir, "log", "-1", "--format=%H") == out["commit"]


@pytest.mark.docker
def test_req089_verify_command_recorded_whole(make_ctx, fake_runtime, project_root, monkeypatch):
    import json

    from harness.entry import run
    from tests.harness.conftest import write_policy

    monkeypatch.setenv("BBTG_TEST_TOKEN", "s3cr3t-value-0123456789")
    write_policy(project_root, host_commands=True, secrets={"env_names": ["BBTG_TEST_TOKEN"]})
    ctx = make_ctx()
    long_command = ": " + "x" * 2990 + "; true"
    assert len(long_command) > 2000
    long_content = "z" * 3000
    seen = {}

    def main(tools, message):
        (ctx.workdir / "a.txt").write_text("x")
        seen["host"] = tools.call("request_commit", {"verify_command": long_command, "message": "one",
                                                     "where": "host"})
        (ctx.workdir / "b.txt").write_text("y")
        seen["default"] = tools.call("request_commit", {"verify_command": ": s3cr3t-value-0123456789; true",
                                                        "message": "two"})
        tools.call("write_file", {"path": "big.txt", "content": long_content})
        return "done"

    run(ctx, fake_runtime([main]))
    assert seen["host"]["committed"] is True and seen["default"]["committed"] is True
    rows = commit_rows(ctx.workdir, ctx.run_id)
    assert len(rows) == 2
    # the full command and the place, and the commit it belongs to
    assert rows[0]["verify_command"] == long_command and rows[0]["where"] == "host"
    assert rows[0]["commit"] == seen["host"]["commit"]
    # no where given: container
    assert rows[1]["where"] == "container" and rows[1]["commit"] == seen["default"]["commit"]
    # the record is written after the commit, so the commit does not hold it
    committed = git(ctx.workdir, "show", f"{seen['host']['commit']}:.bbtg/decisions/{ctx.run_id}.jsonl")
    assert '"kind": "commit"' not in committed
    # a secret in the command is masked
    assert "s3cr3t-value" not in rows[1]["verify_command"] and "***" in rows[1]["verify_command"]
    # other tools' arguments are still cut at 2 000 characters
    path = ctx.workdir / ".bbtg/decisions" / f"{ctx.run_id}.jsonl"
    calls = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
    written = next(row for row in calls if row["kind"] == "tool_call" and row["tool"] == "write_file")
    assert len(written["args"]["content"]) < len(long_content) and "[3000 chars]" in written["args"]["content"]
    # the generic record of the commit call keeps cutting its arguments
    commit_call = next(row for row in calls if row["kind"] == "tool_call" and row["tool"] == "request_commit")
    cut = commit_call["args"]["verify_command"]
    assert cut == long_command[:2000] + f"... [{len(long_command)} chars]"


@pytest.mark.docker
@pytest.mark.parametrize("final_check_enabled", [True, False])
def test_commit_row_says_whether_the_check_passed(executor_with_policy, final_check_enabled):
    executor = executor_with_policy(final_check_enabled=final_check_enabled)
    (executor.ctx.workdir / "a.txt").write_text("x")
    out = executor.call("request_commit", {"verify_command": "true", "message": "m"})
    assert out["committed"] is True and out["verified"] is final_check_enabled
    rows = stored_commit_rows(executor)
    assert [row["verified"] for row in rows] == [final_check_enabled]


@pytest.mark.docker
def test_unreadable_commit_id_is_reported_and_no_row_is_written(executor, monkeypatch):
    workdir = executor.ctx.workdir
    (workdir / "a.txt").write_text("x")
    real_git = executor._git

    def failing_rev_parse(*args):
        if args[:2] == ("rev-parse", "HEAD"):
            return 128, "fatal: boom"
        return real_git(*args)

    monkeypatch.setattr(executor, "_git", failing_rev_parse)
    out = executor.call("request_commit", {"verify_command": "true", "message": "m"})
    assert out["ok"] is True and out["committed"] is True and out["commit"] is None
    assert "could not be read" in out["warning"]
    assert git(workdir, "log", "-1", "--format=%s") == "m"
    assert stored_commit_rows(executor) == []


@pytest.mark.docker
def test_failed_commit_record_does_not_look_like_a_failed_commit(executor, monkeypatch):
    workdir = executor.ctx.workdir
    (workdir / "a.txt").write_text("x")

    def refusing(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(executor.records, "append_commit", refusing)
    out = executor.call("request_commit", {"verify_command": "true", "message": "m"})
    assert out["ok"] is True and out["committed"] is True
    assert out["commit"] == head(workdir)
    assert "could not be written" in out["warning"] and "disk full" in out["warning"]


@pytest.mark.docker
def test_req073_host_verification_finds_evaluator(executor_with_policy):
    executor = executor_with_policy(host_commands=True, final_check_enabled=True)
    (executor.ctx.workdir / "a.txt").write_text("x")
    out = executor.call("request_commit", {"verify_command": "bbtg-eval rules >/dev/null", "message": "m",
                                           "where": "host"})
    assert out["ok"] is True and out["committed"] is True and out["verified"] is True
