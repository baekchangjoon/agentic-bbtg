import pytest

from tests.harness.conftest import git, record_start_of, write_policy, write_test


def head(workdir):
    return git(workdir, "rev-parse", "HEAD")


def committed_files(workdir, sha):
    return git(workdir, "show", "--name-only", "--format=", sha).split()


DECISION = {"subject": "s", "background": "b", "rationale": "r", "chosen": "c"}


@pytest.mark.docker
def test_req013_failed_check_blocks_commit(executor):
    workdir = executor.ctx.workdir
    write_test(workdir, "a.txt", "x")
    before = head(workdir)
    out = executor.call("request_commit", {"verify_command": "echo boom; exit 3", "message": "m"})
    assert out["ok"] is True and out["committed"] is False
    assert out["exit_code"] == 3 and "boom" in out["output"]
    assert head(workdir) == before


@pytest.mark.docker
def test_req014_passed_check_commits_with_traces(executor):
    workdir = executor.ctx.workdir
    executor.call("record_decision", DECISION)
    write_test(workdir, "a.txt", "x")
    out = executor.call(
        "request_commit", {"verify_command": "test -f src/bbtg/a.txt", "message": "add tests: 'quoted' \"msg\""}
    )
    assert out["committed"] is True and out["verified"] is True
    assert out["commit"] == head(workdir)
    files = committed_files(workdir, out["commit"])
    assert "src/bbtg/a.txt" in files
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
    write_test(workdir, "FooIT.java", "class FooIT {}")
    # the order seen in two real runs: the index first (to show new files to a checker), the rule later
    staged = executor.call("run_command", {"command": "cd /work && git add -A -N && git status --short"})
    assert "build/app.jar" in staged["output"]
    (workdir / ".gitignore").write_text("build/\n")
    out = executor.call("request_commit", {"verify_command": "test -f build/app.jar", "message": "m"})
    assert out["committed"] is True
    files = committed_files(workdir, out["commit"])
    assert "src/bbtg/FooIT.java" in files and ".gitignore" in files
    assert "build/app.jar" not in files
    # the agent is told what went in
    assert "src/bbtg/FooIT.java" in out["files"] and "build/app.jar" not in out["files"]
    assert out["file_count"] == len(files) and out["files_outside_traces"] == 2
    assert (workdir / "build/app.jar").exists()   # left in the working folder, only not committed


@pytest.mark.docker
def test_req097_file_removed_from_the_index_only_stays_in_the_commit(executor):
    workdir = executor.ctx.workdir
    executor.call("run_command", {"command": "cd /work && git rm -q --cached README.md"})
    write_test(workdir, "a.txt", "x")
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
    write_test(workdir, "a.txt", "x")
    first = executor.call("request_commit", {"verify_command": "true", "message": "one"})
    assert first["committed"] is True
    executor.call("run_command", {"command": "cd /work && git rm -r -q --cached .bbtg"})
    write_test(workdir, "b.txt", "y")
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
    write_test(workdir, "a.txt", "x")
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
    write_test(workdir, "a.txt", "x")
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
        write_test(ctx.workdir, "a.txt", "x")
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
    write_test(workdir, "a.txt", "x")
    (workdir / ".git/index.lock").write_text("")
    out = executor.call("request_commit", {"verify_command": "true", "message": "m"})
    assert out["committed"] is False and "git add" in out["error"]


def spy_on_host(monkeypatch):
    """Records every command that is sent to the host; the real call still happens."""
    from harness.tools import executor as executor_module

    sent = []
    real = executor_module.run_on_host

    def recording(command, cwd, timeout_s=600, **kwargs):
        sent.append(command)
        return real(command, cwd, timeout_s, **kwargs)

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
    write_test(workdir, "a.txt", "x")
    # /.dockerenv exists in the sandbox container and not on the host
    on_host = executor.call("request_commit", {"verify_command": "test ! -e /.dockerenv", "message": "m",
                                               "where": "host"})
    assert on_host["ok"] is True and on_host["committed"] is True and on_host["verified"] is True
    assert on_host["commit"] == head(workdir)
    # without where the same command runs in the container, where it fails
    write_test(workdir, "b.txt", "y")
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
    write_test(workdir, "a.txt", "x")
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
    write_test(workdir, "a.txt", "x")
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
        write_test(ctx.workdir, "a.txt", "x")
        seen["host"] = tools.call("request_commit", {"verify_command": long_command, "message": "one",
                                                     "where": "host"})
        write_test(ctx.workdir, "b.txt", "y")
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
    write_test(executor.ctx.workdir, "a.txt", "x")
    out = executor.call("request_commit", {"verify_command": "true", "message": "m"})
    assert out["committed"] is True and out["verified"] is final_check_enabled
    rows = stored_commit_rows(executor)
    assert [row["verified"] for row in rows] == [final_check_enabled]


@pytest.mark.docker
def test_unreadable_commit_id_is_reported_and_no_row_is_written(executor, monkeypatch):
    workdir = executor.ctx.workdir
    write_test(workdir, "a.txt", "x")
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
    write_test(workdir, "a.txt", "x")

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
    write_test(executor.ctx.workdir, "a.txt", "x")
    out = executor.call("request_commit", {"verify_command": "bbtg-eval rules >/dev/null", "message": "m",
                                           "where": "host"})
    assert out["ok"] is True and out["committed"] is True and out["verified"] is True


# --- REQ-135, REQ-136: a check on the host, by a judging main, and its clean copy ------------------------------

ONLY_HERE = "only-here"   # an ignored file of the working folder: never staged, so never in the clean copy


def in_the_copy(command: str) -> str:
    """A verify command that does `command` only where the ignored file is missing, that is on the clean copy."""
    return f"if [ -e {ONLY_HERE} ]; then true; else {command}; fi"


def keep_a_file_out_of_the_copy(workdir):
    (workdir / ".gitignore").write_text(f"{ONLY_HERE}\n")
    (workdir / ONLY_HERE).write_text("in the working folder only")


def spy_on_both_host_runs(monkeypatch):
    """Every command sent to the host, with the folder it ran in and what that folder was while it ran: the check
    where the work was done goes through the executor, the run on the clean copy through the sandbox module."""
    import os
    import stat
    from pathlib import Path
    from types import SimpleNamespace

    from harness import sandbox
    from harness.tools import executor as executor_module

    sent = []

    def wrap(real):
        def recording(command, cwd, timeout_s=600, **kwargs):
            folder = Path(cwd).resolve()
            info = os.stat(folder)
            sent.append(SimpleNamespace(command=command, cwd=folder, mode=stat.S_IMODE(info.st_mode),
                                        owner=info.st_uid, env=kwargs.get("env")))
            return real(command, cwd, timeout_s, **kwargs)
        return recording

    monkeypatch.setattr(executor_module, "run_on_host", wrap(executor_module.run_on_host))
    monkeypatch.setattr(sandbox, "run_on_host", wrap(sandbox.run_on_host))
    return sent


def spy_on_containers(monkeypatch):
    """Every command run in a container of the run (the real call still happens), and every clean container."""
    from harness import sandbox
    from harness.tools import executor as executor_module

    ran = []
    real_exec, real_copy = sandbox.Sandbox.exec, executor_module.run_on_a_copy

    def recording_exec(self, command, timeout_s=600):
        ran.append((self.kind, command))
        return real_exec(self, command, timeout_s)

    def recording_copy(run_id, image, archive, files, command, timeout_s=1800):
        ran.append(("clean", command))
        return real_copy(run_id, image, archive, files, command, timeout_s)

    monkeypatch.setattr(sandbox.Sandbox, "exec", recording_exec)
    monkeypatch.setattr(executor_module, "run_on_a_copy", recording_copy)
    return ran


def executor_as(make_ctx, project_root, fake_runtime, role: str, **policy):
    from harness.context import MAIN_AGENT
    from harness.tools.executor import build_executor

    write_policy(project_root, agent={"main_role": role, "skill_exposure": "delegate"}, **policy)
    ctx = make_ctx()
    built = build_executor(ctx, MAIN_AGENT, fake_runtime([]))
    record_start_of(ctx)
    return built


def staged(workdir) -> str:
    return git(workdir, "diff", "--cached", "--name-only")


@pytest.mark.docker
def test_req136_judging_main_verifies_on_the_host_only_when_switched_on(make_ctx, project_root, fake_runtime,
                                                                        monkeypatch):
    sent = spy_on_both_host_runs(monkeypatch)
    ran = spy_on_containers(monkeypatch)
    main = executor_as(make_ctx, project_root, fake_runtime, "judge_only", host_commands=True, clean_run=False)
    workdir = main.ctx.workdir
    write_test(workdir, "a.txt", "x")
    # host commands on: the check runs on the host (/.dockerenv is there in the container only), and only there
    check = "test ! -e /.dockerenv"
    out = main.call("request_commit", {"verify_command": check, "message": "m", "where": "host"})
    assert out["ok"] is True and out["committed"] is True and out["verified"] is True, out
    assert out["commit"] == head(workdir) and "src/bbtg/a.txt" in out["files"]
    assert [(call.command, call.cwd) for call in sent] == [(check, workdir.resolve())]
    assert not any(command == check for _, command in ran)          # never in a container as well
    assert "clean_run_skipped" not in out
    [row] = stored_commit_rows(main)
    assert row["where"] == "host" and row["verified"] is True
    # the main agent still runs no command on the host itself
    refused = main.call("run_command", {"command": "touch made-on-host", "where": "host"})
    assert refused["ok"] is False and "host" in refused["error"]
    assert not (workdir / "made-on-host").exists() and len(sent) == 1
    # host commands off: refused with the policy's answer before anything runs, git included
    off = executor_as(make_ctx, project_root, fake_runtime, "judge_only", host_commands=False, clean_run=False)
    write_test(workdir, "b.txt", "y")
    before, sent_before, ran_before = head(workdir), len(sent), len(ran)
    out = off.call("request_commit", {"verify_command": "touch made-by-check", "message": "m", "where": "host"})
    assert out["ok"] is False and "host_commands" in out["error"]
    assert len(sent) == sent_before and len(ran) == ran_before
    assert head(workdir) == before and not (workdir / "made-by-check").exists()


@pytest.mark.docker
def test_req136_a_change_the_host_check_makes_is_put_back_and_refused(make_ctx, project_root, fake_runtime):
    main = executor_as(make_ctx, project_root, fake_runtime, "judge_only", host_commands=True, clean_run=False)
    workdir = main.ctx.workdir
    write_test(workdir, "a.txt", "x")
    before = head(workdir)
    out = main.call("request_commit", {"verify_command": "echo changed > README.md", "message": "m",
                                       "where": "host"})
    assert out["committed"] is False and "README.md" in out["error"] and "undone" in out["error"]
    assert (workdir / "README.md").read_text() == "# target\n"   # the tracked file is as it was
    assert head(workdir) == before and staged(workdir) == ""
    # a check that changes nothing then commits what the work left, and nothing of the earlier check
    out = main.call("request_commit", {"verify_command": "true", "message": "m", "where": "host"})
    assert out["committed"] is True and "src/bbtg/a.txt" in out["files"] and "README.md" not in out["files"]


@pytest.mark.docker
@pytest.mark.parametrize("role", ["judge_only", "judge_and_work"])
def test_req135_host_verification_runs_again_on_a_clean_copy(role, make_ctx, project_root, fake_runtime,
                                                             monkeypatch):
    import os

    from tests.harness.conftest import REPO_ROOT

    sent = spy_on_both_host_runs(monkeypatch)
    ran = spy_on_containers(monkeypatch)
    main = executor_as(make_ctx, project_root, fake_runtime, role, host_commands=True, clean_run=True)
    workdir = main.ctx.workdir
    keep_a_file_out_of_the_copy(workdir)
    write_test(workdir, "a.txt", "x")
    before = head(workdir)
    # passes where the work was done only because of a file that is not staged: refused by the run on the copy
    leaning = main.call("request_commit", {"verify_command": f"test -f {ONLY_HERE}", "message": "m",
                                           "where": "host"})
    assert leaning["ok"] is True and leaning["committed"] is False and leaning["exit_code"] == 1, leaning
    assert "clean copy" in leaning["error"] and "host" in leaning["error"]
    assert head(workdir) == before and staged(workdir) == ""
    assert [call.cwd == workdir.resolve() for call in sent] == [True, False]
    assert not sent[1].cwd.exists()
    # passes on what is staged alone: it runs twice on the host, where the work was done and on the copy, and
    # the copy holds the staged files, not the ignored one, as a history of exactly one commit
    sent.clear()
    probe = in_the_copy(f'[ "$(git rev-list --count HEAD)" = 1 ] && [ "$(git log -1 --format=%s)" = state ] '
                        f'&& test -f src/bbtg/a.txt && test -f .gitignore && test ! -e {ONLY_HERE} '
                        '&& test -z "$(git status --porcelain)"')
    out = main.call("request_commit", {"verify_command": probe, "message": "m", "where": "host"})
    assert out["committed"] is True and out["verified"] is True and "src/bbtg/a.txt" in out["files"], out
    assert [call.command for call in sent] == [probe, probe]
    first, copy = sent
    assert first.cwd == workdir.resolve() and copy.cwd != workdir.resolve()
    assert not copy.cwd.exists()                                     # removed once the request ended
    assert copy.mode == 0o700 and copy.owner == os.getuid()
    for folder in (workdir, project_root, main.ctx.state_dir, REPO_ROOT):
        assert folder.resolve() not in copy.cwd.parents and copy.cwd != folder.resolve()
    assert not any(command == probe for _, command in ran)          # no run of the check in a container
    # the commit's row says where the check ran and that the clean run ran, on the host, and passed
    [row] = stored_commit_rows(main)
    assert row["where"] == "host" and row["verified"] is True
    assert row["clean_run"] == {"ran": True, "where": "host", "result": "passed"}


@pytest.mark.docker
def test_req135_with_the_clean_run_off_the_host_check_runs_once(make_ctx, project_root, fake_runtime, monkeypatch):
    sent = spy_on_both_host_runs(monkeypatch)
    main = executor_as(make_ctx, project_root, fake_runtime, "judge_only", host_commands=True, clean_run=False)
    keep_a_file_out_of_the_copy(main.ctx.workdir)
    out = main.call("request_commit", {"verify_command": f"test -f {ONLY_HERE}", "message": "m", "where": "host"})
    assert out["committed"] is True and len(sent) == 1 and sent[0].cwd == main.ctx.workdir.resolve()
    [row] = stored_commit_rows(main)
    assert row["clean_run"] == {"ran": False, "where": None, "result": None, "reason": "switched off"}


@pytest.mark.docker
def test_commit_row_says_where_the_clean_run_ran_for_a_check_in_the_container(executor_with_policy):
    executor = executor_with_policy(clean_run=True)
    write_test(executor.ctx.workdir, "a.txt", "x")
    assert executor.call("request_commit", {"verify_command": "true", "message": "m"})["committed"] is True
    disabled = executor_with_policy(clean_run=True, final_check_enabled=False)
    write_test(disabled.ctx.workdir, "b.txt", "y")
    assert disabled.call("request_commit", {"verify_command": "true", "message": "m"})["committed"] is True
    [row] = stored_commit_rows(executor)
    assert row["where"] == "container" and row["clean_run"] == {"ran": True, "where": "container", "result": "passed"}
    [row] = stored_commit_rows(disabled)
    assert row["verified"] is False
    assert row["clean_run"] == {"ran": False, "where": None, "result": None, "reason": "no final check"}


@pytest.mark.docker
def test_req135_a_staged_link_to_outside_is_written_as_a_link_and_never_followed(make_ctx, project_root,
                                                                                fake_runtime, tmp_path):
    import os
    import shlex

    main = executor_as(make_ctx, project_root, fake_runtime, "judge_and_work", host_commands=True, clean_run=True)
    workdir = main.ctx.workdir
    keep_a_file_out_of_the_copy(workdir)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("keep")
    os.chmod(outside / "secret.txt", 0o600)
    (workdir / "src/bbtg").mkdir(parents=True)
    os.symlink(outside / "secret.txt", workdir / "src/bbtg/escape")
    os.symlink(outside, workdir / "src/bbtg/escape-dir")
    probe = in_the_copy("cd src/bbtg && test -L escape "
                        f"&& [ \"$(readlink escape)\" = {shlex.quote(str(outside / 'secret.txt'))} ] "
                        "&& test -L escape-dir")
    out = main.call("request_commit", {"verify_command": probe, "message": "m", "where": "host"})
    assert out["committed"] is True and "src/bbtg/escape" in out["files"], out
    assert sorted(path.name for path in outside.iterdir()) == ["secret.txt"]
    assert (outside / "secret.txt").read_text() == "keep" and (os.stat(outside / "secret.txt").st_mode & 0o777) == 0o600


@pytest.mark.docker
def test_req135_a_copy_run_past_the_time_cap_leaves_no_folder_and_no_process(make_ctx, project_root,
                                                                          fake_runtime, monkeypatch):
    import os
    import re

    sent = spy_on_both_host_runs(monkeypatch)
    main = executor_as(make_ctx, project_root, fake_runtime, "judge_only", host_commands=True, clean_run=True)
    monkeypatch.setattr(main, "_within_wall_limit", lambda timeout_s: 3)
    keep_a_file_out_of_the_copy(main.ctx.workdir)
    sleeping = in_the_copy("echo shell=$$; sleep 120 & echo child=$!; wait")
    out = main.call("request_commit", {"verify_command": sleeping, "message": "m", "where": "host"})
    assert out["committed"] is False and out["timed_out"] is True and "clean copy" in out["error"], out
    pids = [int(pid) for pid in re.findall(r"(?:shell|child)=(\d+)", out["output"])]
    assert len(pids) == 2
    for pid in pids:
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)
    assert len(sent) == 2 and not sent[1].cwd.exists()
    assert staged(main.ctx.workdir) == ""


@pytest.mark.docker
def test_req135_a_judging_mains_copy_run_that_writes_into_the_working_folder_is_put_back(make_ctx, project_root,
                                                                                         fake_runtime):
    import shlex

    main = executor_as(make_ctx, project_root, fake_runtime, "judge_only", host_commands=True, clean_run=True)
    workdir = main.ctx.workdir
    keep_a_file_out_of_the_copy(workdir)
    write_test(workdir, "a.txt", "x")
    before = head(workdir)
    writing = in_the_copy(f"echo changed > {shlex.quote(str(workdir / 'README.md'))}")
    out = main.call("request_commit", {"verify_command": writing, "message": "m", "where": "host"})
    assert out["committed"] is False and "README.md" in out["error"] and "undone" in out["error"], out
    assert (workdir / "README.md").read_text() == "# target\n"
    assert head(workdir) == before and staged(workdir) == ""


@pytest.mark.docker
def test_req135_what_the_copy_run_stages_in_the_working_folder_is_not_committed(make_ctx, project_root, fake_runtime):
    import shlex

    main = executor_as(make_ctx, project_root, fake_runtime, "judge_and_work", host_commands=True, clean_run=True)
    workdir = main.ctx.workdir
    keep_a_file_out_of_the_copy(workdir)
    write_test(workdir, "a.txt", "x")
    before = head(workdir)
    folder = shlex.quote(str(workdir))
    sneaking = in_the_copy(f"printf y > {folder}/sneak.txt && git -C {folder} add sneak.txt")
    out = main.call("request_commit", {"verify_command": sneaking, "message": "m", "where": "host"})
    # Docker Desktop shows a file the host replaced as missing to a running container for a moment, so the paths
    # named can be more than sneak.txt; what holds is the refusal and that nothing of it is committed or staged
    assert out["committed"] is False and "changed while the verify command ran on the clean copy" in out["error"], out
    assert head(workdir) == before and staged(workdir) == ""


@pytest.mark.docker
def test_req135_the_copy_is_made_outside_the_working_folder_or_not_at_all(make_ctx, project_root, fake_runtime,
                                                                         monkeypatch):
    import tempfile

    main = executor_as(make_ctx, project_root, fake_runtime, "judge_and_work", host_commands=True, clean_run=True)
    workdir = main.ctx.workdir
    (workdir / ".gitignore").write_text("temp-inside/\n")
    inside = workdir / "temp-inside"
    inside.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(inside))
    write_test(workdir, "a.txt", "x")
    out = main.call("request_commit", {"verify_command": "touch src/bbtg/ran-here", "message": "m", "where": "host"})
    assert out["committed"] is False and "could not be set up" in out["error"], out
    assert list(inside.iterdir()) == [] and staged(workdir) == ""


@pytest.mark.docker
def test_req135_git_settings_of_the_harness_environment_do_not_reach_the_copy(make_ctx, project_root, fake_runtime,
                                                                            monkeypatch):
    main = executor_as(make_ctx, project_root, fake_runtime, "judge_and_work", host_commands=True, clean_run=True)
    workdir = main.ctx.workdir
    keep_a_file_out_of_the_copy(workdir)
    probe = in_the_copy('[ -z "${GIT_DIR+x}" ] && [ -z "${GIT_BBTG_PROBE+x}" ] '
                        '&& [ "$(git log -1 --format=%s)" = state ]')
    with monkeypatch.context() as patch:
        patch.setenv("GIT_DIR", str(workdir / ".git"))   # git in the copy would read the working folder's history
        patch.setenv("GIT_BBTG_PROBE", "1")
        out = main.call("request_commit", {"verify_command": probe, "message": "m", "where": "host"})
    assert out["committed"] is True, out


@pytest.mark.docker
def test_req135_the_copy_is_removed_when_the_harness_is_terminated(make_ctx, project_root, fake_runtime, monkeypatch):
    from evaluator.procgroup import Terminated
    from harness import sandbox

    seen = []

    def terminated(command, cwd, timeout_s=600, **kwargs):
        seen.append(cwd)
        raise Terminated("SIGTERM")

    monkeypatch.setattr(sandbox, "run_on_host", terminated)
    main = executor_as(make_ctx, project_root, fake_runtime, "judge_only", host_commands=True, clean_run=True)
    write_test(main.ctx.workdir, "a.txt", "x")
    with pytest.raises(Terminated):
        main.call("request_commit", {"verify_command": "true", "message": "m", "where": "host"})
    assert len(seen) == 1 and not seen[0].exists()


# The copy on the host, laid out from an archive (no Docker): what may not be in it, and what is always removed.

def _archive_of(tmp_path, members):
    """A tar file of (name, type, payload) members, the way the harness's archive with a history looks."""
    import io
    import tarfile

    path = tmp_path / "state.tar"
    with tarfile.open(path, "w") as tar:
        for name, kind, payload in members:
            info = tarfile.TarInfo(name)
            if kind == "file":
                info.size = len(payload)
                tar.addfile(info, io.BytesIO(payload))
                continue
            info.type = {"dir": tarfile.DIRTYPE, "link": tarfile.SYMTYPE, "hard": tarfile.LNKTYPE,
                         "fifo": tarfile.FIFOTYPE}[kind]
            if kind == "dir":
                info.mode = 0o755
            else:
                info.linkname = payload
            tar.addfile(info)
    return path


HISTORY = [("./.git", "dir", None), ("./.git/HEAD", "file", b"ref: refs/heads/master\n")]


@pytest.fixture
def host_temp(tmp_path, monkeypatch):
    """The temporary folder of this test stands in for the system's, so that what is left in it can be seen."""
    import tempfile

    folder = tmp_path / "temp"
    folder.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(folder))
    return folder


@pytest.mark.parametrize("case", ["hard link", "fifo", "a .GIT folder", "a nested .git", "a way up",
                                  "through a link", "a file missing", "no history"])
def test_req135_a_copy_that_cannot_be_laid_out_safely_is_a_setup_failure(case, tmp_path, host_temp):
    from harness.sandbox import run_on_a_host_copy

    outside = tmp_path / "outside"
    outside.mkdir()
    marker = tmp_path / "command-ran"
    members, files = {
        "hard link": ([*HISTORY, ("./a.txt", "file", b"a"), ("./b.txt", "hard", "a.txt")], 2),
        "fifo": ([*HISTORY, ("./pipe", "fifo", "")], 1),
        "a .GIT folder": ([*HISTORY, ("./.GIT", "dir", None), ("./.GIT/config", "file", b"[core]\n")], 1),
        "a nested .git": ([*HISTORY, ("./sub", "dir", None), ("./sub/.git", "dir", None),
                           ("./sub/.git/config", "file", b"[core]\n")], 1),
        "a way up": ([*HISTORY, ("../escaped.txt", "file", b"x")], 1),
        "through a link": ([*HISTORY, ("./out", "link", str(outside)), ("./out/planted.txt", "file", b"x")], 2),
        "a file missing": ([*HISTORY, ("./a.txt", "file", b"a")], 2),
        "no history": ([("./a.txt", "file", b"a")], 1),
    }[case]
    archive_path = _archive_of(tmp_path, members)
    with archive_path.open("rb") as archive:
        done = run_on_a_host_copy(archive, files, f"touch {marker}", 10, keep_out=(tmp_path / "workdir",))
    assert done.setup_failed is True and done.exit_code != 0, done
    assert not marker.exists()
    assert list(host_temp.iterdir()) == []                         # the folder is gone
    assert list(outside.iterdir()) == [] and not (tmp_path / "escaped.txt").exists()


def test_req135_a_whole_copy_runs_the_command_in_a_folder_of_its_own(tmp_path, host_temp):
    from harness.sandbox import run_on_a_host_copy

    outside = tmp_path / "outside"
    outside.mkdir()
    members = [*HISTORY, ("./a.txt", "file", b"a"), ("./sub", "dir", None), ("./sub/b.txt", "file", b"b"),
               ("./link", "link", str(outside))]
    with _archive_of(tmp_path, members).open("rb") as archive:
        done = run_on_a_host_copy(archive, 3, 'test -f a.txt && test -f sub/b.txt && test -L link && pwd -P; exit 4',
                                  10, keep_out=(tmp_path / "workdir",))
    assert done.setup_failed is False and done.exit_code == 4, done
    assert str(host_temp.resolve()) in done.output
    assert list(host_temp.iterdir()) == [] and list(outside.iterdir()) == []


def test_req135_a_copy_inside_a_folder_it_must_stay_out_of_is_refused(tmp_path, host_temp):
    from harness.sandbox import run_on_a_host_copy

    marker = tmp_path / "command-ran"
    with _archive_of(tmp_path, [*HISTORY, ("./a.txt", "file", b"a")]).open("rb") as archive:
        done = run_on_a_host_copy(archive, 1, f"touch {marker}", 10, keep_out=(tmp_path,))
    assert done.setup_failed is True and "outside" in done.output and not marker.exists()
    assert list(host_temp.iterdir()) == []


# Host commands run with the policy's sandbox image in BBTG_SANDBOX_IMAGE (no Docker: the git of the commit path is
# stood in for; the host command itself is real).

POLICY_IMAGE = "image-of-the-policy:1"
PRINTS_THE_IMAGE = 'echo "image=$BBTG_SANDBOX_IMAGE other=$BBTG_OTHER_SETTING"; exit 5'
SEEN = f"image={POLICY_IMAGE} other=kept"


@pytest.fixture
def host_executor(make_ctx, project_root, fake_runtime, monkeypatch):
    """A main agent of a policy that allows host commands and names its own image; the harness's own environment
    names another image and one more variable."""
    from tests.harness.conftest import write_policy_image

    monkeypatch.setenv("BBTG_SANDBOX_IMAGE", "image-of-the-harness:2")
    monkeypatch.setenv("BBTG_OTHER_SETTING", "kept")
    write_policy_image(project_root, POLICY_IMAGE)
    return lambda role: executor_as(make_ctx, project_root, fake_runtime, role, host_commands=True, clean_run=True)


def test_req073_a_host_command_gets_the_policys_image(host_executor):
    import os

    main = host_executor("judge_and_work")
    out = main.call("run_command", {"command": PRINTS_THE_IMAGE, "where": "host"})
    assert out["exit_code"] == 5 and SEEN in out["output"], out
    assert os.environ["BBTG_SANDBOX_IMAGE"] == "image-of-the-harness:2"   # the harness's own is left as it was


@pytest.mark.parametrize("role", ["judge_only", "judge_and_work"])
def test_req070_a_host_verify_command_gets_the_policys_image(host_executor, monkeypatch, role):
    main = host_executor(role)
    if role == "judge_only":   # the state of the working folder is read with git in a container: stood in for
        monkeypatch.setattr(main, "_working_folder_state", lambda: "the same state")
        refusal, _ = main._verify_without_changing(PRINTS_THE_IMAGE, "host")
    else:
        refusal = main._run(PRINTS_THE_IMAGE, 60, "host")
    assert refusal["exit_code"] == 5 and SEEN in refusal["output"], refusal


def test_req135_the_clean_copy_run_on_the_host_gets_the_policys_image(host_executor, monkeypatch, tmp_path,
                                                                      host_temp):
    main = host_executor("judge_and_work")
    answers = {"write-tree": "tree-1", "rev-parse": "head-1"}   # git in a container, stood in for
    monkeypatch.setattr(main, "_git", lambda *args: (0, answers[args[0]] + "\n"))
    with _archive_of(tmp_path, [*HISTORY, ("./a.txt", "file", b"a")]).open("rb") as archive:
        refusal = main._clean_run_on_host(PRINTS_THE_IMAGE, "tree-1", archive, 1)
    assert refusal["exit_code"] == 5 and SEEN in refusal["output"], refusal
    assert list(host_temp.iterdir()) == []


# A host command does not get the tokens and accounts of the outside stores.

STORES_WITH_SECRETS = [
    {"name": "tickets", "kind": "jira", "access": "read_only", "base_url": "https://jira.example.test",
     "project": "ORD", "user_env": "BBTG_T_USER", "token_env": "BBTG_T_TOKEN"},
    {"name": "code", "kind": "github", "access": "read_only", "repo": "octo/shop", "enabled": False,
     "token_env": "BBTG_T_OFF_TOKEN"}]
SHOWS_WHAT_IT_GOT = ('echo "user=${BBTG_T_USER-gone} token=${BBTG_T_TOKEN-gone} off=${BBTG_T_OFF_TOKEN-gone} '
                     'build=${BBTG_T_OF_THE_BUILD-gone} plain=${BBTG_T_PLAIN-gone}"; exit 5')
WITHOUT_THE_SECRETS = "user=gone token=gone off=gone build=dummy-of_the_build plain=dummy-plain"


@pytest.fixture
def executor_with_stores(make_ctx, project_root, fake_runtime, monkeypatch):
    for name in ("USER", "TOKEN", "OFF_TOKEN", "OF_THE_BUILD", "PLAIN"):
        monkeypatch.setenv(f"BBTG_T_{name}", f"dummy-{name.lower()}")
    return lambda role: executor_as(make_ctx, project_root, fake_runtime, role, host_commands=True, clean_run=True,
                                    context={"stores": STORES_WITH_SECRETS},
                                    secrets={"env_names": ["BBTG_T_OF_THE_BUILD", "BBTG_T_TOKEN"]})


def test_req274_a_host_command_does_not_get_the_secrets_of_the_stores(executor_with_stores):
    import os

    out = executor_with_stores("judge_and_work").call("run_command", {"command": SHOWS_WHAT_IT_GOT, "where": "host"})
    assert out["exit_code"] == 5 and WITHOUT_THE_SECRETS in out["output"], out
    assert os.environ["BBTG_T_TOKEN"] == "dummy-token"   # the harness still has it, to read the store


def test_req274_nor_does_the_check_before_a_commit(executor_with_stores, monkeypatch):
    main = executor_with_stores("judge_only")
    monkeypatch.setattr(main, "_working_folder_state", lambda: "the same state")
    refusal, _ = main._verify_without_changing(SHOWS_WHAT_IT_GOT, "host")
    assert refusal["exit_code"] == 5 and WITHOUT_THE_SECRETS in refusal["output"], refusal


def test_req274_nor_does_the_check_in_the_clean_copy(executor_with_stores, monkeypatch, tmp_path, host_temp):
    main = executor_with_stores("judge_and_work")
    answers = {"write-tree": "tree-1", "rev-parse": "head-1"}   # git in a container, stood in for
    monkeypatch.setattr(main, "_git", lambda *args: (0, answers[args[0]] + "\n"))
    with _archive_of(tmp_path, [*HISTORY, ("./a.txt", "file", b"a")]).open("rb") as archive:
        refusal = main._clean_run_on_host(SHOWS_WHAT_IT_GOT, "tree-1", archive, 1)
    assert refusal["exit_code"] == 5 and WITHOUT_THE_SECRETS in refusal["output"], refusal


def test_req135_a_copy_the_command_made_hard_to_remove_is_still_removed(tmp_path, host_temp):
    from harness.sandbox import run_on_a_host_copy

    with _archive_of(tmp_path, [*HISTORY, ("./sub", "dir", None), ("./sub/b.txt", "file", b"b")]).open("rb") as archive:
        done = run_on_a_host_copy(archive, 1, "chmod 000 sub && chmod 500 .", 10, keep_out=(tmp_path / "workdir",))
    assert done.exit_code == 0 and done.setup_failed is False, done
    assert list(host_temp.iterdir()) == []


def test_req135_a_terminated_copy_run_leaves_no_folder_and_no_process(tmp_path, host_temp):
    import os
    import re
    import signal
    import threading

    from evaluator.procgroup import Terminated
    from harness.sandbox import run_on_a_host_copy

    class NotCaught(Exception):
        pass

    def not_caught(_number, _frame):   # only seen if the copy run did not take SIGTERM over
        raise NotCaught()

    previous = signal.signal(signal.SIGTERM, not_caught)
    log = tmp_path / "pids.txt"
    timer = threading.Timer(2.0, os.kill, (os.getpid(), signal.SIGTERM))
    try:
        with _archive_of(tmp_path, [*HISTORY, ("./a.txt", "file", b"a")]).open("rb") as archive:
            timer.start()
            with pytest.raises(Terminated):
                run_on_a_host_copy(archive, 1, f"echo shell=$$ >> {log}; sleep 120 & echo child=$! >> {log}; wait",
                                   60, keep_out=(tmp_path / "workdir",))
    finally:
        timer.cancel()
        signal.signal(signal.SIGTERM, previous)
    pids = [int(pid) for pid in re.findall(r"=(\d+)", log.read_text())]
    assert len(pids) == 2
    for pid in pids:
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)
    assert list(host_temp.iterdir()) == []


def _passed():
    from harness.sandbox import CommandResult

    return CommandResult(0, "", False, False)


# --- REQ-107: the final check is run once more in a clean container -----------------------------

def test_req107_clean_run_is_on_in_the_shipped_policy():
    from harness.policy import load_policy
    from tests.harness.conftest import REPO_ROOT

    policy = load_policy(REPO_ROOT / "policy/policy.yaml")
    assert policy.final_check_clean_run is True and "clean_run" in policy.summary()


@pytest.mark.docker
def test_req107_check_that_needs_only_what_is_committed_passes_twice(executor_with_policy):
    executor = executor_with_policy(clean_run=True)
    workdir = executor.ctx.workdir
    executor.call("record_decision", DECISION)   # so that the run has a record to place under .bbtg/
    write_test(workdir, "FooIT.java", "class FooIT {}")
    out = executor.call("request_commit", {
        # .bbtg is there in the second run only: the records are placed after the first one
        "verify_command": "cd /work && test -f src/bbtg/FooIT.java && git log --oneline | grep -q . "
                          "&& { [ \"$(git log -1 --format=%s)\" != state ] || test -d .bbtg; }",
        "message": "m"})
    assert out["committed"] is True and out["verified"] is True and "src/bbtg/FooIT.java" in out["files"]


@pytest.mark.docker
def test_req107_the_second_run_really_happens_on_what_is_staged(executor_with_policy, monkeypatch):
    from harness.tools import executor as module

    calls = []
    real = module.run_on_a_copy

    def spy(run_id, image, archive, files, command, timeout_s=1800):
        calls.append((archive.seek(0, 2), files, command))
        return real(run_id, image, archive, files, command, timeout_s)

    monkeypatch.setattr(module, "run_on_a_copy", spy)
    executor = executor_with_policy(clean_run=True)
    write_test(executor.ctx.workdir, "FooIT.java", "class FooIT {}")
    out = executor.call("request_commit", {"verify_command": "test -f /work/src/bbtg/FooIT.java", "message": "m"})
    assert out["committed"] is True
    assert len(calls) == 1 and calls[0][0] > 0 and calls[0][1] >= 1 and calls[0][2] == "test -f /work/src/bbtg/FooIT.java"


def _tar_of(files: dict) -> bytes:
    import io
    import tarfile

    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as tar:
        for name, content in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(content)
            tar.addfile(info, io.BytesIO(content))
    return buffer.getvalue()


@pytest.mark.docker
@pytest.mark.parametrize("case", ["cut short", "not an archive", "a file missing", "whole"])
def test_req107_clean_copy_that_cannot_be_laid_out_is_a_setup_failure_and_the_command_is_not_run(case, tmp_path):
    """A broken or partial copy must not let the command pass: `true` would pass on anything."""
    import subprocess
    import uuid

    from harness.sandbox import LABEL, run_on_a_copy

    whole = _tar_of({"a.txt": b"a" * 100_000, "b.txt": b"b"})
    data, files = {"cut short": (whole[:50_000], 2), "not an archive": (b"this is no tar stream" * 100, 2),
                   "a file missing": (_tar_of({"a.txt": b"a"}), 2), "whole": (whole, 2)}[case]
    run_id = f"test-{uuid.uuid4().hex[:8]}"
    path = tmp_path / "state.tar"
    path.write_bytes(data)
    try:
        with path.open("rb") as archive:
            done = run_on_a_copy(run_id, "bbtg-sandbox:local", archive, files, "true", 60)
    finally:
        left = subprocess.run(["docker", "ps", "-aq", "--filter", f"label={LABEL}={run_id}"],
                              capture_output=True, text=True).stdout.split()
        assert left == []
    assert done.setup_failed is (case != "whole") and (done.exit_code == 0) is (case == "whole"), done


@pytest.mark.docker
def test_req107_command_that_ends_with_any_code_is_reported_as_the_command_and_not_as_setup(executor_with_policy, tmp_path):
    import uuid

    from harness.sandbox import run_on_a_copy

    path = tmp_path / "state.tar"
    path.write_bytes(_tar_of({"a.txt": b"a"}))
    for code in (1, 97, 125):
        with path.open("rb") as archive:
            done = run_on_a_copy(f"test-{uuid.uuid4().hex[:8]}", "bbtg-sandbox:local", archive, 1,
                                 f"echo __BBTG_SETUP_FAILED__; exit {code}", 60)
        assert done.exit_code == code and done.setup_failed is False, done
    executor = executor_with_policy(clean_run=True)
    write_test(executor.ctx.workdir, "FooIT.java", "class FooIT {}")
    out = executor.call("request_commit", {
        "verify_command": "[ \"$(git -C /work log -1 --format=%s)\" != state ] || exit 97", "message": "m"})
    assert out["committed"] is False and out["exit_code"] == 97 and "failed in a clean container" in out["error"]


@pytest.mark.docker
def test_req107_clean_run_returns_bounded_output_whatever_the_command_prints(tmp_path):
    import uuid

    from harness.sandbox import OUTPUT_LIMIT, run_on_a_copy

    path = tmp_path / "state.tar"
    path.write_bytes(_tar_of({"a.txt": b"a"}))
    with path.open("rb") as archive:
        done = run_on_a_copy(f"test-{uuid.uuid4().hex[:8]}", "bbtg-sandbox:local", archive, 1,
                             "head -c 3000000 /dev/zero | tr '\\0' x; echo; echo the-end; exit 3", 60)
    assert done.exit_code == 3 and done.truncated is True
    assert len(done.output) <= OUTPUT_LIMIT and done.output.rstrip().endswith("the-end")


@pytest.mark.docker
def test_req107_state_larger_than_the_limit_is_refused_with_that_reason(executor_with_policy, monkeypatch):
    from harness import sandbox

    executor = executor_with_policy(clean_run=True)
    workdir = executor.ctx.workdir
    write_test(workdir, "FooIT.java", "class FooIT {}" * 2000)
    monkeypatch.setattr(sandbox, "ARCHIVE_LIMIT", 4096)
    out = executor.call("request_commit", {"verify_command": "true", "message": "m"})
    assert out["committed"] is False and "larger than" in out["error"]
    assert git(workdir, "diff", "--cached", "--name-only") == "" and git(workdir, "log", "--format=%s") == "init"


@pytest.mark.docker
def test_req107_clean_run_has_one_commit_and_no_way_back_to_the_working_folder(executor_with_policy):
    """The second run must not be able to read what is not committed, by any path."""
    executor = executor_with_policy(clean_run=True)
    workdir = executor.ctx.workdir
    (workdir / ".gitignore").write_text("build/\n")
    (workdir / ".gitattributes").write_text("docs/ export-ignore\n")
    (workdir / "docs").mkdir()
    (workdir / "docs/contract.md").write_text("the contract")
    (workdir / "build").mkdir()
    (workdir / "build/prebuilt.jar").write_text("jar")
    (workdir / "FooIT.java").write_text("class FooIT {}")
    git(workdir, "add", "-A")
    git(workdir, "commit", "-q", "-m", "second commit, so that the history here is longer than one")
    write_test(workdir, "BarIT.java", "class BarIT {}")
    # In the clean container (one commit) every part must hold: nothing of the host attached, the
    # ignored file nowhere, the staged file there, and a file the attributes would keep out of an
    # archive there as well, since it is in the commit.
    probe = ("if [ \"$(git -C /work rev-list --count HEAD)\" = 1 ]; then "
             "test ! -e /src && ! find / -xdev -name prebuilt.jar 2>/dev/null | grep -q . "
             "&& test -f /work/src/bbtg/BarIT.java && test -f /work/docs/contract.md; else true; fi")
    out = executor.call("request_commit", {"verify_command": probe, "message": "m"})
    assert out["committed"] is True, out
    write_test(workdir, "BazIT.java", "class BazIT {}")
    leaked = executor.call("request_commit", {
        "verify_command": "test -f /src/build/prebuilt.jar || test -f /work/build/prebuilt.jar", "message": "m"})
    assert leaked["committed"] is False
    history = executor.call("request_commit", {"verify_command": "git -C /work log --format=%s | grep -qx init",
                                               "message": "m"})
    assert history["committed"] is False and "one commit" in history["error"]


@pytest.mark.docker
def test_req107_refusal_before_any_commit_leaves_nothing_staged(executor_with_policy, tmp_path):
    executor = executor_with_policy(clean_run=True)
    workdir = executor.ctx.workdir
    import shutil

    shutil.rmtree(workdir / ".git")
    git(workdir, "init", "-q")
    write_test(workdir, "FooIT.java", "class FooIT {}")
    # Passes where the work was done and fails only in the clean container: the refusal has to come
    # from the second run, after everything was staged.
    executor.call("run_command", {"command": "touch /root/only-here"})
    out = executor.call("request_commit", {"verify_command": "test -f /root/only-here", "message": "m"})
    assert out["committed"] is False and "clean container" in out["error"], out
    assert git(workdir, "diff", "--cached", "--name-only") == ""


def test_req107_too_little_time_left_is_told_apart_from_a_failing_command(executor_with_policy, monkeypatch):
    from harness.tools import executor as module

    executor = executor_with_policy(clean_run=True)
    monkeypatch.setattr(module, "remaining_wall_seconds", lambda policy, records: 5)
    for where in ("container", "host"):   # the clean copy on the host is held to the same time
        refusal = executor._clean_run("true", where)
        assert refusal["committed"] is False and "time limit" in refusal["error"]


@pytest.mark.docker
def test_req107_check_that_leans_on_what_the_work_left_in_the_container_is_refused(executor_with_policy):
    """A dependency cache, an installed tool, a running service: none of it is in a clean container."""
    executor = executor_with_policy(clean_run=True)
    workdir = executor.ctx.workdir
    write_test(workdir, "FooIT.java", "class FooIT {}")
    executor.call("run_command", {"command": "mkdir -p /root/.m2 && echo jar > /root/.m2/dependency.jar; "
                                             "nohup python3 -m http.server 8317 >/dev/null 2>&1 & sleep 2"})
    before = head(workdir)
    reach = "python3 -c \"import socket; socket.create_connection(('127.0.0.1', 8317), 3)\""
    assert executor.call("run_command", {"command": reach})["exit_code"] == 0   # it is up where the work was done
    for command in ("test -f /root/.m2/dependency.jar", reach):
        out = executor.call("request_commit", {"verify_command": command, "message": "m"})
        assert out["committed"] is False and "clean container" in out["error"] and out["exit_code"] != 0
    assert head(workdir) == before
    assert git(workdir, "diff", "--cached", "--name-only") == ""   # nothing left staged


@pytest.mark.docker
def test_req107_check_that_leans_on_ignored_build_output_is_refused(executor_with_policy):
    executor = executor_with_policy(clean_run=True)
    workdir = executor.ctx.workdir
    (workdir / ".gitignore").write_text("build/\n")
    (workdir / "build").mkdir()
    (workdir / "build/prebuilt.jar").write_text("jar")
    write_test(workdir, "FooIT.java", "class FooIT {}")
    out = executor.call("request_commit", {"verify_command": "test -f /work/build/prebuilt.jar", "message": "m"})
    assert out["committed"] is False and "clean container" in out["error"]


@pytest.mark.docker
def test_req107_what_the_clean_run_writes_does_not_reach_the_working_folder(executor_with_policy):
    executor = executor_with_policy(clean_run=True)
    workdir = executor.ctx.workdir
    (workdir / ".gitignore").write_text("out/\n")
    write_test(workdir, "FooIT.java", "class FooIT {}")
    out = executor.call("request_commit", {
        "verify_command": "cd /work && mkdir -p out && echo run >> out/runs.txt; true",
        "message": "m"})
    assert out["committed"] is True
    assert (workdir / "out/runs.txt").read_text().count("run") == 1   # written once: by the first run only


@pytest.mark.docker
def test_req107_clean_run_can_be_switched_off(executor_with_policy):
    executor = executor_with_policy(clean_run=False)
    executor.call("run_command", {"command": "echo x > /root/only-here"})
    write_test(executor.ctx.workdir, "FooIT.java", "class FooIT {}")
    out = executor.call("request_commit", {"verify_command": "test -f /root/only-here", "message": "m"})
    assert out["committed"] is True


# --- REQ-130: a defect is always reported and nothing waits for the answer ---------------------

MARKED_CLASS = '''import org.junit.jupiter.api.Tag;
import org.junit.jupiter.api.Test;

// bbtg-eval:suspected-defect 계약은 400을 정했는데 대상은 500을 돌려준다
@Tag("suspected-defect")
class OrderSuspectedDefectIT {
    @Test
    void rejectsMissingUser() { throw new AssertionError("expected 400 but was 500"); }
}
'''
# Stands for a test command whose only failures are in the marked class: it ends with 0.
ONLY_MARKED_FAIL = "test -f /work/src/bbtg/java/OrderSuspectedDefectIT.java"


def _write_marked_class(workdir):
    folder = workdir / "src/bbtg/java"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "OrderSuspectedDefectIT.java").write_text(MARKED_CLASS)


@pytest.mark.docker
def test_req130_commit_with_a_marked_failing_class_needs_no_defect_permission(executor):
    """No request_action at all: the harness does not look for a permitted report_defect before committing."""
    _write_marked_class(executor.ctx.workdir)
    out = executor.call("request_commit", {"verify_command": ONLY_MARKED_FAIL, "message": "m"})
    assert out["committed"] is True and out["verified"] is True
    assert "src/bbtg/java/OrderSuspectedDefectIT.java" in committed_files(executor.ctx.workdir, out["commit"])


@pytest.mark.docker
def test_req130_refused_defect_report_changes_nothing_about_the_commit(executor_with_policy):
    """Under notify_only the report is refused, the person is told by the policy, and the commit goes through."""
    from tests.harness.conftest import SpyNotifier

    spy = SpyNotifier()
    executor = executor_with_policy(notifier=spy, actions={"default": "execute", "report_defect": "notify_only"})
    refused = executor.call("request_action", {"kind": "report_defect", "target": "POST /orders",
                                               "reason": "계약은 400, 대상은 500"})
    assert refused["permitted"] is False and refused["notified"] is True
    assert len(spy.sent) == 1 and "POST /orders" in spy.sent[0].body   # the person was told all the same
    _write_marked_class(executor.ctx.workdir)
    out = executor.call("request_commit", {"verify_command": ONLY_MARKED_FAIL, "message": "m"})
    assert out["committed"] is True and out["verified"] is True
    assert "src/bbtg/java/OrderSuspectedDefectIT.java" in committed_files(executor.ctx.workdir, out["commit"])


def test_req135_request_commit_tells_where_a_host_check_runs_its_second_time():
    """What the agent reads about request_commit matches REQ-135 and REQ-136, and nothing provisional is left."""
    from harness.tools.specs import SPEC_BY_NAME

    description = SPEC_BY_NAME["request_commit"].description
    assert "호스트의 새 임시 폴더" in description and "커밋 하나짜리 이력" in description
    assert "호스트의 의존성 캐시" in description             # the copy on the host is not as clean as a container
    assert "판단만 하는 메인 에이전트도" in description and "되돌려지고 커밋되지 않는다" in description
    assert "git은 어느 쪽이든 컨테이너 안에서 돈다" in description
    for provisional in ("아직", "하지 않고", "건너뛴", "하지 않은 사실"):
        assert provisional not in description, provisional


# What the automated security review of 18c3ae6 pointed at: the removal of the copy and a copy run that raises.

def test_req135_removing_the_copy_never_changes_rights_outside_it(tmp_path, host_temp):
    import os
    import stat

    from harness.sandbox import run_on_a_host_copy

    outside = tmp_path / "outside"
    outside.mkdir()
    os.chmod(outside, 0o500)
    temp_mode = stat.S_IMODE(os.stat(host_temp).st_mode)
    members = [*HISTORY, ("./sub", "dir", None), ("./sub/deep", "dir", None), ("./sub/deep/b.txt", "file", b"b"),
               ("./out", "link", str(outside))]
    try:
        with _archive_of(tmp_path, members).open("rb") as archive:
            done = run_on_a_host_copy(archive, 2, "chmod 000 sub/deep && chmod 000 sub && chmod 000 .", 10,
                                      keep_out=(tmp_path / "workdir",))
        assert done.exit_code == 0 and done.left_behind == "", done
        assert list(host_temp.iterdir()) == []
        assert stat.S_IMODE(os.stat(outside).st_mode) == 0o500          # the link was never followed
        assert stat.S_IMODE(os.stat(host_temp).st_mode) == temp_mode    # nor the folder the copy was made in
    finally:
        os.chmod(outside, 0o700)


def test_req135_a_copy_that_cannot_be_removed_is_told_and_not_raised(tmp_path, host_temp, monkeypatch):
    import shutil

    from harness import sandbox

    def failing(*_args, **_kwargs):
        raise RuntimeError("not an OSError")

    monkeypatch.setattr(sandbox.shutil, "rmtree", failing)
    try:
        with _archive_of(tmp_path, [*HISTORY, ("./a.txt", "file", b"a")]).open("rb") as archive:
            done = sandbox.run_on_a_host_copy(archive, 1, "true", 10, keep_out=(tmp_path / "workdir",))
        assert done.exit_code == 0 and "not an OSError" in done.left_behind, done
    finally:
        monkeypatch.undo()
        for left in host_temp.iterdir():
            shutil.rmtree(left)


@pytest.mark.docker
def test_req135_a_copy_run_that_raises_puts_a_judging_mains_change_back_and_commits_nothing(make_ctx, project_root,
                                                                                         fake_runtime, monkeypatch):
    from harness import sandbox

    main = executor_as(make_ctx, project_root, fake_runtime, "judge_only", host_commands=True, clean_run=True)
    workdir = main.ctx.workdir
    write_test(workdir, "a.txt", "x")
    before = head(workdir)

    def changing_then_raising(command, cwd, timeout_s=600, **kwargs):
        (workdir / "README.md").write_text("changed by the copy run\n")
        raise RuntimeError("the copy run broke")

    monkeypatch.setattr(sandbox, "run_on_host", changing_then_raising)
    out = main.call("request_commit", {"verify_command": "true", "message": "m", "where": "host"})
    assert out.get("committed") is not True and "the copy run broke" in out["error"], out
    assert (workdir / "README.md").read_text() == "# target\n"
    assert head(workdir) == before and staged(workdir) == ""


@pytest.mark.skipif(__import__("sys").platform != "darwin", reason="access control lists set with chmod +a: macOS")
def test_req135_a_copy_whose_folder_the_command_locked_with_an_acl_is_removed_or_told(tmp_path, host_temp):
    import subprocess

    from harness.sandbox import run_on_a_host_copy

    members = [*HISTORY, ("./sub", "dir", None), ("./sub/b.txt", "file", b"b")]
    try:
        with _archive_of(tmp_path, members).open("rb") as archive:
            done = run_on_a_host_copy(archive, 1, 'chmod +a "everyone deny list,search,delete_child" sub', 10,
                                      keep_out=(tmp_path / "workdir",))
        assert done.exit_code == 0, done
        # The folder cannot be opened, so its ACL cannot be taken off through a descriptor, and the harness does
        # not act on its name again (a link could be swapped in): the copy stays, and it is said where it is.
        left = list(host_temp.iterdir())
        assert left == [] or (len(left) == 1 and str(left[0]) in done.left_behind), done
    finally:
        for left in host_temp.iterdir():   # what a failed removal left, for this test's own folder only
            subprocess.run(["chmod", "-RN", str(left)], check=False)
            subprocess.run(["rm", "-rf", str(left)], check=False)


def test_req135_removing_the_copy_never_changes_a_file_the_command_hard_linked_into_it(tmp_path, host_temp):
    import os
    import shlex
    import stat

    from harness.sandbox import run_on_a_host_copy

    outside = tmp_path / "outside.txt"
    outside.write_text("keep me")
    os.chmod(outside, 0o444)
    command = f"ln {shlex.quote(str(outside))} planted && mkdir locked && ln planted locked/again && chmod 000 locked"
    try:
        with _archive_of(tmp_path, [*HISTORY, ("./a.txt", "file", b"a")]).open("rb") as archive:
            done = run_on_a_host_copy(archive, 1, command, 10, keep_out=(tmp_path / "workdir",))
        assert done.exit_code == 0, done
        assert stat.S_IMODE(os.lstat(outside).st_mode) == 0o444 and outside.read_text() == "keep me"
        assert list(host_temp.iterdir()) == [] and done.left_behind == ""
    finally:
        os.chmod(outside, 0o644)


@pytest.mark.skipif(__import__("sys").platform != "darwin", reason="file flags set with chflags: macOS")
def test_req135_an_unchangeable_file_hard_linked_into_the_copy_keeps_its_flag_and_the_copy_is_told(tmp_path,
                                                                                                  host_temp):
    import os
    import shlex
    import shutil
    import stat

    from harness.sandbox import run_on_a_host_copy

    outside = tmp_path / "outside.txt"
    outside.write_text("keep me")
    # macOS does not hard-link a file already marked unchangeable: the command links it first, then marks it
    command = f"ln {shlex.quote(str(outside))} planted && chflags uchg planted"
    try:
        with _archive_of(tmp_path, [*HISTORY, ("./a.txt", "file", b"a")]).open("rb") as archive:
            done = run_on_a_host_copy(archive, 1, command, 10, keep_out=(tmp_path / "workdir",))
        assert done.exit_code == 0, done
        assert os.lstat(outside).st_flags & stat.UF_IMMUTABLE and outside.read_text() == "keep me"
        assert done.left_behind != ""                       # the copy could not go: it is said, so nothing is committed
    finally:
        os.chflags(outside, 0)
        for left in host_temp.iterdir():   # this test's own leftover only
            for root, _folders, names in os.walk(left):
                for name in names:
                    os.chflags(os.path.join(root, name), 0, follow_symlinks=False)
            shutil.rmtree(left)


# --- fix round 1 of 16c-3: removal under SIGTERM, a copy left behind, the guard of links, the check-then-change race

def test_req135_a_sigterm_during_the_removal_finishes_the_removal_and_then_reaches_the_caller(tmp_path, host_temp,
                                                                                            monkeypatch):
    import os
    import signal

    from evaluator.procgroup import Terminated
    from harness import sandbox

    class NotCaught(Exception):
        pass

    def not_caught(_number, _frame):   # only seen if nobody took SIGTERM over
        raise NotCaught()

    real_rmtree = sandbox.shutil.rmtree
    calls = []

    def terminated_while_removing(path, *args, **kwargs):
        calls.append(path)
        if len(calls) == 1:
            os.kill(os.getpid(), signal.SIGTERM)   # arrives while the removal runs
        return real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(sandbox.shutil, "rmtree", terminated_while_removing)
    previous = signal.signal(signal.SIGTERM, not_caught)
    try:
        with _archive_of(tmp_path, [*HISTORY, ("./a.txt", "file", b"a")]).open("rb") as archive:
            with pytest.raises(Terminated):
                sandbox.run_on_a_host_copy(archive, 1, "true", 10, keep_out=(tmp_path / "workdir",))
    finally:
        signal.signal(signal.SIGTERM, previous)
    assert calls and list(host_temp.iterdir()) == []


def test_req135_a_copy_left_behind_is_told_also_when_the_run_raises(tmp_path, host_temp, monkeypatch):
    import shutil

    from harness import sandbox

    def broken(*_args, **_kwargs):
        raise RuntimeError("the run broke")

    def not_removing(*_args, **_kwargs):
        raise RuntimeError("cannot remove")

    monkeypatch.setattr(sandbox, "run_on_host", broken)
    monkeypatch.setattr(sandbox.shutil, "rmtree", not_removing)
    try:
        with _archive_of(tmp_path, [*HISTORY, ("./a.txt", "file", b"a")]).open("rb") as archive:
            with pytest.raises(RuntimeError, match="the run broke") as raised:
                sandbox.run_on_a_host_copy(archive, 1, "true", 10, keep_out=(tmp_path / "workdir",))
        [left] = list(host_temp.iterdir())
        assert str(left) in raised.value.bbtg_left_behind and "cannot remove" in raised.value.bbtg_left_behind
        assert any(str(left) in note for note in raised.value.__notes__)
    finally:
        monkeypatch.undo()
        for left in host_temp.iterdir():
            shutil.rmtree(left)


@pytest.mark.docker
def test_req135_a_copy_that_could_not_be_removed_blocks_the_commit(make_ctx, project_root, fake_runtime, monkeypatch):
    from harness.sandbox import CommandResult
    from harness.tools import executor as module

    left = "/tmp/bbtg-clean-copy-planted: it is still there"
    monkeypatch.setattr(module, "run_on_a_host_copy",
                        lambda *args, **kwargs: CommandResult(0, "", False, False, left_behind=left))
    main = executor_as(make_ctx, project_root, fake_runtime, "judge_and_work", host_commands=True, clean_run=True)
    workdir = main.ctx.workdir
    write_test(workdir, "a.txt", "x")
    before = head(workdir)
    out = main.call("request_commit", {"verify_command": "true", "message": "m", "where": "host"})
    assert out["committed"] is False and left in out["error"], out
    assert head(workdir) == before and staged(workdir) == ""


def _pass_through(member, _path):
    return member


@pytest.mark.parametrize("case", ["through a link", "through a chain of links", "over a link"])
def test_req135_the_copy_refuses_a_path_through_a_link_without_the_stdlib_filter(case, tmp_path, host_temp,
                                                                                 monkeypatch):
    """The guard holds on its own: tarfile.tar_filter (realpath) had bypasses before Python 3.12.11."""
    import tarfile

    from harness.sandbox import run_on_a_host_copy

    monkeypatch.setattr(tarfile, "tar_filter", _pass_through)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "victim.txt").write_text("keep")
    members = {
        "through a link": [("./out", "link", str(outside)), ("./out/planted.txt", "file", b"x")],
        "through a chain of links": [("./a", "link", "b"), ("./b", "link", str(outside)),
                                     ("./a/planted.txt", "file", b"x")],
        "over a link": [("./victim.txt", "link", str(outside / "victim.txt")), ("./victim.txt", "file", b"x")],
    }[case]
    marker = tmp_path / "command-ran"
    with _archive_of(tmp_path, [*HISTORY, *members]).open("rb") as archive:
        done = run_on_a_host_copy(archive, 2, f"touch {marker}", 10, keep_out=(tmp_path / "workdir",))
    assert done.setup_failed is True and not marker.exists(), done
    assert sorted(path.name for path in outside.iterdir()) == ["victim.txt"]
    assert (outside / "victim.txt").read_text() == "keep"
    assert list(host_temp.iterdir()) == []


@pytest.mark.skipif(__import__("sys").platform != "darwin", reason="flags and access control lists: macOS")
def test_req135_a_folder_swapped_for_a_link_between_check_and_change_changes_nothing_outside(tmp_path, host_temp,
                                                                                           monkeypatch):
    import os
    import stat
    import subprocess

    from harness import sandbox

    outside = tmp_path / "outside"
    outside.mkdir()
    subprocess.run(["chmod", "+a", "everyone deny delete", str(outside)], check=True)
    os.chflags(outside, stat.UF_NODUMP)
    os.chmod(outside, 0o500)
    acl_before = subprocess.run(["ls", "-led", str(outside)], capture_output=True, text=True).stdout.split("\n", 1)[1]
    real_check = sandbox._lstat_at
    swapped = []

    # Between the check and the change a folder becomes a link to outside: sub on the first try, and the folder it
    # was moved to on the second try (the one that also takes access control lists off).
    moved_to = {"sub": "sub-moved", "sub-moved": "sub-moved-again"}

    def swapping(parent_fd, name):
        checked = real_check(parent_fd, name)
        if name in moved_to and name not in swapped:
            os.rename(name, moved_to[name], src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
            os.symlink(outside, name, dir_fd=parent_fd)
            swapped.append(name)
        return checked

    monkeypatch.setattr(sandbox, "_lstat_at", swapping)
    try:
        members = [*HISTORY, ("./sub", "dir", None), ("./sub/b.txt", "file", b"b")]
        with _archive_of(tmp_path, members).open("rb") as archive:
            done = sandbox.run_on_a_host_copy(archive, 1, "chmod 000 sub", 10, keep_out=(tmp_path / "workdir",))
        assert swapped == ["sub", "sub-moved"] and done.exit_code == 0, done
        info = os.lstat(outside)
        assert stat.S_IMODE(info.st_mode) == 0o500 and info.st_flags == stat.UF_NODUMP
        assert subprocess.run(["ls", "-led", str(outside)], capture_output=True, text=True).stdout.split("\n", 1)[1] \
            == acl_before and "deny delete" in acl_before
        assert list(host_temp.iterdir()) == [] or done.left_behind
    finally:
        os.chflags(outside, 0)
        os.chmod(outside, 0o700)
        subprocess.run(["chmod", "-N", str(outside)], check=False)
        for left in host_temp.iterdir():
            subprocess.run(["chmod", "-RN", str(left)], check=False)
            subprocess.run(["chmod", "-R", "u+rwx", str(left)], check=False)
            subprocess.run(["rm", "-rf", str(left)], check=False)


# --- fix round 2 of 16c-3: the copy is found again by its run, from the main harness process ------------------------

def _leave_a_copy(tmp_path, run_id, registry, monkeypatch=None):
    """Runs a copy the way a tool server that is killed would: the removal never happens."""
    from harness import sandbox

    real = sandbox._remove_copy
    sandbox._remove_copy = lambda folder: None
    try:
        with _archive_of(tmp_path, [*HISTORY, ("./a.txt", "file", b"a")]).open("rb") as archive:
            return sandbox.run_on_a_host_copy(archive, 1, "true", 10, keep_out=(tmp_path / "workdir",),
                                              run_id=run_id, registry=registry)
    finally:
        sandbox._remove_copy = real


def test_req135_a_copy_left_by_a_tool_server_on_a_worker_thread_is_removed_at_the_end_of_the_run(tmp_path,
                                                                                                host_temp):
    import threading

    import anyio
    import anyio.to_thread

    from harness import sandbox

    registry = sandbox.host_copy_registry(tmp_path / "state")
    seen = {}

    def tool_call():   # as harness/runtime/mcp_server.py runs executor.call
        seen["main thread"] = threading.current_thread() is threading.main_thread()
        return _leave_a_copy(tmp_path, "run-abc12345", registry)

    async def serve():
        return await anyio.to_thread.run_sync(tool_call)

    anyio.run(serve)
    assert seen["main thread"] is False
    [left] = list(host_temp.iterdir())
    assert left.name.startswith("bbtg-clean-copy-run-abc12345-") and left.is_dir()
    assert sandbox.remove_host_copies_for_run("run-abc12345", registry) == []
    assert list(host_temp.iterdir()) == [] and list(registry.iterdir()) == []


@pytest.mark.parametrize("ending", ["returns", "Terminated", "KeyboardInterrupt"])
def test_req135_the_end_of_a_run_removes_its_own_copies_and_no_one_elses(ending, make_ctx, fake_runtime, tmp_path,
                                                                        host_temp):
    from evaluator.procgroup import Terminated
    from harness import sandbox
    from harness.entry import run

    ctx = make_ctx()
    others = [host_temp / "bbtg-clean-copy-other-run-abcdefgh", host_temp / f"bbtg-clean-copy-{ctx.run_id}-b-abcdefgh"]

    def session(tools, message):
        _leave_a_copy(tmp_path, ctx.run_id, sandbox.host_copy_registry(ctx.state_dir))
        for other in others:   # another run's copy; one whose run id only starts like this one's
            other.mkdir()
            (other / "kept.txt").write_text("kept")
        if ending == "Terminated":
            raise Terminated("SIGTERM")
        if ending == "KeyboardInterrupt":
            raise KeyboardInterrupt
        return "done"

    record = run(ctx, fake_runtime([session]))
    assert sorted(path.name for path in host_temp.iterdir()) == sorted(other.name for other in others)
    assert all((other / "kept.txt").read_text() == "kept" for other in others)
    assert record["host_copies_left_behind"] == []
    assert record["stop_reason"] == ("completed" if ending == "returns" else "interrupted")


def test_req135_a_copy_that_cannot_be_removed_at_the_end_of_the_run_is_named_in_the_run_record(make_ctx,
                                                                                              fake_runtime, tmp_path,
                                                                                              host_temp, monkeypatch):
    import shutil

    from harness import sandbox
    from harness.entry import run

    ctx = make_ctx()

    def session(tools, message):
        _leave_a_copy(tmp_path, ctx.run_id, sandbox.host_copy_registry(ctx.state_dir))
        monkeypatch.setattr(sandbox, "_remove_copy", lambda folder: "a process still writes into it")
        return "done"

    record = run(ctx, fake_runtime([session]))
    monkeypatch.undo()
    [left] = list(host_temp.iterdir())
    try:
        [told] = record["host_copies_left_behind"]
        assert str(left) in told and "a process still writes into it" in told
        written = __import__("json").loads((ctx.state_dir / "runs" / f"{ctx.run_id}.json").read_text())
        assert written["host_copies_left_behind"] == record["host_copies_left_behind"]
    finally:
        shutil.rmtree(left)


def test_req135_the_end_of_a_run_follows_no_link_and_removes_nothing_that_is_not_a_copy_folder(tmp_path, host_temp):
    import os

    from harness import sandbox

    run_id = "run-abc12345"
    registry = sandbox.host_copy_registry(tmp_path / "state")
    registry.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "victim.txt").write_text("keep")
    link = host_temp / f"bbtg-clean-copy-{run_id}-aaaaaaaa"
    os.symlink(outside, link)
    plain = host_temp / f"bbtg-clean-copy-{run_id}-bbbbbbbb"
    plain.write_text("a file")
    forged = tmp_path / "not-a-copy"
    forged.mkdir()
    for number, path in enumerate((link, plain, forged)):   # entries as if the tool had written them
        (registry / f"forged-{number}.path").write_text(str(path))
    told = sandbox.remove_host_copies_for_run(run_id, registry)
    assert link.is_symlink() and plain.read_text() == "a file" and forged.is_dir()
    assert (outside / "victim.txt").read_text() == "keep"
    assert any(str(link) in line and "not a folder" in line for line in told)
    assert any(str(plain) in line and "not a folder" in line for line in told)
    assert any(str(forged) in line and "not a copy of this run" in line for line in told)


@pytest.mark.skipif(__import__("sys").platform != "darwin", reason="file flags set with chflags: macOS")
def test_req135_a_flag_child_that_fails_does_not_keep_the_rest_of_the_removal_from_being_tried(tmp_path, host_temp,
                                                                                             monkeypatch):
    import subprocess

    from harness import sandbox

    real_run = subprocess.run

    def failing_child(argv, *args, **kwargs):
        if argv and argv[0] in ("/usr/bin/chflags", "/bin/chmod"):
            raise subprocess.TimeoutExpired(argv, 60)
        return real_run(argv, *args, **kwargs)

    monkeypatch.setattr(sandbox.subprocess, "run", failing_child)
    members = [*HISTORY, ("./sub", "dir", None), ("./sub/b.txt", "file", b"b")]
    with _archive_of(tmp_path, members).open("rb") as archive:
        done = sandbox.run_on_a_host_copy(archive, 1, "chflags nodump sub", 10, keep_out=(tmp_path / "workdir",))
    assert done.exit_code == 0 and done.left_behind == "", done
    assert list(host_temp.iterdir()) == []


# --- fix round 3 of 16c-3: a sweep that never raises, tries every copy once, and runs whatever the containers do --

def test_req135_the_sweep_tells_entries_it_cannot_read_and_still_removes_the_others(tmp_path, host_temp):
    import os
    import threading

    from harness import sandbox

    run_id = "run-abc12345"
    registry = sandbox.host_copy_registry(tmp_path / "state")
    _leave_a_copy(tmp_path, run_id, registry)
    (registry / "a-undecodable.path").write_bytes(b"\xff\xfe")
    (registry / "b-oversized.path").write_text("/" + "x" * 5000)
    fifo = registry / "c-fifo.path"
    os.mkfifo(fifo)
    told = []
    sweep = threading.Thread(target=lambda: told.extend(sandbox.remove_host_copies_for_run(run_id, registry)),
                             daemon=True)
    sweep.start()
    sweep.join(20)
    try:
        assert not sweep.is_alive(), "the sweep hangs on the FIFO"
        assert list(host_temp.iterdir()) == []                          # the good entry's copy is gone
        for name in ("a-undecodable", "b-oversized", "c-fifo"):
            assert any(name in line for line in told), (name, told)
    finally:
        try:   # lets a sweep that blocked on opening the FIFO go
            os.close(os.open(fifo, os.O_WRONLY | os.O_NONBLOCK))
        except OSError:
            pass


def test_req135_an_entry_that_vanishes_during_the_sweep_does_not_hide_the_others(tmp_path, host_temp, monkeypatch):
    from harness import sandbox

    run_id = "run-abc12345"
    registry = sandbox.host_copy_registry(tmp_path / "state")
    vanishing = registry / "0-first.path"
    registry.mkdir(parents=True)
    vanishing.write_text(str(host_temp / f"bbtg-clean-copy-{run_id}-zzzzzzzz"))
    _leave_a_copy(tmp_path, run_id, registry)   # listed under a later name
    real_read = sandbox._read_entry

    def read(entry):
        if entry.name == vanishing.name:
            entry.unlink()   # the tool's own end takes it off the list just now
        return real_read(entry)

    monkeypatch.setattr(sandbox, "_read_entry", read)
    # the copy is not in this process's temporary folder under its name: only the list can find it
    monkeypatch.setattr(sandbox, "_is_copy_of", lambda name, rid: name.startswith(f"bbtg-clean-copy-{rid}-"))
    monkeypatch.setattr(sandbox.os, "listdir", _listdir_without_the_temporary_folder(host_temp))
    assert sandbox.remove_host_copies_for_run(run_id, registry) == []
    assert list(host_temp.iterdir()) == []


def _listdir_without_the_temporary_folder(folder):
    import os

    real = os.listdir

    def listdir(path="."):
        return [] if os.path.realpath(path) == os.path.realpath(folder) else real(path)
    return listdir


def test_req135_a_copy_found_by_both_sources_through_a_linked_temporary_folder_is_tried_once(tmp_path, host_temp,
                                                                                            monkeypatch):
    import os
    import tempfile

    from harness import sandbox

    run_id = "run-abc12345"
    linked = tmp_path / "temp-through-a-link"
    os.symlink(host_temp, linked)   # as /var is a link to /private/var on macOS
    monkeypatch.setattr(tempfile, "tempdir", str(linked))
    registry = sandbox.host_copy_registry(tmp_path / "state")
    _leave_a_copy(tmp_path, run_id, registry)
    tries = []

    def holding(folder):
        tries.append(folder)
        return "a process still writes into it"

    monkeypatch.setattr(sandbox, "_remove_copy", holding)
    told = sandbox.remove_host_copies_for_run(run_id, registry)
    monkeypatch.undo()
    for left in host_temp.iterdir():
        __import__("shutil").rmtree(left)
    assert len(tries) == 1 and len(told) == 1, (tries, told)


def test_req135_a_failure_to_remove_the_containers_does_not_keep_the_copies_or_the_record(make_ctx, fake_runtime,
                                                                                         tmp_path, host_temp,
                                                                                         monkeypatch):
    from harness import entry as entry_module
    from harness import sandbox

    ctx = make_ctx()

    def session(tools, message):
        _leave_a_copy(tmp_path, ctx.run_id, sandbox.host_copy_registry(ctx.state_dir))
        return "done"

    def no_docker(run_id):
        raise FileNotFoundError("docker")

    monkeypatch.setattr(entry_module.Sandbox, "remove_for_run", staticmethod(no_docker))
    record = entry_module.run(ctx, fake_runtime([session]))
    assert list(host_temp.iterdir()) == []
    assert record["stop_reason"] == "completed" and "FileNotFoundError" in record["cleanup_error"]
    written = __import__("json").loads((ctx.state_dir / "runs" / f"{ctx.run_id}.json").read_text())
    assert "FileNotFoundError" in written["cleanup_error"]


def test_req135_an_unreadable_entry_does_not_cost_the_run_its_record(make_ctx, fake_runtime, tmp_path, host_temp):
    from harness import sandbox
    from harness.entry import run

    ctx = make_ctx()

    def session(tools, message):
        registry = sandbox.host_copy_registry(ctx.state_dir)
        _leave_a_copy(tmp_path, ctx.run_id, registry)
        (registry / "broken.path").write_bytes(b"\xff\xfe")
        return "done"

    record = run(ctx, fake_runtime([session]))
    assert list(host_temp.iterdir()) == []
    assert any("broken.path" in line for line in record["host_copies_left_behind"])


# --- fix round 4 of 16c-3: a stop signal during the cleanup and the record of the run --------------------------------

@pytest.mark.parametrize("where", ["removing containers", "removing copies", "writing the record"])
@pytest.mark.parametrize("first", ["SIGTERM", "SIGHUP", "SIGINT"])
def test_req138_a_stop_signal_during_the_cleanup_of_the_run_is_held_back_until_the_record_is_written(
        first, where, make_ctx, fake_runtime, tmp_path, host_temp, monkeypatch):
    import json
    import os
    import signal

    from evaluator.procgroup import Terminated
    from harness import entry as entry_module
    from harness import sandbox
    from harness.cli import stop_signals_raise

    ctx = make_ctx()
    sent: list[str] = []

    def send(name):
        sent.append(name)
        os.kill(os.getpid(), getattr(signal, name))

    def session(tools, message):
        _leave_a_copy(tmp_path, ctx.run_id, sandbox.host_copy_registry(ctx.state_dir))
        return "done"

    def removing_containers(run_id):
        if where == "removing containers":
            send(first)

    real_open_up = sandbox._open_up_folders
    second = []

    def removing_copies(folder, clear_acls):   # inside the removal's own holding back of signals
        if not second:
            if where == "removing copies":
                send(first)
            second.append("SIGTERM")
            send("SIGTERM")   # a second signal, also held back
        return real_open_up(folder, clear_acls)

    real_write = entry_module.RecordStore.write_run

    def writing(store, record):
        if where == "writing the record" and record.get("ended_at") and len(sent) < 2:
            send(first)
        return real_write(store, record)

    monkeypatch.setattr(entry_module.Sandbox, "remove_for_run", staticmethod(removing_containers))
    monkeypatch.setattr(sandbox, "_open_up_folders", removing_copies)
    monkeypatch.setattr(entry_module.RecordStore, "write_run", writing)
    previous_interrupt = signal.signal(signal.SIGINT, signal.default_int_handler)
    try:
        # as harness/cli.py runs a run: SIGTERM and SIGHUP raise Terminated, SIGINT raises KeyboardInterrupt
        with stop_signals_raise(), pytest.raises((Terminated, KeyboardInterrupt)) as raised:
            entry_module.run(ctx, fake_runtime([session]))
    finally:
        signal.signal(signal.SIGINT, previous_interrupt)
    assert len(sent) == 2
    # the first signal held back reaches the caller as it would have without the holding back, once all is done
    assert raised.type is (KeyboardInterrupt if sent[0] == "SIGINT" else Terminated)
    assert list(host_temp.iterdir()) == []   # the sweep was not cut
    written = json.loads((ctx.state_dir / "runs" / f"{ctx.run_id}.json").read_text())
    assert written["stop_reason"] == "completed"   # the session had ended on its own
    assert written["host_copies_left_behind"] == [] and written["ended_at"]
    assert written["signals_held_back"] == sent   # neither signal is lost silently



# --- fix round 5 of 16c-3: a Docker that does not answer does not keep the run from its sweep and its record ------

def test_req138_a_docker_that_hangs_while_the_containers_are_removed_is_given_up_after_its_time_cap(
        make_ctx, fake_runtime, tmp_path, host_temp, monkeypatch):
    import os
    import signal
    import time

    from harness import entry as entry_module
    from harness import sandbox

    ctx = make_ctx()
    fake_bin, pids = tmp_path / "fake-bin", tmp_path / "docker-pids"
    fake_bin.mkdir()
    docker = fake_bin / "docker"
    docker.write_text(f"#!/bin/sh\necho $$ >> {pids}\nexec sleep 300\n")   # one process: the pid is the sleep's
    docker.chmod(0o755)

    def session(tools, message):
        _leave_a_copy(tmp_path, ctx.run_id, sandbox.host_copy_registry(ctx.state_dir))
        monkeypatch.setenv("PATH", f"{fake_bin}{os.pathsep}{os.environ['PATH']}")   # only for the cleanup
        return "done"

    monkeypatch.setattr(sandbox, "DOCKER_CLEANUP_TIMEOUT_S", 1)
    started = time.monotonic()
    try:
        record = entry_module.run(ctx, fake_runtime([session]))
        elapsed = time.monotonic() - started
    finally:
        for pid in map(int, pids.read_text().split() if pids.exists() else []):
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
    assert elapsed < 1 + 10, elapsed   # the cap and a margin; never the stand-in's 300 seconds
    assert list(host_temp.iterdir()) == []   # the sweep ran
    assert record["stop_reason"] == "completed" and record["host_copies_left_behind"] == []
    assert "did not answer within 1 s" in record["cleanup_error"], record["cleanup_error"]
