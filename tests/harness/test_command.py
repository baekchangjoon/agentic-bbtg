import os
import sysconfig
import time
from pathlib import Path

import pytest

from harness.entry import run
from tests.harness.conftest import docker_ps


@pytest.mark.docker
def test_req008_runs_in_container_host_denied(executor):
    (executor.ctx.workdir / "marker.txt").write_text("from-host")
    out = executor.call(
        "run_command",
        {"command": "pwd && cat marker.txt && (test ! -S /var/run/docker.sock && echo nosock)"},
    )
    assert out["ok"] and out["exit_code"] == 0
    assert "/work" in out["output"] and "from-host" in out["output"] and "nosock" in out["output"]
    denied = executor.call("run_command", {"command": "pwd", "where": "host"})
    assert denied["ok"] is False and "host" in denied["error"]


@pytest.mark.docker
def test_req008_container_persists_between_calls(executor):
    executor.call("run_command", {"command": "nohup sleep 300 >/dev/null 2>&1 & echo started"})
    out = executor.call("run_command", {"command": "pgrep -f 'sleep 300' >/dev/null && echo alive"})
    assert "alive" in out["output"]
    assert executor.call("run_command", {"command": "exit 7"})["exit_code"] == 7


def test_req009_host_allowed_when_enabled(executor_with_policy):
    executor = executor_with_policy(host_commands=True)
    out = executor.call("run_command", {"command": "pwd", "where": "host"})
    assert out["ok"] and str(executor.ctx.workdir.resolve()) in out["output"]


@pytest.mark.docker
def test_long_output_truncated_and_timeout_reported(executor):
    out = executor.call("run_command", {"command": "yes x | head -c 200000"})
    assert out["truncated"] is True and len(out["output"]) <= 20000
    out = executor.call("run_command", {"command": "sleep 30", "timeout_s": 1})
    assert out["timed_out"] is True


@pytest.mark.docker
def test_req138_the_runs_container_is_removed_on_error_and_interrupt(make_ctx, fake_runtime):
    def interrupted(tools, message):
        assert tools.call("run_command", {"command": "true"})["ok"]
        raise KeyboardInterrupt

    ctx = make_ctx()
    record = run(ctx, fake_runtime([interrupted]))
    assert record["stop_reason"] == "interrupted"
    assert docker_ps(f"bbtg-run={ctx.run_id}") == []


@pytest.mark.docker
def test_req033_container_removed_after_error_and_after_limit_stop(make_ctx, fake_runtime, project_root):
    from tests.harness.conftest import write_policy

    def failing(tools, message):
        assert tools.call("run_command", {"command": "true"})["ok"]
        raise RuntimeError("boom")

    ctx = make_ctx()
    assert run(ctx, fake_runtime([failing]))["stop_reason"] == "error"
    assert docker_ps(f"bbtg-run={ctx.run_id}") == []

    write_policy(project_root, limits={"max_sessions": 1})

    def limited(tools, message):
        assert tools.call("run_command", {"command": "true"})["ok"]
        assert tools.call("delegate", {"mode": "session", "task": "x"})["stopped"] is True
        return "done"

    ctx = make_ctx()
    assert run(ctx, fake_runtime([limited]))["stop_reason"] == "limit:max_sessions"
    assert docker_ps(f"bbtg-run={ctx.run_id}") == []


@pytest.mark.docker
def test_command_that_empties_tmp_still_returns_its_result(executor):
    out = executor.call("run_command", {"command": "echo before; rm -rf /tmp/* /tmp/.[!.]* ; exit 3"})
    assert out["ok"] is True and out["exit_code"] == 3


@pytest.mark.docker
def test_req098_policy_mounts_are_attached_to_the_container(executor_with_policy, tmp_path):
    shared, seed = tmp_path / "shared", tmp_path / "seed"
    shared.mkdir()
    seed.mkdir()
    (seed / "given.txt").write_text("from-host")
    executor = executor_with_policy(mounts=[
        {"host": str(shared), "container": "/root/.m2"},
        {"host": str(seed), "container": "/seed", "read_only": True},
    ])
    out = executor.call("run_command", {"command": "echo kept > /root/.m2/made.txt && cat /seed/given.txt"})
    assert out["exit_code"] == 0 and "from-host" in out["output"]
    assert (shared / "made.txt").read_text().strip() == "kept"
    refused = executor.call("run_command", {"command": "echo x > /seed/new.txt"})
    assert refused["exit_code"] != 0 and not (seed / "new.txt").exists()


def _pid_exists(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _scripts_bbtg_eval() -> str:
    return str(Path(sysconfig.get_path("scripts")) / "bbtg-eval")


def test_req073_host_command_finds_evaluator(executor_with_policy, tmp_path, monkeypatch):
    executor = executor_with_policy(host_commands=True)
    assert Path(sysconfig.get_path("scripts"), "bbtg-eval").exists()
    # an ordinary profile-less login shell
    home = tmp_path / "plain-home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    out = executor.call("run_command", {"command": "command -v bbtg-eval", "where": "host"})
    assert out["ok"] and out["exit_code"] == 0 and out["output"].strip() == _scripts_bbtg_eval()
    # a login shell whose profile rebuilds PATH without the tool folder
    profile_home = tmp_path / "profile-home"
    profile_home.mkdir()
    (profile_home / ".bash_profile").write_text("PATH=/usr/bin:/bin\nexport PATH\n")
    monkeypatch.setenv("HOME", str(profile_home))
    out = executor.call("run_command", {"command": "command -v bbtg-eval", "where": "host"})
    assert out["ok"] and out["exit_code"] == 0 and out["output"].strip() == _scripts_bbtg_eval()


def test_req073_scripts_folder_with_a_space_is_quoted(monkeypatch, tmp_path):
    from harness import sandbox

    folder = tmp_path / "bin dir"
    folder.mkdir()
    tool = folder / "my-tool"
    tool.write_text("#!/bin/sh\necho found\n")
    tool.chmod(0o755)
    monkeypatch.setattr(sandbox.sysconfig, "get_path", lambda name: str(folder))
    done = sandbox.run_on_host("my-tool", tmp_path, 20)
    assert done.exit_code == 0 and done.output.strip() == "found"


def test_req074_host_timeout_kills_children(executor_with_policy, tmp_path, monkeypatch):
    from evaluator import procgroup

    monkeypatch.setattr(procgroup, "GRACE_S", 1)
    executor = executor_with_policy(host_commands=True)
    pid_file = tmp_path / "child.pid"
    pid = None
    try:
        started = time.monotonic()
        out = executor.call("run_command", {"command": f"sleep 600 & echo $! > {pid_file}; wait",
                                            "where": "host", "timeout_s": 2})
        took = time.monotonic() - started
        pid = int(pid_file.read_text())
        assert out["ok"] and out["timed_out"] is True and out["exit_code"] is None
        assert took < 8
        assert not _pid_exists(pid)
    finally:
        if pid is None and pid_file.exists():
            pid = int(pid_file.read_text())
        if pid is not None and _pid_exists(pid):
            os.kill(pid, 9)


def test_req074_child_left_running_after_the_command_returned_is_ended(executor_with_policy, tmp_path, monkeypatch):
    from evaluator import procgroup

    monkeypatch.setattr(procgroup, "GRACE_S", 1)
    executor = executor_with_policy(host_commands=True)
    pid_file = tmp_path / "child.pid"
    pid = None
    try:
        out = executor.call("run_command", {"command": f"sleep 600 >/dev/null 2>&1 & echo $! > {pid_file}; echo done",
                                            "where": "host", "timeout_s": 20})
        pid = int(pid_file.read_text())
        assert out["ok"] and out["exit_code"] == 0 and out["timed_out"] is False
        assert "done" in out["output"] and "still running" in out["output"]
        assert not _pid_exists(pid)
    finally:
        if pid is None and pid_file.exists():
            pid = int(pid_file.read_text())
        if pid is not None and _pid_exists(pid):
            os.kill(pid, 9)


def test_host_output_is_cut_to_its_tail_and_no_log_file_is_left(tmp_path, monkeypatch):
    from harness import sandbox

    created = []
    real_mkstemp = sandbox.tempfile.mkstemp

    def recording(*args, **kwargs):
        descriptor, name = real_mkstemp(*args, **kwargs)
        created.append(Path(name))
        return descriptor, name

    monkeypatch.setattr(sandbox.tempfile, "mkstemp", recording)
    done = sandbox.run_on_host("yes x | head -c 100000; echo END", tmp_path, 30)
    assert done.truncated is True and len(done.output) <= sandbox.OUTPUT_LIMIT
    assert done.output.rstrip().endswith("END")
    assert created and not any(path.exists() for path in created)
    assert not list(tmp_path.iterdir())   # nothing was created in the working folder


def test_host_output_flood_is_ended_and_reported(tmp_path, monkeypatch):
    from harness import sandbox

    monkeypatch.setattr(sandbox, "HOST_OUTPUT_CAP_BYTES", 200_000)
    done = sandbox.run_on_host("yes x", tmp_path, 30)
    assert done.truncated is True and done.exit_code is None
    assert "output limit" in done.output


@pytest.mark.parametrize("swap", [
    pytest.param('ln -s "$TARGET" "$log"', id="symlink-to-file"),
    pytest.param('ln -s /dev/zero "$log"', id="symlink-to-dev-zero"),
    pytest.param('mkfifo "$log"', id="fifo"),
    pytest.param(":", id="deleted"),
])
def test_host_log_replaced_by_the_command_is_not_followed(tmp_path, monkeypatch, swap):
    import tempfile

    from harness import sandbox

    temp = tmp_path / "temp"
    temp.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    target = tmp_path / "other.txt"
    target.write_text("CONTENT-OF-ANOTHER-FILE\n")
    workdir = tmp_path / "work"
    workdir.mkdir()
    monkeypatch.setenv("TMPDIR", str(temp))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("TARGET", str(target))
    monkeypatch.setattr(tempfile, "tempdir", str(temp))
    command = f'log=$(ls "$TMPDIR"/bbtg-host-*.log); echo before; rm -f "$log"; {swap}; exit 7'
    started = time.monotonic()
    done = sandbox.run_on_host(command, workdir, 30)
    assert time.monotonic() - started < 15
    assert done.exit_code == 7 and done.timed_out is False
    assert "before" in done.output and "CONTENT-OF-ANOTHER-FILE" not in done.output
    assert len(done.output) <= sandbox.OUTPUT_LIMIT
    assert list(temp.glob("bbtg-host-*")) == []


def test_host_process_ended_message_tells_when_the_count_is_not_known(tmp_path, monkeypatch):
    from evaluator import procgroup
    from harness import sandbox

    monkeypatch.setattr(procgroup, "GRACE_S", 1)
    monkeypatch.setattr(procgroup, "_survivors", lambda group_id: ("? (process table unreadable)",))
    done = sandbox.run_on_host("echo hi", tmp_path, 20)
    assert "an unknown number of processes" in done.output

    monkeypatch.setattr(procgroup, "_survivors", lambda group_id: tuple(f"{n} sleep" for n in range(procgroup.MAX_SURVIVORS)))
    done = sandbox.run_on_host("echo hi", tmp_path, 20)
    assert f"at least {procgroup.MAX_SURVIVORS} processes" in done.output
