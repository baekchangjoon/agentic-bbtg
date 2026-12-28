"""The model is a policy setting, auto by default (REQ-285, REQ-286)."""
import json
import time

import pytest
import yaml

from harness.cli import main, parse_args, resolve_model
from harness.policy import load_policy
from harness.runtime.claude_cli import ClaudeCliRuntime
from tests.harness import claude_standin
from tests.harness.claude_standin import run_bbtg_claude
from tests.harness.conftest import REPO_ROOT, write_policy
from tests.harness.kiro_standin import recorded_pids, still_running


def test_req285_the_shipped_policy_and_one_without_the_key_mean_auto(project_root):
    assert load_policy(REPO_ROOT / "policy/policy.yaml").model == "auto"
    path = project_root / "policy/policy.yaml"
    data = yaml.safe_load(path.read_text())
    assert data["agent"].pop("model") == "auto"
    path.write_text(yaml.safe_dump(data, allow_unicode=True))
    assert load_policy(path).model == "auto"


@pytest.mark.parametrize("argument, chosen", [(None, "glm-5"), ("minimax-m2.5", "minimax-m2.5"), ("auto", "auto")])
def test_req285_the_argument_wins_over_the_policy(argument, chosen, project_root, workdir):
    write_policy(project_root, agent={"model": "glm-5"})
    args = parse_args(["run", "--workdir", str(workdir), "--request", "r",
                       *([] if argument is None else ["--model", argument])])
    assert resolve_model(args, load_policy(project_root / "policy/policy.yaml")) == chosen


def test_req286_the_claude_adapter_keeps_no_model_for_auto():
    assert ClaudeCliRuntime(model="auto").model is None
    assert ClaudeCliRuntime().model is None
    assert ClaudeCliRuntime(model="some-model").model == "some-model"


@pytest.mark.parametrize("policy_model, argument, passed", [
    (None, None, None), (None, "auto", None), (None, "some-model", "some-model"),
    ("some-model", None, "some-model"), ("some-model", "other", "other"), ("some-model", "auto", None)])
def test_req286_what_the_claude_cli_is_given(policy_model, argument, passed, workdir, project_root, tmp_path):
    """policy_model None: the policy as shipped."""
    if policy_model is not None:
        write_policy(project_root, agent={"model": policy_model})
    extra = [] if argument is None else ["--model", argument]
    run = run_bbtg_claude(tmp_path, workdir, project_root, *extra, delegate=True)
    assert run.exit_code == 0, (run.stdout, run.stderr, run.calls)
    assert [depth for depth, _ in run.sessions] == [0, 1], run.calls   # the main session and the delegated one
    for depth, argv in run.sessions:
        if passed is None:
            assert "--model" not in argv, depth
        else:
            assert argv.count("--model") == 1 and argv[argv.index("--model") + 1] == passed, depth
    (_, delegated), (_, listed) = run.calls
    assert json.loads(delegated)["ok"] and json.loads(listed)["ok"], run.calls


@pytest.mark.parametrize("value", ["", "  ", 3, ["a"], None])
def test_req285_a_model_that_is_not_text_is_refused(value, workdir, project_root, tmp_path):
    write_policy(project_root, agent={"model": value})
    run = run_bbtg_claude(tmp_path, workdir, project_root)
    assert run.exit_code == 2, (run.stdout, run.stderr)
    assert run.stderr.startswith("bbtg: ") and len(run.stderr.splitlines()) == 1 and "agent.model" in run.stderr
    assert run.sessions == [] and run.record is None


@pytest.mark.parametrize("arguments, word", [
    (["--model", ""], "--model"), (["--model", "  "], "--model"),
    (["--policy", "/nonexistent/policy.yaml"], "/nonexistent/policy.yaml"),
    (["--request-file", "/nonexistent/request.txt"], "/nonexistent/request.txt")])
def test_a_wrong_argument_is_refused_in_one_line(arguments, word, workdir, project_root, capsys):
    request = [] if "--request-file" in arguments else ["--request", "r"]
    # a runtime that does not exist: were the argument let through, nothing real would be started
    code = main(["run", "--workdir", str(workdir), *request, "--project-root", str(project_root),
                 "--runtime", "none", *arguments])
    said = capsys.readouterr().err
    assert code == 2 and said.startswith("bbtg: ") and len(said.splitlines()) == 1 and word in said
    assert not (project_root / ".run-state").exists()


@pytest.mark.parametrize("blank", ["", "  "])
def test_a_blank_model_argument_is_no_model(blank, project_root, workdir):
    args = parse_args(["run", "--workdir", str(workdir), "--request", "r", "--model", blank])
    with pytest.raises(ValueError, match="--model"):
        resolve_model(args, load_policy(project_root / "policy/policy.yaml"))


def test_the_stand_in_claude_leaves_nothing_when_the_harness_dies(monkeypatch, workdir, project_root, tmp_path):
    """The delegated session kills the harness, whose PID the main one hands on, and goes on running."""
    monkeypatch.setattr(claude_standin, "STAND_IN_CLAUDE", claude_standin.STAND_IN_CLAUDE.replace(
        "\nasync def work", """
import signal, time
if depth:
    os.kill(int(os.environ["HARNESS_PID"]), signal.SIGKILL)
    time.sleep(60)
os.environ["HARNESS_PID"] = str(os.getppid())


async def work"""))
    run = run_bbtg_claude(tmp_path, workdir, project_root, delegate=True)
    assert run.exit_code == -9 and run.record["stop_reason"] == "in_progress"
    processes = tmp_path / "processes"
    assert len(recorded_pids(processes)) == 3   # both sessions and the tool server between them
    deadline = time.monotonic() + 10
    while still_running(processes) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert still_running(processes) == []
