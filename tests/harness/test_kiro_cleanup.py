"""Nothing of a kiro run outlives it, however it ends: end to end with the stand-in kiro-cli, whose layers sit in
several process groups like the real one's. What is checked is checked at the moment `bbtg run` has exited, by PID and
start time."""
import json
import os
import shutil
import signal
import subprocess
import time
from functools import partial

import pytest

from harness import cli
from harness.runtime import kiro_cli, proctree
from harness.runtime.kiro_cli import KiroCliRuntime
from harness.runtime.proctree import Descendants, Process, process_table
from tests.harness.conftest import write_policy
from tests.harness.kiro_standin import install, kill_recorded, recorded_pids, run_bbtg, signals_at_default, still_running
from tests.harness.test_kiro_adapter import make_spec, stand  # noqa: F401 (stand: a fixture)
from tests.harness.test_kiro_run import DELEGATE, LIST, bbtg, completed, wait_until  # noqa: F401 (bbtg: a fixture)

LAYERS = 4   # of a session: kiro-cli, kiro-cli-chat, the engine, the tool server
ENDINGS = [("normal", "completed"), ("ignores_eof", "completed"), ("engine_killed", "error"),
           ("time_limit", "limit:max_wall_minutes"), ("SIGTERM", "interrupted"), ("SIGHUP", "interrupted"),
           ("SIGINT", "interrupted"), ("SIGTERM_ignored", "interrupted")]
STUBBORN = {"ignore_eof": True, "ignore_sigterm": True}


def delegating(main=None, sub=None) -> dict:
    """A main session that hands one task to a delegated one, which stays in its turn unless told otherwise."""
    return {"main": {"steps": [DELEGATE, ["say", "끝"]], "chat": "stays", **(main or {})},
            "sub": {"steps": [["sleep", 60]], "chat": "stays", **(sub or {})}}


def folders_of(run, depth: int) -> list:
    return [path.parent for path in run.records_folder.glob("*/depth") if path.read_text() == str(depth)]


def pids_of(run, depth: int) -> dict[str, int]:
    """What the layers of the main (0) or the delegated (1) session wrote down."""
    (folder,) = folders_of(run, depth)
    return {name: int(pid) for name, pid in map(str.split, (folder / "pids").read_text().splitlines())}


def both_in_their_turn(run) -> bool:
    return sum('"session/prompt"' in path.read_text() for path in run.records_folder.glob("*/received.jsonl")) == 2


def the_delegated_one_is_back(run) -> bool:
    return any(run.records_folder.glob("*/calls.jsonl"))


def nothing_left(run) -> None:
    assert (run.left_running(), run.left_folders()) == ([], [])


@pytest.mark.parametrize("ending, stop_reason", ENDINGS)
def test_req292_nothing_is_left_running(ending, stop_reason, bbtg, project_root):
    main, sub = {}, {}
    if ending in ("normal", "ignores_eof"):
        sub["steps"] = [LIST, ["say", "하위의 답"]]
        main["ignore_eof"] = ending == "ignores_eof"
    elif ending == "SIGTERM_ignored":
        main = sub = STUBBORN
    elif ending == "time_limit":
        write_policy(project_root, limits={"max_wall_minutes": 0.15})
    if stop_reason != "completed":   # it does not end just because the main session does
        sub = {**sub, "ignore_eof": True}
    run = bbtg(delegating(main, sub), wait=False)
    wait_until(lambda: (the_delegated_one_is_back if stop_reason == "completed" else both_in_their_turn)(run),
               "the delegated session did not get that far")
    if stop_reason != "completed":
        assert run.process.poll() is None and len(run.left_running()) == 2 * LAYERS
    cue = time.monotonic()
    if ending == "engine_killed":
        os.kill(pids_of(run, 0)["engine"], signal.SIGKILL)
    elif ending.startswith("SIG"):
        os.kill(run.process.pid, getattr(signal, ending.removesuffix("_ignored")))
    run.finish()
    nothing_left(run)
    assert time.monotonic() - cue < 40
    assert len(run.pids()) == 2 * LAYERS
    assert run.record["stop_reason"] == stop_reason and run.record["cleanup_error"] is None, run.record
    assert run.exit_code == (0 if stop_reason == "completed" else 1)
    if ending == "time_limit":   # as the real one: the outer layers had to be ended
        assert (folders_of(run, 0)[0] / "stayed").exists()


def test_req292_a_second_signal_does_not_wait(bbtg):
    run = bbtg(delegating(STUBBORN, STUBBORN), wait=False)
    wait_until(lambda: both_in_their_turn(run), "the delegated session did not get that far")
    assert len(run.left_running()) == 2 * LAYERS
    cue = time.monotonic()
    os.kill(run.process.pid, signal.SIGTERM)
    time.sleep(1)
    assert run.process.poll() is None   # it waits for what ignores the signal
    os.kill(run.process.pid, signal.SIGINT)
    run.finish()
    nothing_left(run)
    assert time.monotonic() - cue < 8
    assert run.exit_code == 1 and run.record["stop_reason"] == "interrupted" and run.record["cleanup_error"] is None


def test_req292_a_delegated_session_that_fails_to_start_leaves_the_main_one(bbtg):
    run = bbtg(delegating({"steps": [DELEGATE, ["sleep", 4], ["say", "끝"]]}, {"silent": "session/new"}), wait=False,
               env={"BBTG_KIRO_START_LIMIT_S": "3"})
    wait_until(lambda: the_delegated_one_is_back(run), "the delegated session did not end")
    main, sub = (set(pids_of(run, depth).values()) for depth in (0, 1))
    assert len(main) == LAYERS and len(sub) == LAYERS - 1   # it did not get to its tool server
    assert set(run.left_running()) == main
    completed(run.finish())
    nothing_left(run)
    answer = json.loads(run.sessions[0].calls[0][1])
    assert answer["stop_reason"] == "error" and "session/new" in answer["final_text"]


def test_req292_the_engine_dies_during_the_start(bbtg):
    """Right after it has started its tool server, so that the link to it is lost before anyone has seen it."""
    run = bbtg({"main": {"die_in_start": True, "chat": "stays"}})
    nothing_left(run)
    assert "tool_server" in pids_of(run, 0)
    assert run.exit_code == 1 and run.record["stop_reason"] == "error" and run.record["cleanup_error"] is None


def test_req292_the_engine_of_a_delegated_session_dies_during_the_start(bbtg):
    run = completed(bbtg(delegating(sub={"die_in_start": True})))
    nothing_left(run)
    assert "tool_server" in pids_of(run, 1) and len(run.pids()) == 2 * LAYERS
    assert json.loads(run.sessions[0].calls[0][1])["stop_reason"] == "error"


def test_req292_the_engine_is_looked_for_before_it_can_start_the_tool_server(stand, make_ctx, monkeypatch):
    """The same with no other look in between, which could see the engine by chance."""
    monkeypatch.setattr(kiro_cli, "START_LOOK_S", 1000)
    monkeypatch.setattr(kiro_cli, "end", partial(kiro_cli.end, wait_s=0.3))
    run = stand.play({"main": {"die_in_start": True}})
    result = KiroCliRuntime(outermost=True).start_session(make_spec(make_ctx())).send("x")
    assert result.stop_reason == "error" and "tool_server" in pids_of(run, 0)
    nothing_left(run)


def test_a_signal_during_the_start(bbtg):
    run = bbtg({"main": {"silent": "session/new", "chat": "stays"}}, wait=False)
    wait_until(lambda: any('"session/new"' in path.read_text() for path in run.records_folder.glob("*/received.jsonl")),
               "the session was not asked for")
    assert len(run.left_running()) == LAYERS - 1
    os.kill(run.process.pid, signal.SIGTERM)
    run.finish()
    nothing_left(run)
    assert run.exit_code == 1 and run.record["stop_reason"] == "interrupted"


@pytest.fixture
def side_by_side(tmp_path, workdir, project_root):
    """Starts runs that have a folder, a target and a project of their own each."""
    runs = []

    def start(scenario):
        folder = tmp_path / f"run-{len(runs)}"
        folder.mkdir()
        runs.append(run_bbtg(folder, shutil.copytree(workdir, folder / "target"),
                             shutil.copytree(project_root, folder / "project"), scenario, wait=False))
        return runs[-1]

    yield start
    for run in runs:
        run.kill()


def test_two_runs_at_once(side_by_side):
    ended = side_by_side(delegating())
    other = side_by_side(delegating({"steps": [DELEGATE, LIST, ["sleep", 4], ["say", "끝"]]}, {"steps": [LIST]}))
    wait_until(lambda: both_in_their_turn(ended) and the_delegated_one_is_back(other), "they did not get that far")
    os.kill(ended.process.pid, signal.SIGTERM)
    ended.finish()
    nothing_left(ended)
    assert ended.record["stop_reason"] == "interrupted"
    assert set(pids_of(other, 0).values()) == set(other.left_running()) and other.left_folders() != []
    completed(other.finish())
    nothing_left(other)


def test_req293_another_kiro_cli_is_left_alone(bbtg, tmp_path):
    """One the user runs, started before the run and not by it."""
    folder = tmp_path / "of-the-user"
    (folder / ".kiro/agents").mkdir(parents=True)
    (folder / ".kiro/agents/bbtg.json").write_text(json.dumps(
        {"prompt": "", "mcpServers": {"bbtg": {"env": {"BBTG_AGENT": '{"depth": 0}'}}}}))
    env, records = install(folder, {"main": {"chat": "stays"}})
    other = subprocess.Popen([shutil.which("kiro-cli", path=env["PATH"]), "acp", "--agent-engine", "v3"], cwd=folder,
                             env=env, stdin=subprocess.PIPE, preexec_fn=signals_at_default)
    try:
        wait_until(lambda: any(records.glob("*/depth")), "the other kiro-cli did not start")
        run = bbtg(delegating(), wait=False)
        wait_until(lambda: both_in_their_turn(run), "the delegated session did not get that far")
        os.kill(run.process.pid, signal.SIGTERM)
        run.finish()
        nothing_left(run)
        assert len(still_running(records, certain=True)) == LAYERS - 1 == len(recorded_pids(records))
    finally:
        kill_recorded(records)
        other.kill()
        other.wait()
        other.stdin.close()


def test_req292_what_is_left_is_told(stand, workdir, project_root, monkeypatch, capsys):
    """A child that nothing ends, by way of a made-up process table; its number is above any real PID."""
    secret, stuck = "v4lue-of-a-secret", 10_000_001
    write_policy(project_root, secrets={"env_names": ["BBTG_TEST_SECRET"]})
    monkeypatch.setenv("BBTG_TEST_SECRET", secret)
    run = stand.play({})
    made = []

    def with_a_stuck_child(root_pid):
        made.append(root_pid)
        return Descendants(root_pid, lambda: {**process_table(), stuck: (
            root_pid, "start", "U", f"stuck {'x' * 85} {secret}", 0)})

    monkeypatch.setattr(kiro_cli, "Descendants", with_a_stuck_child)
    monkeypatch.setattr(kiro_cli, "end", partial(kiro_cli.end, wait_s=1, grace_s=0.2))
    monkeypatch.setattr(proctree, "KILL_WAIT_S", 0.2)
    code = cli.main(["run", "--workdir", str(workdir), "--request", "요청", "--project-root", str(project_root),
                     "--runtime", "kiro"])
    told = [line for line in capsys.readouterr().err.splitlines() if line.startswith("bbtg: ")]
    (path,) = project_root.glob(".run-state/*/runs/*.json")
    record = json.loads(path.read_text(encoding="utf-8"))
    assert len(made) == 1 and code == 1 and record["stop_reason"] == "completed"
    assert record["cleanup_error"].endswith(f": {stuck} stuck") and told == [f"bbtg: {record['cleanup_error']}"]
    kept = [one for one in (project_root / ".run-state").rglob("*") if one.is_file()]
    assert not any(secret[:6] in one.read_text(encoding="utf-8") for one in kept)
    assert run.left_folders() == []


@pytest.mark.parametrize("secret", ["v4lue\nof-a-secret", "비밀번호-한글"], ids=["newline", "korean"])
def test_req292_no_argument_of_what_is_left_is_told(secret, stand, workdir, project_root, monkeypatch, capsys):
    """`ps` writes such characters in another way, so that the value would not be found and masked."""
    write_policy(project_root, secrets={"env_names": ["BBTG_TEST_SECRET"]})
    monkeypatch.setenv("BBTG_TEST_SECRET", secret)
    stand.play({})
    child = subprocess.Popen(["/bin/sh", "-c", "read line", f"--token={secret}"], stdin=subprocess.PIPE)
    try:
        ended = kiro_cli.end

        def with_one_left(process, found, **options):
            _, started, _, command, _ = process_table()[child.pid]
            assert "--token=" in command and secret not in command
            left, stopped = ended(process, found, **options)
            return [*left, Process(child.pid, started, command)], stopped

        monkeypatch.setattr(kiro_cli, "end", with_one_left)
        code = cli.main(["run", "--workdir", str(workdir), "--request", "요청", "--project-root", str(project_root),
                         "--runtime", "kiro"])
    finally:
        child.kill()
        child.wait()
        child.stdin.close()
    said = capsys.readouterr()
    told = [said.out, said.err, *(path.read_text(encoding="utf-8")
                                  for path in (project_root / ".run-state").rglob("*") if path.is_file())]
    assert code == 1 and f": {child.pid} sh" in said.err
    assert not any(word in text for word in ("--token", "of-a-secret", "read line") for text in told)
