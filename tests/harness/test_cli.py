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
    monkeypatch.setattr(cli, "make_runtime", lambda name, model: object())
    code = cli.main(["run", "--workdir", str(workdir), "--request", "r", "--project-root", str(project_root)])
    assert code == 2
    assert capsys.readouterr().err.startswith("bbtg: ")


# --- fix round 3 of 16c-3: SIGTERM to the main harness process, on the path a real run takes ---------------------

FAKE_CLAUDE = r'''#!{python}
"""Stands in for the agent CLI: leaves a host copy of the run as a killed tool server would, starts a child of its
own, writes both PIDs, then waits to be ended."""
import json, os, subprocess, sys, tempfile, time
sys.path.insert(0, {code_root!r})
from harness import sandbox
from harness.context import RunContext

config = json.load(open(sys.argv[sys.argv.index("--mcp-config") + 1]))
ctx = RunContext.from_json(config["mcpServers"]["bbtg"]["env"]["BBTG_CTX"])
folder = tempfile.mkdtemp(prefix=sandbox._copy_prefix(ctx.run_id))
sandbox._list_copy(sandbox.host_copy_registry(ctx.state_dir), sandbox.Path(folder).resolve())
child = subprocess.Popen(["sleep", "300"])
with open({pids!r} + ".tmp", "w") as handle:
    handle.write(f"{{os.getpid()}} {{child.pid}}")
os.rename({pids!r} + ".tmp", {pids!r})
time.sleep(300)
'''


def test_a_sigterm_to_the_harness_ends_the_run_as_interrupted_and_removes_what_it_made(workdir, project_root,
                                                                                       tmp_path):
    import json
    import os
    import shutil
    import signal
    import subprocess
    import sys
    import time

    from tests.harness.conftest import REPO_ROOT

    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    pids = tmp_path / "pids"
    claude = fake_bin / "claude"
    claude.write_text(FAKE_CLAUDE.format(python=sys.executable, code_root=str(REPO_ROOT), pids=str(pids)))
    claude.chmod(0o755)
    temp = tmp_path / "temp"
    temp.mkdir()
    other = temp / "bbtg-clean-copy-other-run-abcdefgh"
    other.mkdir()
    env = {**os.environ, "PATH": f"{fake_bin}{os.pathsep}{os.environ['PATH']}", "TMPDIR": str(temp),
           "PYTHONPATH": str(REPO_ROOT)}
    # never the real agent CLI: it would cost money
    assert shutil.which("claude", path=env["PATH"]) == str(claude)
    harness = subprocess.Popen([sys.executable, "-m", "harness.cli", "run", "--workdir", str(workdir),
                                "--request", "요청", "--project-root", str(project_root), "--runtime", "claude"],
                               cwd=str(REPO_ROOT), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    agent_pid = stand_in_pid = None
    try:
        deadline = time.monotonic() + 60
        while not pids.exists():
            assert harness.poll() is None, harness.communicate()
            assert time.monotonic() < deadline, "the stand-in agent CLI did not start"
            time.sleep(0.1)
        agent_pid, stand_in_pid = map(int, pids.read_text().split())
        os.kill(harness.pid, signal.SIGTERM)
        out, err = harness.communicate(timeout=60)
        assert harness.returncode == 1, (harness.returncode, out, err)   # an interrupted run, not a killed process
        [state] = list((project_root / ".run-state").iterdir())
        record = json.loads((state / "runs" / f"{state.name}.json").read_text())
        assert record["stop_reason"] == "interrupted" and record["host_copies_left_behind"] == []
        assert sorted(path.name for path in temp.iterdir() if path.name.startswith("bbtg-clean-copy-")) == [other.name]
        for pid in (agent_pid, stand_in_pid):   # the agent CLI and what it started are ended
            with pytest.raises(ProcessLookupError):
                os.kill(pid, 0)
    finally:
        if harness.poll() is None:
            harness.kill()
            harness.wait()
        for pid in (agent_pid, stand_in_pid):   # only the PIDs this test learned
            if pid:
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
