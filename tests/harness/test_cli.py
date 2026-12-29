import pytest

from harness.cli import build_context, parse_args


def test_cli_builds_context_with_request_file_verbatim(workdir, project_root, tmp_path):
    request_file = tmp_path / "request.txt"
    request_file.write_text("  첫 줄\n둘째 줄  \n")
    args = parse_args(
        ["run", "--workdir", str(workdir), "--request-file", str(request_file),
         "--trigger", "pr", "--base", "aaa", "--head", "bbb", "--pr", "12", "--repo", "o/r",
         "--project-root", str(project_root)]
    )
    ctx = build_context(args)
    assert ctx.request == "  첫 줄\n둘째 줄  \n"
    assert ctx.trigger == {"kind": "pr", "base": "aaa", "head": "bbb", "pr": 12, "repo": "o/r"}
    assert ctx.workdir == workdir.resolve() and ctx.policy_path == project_root / "policy/policy.yaml"
    assert ctx.run_id and ctx.runtime_name
    assert ctx.state_dir.name == ctx.run_id and workdir.resolve() not in ctx.state_dir.parents


def test_cli_requires_a_request(workdir):
    with pytest.raises(SystemExit):
        parse_args(["run", "--workdir", str(workdir)])


@pytest.mark.parametrize("layout", ["workdir_is_project", "policy_inside_workdir", "workdir_above_project"])
def test_cli_refuses_a_workdir_the_agent_could_use_to_reach_the_harness(layout, project_root, tmp_path):
    """The agent can write anywhere in the working folder: policy, code and run state must lie outside."""
    if layout == "workdir_is_project":
        argv = ["--workdir", str(project_root), "--project-root", str(project_root)]
    elif layout == "policy_inside_workdir":
        target = tmp_path / "target"
        target.mkdir()
        (target / "policy.yaml").write_text((project_root / "policy/policy.yaml").read_text())
        argv = ["--workdir", str(target), "--project-root", str(project_root),
                "--policy", str(target / "policy.yaml")]
    else:
        argv = ["--workdir", str(project_root.parent), "--project-root", str(project_root)]
    with pytest.raises(ValueError, match="outside the working folder"):
        build_context(parse_args(["run", *argv, "--request", "x"]))


def test_cli_allows_a_workdir_below_the_project(project_root):
    inside = project_root / "copies" / "target"
    inside.mkdir(parents=True)
    ctx = build_context(parse_args(["run", "--workdir", str(inside), "--project-root", str(project_root),
                                    "--request", "x"]))
    assert ctx.workdir == inside.resolve()


def test_cli_refuses_a_workdir_that_holds_the_harness_code(project_root):
    """--project-root may point elsewhere; the code the harness runs from must still lie outside."""
    import harness

    code_root = __import__("pathlib").Path(harness.__file__).resolve().parents[1]
    with pytest.raises(ValueError, match="harness code"):
        build_context(parse_args(["run", "--workdir", str(code_root), "--project-root", str(project_root),
                                  "--request", "x"]))


def test_req098_cli_reports_a_refused_mount_in_one_line(workdir, project_root, tmp_path, capsys, monkeypatch):
    """Same shape as a refused working folder: one line on stderr, exit code 2, no traceback."""
    from harness import cli
    from tests.harness.conftest import write_policy

    write_policy(project_root, mounts=[{"host": str(project_root / "policy"), "container": "/cache"}])
    monkeypatch.setattr(cli, "make_runtime", lambda name, model, outermost: object())
    code = cli.main(["run", "--workdir", str(workdir), "--request", "r", "--project-root", str(project_root)])
    assert code == 2
    assert capsys.readouterr().err.startswith("bbtg: ")


# --- fix round 4 of 16c-3: what the run left behind, and a signal held back during its cleanup, reach the console ---

def _main_with(run, workdir, project_root, monkeypatch, capsys):
    from harness import cli, entry

    made = {}

    def make_runtime(name, model, outermost):
        made["outermost"] = outermost
        return object()

    monkeypatch.setattr(cli, "make_runtime", make_runtime)
    monkeypatch.setattr(entry, "run", run)
    code = cli.main(["run", "--workdir", str(workdir), "--request", "r", "--project-root", str(project_root)])
    assert made["outermost"] is True   # the process that owns the run leads the agent's process group
    return code, capsys.readouterr()


def _record(**fields):
    return {"stop_reason": "completed", "usage": {}, "final_text": "끝", "host_copies_left_behind": [],
            "cleanup_error": None, "signals_held_back": [], **fields}


@pytest.mark.parametrize("left", ["copies", "containers", "both"])
def test_req138_a_completed_run_that_left_something_behind_exits_1_and_tells_it(left, workdir, project_root, monkeypatch,
                                                                         capsys):
    copies = ["/tmp/bbtg-clean-copy-x-abcdefgh: it is still there"] if left != "containers" else []
    cleanup = "the run's containers could not be removed: FileNotFoundError: docker" if left != "copies" else None
    code, output = _main_with(lambda ctx, runtime: _record(host_copies_left_behind=copies, cleanup_error=cleanup),
                              workdir, project_root, monkeypatch, capsys)
    assert code == 1
    told = [line for line in output.err.splitlines() if line.startswith("bbtg: ")]
    assert told, output.err
    for item in [*copies, *([cleanup] if cleanup else [])]:
        assert any(item in line for line in told), (item, told)
    assert '"stop_reason": "completed"' in output.out   # the summary is still printed


def test_req138_exits_0_only_for_a_completed_run_that_left_nothing(workdir, project_root, monkeypatch, capsys):
    code, output = _main_with(lambda ctx, runtime: _record(), workdir, project_root, monkeypatch, capsys)
    assert code == 0 and output.err == ""


@pytest.mark.parametrize("stop_reason", ["interrupted", "limit:max_cost", "limit:max_wall_minutes"])
def test_req138_an_interrupted_run_or_one_ended_by_a_limit_exits_1(stop_reason, workdir, project_root, monkeypatch,
                                                                   capsys):
    """The reason is the record's stop_reason, shown in the summary on stdout (no `bbtg:` line of its own)."""
    code, output = _main_with(lambda ctx, runtime: _record(stop_reason=stop_reason), workdir, project_root,
                              monkeypatch, capsys)
    assert code == 1
    assert f'"stop_reason": "{stop_reason}"' in output.out


@pytest.mark.parametrize("refused", ["working folder", "policy"])
def test_req138_a_request_refused_before_any_session_exits_2(refused, project_root, workdir, monkeypatch, capsys):
    from harness import cli, entry

    started = []

    def run(ctx, runtime):   # entry.run refuses a policy before any session starts
        raise ValueError("the policy is refused")

    monkeypatch.setattr(cli, "make_runtime", lambda name, model, outermost: started.append(name) or object())
    monkeypatch.setattr(entry, "run", run)
    target = project_root if refused == "working folder" else workdir
    code = cli.main(["run", "--workdir", str(target), "--request", "r", "--project-root", str(project_root)])
    assert code == 2
    err = capsys.readouterr().err
    assert err.startswith("bbtg: ") and len(err.splitlines()) == 1
    assert started == ([] if refused == "working folder" else ["claude"])


@pytest.mark.parametrize("raised", ["Terminated", "KeyboardInterrupt"])
def test_req138_a_signal_that_arrived_while_the_run_cleaned_up_exits_1_and_is_told(raised, workdir, project_root, monkeypatch, capsys):
    """entry.run delivers a held-back signal once the record is written: cli.main reads that record and tells it."""
    import json

    from evaluator.procgroup import Terminated

    def run(ctx, runtime):
        runs = ctx.state_dir / "runs"
        runs.mkdir(parents=True)
        held = ["SIGTERM"] if raised == "Terminated" else ["SIGINT"]
        record = _record(signals_held_back=held, host_copies_left_behind=["/tmp/left: why"], run_id=ctx.run_id)
        (runs / f"{ctx.run_id}.json").write_text(json.dumps(record))
        raise Terminated("SIGTERM") if raised == "Terminated" else KeyboardInterrupt

    code, output = _main_with(run, workdir, project_root, monkeypatch, capsys)
    assert code == 1
    told = [line for line in output.err.splitlines() if line.startswith("bbtg: ")]
    signal_name = "SIGTERM" if raised == "Terminated" else "SIGINT"
    assert any(signal_name in line for line in told), told
    assert any("/tmp/left: why" in line for line in told), told
    assert '"stop_reason": "completed"' in output.out


def test_req138_an_interruption_before_the_record_was_written_exits_1_and_is_told(workdir, project_root, monkeypatch, capsys):
    from evaluator.procgroup import Terminated

    def run(ctx, runtime):
        raise Terminated("SIGTERM")

    code, output = _main_with(run, workdir, project_root, monkeypatch, capsys)
    assert code == 1
    assert output.err.startswith("bbtg: ") and "no final record" in output.err


# --- fix rounds 3 and 4 of 16c-3: a stop signal to the main harness process, on the path a real run takes ----------

# Every stand-in writes its process group as the very first thing it does (before any import that could fail), into a
# file named after its PID: the test's `finally` can then end every group a stand-in sat in, also when an assertion
# failed before the stand-ins wrote anything else.
STAND_IN_HEAD = r"""#!{python}
import os
with open(os.path.join({groups!r}, str(os.getpid())), "w") as handle:
    handle.write(str(os.getpgrp()))
import json, subprocess, sys, tempfile, time
sys.path.insert(0, {code_root!r})


def write_pids(name, *pids):
    with open(os.path.join({pids!r}, name + ".tmp"), "w") as handle:
        handle.write(" ".join(str(pid) for pid in pids))
    os.rename(os.path.join({pids!r}, name + ".tmp"), os.path.join({pids!r}, name))
"""

FAKE_CLAUDE = STAND_IN_HEAD + r"""
from harness import sandbox
from harness.context import AgentRef, RunContext

server_env = json.load(open(sys.argv[sys.argv.index("--mcp-config") + 1]))["mcpServers"]["bbtg"]["env"]
ctx = RunContext.from_json(server_env["BBTG_CTX"])
if AgentRef.from_json(server_env["BBTG_AGENT"]).depth == 0:
    # The outer CLI: leaves a host copy of the run as a killed tool server would, and starts its tool server the way
    # the real CLI does (a child, its standard input a pipe from the CLI, the server's environment from the config).
    folder = tempfile.mkdtemp(prefix=sandbox._copy_prefix(ctx.run_id))
    sandbox._list_copy(sandbox.host_copy_registry(ctx.state_dir), sandbox.Path(folder).resolve())
    server = subprocess.Popen([sys.executable, {tool_server!r}], stdin=subprocess.PIPE,
                              env={{**os.environ, **server_env}})
    write_pids("outer", os.getpid(), server.pid)
else:
    # A delegated CLI, started by the stand-in tool server through the real adapter: a child of its own, then waits.
    child = subprocess.Popen(["sleep", "300"])
    write_pids("delegated", os.getpid(), child.pid)
time.sleep(300)
"""

# Stands in for the tool server: on a worker thread, as harness/runtime/mcp_server.py runs a tool, it starts a
# delegated session with the runtime made the way mcp_server.make_runtime makes it (the real ClaudeCliRuntime, whose
# CLI is the stand-in above).
FAKE_TOOL_SERVER = STAND_IN_HEAD + r"""
import anyio
import anyio.to_thread
from harness.context import AgentRef, RunContext
from harness.runtime import mcp_server
from harness.runtime.base import SessionSpec

ctx = RunContext.from_json(os.environ["BBTG_CTX"])
parent = AgentRef.from_json(os.environ["BBTG_AGENT"])
runtime = mcp_server.make_runtime(os.environ.get("BBTG_RUNTIME", ctx.runtime_name))
spec = SessionSpec("delegated", ctx.workdir, AgentRef("sub-1", parent.agent_id, parent.depth + 1), ctx)
anyio.run(anyio.to_thread.run_sync, lambda: runtime.start_session(spec).send("task"))
"""


def _gone_within(seconds, probe) -> bool:
    import time

    deadline = time.monotonic() + seconds
    while True:
        try:
            probe()
        except ProcessLookupError:
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.1)


@pytest.mark.parametrize("stop", ["SIGTERM", "SIGHUP", "SIGINT"])
def test_req138_a_stop_signal_to_the_harness_ends_the_run_as_interrupted_and_removes_what_it_made(stop, workdir, project_root,
                                                                                       tmp_path):
    import json
    import os
    import shutil
    import signal
    import subprocess
    import sys
    import time

    from tests.harness.conftest import REPO_ROOT, fake_docker

    fake_bin, groups, pids = tmp_path / "fake-bin", tmp_path / "groups", tmp_path / "pids"
    for folder in (fake_bin, groups, pids):
        folder.mkdir()
    values = dict(python=sys.executable, code_root=str(REPO_ROOT), groups=str(groups), pids=str(pids))
    tool_server = tmp_path / "tool_server.py"
    tool_server.write_text(FAKE_TOOL_SERVER.format(**values))
    claude = fake_bin / "claude"
    claude.write_text(FAKE_CLAUDE.format(tool_server=str(tool_server), **values))
    claude.chmod(0o755)
    docker = fake_docker(fake_bin)
    temp = tmp_path / "temp"
    temp.mkdir()
    other = temp / "bbtg-clean-copy-other-run-abcdefgh"
    other.mkdir()
    env = {**os.environ, "PATH": f"{fake_bin}{os.pathsep}{os.environ['PATH']}", "TMPDIR": str(temp),
           "PYTHONPATH": str(REPO_ROOT)}
    # never the real agent CLI: it would cost money
    assert shutil.which("claude", path=env["PATH"]) == str(claude)
    assert shutil.which("docker", path=env["PATH"]) == str(docker)
    # In a session of its own, so that the test can end the harness's group without touching its own. The signal starts
    # at its default: a shell that started pytest with `&` hands down an ignored SIGINT, and the harness leaves an
    # ignored signal ignored, so the run would never end.
    harness = subprocess.Popen([sys.executable, "-m", "harness.cli", "run", "--workdir", str(workdir),
                                "--request", "요청", "--project-root", str(project_root), "--runtime", "claude"],
                               cwd=str(REPO_ROOT), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                               start_new_session=True,
                               preexec_fn=lambda: signal.signal(getattr(signal, stop), signal.SIG_DFL))
    groups_gone: set[int] = set()   # group ids only, each shown gone by killpg(group, 0); never a PID
    try:
        deadline = time.monotonic() + 60
        while not ((pids / "outer").exists() and (pids / "delegated").exists()):
            assert harness.poll() is None, harness.communicate()
            assert time.monotonic() < deadline, "the stand-in agent CLIs did not start"
            time.sleep(0.1)
        outer, tool_server_pid = map(int, (pids / "outer").read_text().split())
        delegated, delegated_child = map(int, (pids / "delegated").read_text().split())
        # one process group for everything the agent started: the delegated CLI is in the outer CLI's group
        assert os.getpgid(delegated) == os.getpgid(outer) == outer != os.getpgid(harness.pid)
        os.kill(harness.pid, getattr(signal, stop))
        out, err = harness.communicate(timeout=60)
        assert harness.returncode == 1, (harness.returncode, out, err)   # an interrupted run, not a killed process
        [state] = list((project_root / ".run-state").iterdir())
        record = json.loads((state / "runs" / f"{state.name}.json").read_text())
        assert record["stop_reason"] == "interrupted" and record["host_copies_left_behind"] == []
        assert json.loads((state / "start-files.json").read_text())["error"]   # the fake docker fails: a reason
        assert sorted(path.name for path in temp.iterdir() if path.name.startswith("bbtg-clean-copy-")) == [other.name]
        # the outer CLI, its tool server, the delegated CLI and what it started are all ended
        for pid in (outer, tool_server_pid, delegated, delegated_child):
            assert _gone_within(10, lambda: os.kill(pid, 0)), f"process {pid} is still running"
        for group in {int(path.read_text()) for path in groups.iterdir()}:
            assert _gone_within(10, lambda: os.killpg(group, 0)), f"process group {group} is still there"
            groups_gone.add(group)
    finally:
        if harness.poll() is None:
            os.killpg(harness.pid, signal.SIGKILL)   # the group the test itself created
            harness.wait()
        # only the groups the stand-ins wrote down, and only those not already shown to be gone
        for group in {int(path.read_text()) for path in groups.iterdir() if path.read_text()} - groups_gone:
            try:
                os.killpg(group, signal.SIGKILL)
            except ProcessLookupError:
                pass


# --- fix round 5 of 16c-3: a signal the process was started ignoring stays ignored (nohup) ---------------------------

@pytest.mark.parametrize("name", ["SIGTERM", "SIGHUP", "SIGINT"])
def test_req138_stop_signals_raise_leaves_an_ignored_signal_ignored(name):
    import signal

    from harness.cli import stop_signals_raise

    number = getattr(signal, name)
    previous = signal.signal(number, signal.SIG_IGN)
    try:
        with stop_signals_raise():
            assert signal.getsignal(number) is signal.SIG_IGN
            signal.raise_signal(number)   # ignored: nothing is raised
        assert signal.getsignal(number) is signal.SIG_IGN
    finally:
        signal.signal(number, previous)


@pytest.mark.parametrize("name", ["SIGTERM", "SIGHUP", "SIGINT"])
def test_req138_signals_held_back_neither_hooks_nor_notes_an_ignored_signal(name):
    import signal

    from harness.signals import signals_held_back

    number = getattr(signal, name)
    previous = signal.signal(number, signal.SIG_IGN)
    try:
        with signals_held_back() as held:
            assert signal.getsignal(number) is signal.SIG_IGN
            signal.raise_signal(number)
        assert held.arrived == [] and signal.getsignal(number) is signal.SIG_IGN
    finally:
        signal.signal(number, previous)


FINISHING_CLAUDE = STAND_IN_HEAD + r"""
write_pids("outer", os.getpid())
deadline = time.monotonic() + 60
while not os.path.exists({go!r}) and time.monotonic() < deadline:
    time.sleep(0.05)
print(json.dumps({{"result": "ok", "is_error": False, "total_cost_usd": 0.0, "usage": {{}}}}))
"""


def test_req138_a_run_started_with_sighup_ignored_goes_on_after_a_sighup(workdir, project_root, tmp_path):
    """As under `nohup bbtg run … &` and a logout: the hang-up is ignored by the harness and the run completes."""
    import json
    import os
    import shutil
    import signal
    import subprocess
    import sys
    import time

    from tests.harness.conftest import REPO_ROOT, fake_docker

    fake_bin, groups, pids = tmp_path / "fake-bin", tmp_path / "groups", tmp_path / "pids"
    for folder in (fake_bin, groups, pids):
        folder.mkdir()
    go = tmp_path / "go"
    claude = fake_bin / "claude"
    claude.write_text(FINISHING_CLAUDE.format(python=sys.executable, code_root=str(REPO_ROOT), groups=str(groups),
                                              pids=str(pids), go=str(go)))
    claude.chmod(0o755)
    docker = fake_docker(fake_bin)
    env = {**os.environ, "PATH": f"{fake_bin}{os.pathsep}{os.environ['PATH']}", "PYTHONPATH": str(REPO_ROOT)}
    assert shutil.which("claude", path=env["PATH"]) == str(claude)   # never the real agent CLI
    assert shutil.which("docker", path=env["PATH"]) == str(docker)
    ignoring = ("import os, signal, sys; signal.signal(signal.SIGHUP, signal.SIG_IGN); "
                "os.execv(sys.executable, [sys.executable, '-m', 'harness.cli', *sys.argv[1:]])")
    harness = subprocess.Popen([sys.executable, "-c", ignoring, "run", "--workdir", str(workdir), "--request", "요청",
                                "--project-root", str(project_root), "--runtime", "claude"],
                               cwd=str(REPO_ROOT), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                               start_new_session=True)
    try:
        deadline = time.monotonic() + 60
        while not (pids / "outer").exists():
            assert harness.poll() is None, harness.communicate()
            assert time.monotonic() < deadline, "the stand-in agent CLI did not start"
            time.sleep(0.1)
        os.kill(harness.pid, signal.SIGHUP)
        time.sleep(0.5)
        assert harness.poll() is None   # the hang-up did not end it
        go.write_text("")
        out, err = harness.communicate(timeout=60)
        assert harness.returncode == 0, (harness.returncode, out, err)
        [state] = list((project_root / ".run-state").iterdir())
        record = json.loads((state / "runs" / f"{state.name}.json").read_text())
        assert record["stop_reason"] == "completed" and record["signals_held_back"] == []
        assert json.loads((state / "start-files.json").read_text())["error"]   # the fake docker fails: a reason
    finally:
        if harness.poll() is None:
            os.killpg(harness.pid, signal.SIGKILL)   # the group the test itself created
            harness.wait()
        for group in {int(path.read_text()) for path in groups.iterdir() if path.read_text()}:
            try:
                os.killpg(group, 0)
            except ProcessLookupError:
                continue
            os.killpg(group, signal.SIGKILL)


def test_req112_a_run_without_the_goal_file_is_refused_in_one_line(workdir, project_root, monkeypatch, capsys):
    """The goal every session is given is missing: the same shape as a refused policy, with the file's path."""
    from harness import cli
    from harness.context import goal_path

    goal_path(project_root).unlink()
    monkeypatch.setattr(cli, "make_runtime", lambda name, model, outermost: object())
    code = cli.main(["run", "--workdir", str(workdir), "--request", "r", "--project-root", str(project_root)])
    assert code == 2
    err = capsys.readouterr().err
    assert err.startswith("bbtg: ") and len(err.splitlines()) == 1 and str(goal_path(project_root)) in err
    assert not (workdir / ".bbtg").exists() or not any((workdir / ".bbtg").rglob("*.json"))   # no record was written


@pytest.mark.parametrize("fields, told", [
    ({"error": "FileNotFoundError: no\nclaude"}, ["bbtg: FileNotFoundError: no claude"]),
    ({"error": None, "final_text": " "}, ["bbtg: the run ended in an error, and no reason was told"]),
    ({"error": None, "final_text": "why"}, []), ({"error": "e", "stop_reason": "limit:max_cost"}, [])])
def test_an_error_without_a_final_text_tells_its_reason(fields, told, workdir, project_root, monkeypatch, capsys):
    record = _record(**{"stop_reason": "error", "final_text": "", **fields})
    code, output = _main_with(lambda ctx, runtime: record, workdir, project_root, monkeypatch, capsys)
    assert code == 1 and output.err.splitlines() == told


def test_a_run_without_an_installed_claude_tells_so(workdir, project_root, tmp_path, monkeypatch, capsys):
    from harness import cli

    folder = tmp_path / "bin"
    folder.mkdir()
    (folder / "docker").write_text("#!/bin/sh\nexit 0\n")
    (folder / "docker").chmod(0o755)
    monkeypatch.setenv("PATH", str(folder))
    code = cli.main(["run", "--workdir", str(workdir), "--request", "r", "--project-root", str(project_root),
                     "--runtime", "claude"])
    output = capsys.readouterr()
    assert code == 1 and '"stop_reason": "error"' in output.out
    assert output.err.startswith("bbtg: ") and len(output.err.splitlines()) == 1 and "claude" in output.err
