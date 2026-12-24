import pytest

from tests.harness.conftest import git, write_policy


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


def test_host_verification_of_a_judging_main_is_refused_before_anything_runs(make_ctx, project_root, fake_runtime,
                                                                            monkeypatch):
    """Until REQ-136: its check runs in the working container only, which must not be recorded as host."""
    from harness.context import MAIN_AGENT
    from harness.sandbox import Sandbox
    from harness.tools.executor import build_executor

    write_policy(project_root, agent={"main_role": "judge_only", "skill_exposure": "delegate"}, host_commands=True)
    sent = spy_on_host(monkeypatch)
    ran = []
    monkeypatch.setattr(Sandbox, "exec", lambda self, command, timeout_s=600: ran.append(command))
    executor = build_executor(make_ctx(), MAIN_AGENT, fake_runtime([]))
    before = head(executor.ctx.workdir)
    out = executor.call("request_commit", {"verify_command": "touch made-by-check", "message": "m", "where": "host"})
    assert out["ok"] is False and "host" in out["error"] and "not" in out["error"]
    assert sent == [] and ran == []
    assert head(executor.ctx.workdir) == before and not (executor.ctx.workdir / "made-by-check").exists()


@pytest.mark.docker
def test_clean_run_is_skipped_and_said_for_a_verification_on_the_host(executor_with_policy, monkeypatch):
    """Until REQ-135: the clean container has no Docker, so a check meant for the host is not run there."""
    from harness.tools import executor as module

    copies = []
    monkeypatch.setattr(module, "run_on_a_copy", lambda *args, **kwargs: copies.append(args))
    executor = executor_with_policy(host_commands=True, clean_run=True)
    workdir = executor.ctx.workdir
    (workdir / "a.txt").write_text("x")
    out = executor.call("request_commit", {"verify_command": "test ! -e /.dockerenv", "message": "m",
                                           "where": "host"})
    assert out["committed"] is True and out["verified"] is True and out["commit"] == head(workdir)
    assert copies == []
    assert "skipped" in out["clean_run_skipped"] and "host" in out["clean_run_skipped"]
    # a check in the container still gets its clean run, and the result says nothing was skipped
    (workdir / "b.txt").write_text("y")
    monkeypatch.setattr(module, "run_on_a_copy", lambda *args, **kwargs: (copies.append(args), _passed())[1])
    out = executor.call("request_commit", {"verify_command": "true", "message": "m"})
    assert out["committed"] is True and len(copies) == 1 and "clean_run_skipped" not in out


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
    (workdir / "FooIT.java").write_text("class FooIT {}")
    out = executor.call("request_commit", {
        # .bbtg is there in the second run only: the records are placed after the first one
        "verify_command": "cd /work && test -f FooIT.java && git log --oneline | grep -q . "
                          "&& { [ \"$(git log -1 --format=%s)\" != state ] || test -d .bbtg; }",
        "message": "m"})
    assert out["committed"] is True and out["verified"] is True and "FooIT.java" in out["files"]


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
    (executor.ctx.workdir / "FooIT.java").write_text("class FooIT {}")
    out = executor.call("request_commit", {"verify_command": "test -f /work/FooIT.java", "message": "m"})
    assert out["committed"] is True
    assert len(calls) == 1 and calls[0][0] > 0 and calls[0][1] >= 1 and calls[0][2] == "test -f /work/FooIT.java"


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
    (executor.ctx.workdir / "FooIT.java").write_text("class FooIT {}")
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
    (workdir / "FooIT.java").write_text("class FooIT {}" * 2000)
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
    (workdir / "BarIT.java").write_text("class BarIT {}")
    # In the clean container (one commit) every part must hold: nothing of the host attached, the
    # ignored file nowhere, the staged file there, and a file the attributes would keep out of an
    # archive there as well, since it is in the commit.
    probe = ("if [ \"$(git -C /work rev-list --count HEAD)\" = 1 ]; then "
             "test ! -e /src && ! find / -xdev -name prebuilt.jar 2>/dev/null | grep -q . "
             "&& test -f /work/BarIT.java && test -f /work/docs/contract.md; else true; fi")
    out = executor.call("request_commit", {"verify_command": probe, "message": "m"})
    assert out["committed"] is True, out
    (workdir / "BazIT.java").write_text("class BazIT {}")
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
    (workdir / "FooIT.java").write_text("class FooIT {}")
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
    refusal = executor._clean_run("true")
    assert refusal["committed"] is False and "time limit" in refusal["error"]


@pytest.mark.docker
def test_req107_check_that_leans_on_what_the_work_left_in_the_container_is_refused(executor_with_policy):
    """A dependency cache, an installed tool, a running service: none of it is in a clean container."""
    executor = executor_with_policy(clean_run=True)
    workdir = executor.ctx.workdir
    (workdir / "FooIT.java").write_text("class FooIT {}")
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
    (workdir / "FooIT.java").write_text("class FooIT {}")
    out = executor.call("request_commit", {"verify_command": "test -f /work/build/prebuilt.jar", "message": "m"})
    assert out["committed"] is False and "clean container" in out["error"]


@pytest.mark.docker
def test_req107_what_the_clean_run_writes_does_not_reach_the_working_folder(executor_with_policy):
    executor = executor_with_policy(clean_run=True)
    workdir = executor.ctx.workdir
    (workdir / ".gitignore").write_text("out/\n")
    (workdir / "FooIT.java").write_text("class FooIT {}")
    out = executor.call("request_commit", {
        "verify_command": "cd /work && mkdir -p out && echo run >> out/runs.txt; true",
        "message": "m"})
    assert out["committed"] is True
    assert (workdir / "out/runs.txt").read_text().count("run") == 1   # written once: by the first run only


@pytest.mark.docker
def test_req107_clean_run_can_be_switched_off(executor_with_policy):
    executor = executor_with_policy(clean_run=False)
    executor.call("run_command", {"command": "echo x > /root/only-here"})
    (executor.ctx.workdir / "FooIT.java").write_text("class FooIT {}")
    out = executor.call("request_commit", {"verify_command": "test -f /root/only-here", "message": "m"})
    assert out["committed"] is True


# --- REQ-130: a defect is always reported and nothing waits for the answer ---------------------

MARKED_CLASS = '''import org.junit.jupiter.api.Tag;
import org.junit.jupiter.api.Test;

// bbtg-eval:known-defect 계약은 400을 정했는데 대상은 500을 돌려준다
@Tag("known-defect")
class OrderKnownDefectIT {
    @Test
    void rejectsMissingUser() { throw new AssertionError("expected 400 but was 500"); }
}
'''
# Stands for a test command whose only failures are in the marked class: it ends with 0.
ONLY_MARKED_FAIL = "test -f /work/src/test/java/OrderKnownDefectIT.java"


def _write_marked_class(workdir):
    folder = workdir / "src/test/java"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "OrderKnownDefectIT.java").write_text(MARKED_CLASS)


@pytest.mark.docker
def test_req130_commit_with_a_marked_failing_class_needs_no_defect_permission(executor):
    """No request_action at all: the harness does not look for a permitted report_defect before committing."""
    _write_marked_class(executor.ctx.workdir)
    out = executor.call("request_commit", {"verify_command": ONLY_MARKED_FAIL, "message": "m"})
    assert out["committed"] is True and out["verified"] is True
    assert "src/test/java/OrderKnownDefectIT.java" in committed_files(executor.ctx.workdir, out["commit"])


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
    assert "src/test/java/OrderKnownDefectIT.java" in committed_files(executor.ctx.workdir, out["commit"])
