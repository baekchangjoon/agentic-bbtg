"""The ACP connection against small peers, and the kiro adapter called from this process."""
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from evaluator.procgroup import Terminated
from harness.context import MAIN_AGENT, AgentRef, build_sub_prompt, build_system_prompt
from harness.policy import load_policy, settle_default_service
from harness.records import RecordStore, mask
from harness.runtime import acp, kiro_cli, tool_server
from harness.runtime.base import SessionSpec
from harness.runtime.claude_cli import ClaudeCliRuntime
from harness.runtime.kiro_cli import CORRECTION, RUN_FOLDER_ENV, KiroCliRuntime
from harness.runtime.proctree import Process, read_survivors, signals_noted
from harness.skills import list_skills
from tests.harness.claude_standin import run_bbtg_claude
from tests.harness.conftest import REPO_ROOT, write_policy
from tests.harness.context_support import fake_adapter_module
from tests.harness.kiro_standin import KiroRun, install, run_bbtg
from tests.harness.test_kiro_run import in_the_turn


# --- the connection --------------------------------------------------------------------------------------------------

@pytest.fixture
def connect():
    """Starts a Python peer; ends it, and anything in its group, whatever the test did."""
    made = []

    def start(code: str) -> acp.Connection:
        connection = acp.Connection([sys.executable, "-c", code], dict(os.environ), Path("/"), new_session=True)
        made.append(connection)
        return connection

    yield start
    for connection in made:
        try:
            os.killpg(connection.process.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):   # macOS answers EPERM for a group of zombies
            pass
        connection.process.wait()


ECHO = "import sys\nfor line in sys.stdin: print(line, end='', flush=True)"


def rest(connection, seconds=10.0) -> list[dict]:
    """Every message until the connection is closed."""
    messages, deadline = [], time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            message = connection.next(0.2)
        except acp.Closed:
            return messages
        if message is not None:
            messages.append(message)
    raise AssertionError(f"not closed: {messages}")


def test_messages_go_out_and_come_in_one_per_line(connect):
    connection = connect(ECHO)
    first = connection.request("첫 요청", {"text": "줄\n바꿈"})
    second = connection.request("another", {})
    connection.notify("told", {"a": 1})
    connection.reply(7, {"b": 2})
    connection.reply_error("x", -32601, "no")
    assert first != second
    assert [connection.next(10) for _ in range(5)] == [
        {"jsonrpc": "2.0", "id": first, "method": "첫 요청", "params": {"text": "줄\n바꿈"}},
        {"jsonrpc": "2.0", "id": second, "method": "another", "params": {}},
        {"jsonrpc": "2.0", "method": "told", "params": {"a": 1}},
        {"jsonrpc": "2.0", "id": 7, "result": {"b": 2}},
        {"jsonrpc": "2.0", "id": "x", "error": {"code": -32601, "message": "no"}}]
    started = time.monotonic()
    assert connection.next(0.3) is None
    assert 0.25 < time.monotonic() - started < 2


def test_what_was_sent_before_the_input_is_closed_arrives(connect):
    connection = connect(ECHO)
    connection.notify("last", {})
    connection.close_input()
    connection.close_input()
    connection.notify("too late", {})
    assert [message["method"] for message in rest(connection)] == ["last"]
    with pytest.raises(acp.Closed):   # and stays so
        connection.next(0)


def test_a_peer_that_does_not_read_blocks_nothing(connect):
    connection = connect("import time; time.sleep(30)")
    started = time.monotonic()
    connection.request("big", {"text": "x" * 5_000_000})
    connection.close_input()
    assert connection.next(0) is None
    assert time.monotonic() - started < 2


def test_signals_at_the_end_of_the_wait_do_not_make_it_endless(connect):
    """queue.SimpleQueue.get waits for ever when a handler that returns ran right at its deadline (CPython 3.12)."""
    connection = connect("import sys, time; time.sleep(8); print('{}', flush=True); time.sleep(30)")   # wakes it at last
    previous = signal.signal(signal.SIGALRM, lambda *_: None)
    started, longest = time.monotonic(), 0.0
    try:
        signal.setitimer(signal.ITIMER_REAL, 0.0003, 0.0003)
        while time.monotonic() - started < 2:
            before = time.monotonic()
            connection.next(0.002)
            longest = max(longest, time.monotonic() - before)
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)
    assert longest < 1


def test_messages_before_the_end_come_first(connect):
    connection = connect("print('{\"a\": 1}\\nnoise\\n[1]\\n\\n{\"a\": 2}')")
    connection.process.wait()
    assert rest(connection) == [{"a": 1}, {"a": 2}]


def test_bytes_that_are_not_text_are_skipped(connect):
    connection = connect("import sys; sys.stdout.buffer.write(b'\\xff\\xfe{\\n{\"a\": 1}\\n')")
    assert rest(connection) == [{"a": 1}]


def test_an_ended_process_is_closed_though_a_child_holds_the_output(connect):
    connection = connect("import subprocess, sys; print('{\"a\": 1}', flush=True); "
                         "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])")
    started = time.monotonic()
    assert rest(connection) == [{"a": 1}]
    assert time.monotonic() - started < 5


def test_an_input_that_cannot_be_written_closes_the_connection(connect):
    connection = connect("import os, time; os.close(0); print('{}', flush=True); time.sleep(30)")
    assert connection.next(10) == {}
    connection.notify("into nothing", {})
    assert rest(connection, 5) == []
    assert connection.process.poll() is None


def test_what_comes_soon_after_a_failed_write_is_still_received(connect):
    connection = connect("import os, time; os.close(0); print('{}', flush=True); time.sleep(0.25); "
                         "print('{\"last\": 1}', flush=True); time.sleep(30)")
    assert connection.next(10) == {}
    connection.notify("into nothing", {})
    started = time.monotonic()
    assert rest(connection, 5) == [{"last": 1}]
    assert time.monotonic() - started < 2


def test_the_end_of_stderr_is_kept_and_a_lot_of_it_blocks_nothing(connect):
    connection = connect("import sys; sys.stderr.write('가' + 'x' * 1_000_000 + 'the end'); sys.stderr.flush(); print('{}')")
    assert rest(connection) == [{}]
    tail = connection.stderr_tail()
    assert tail.endswith("xthe end") and len(tail) == 64 * 1024


def test_stderr_that_a_child_holds_open_is_waited_for_a_second_only(connect):
    connection = connect("import subprocess, sys; print('why', file=sys.stderr, flush=True); "
                         "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])")
    connection.process.wait()
    started = time.monotonic()
    assert connection.stderr_tail() == "why\n"
    assert time.monotonic() - started < 3


# --- the adapter -----------------------------------------------------------------------------------------------------

def make_spec(ctx, agent=MAIN_AGENT):
    return SessionSpec("SYSTEM PROMPT\n", ctx.workdir, agent, ctx)


class Stand:
    """The stand-in for a session started from this process."""

    def __init__(self, tmp_path, monkeypatch):
        self.tmp_path, self.monkeypatch = tmp_path, monkeypatch

    def play(self, scenario) -> KiroRun:
        env, records = install(self.tmp_path, scenario)
        for name in ("PATH", "HOME", "TMPDIR", "PYTHONPATH"):
            self.monkeypatch.setenv(name, env[name])
        for name in ("KIRO_HOME", RUN_FOLDER_ENV):
            self.monkeypatch.delenv(name, raising=False)
        self.monkeypatch.setattr("tempfile.tempdir", None)   # read TMPDIR again
        for name in ("kiro-cli", "claude", "docker"):
            assert shutil.which(name) == str(self.tmp_path / "fake-bin" / name)
        self.run = KiroRun(None, None, records, Path(env["HOME"]), Path(env["TMPDIR"]))
        return self.run


@pytest.fixture
def stand(tmp_path, monkeypatch):
    made = Stand(tmp_path, monkeypatch)
    yield made
    left, failures = made.run.left_running(), made.run.failures()
    made.run.kill()
    assert left == [] and failures == []


def test_the_runtime_says_what_it_is():
    runtime = KiroCliRuntime()
    assert (runtime.name, runtime.cost_unit, runtime.supports_native_skills) == ("kiro", "credits", False)
    assert runtime.model == "auto" and KiroCliRuntime("glm-5").model == "glm-5"


def test_both_adapters_give_their_tool_server_the_same(make_ctx, project_root, monkeypatch):
    write_policy(project_root, secrets={"env_names": ["BBTG_TEST_TOKEN", "BBTG_UNSET_TOKEN"]})
    monkeypatch.setenv("BBTG_TEST_TOKEN", "v4lue")
    ctx, agent = make_ctx(), AgentRef("child", "main", 1)
    env = tool_server.environment(ctx, agent, "claude", None)
    assert env == {"BBTG_CTX": ctx.to_json(), "BBTG_AGENT": agent.to_json(), "BBTG_RUNTIME": "claude",
                   "BBTG_MODEL": "", "PYTHONPATH": str(REPO_ROOT), "BBTG_CONTEXT_ADAPTER_PATHS": "",
                   "BBTG_SECRET_NAMES": "BBTG_TEST_TOKEN"}
    command, args = tool_server.command()
    config = ClaudeCliRuntime().start_session(make_spec(ctx, agent))._mcp_config()
    assert config == {"mcpServers": {"bbtg": {"command": command, "args": args, "env": env}}}


def test_the_tool_server_of_kiro_is_told_of_the_context_stores(make_ctx, project_root, tmp_path, monkeypatch):
    folder = fake_adapter_module(tmp_path, kind="fake_ro", config_schema={
        "type": "object", "additionalProperties": False, "properties": {"token_env": {"type": "string"}}})
    (tmp_path / "link").symlink_to(folder)
    monkeypatch.setenv("BBTG_CONTEXT_ADAPTER_PATHS", str(tmp_path / "link"))
    monkeypatch.setenv("BBTG_STORE_TOKEN", "st0re-v4lue")
    write_policy(project_root, context={"stores": [
        {"name": "ext", "kind": "fake_ro", "access": "read_only", "token_env": "BBTG_STORE_TOKEN"}]})
    server = idle_engine(make_ctx())._server_entry("/run-folder")
    assert server["env"]["BBTG_CONTEXT_ADAPTER_PATHS"] == str(folder.resolve())
    assert server["env"]["BBTG_SECRET_NAMES"] == "BBTG_STORE_TOKEN" and "st0re-v4lue" not in json.dumps(server)


def test_an_adapter_folder_the_engine_would_change_starts_nothing(stand, make_ctx, tmp_path, monkeypatch):
    folder = tmp_path / "adapters-${HOME}"
    folder.mkdir()
    monkeypatch.setenv("BBTG_CONTEXT_ADAPTER_PATHS", str(folder))
    run = stand.play({})
    result = KiroCliRuntime(outermost=True).start_session(make_spec(make_ctx())).send("x")
    assert result.stop_reason == "error" and "BBTG_CONTEXT_ADAPTER_PATHS" in result.final_text
    assert "${" not in result.final_text and result.usage.credits == 0.0
    assert run.pids() == [] and run.left_folders() == []


def test_req282_the_correction_ends_the_prompt_of_every_kiro_session(tmp_path, workdir, project_root, make_ctx):
    run = run_bbtg(tmp_path, workdir, project_root,
                   {"main": {"steps": [["call", "delegate", {"mode": "session", "task": "x"}]]}})
    assert run.exit_code == 0, (run.stdout, run.stderr)
    main, sub = run.sessions
    ctx = settle_default_service(make_ctx())
    policy = load_policy(ctx.policy_path, ctx)
    assert main.agent["prompt"] == build_system_prompt(ctx, policy) + "\n\n" + CORRECTION
    assert sub.agent["prompt"] == build_sub_prompt(ctx, policy, None, skills=list_skills(project_root)) + "\n\n" + CORRECTION


def test_req282_the_claude_prompt_is_unchanged(tmp_path, workdir, project_root, make_ctx):
    run = run_bbtg_claude(tmp_path, workdir, project_root)
    assert run.exit_code == 0, (run.stdout, run.stderr)
    ((_, argv),) = run.sessions
    ctx = make_ctx()
    assert argv[argv.index("--system-prompt") + 1] == build_system_prompt(ctx, load_policy(ctx.policy_path))


# test_kiro_real_engine.py does the same with the real engine
def test_a_start_can_be_checked_without_a_request(stand, make_ctx):
    run = stand.play({"main": {"chat": "stays"}})
    check = KiroCliRuntime(outermost=True).start_session(make_spec(make_ctx())).check_start()
    assert check.problem is None and check.content_collection == "disabled" and "auto" in check.models
    (session,) = run.sessions
    assert [message["method"] for message in session.received] == ["initialize", "session/new"]
    assert check.session_id.startswith("sess_") and set(run.pids()) <= {one.pid for one in check.processes}
    assert len(run.pids()) == 4 and run.left_running() == [] and run.left_folders() == []


@pytest.mark.parametrize("script, told", [
    ({"auth_error": True}, "Not logged in"), ({"mode": "vibe"}, "the mode is vibe"),
    ({"die_in_start": True}, "ended before the session was over")])
def test_the_check_of_a_start_tells_the_problem(script, told, stand, make_ctx):
    run = stand.play({"main": script})
    check = KiroCliRuntime(outermost=True).start_session(make_spec(make_ctx())).check_start()
    assert told in check.problem and check.processes != []
    assert run.left_running() == [] and run.left_folders() == []


def test_the_check_of_a_start_tells_that_kiro_cli_is_not_installed(make_ctx, tmp_path, monkeypatch):
    ctx, empty = make_ctx(), tmp_path / "empty"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    assert shutil.which("kiro-cli") is None
    check = KiroCliRuntime(outermost=True).start_session(make_spec(ctx)).check_start()
    assert "kiro-cli was not found" in check.problem
    assert (check.session_id, check.processes, check.models, check.content_collection) == ("", [], [], None)


def test_the_prompt_is_written_as_text_and_only_for_the_user(stand, make_ctx, monkeypatch):
    """The folder holds the whole system prompt: nobody else may read it, and it goes when the session does."""
    seen = {}
    run = stand.play({})

    def look(process, found, **options):
        (folder,) = run.left_folders()
        seen["modes"] = {path.stat().st_mode & 0o777 for path in (folder, *folder.iterdir())}
        seen["text"] = next(folder.rglob("bbtg.json")).read_text(encoding="utf-8")
        return ended(process, found, **options)

    ended = kiro_cli.end
    monkeypatch.setattr(kiro_cli, "end", look)
    result = KiroCliRuntime(outermost=True).start_session(make_spec(make_ctx())).send("요청")
    assert (result.final_text, result.stop_reason) == ("끝", "completed")
    assert seen["modes"] == {0o700} and "런타임이 덧붙인 글" in seen["text"]
    assert run.left_folders() == []


def test_a_delegated_session_uses_the_folder_of_the_run_and_leaves_it(stand, make_ctx, monkeypatch, tmp_path):
    """On a worker thread, as in the tool server."""
    run = stand.play({"sub": {"steps": [["say", "하위"]]}})
    folder = tmp_path / "run-folder"
    folder.mkdir()
    monkeypatch.setenv(RUN_FOLDER_ENV, str(folder))
    results = []
    session = KiroCliRuntime().start_session(make_spec(make_ctx(), AgentRef("child", "main", 1)))
    worker = threading.Thread(target=lambda: results.append(session.send("x")))
    worker.start()
    worker.join(60)
    assert results[0].final_text == "하위"
    (seen,) = run.sessions
    assert folder in seen.cwd.parents and folder in Path(seen.env["KIRO_HOME"]).parents
    assert seen.agent["mcpServers"]["bbtg"]["env"][RUN_FOLDER_ENV] == str(folder)
    assert folder.is_dir() and list(folder.iterdir()) == [] and run.left_folders() == []


@pytest.mark.parametrize("outermost", [True, False])
def test_only_the_outermost_session_leads_a_process_session(outermost, stand, make_ctx, monkeypatch):
    stand.play({})
    seen = []

    def look(process, found, **options):
        seen.append(os.getsid(process.pid) == process.pid)
        return ended(process, found, **options)

    ended = kiro_cli.end
    monkeypatch.setattr(kiro_cli, "end", look)
    KiroCliRuntime(outermost=outermost).start_session(make_spec(make_ctx())).send("x")
    assert seen == [outermost]


def test_an_interruption_during_the_turn_goes_on_after_the_cleanup(stand, make_ctx):
    run = stand.play({"main": {"steps": [["sleep", 60]]}})

    def interrupt():
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and not in_the_turn(run):
            time.sleep(0.05)
        os.kill(os.getpid(), signal.SIGINT)

    threading.Thread(target=interrupt, daemon=True).start()
    started = time.monotonic()
    with pytest.raises(KeyboardInterrupt):
        KiroCliRuntime(outermost=True).start_session(make_spec(make_ctx())).send("x")
    assert time.monotonic() - started < 20
    assert len(run.pids()) == 3 and run.left_running() == [] and run.left_folders() == []


def test_an_interruption_while_the_credits_of_a_cut_turn_are_waited_for(stand, make_ctx, project_root, monkeypatch):
    monkeypatch.setattr(kiro_cli, "CREDITS_WAIT_S", 60)
    write_policy(project_root, limits={"max_wall_minutes": 0.1})
    run, ctx = stand.play({"main": {"steps": [["sleep", 60]], "credits": None}}), make_ctx()
    RecordStore(ctx.state_dir, ctx.run_id, []).append_session(MAIN_AGENT, "main", None)
    told = []

    def interrupt():
        deadline = time.monotonic() + 40
        while time.monotonic() < deadline and not any(
                '"session/cancel"' in path.read_text() for path in run.records_folder.glob("*/received.jsonl")):
            time.sleep(0.05)
        told.append(time.monotonic())
        os.kill(os.getpid(), signal.SIGINT)

    threading.Thread(target=interrupt, daemon=True).start()
    with pytest.raises(KeyboardInterrupt):
        KiroCliRuntime(outermost=True).start_session(make_spec(ctx)).send("x")
    assert time.monotonic() - told[0] < 20 and len(run.sessions[0].sent("session/cancel")) == 1
    assert run.left_running() == [] and run.left_folders() == []


def test_an_interruption_raised_by_other_means_leads_through_the_cleanup(stand, make_ctx, monkeypatch):
    run = stand.play({"main": {"steps": [["sleep", 60]]}})
    before = [signal.getsignal(number) for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)]
    following = acp.Connection.next

    def interrupted(connection, timeout_s):
        if in_the_turn(run):
            raise Terminated("SIGTERM")
        return following(connection, timeout_s)

    monkeypatch.setattr(acp.Connection, "next", interrupted)
    with pytest.raises(Terminated):
        KiroCliRuntime(outermost=True).start_session(make_spec(make_ctx())).send("x")
    assert len(run.pids()) == 3 and run.left_running() == [] and run.left_folders() == []
    assert [signal.getsignal(number) for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)] == before


def test_what_could_not_be_ended_is_noted(stand, make_ctx, monkeypatch):
    stand.play({})
    ended = kiro_cli.end
    monkeypatch.setattr(kiro_cli, "end", lambda *args, **options: (
        [*ended(*args, **options)[0], Process(4242, "start", "stuck")], None))
    ctx = make_ctx()
    KiroCliRuntime(outermost=True).start_session(make_spec(ctx)).send("x")
    assert read_survivors(ctx.state_dir) == ["4242 stuck"]


def test_credits_that_never_come_are_unknown_and_the_work_is_still_done(stand, make_ctx, monkeypatch):
    monkeypatch.setattr(kiro_cli, "CREDITS_WAIT_S", 0.3)
    stand.play({"main": {"credits": None}})
    result = KiroCliRuntime(outermost=True).start_session(make_spec(make_ctx())).send("x")
    assert (result.final_text, result.stop_reason, result.usage.credits) == ("끝", "completed", None)


def test_req290_the_session_file_is_read_after_the_engine_has_ended(stand, make_ctx, monkeypatch):
    """The real engine writes its credits also when its input is closed during a tool call."""
    run = stand.play({"main": {"credits": None}})

    def write_late(process, found, **options):
        ending = ended(process, found, **options)
        (file,) = next(run.left_folders()[0].rglob("home")).glob("sessions/*/sess_*/messages.jsonl")
        with open(file, "a") as out:
            out.write(json.dumps({"payload": {"type": "usage_summary", "promptTurnSummaries": [
                {"unit": "credit", "usage": 0.4}]}}) + "\n")
        return ending

    ended = kiro_cli.end
    monkeypatch.setattr(kiro_cli, "end", write_late)
    monkeypatch.setattr(kiro_cli, "CREDITS_WAIT_S", 0.3)
    result = KiroCliRuntime(outermost=True).start_session(make_spec(make_ctx())).send("x")
    assert (result.stop_reason, result.usage.credits) == ("completed", 0.4) and run.left_folders() == []


@pytest.mark.parametrize("change, reason, credits", [
    ({"prompt_error": "monthly usage limit"}, "monthly usage limit", None),
    ({"stop_reason": "refusal", "credits": [0.25]}, "refusal", 0.25),
    ({"steps": [["say", "하다 만 일"], ["die"]]}, "kiro-cli ended", None)], ids=["error", "stop reason", "engine gone"])
def test_a_turn_that_does_not_end_as_it_should_is_an_error(change, reason, credits, stand, make_ctx, monkeypatch):
    monkeypatch.setattr(kiro_cli, "CREDITS_WAIT_S", 0.3)
    run = stand.play({"main": change})
    result = KiroCliRuntime(outermost=True).start_session(make_spec(make_ctx())).send("x")
    assert result.stop_reason == "error" and reason in result.final_text
    assert result.usage.credits == credits and run.left_folders() == []


def test_the_folder_goes_also_when_noting_the_survivors_fails(stand, make_ctx, monkeypatch):
    def full(*_):
        raise OSError("no space left")

    run = stand.play({})
    monkeypatch.setattr(kiro_cli, "note_survivors", full)
    with pytest.raises(OSError):
        KiroCliRuntime(outermost=True).start_session(make_spec(make_ctx())).send("x")
    assert run.left_folders() == []


def test_a_stop_signal_is_not_lost_when_the_cleanup_fails(stand, make_ctx, monkeypatch):
    def full(*_):
        os.kill(os.getpid(), signal.SIGINT)
        raise OSError("no space left")

    run = stand.play({})
    monkeypatch.setattr(kiro_cli, "note_survivors", full)
    with pytest.raises(KeyboardInterrupt):
        KiroCliRuntime(outermost=True).start_session(make_spec(make_ctx())).send("x")
    assert run.left_folders() == []


def idle_engine(ctx):
    """One that was not started, to hand messages to."""
    return kiro_cli._Engine(KiroCliRuntime(), make_spec(ctx), signals_noted())


SAY, CALL, LOAD = "agent_message_chunk", "tool_call", "tool_call_update"


@pytest.mark.parametrize("updates, final", [
    ([(SAY, "뒤"), (SAY, "의 "), (SAY, "글")], "뒤의 글"),
    ([(SAY, "처음"), (CALL, ""), (SAY, "앞"), (CALL, ""), (LOAD, "")], "앞"),
    ([(SAY, "앞"), (LOAD, ""), (SAY, "뒤")], "뒤"),   # loading a tool comes without a tool_call before it
    ([(SAY, "앞"), (CALL, ""), (SAY, "\n")], "앞"),
    ([(SAY, "앞"), ("agent_thought_chunk", "생각")], "앞"),
    ([(CALL, "")], "")])
def test_req284_which_text_is_the_final_one(updates, final, make_ctx):
    engine = idle_engine(make_ctx())
    for kind, text in updates:
        engine._handle({"method": "session/update", "params": {"update": {
            "sessionUpdate": kind, "content": {"type": "text", "text": text}}}})
    assert engine.text.final() == final


@pytest.mark.parametrize("odd", [[], {}, ["x"], {"a": 1}, None, True, 1.5])
def test_names_and_numbers_of_another_shape_read_as_absent(odd, make_ctx):
    engine = idle_engine(make_ctx())
    for message in ({"id": odd, "result": {}}, {"id": odd, "method": "session/request_permission", "params": {}},
                    {"id": 1, "method": odd}, {"method": odd},
                    {"method": "_kiro/mcp/status", "params": {"servers": [
                        {"name": odd, "status": "connected"}, {"name": "bbtg", "status": odd}]}},
                    {"method": "_kiro/tools/didChange", "params": {"tags": [{"tag": odd}, {"tag": "read"}]}}):
        engine._handle(message)
    assert engine.answers.keys() <= {1} and engine.servers == {"bbtg": None} and engine.tags == {"read"}


@pytest.mark.parametrize("entries, credits", [
    ([{"unit": "credit", "usage": 0.25}, {"unit": "token", "usage": 100}], 0.25), ([{"unit": "credit", "usage": 0}], 0.0),
    ([{"unit": "token", "usage": 100}], None), ([], None), (None, None), ([{"unit": "credit"}, "x"], None),
    ([{"unit": "credit", "usage": 0.25}, {"unit": "credit", "usage": -1}], None),
    ([{"unit": "credit", "usage": "1"}, {"unit": "credit", "usage": 0.25}], None),
    ([{"unit": "credit", "usage": sys.float_info.max}] * 2, None)])
def test_req287_only_entries_in_credits_count(entries, credits, make_ctx):
    engine = idle_engine(make_ctx())
    engine.sent = True
    engine._handle({"method": "session/update", "params": {"update": {"sessionUpdate": "session_info_update", "_meta": {
        "kiro": {"kind": "turn_completion", "promptTurnSummaries": entries}}}}})
    assert engine.reported and engine.credits() == credits


def test_req292_the_descendants_are_looked_for_before_the_cancel_is_sent(make_ctx):
    """What the engine ends upon the cancel may leave children whose parent link is then lost."""
    engine, order = idle_engine(make_ctx()), []
    engine.found = SimpleNamespace(update=lambda: order.append("look"))
    engine.connection = SimpleNamespace(notify=lambda method, params: order.append(method))
    engine.reported = True
    engine._cancel()
    assert order == ["look", "session/cancel"]


def test_a_folder_that_cannot_be_removed_is_told(stand, make_ctx, monkeypatch):
    run = stand.play({})
    monkeypatch.setattr(kiro_cli.shutil, "rmtree", lambda *args, **options: None)
    ctx = make_ctx()
    KiroCliRuntime(outermost=True).start_session(make_spec(ctx)).send("x")
    (folder,) = run.left_folders()
    assert read_survivors(ctx.state_dir) == [f"folder left behind: {folder.resolve()}"]


def test_a_limit_reached_before_the_request_cost_nothing(stand, make_ctx, project_root):
    write_policy(project_root, limits={"max_wall_minutes": 0.0001})
    run = stand.play({})
    ctx = make_ctx()
    RecordStore(ctx.state_dir, ctx.run_id, []).append_session(MAIN_AGENT, "main", None)
    result = KiroCliRuntime(outermost=True).start_session(make_spec(ctx)).send("x")
    assert result.stop_reason == "limit:max_wall_minutes" and result.usage.credits == 0.0
    assert not any(session.sent("session/prompt") for session in run.sessions) and run.left_folders() == []


# --- the start -------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("silent", ["initialize", "session/new"])
def test_req281_the_start_has_a_limit(silent, tmp_path, workdir, project_root):
    started = time.monotonic()
    run = run_bbtg(tmp_path, workdir, project_root, {"main": {"silent": silent}},
                   env={"BBTG_KIRO_START_LIMIT_S": "2"})
    assert time.monotonic() - started < 10
    assert run.exit_code == 1 and run.record["stop_reason"] == "error" and silent in run.record["final_text"]
    assert run.record["usage"]["credits"] == 0 and "credits_incomplete" not in run.record["usage"]
    assert [message["method"] for message in run.sessions[0].received][-1] == silent
    assert run.left_running() == [] and run.left_folders() == []


@pytest.mark.parametrize("name", ["BBTG_KIRO_START_LIMIT_S", "BBTG_KIRO_MODEL_WAIT_S"])
@pytest.mark.parametrize("value", ["soon", "nan", "-1"])
def test_req281_a_malformed_time_is_refused_by_name(name, value, tmp_path, workdir, project_root):
    run = run_bbtg(tmp_path, workdir, project_root, {}, env={name: value})
    assert run.exit_code == 2 and run.pids() == [] and run.record is None
    assert run.stderr.startswith("bbtg: ") and len(run.stderr.splitlines()) == 1
    assert name in run.stderr and value in run.stderr


def test_req281_the_limits_that_apply_when_none_is_given():
    """In a process of its own, for they are read when the module is."""
    env = {name: value for name, value in os.environ.items() if not name.startswith("BBTG_KIRO_")}
    told = subprocess.run([sys.executable, "-c", "from harness.runtime import kiro_cli as kiro; "
                                                 "print(kiro.START_LIMIT_S, kiro.MODEL_WAIT_S)"],
                          cwd=REPO_ROOT, env=env, capture_output=True, text=True, check=True).stdout
    assert [float(one) for one in told.split()] == [90, 15]


def test_req281_a_shorter_run_limit_wins(tmp_path, workdir, project_root):
    write_policy(project_root, limits={"max_wall_minutes": 0.05})   # 3 s
    run = run_bbtg(tmp_path, workdir, project_root, {"main": {"silent": "session/new"}},
                   env={"BBTG_KIRO_START_LIMIT_S": "20"})
    assert run.exit_code == 1 and run.record["stop_reason"] == "limit:max_wall_minutes"
    assert run.record["usage"]["credits"] == 0 and not run.sessions[0].sent("session/prompt")
    assert run.left_running() == [] and run.left_folders() == []


def test_req281_the_limit_does_not_reach_into_the_turn(stand, make_ctx, monkeypatch):
    """The clock jumps past the limit when the turn begins, so that the start may be as slow as the machine is."""
    ahead, turn = [0.0], kiro_cli._Engine.take_turn

    def later(engine, message):
        ahead[0] = kiro_cli.START_LIMIT_S + 60
        return turn(engine, message)

    monkeypatch.setattr(kiro_cli, "time", SimpleNamespace(monotonic=lambda: time.monotonic() + ahead[0]))
    monkeypatch.setattr(kiro_cli._Engine, "take_turn", later)
    stand.play({"main": {"steps": [["sleep", 0.5], ["say", "끝"]]}})
    result = KiroCliRuntime(outermost=True).start_session(make_spec(make_ctx())).send("x")
    assert (result.final_text, result.stop_reason) == ("끝", "completed") and ahead[0] > 0


def as_expected(**changes):
    """What the engine has told of a session with two of our tools."""
    return SimpleNamespace(**{"mode": "bbtg", "servers": {"bbtg": "connected"}, "models": ["auto", "glm-5"],
                              "tags": {"read", "@bbtg/delegate", "@bbtg/list_files"}, "collection": "disabled", **changes})


@pytest.mark.parametrize("changes, word", [
    ({}, None), ({"collection": None}, None),   # None: there is no such option
    ({"mode": None}, "mode"), ({"servers": {}}, "bbtg"), ({"servers": {"bbtg": "connecting"}}, "connecting"),
    ({"servers": {"bbtg": "connected", "intruder": "failed"}}, "intruder"), ({"tags": {"read", "@bbtg/list_files"}}, "delegate"),
    ({"tags": {"@bbtg/delegate", "@bbtg/list_files", "@bbtg/more"}}, "@bbtg/more"),
    ({"models": []}, "glm-5"), ({"collection": "None"}, "contentCollection")])
def test_req280_what_is_wrong_with_a_session(changes, word):
    problem = kiro_cli.start_problem(as_expected(**changes), {"delegate", "list_files"}, "glm-5")
    assert problem is None if word is None else word in problem and "list_files" not in problem


def test_req280_auto_is_not_waited_for(stand, make_ctx):
    """Listed at once by the real engine: when it is not, no later list is waited for."""
    run = stand.play({"main": {"models": ["glm-5"], "late_models": 3}})
    started = time.monotonic()
    result = KiroCliRuntime(outermost=True).start_session(make_spec(make_ctx())).send("x")
    assert time.monotonic() - started < 10 and result.stop_reason == "error" and "auto" in result.final_text
    assert result.usage.credits == 0.0 and not run.sessions[0].sent("session/prompt")


def test_req280_an_option_of_another_shape_is_not_taken_as_disabled(make_ctx):
    engine = idle_engine(make_ctx())
    for options in ([{"id": "contentCollection"}], [{"id": "contentCollection", "currentValue": ["disabled"]}]):
        engine._handle({"method": "session/update", "params": {"update": {
            "sessionUpdate": "config_option_update", "configOptions": options}}})
        assert engine.collection not in (None, "disabled")


# --- errors ----------------------------------------------------------------------------------------------------------

def test_req294_a_secret_cut_where_the_kept_errors_begin_leaves_no_piece(stand, make_ctx, project_root, monkeypatch):
    """Masked, the 64 KB that are kept shrink to a few hundred characters: their beginning is told too."""
    write_policy(project_root, secrets={"env_names": ["BBTG_TEST_SECRET"]})
    secret = "".join(chr(0xAC00 + number) for number in range(400))   # 1,200 bytes: the cut is within a character
    monkeypatch.setenv("BBTG_TEST_SECRET", secret)
    stand.play({"main": {"steps": [["stderr", secret * 60 + "the end."], ["die"]]}})
    result = KiroCliRuntime(outermost=True).start_session(make_spec(make_ctx())).send("x")
    assert result.stop_reason == "error" and result.final_text.endswith("\n\n***the end.")
    assert not set(secret) & set(result.final_text)


@pytest.mark.parametrize("text, told", [
    ("kX9secretvaluek boom", "*** boom"),   # begins with a whole secret, whose first letter is also its last
    ("X9secretvaluek boom", "*** boom"), ("k boom", "*** boom"), ("\ufffd9secretvaluekkX9secretvaluek", "***"),
    ("valuekX9secretvaluek boom", "*** boom"),   # the end of one and the beginning of the next share a letter
    ("no piece", "no piece")])
def test_req294_a_cut_text_is_masked_from_its_beginning(text, told, make_ctx):
    engine = idle_engine(make_ctx())
    engine.records = SimpleNamespace(secrets=["kX9secretvaluek"], redact=lambda one: mask(one, ["kX9secretvaluek"]))
    engine.connection = SimpleNamespace(stderr_tail=lambda: text, stderr_cut=True)
    assert engine.last_errors() == told


def test_req294_what_an_uncut_error_begins_with_is_kept(stand, make_ctx, project_root, monkeypatch):
    write_policy(project_root, secrets={"env_names": ["BBTG_TEST_SECRET"]})
    monkeypatch.setenv("BBTG_TEST_SECRET", "a long secret: no")
    stand.play({"main": {"steps": [["stderr", "no space left"], ["die"]]}})
    result = KiroCliRuntime(outermost=True).start_session(make_spec(make_ctx())).send("x")
    assert result.final_text.endswith("\n\nno space left")


@pytest.mark.parametrize("name, problem", [
    ("mkdtemp", OSError("no space left")), ("Popen", PermissionError("kiro-cli may not be run"))])
def test_a_failure_before_the_request_is_told_and_cost_nothing(name, problem, stand, make_ctx, monkeypatch):
    def fail(*_, **__):
        raise problem

    run = stand.play({})
    module = kiro_cli.tempfile if name == "mkdtemp" else acp.subprocess
    with monkeypatch.context() as patch:
        patch.setattr(module, name, fail)
        result = KiroCliRuntime(outermost=True).start_session(make_spec(make_ctx())).send("x")
    assert result.stop_reason == "error" and str(problem) in result.final_text and result.usage.credits == 0.0
    assert run.pids() == [] and run.left_folders() == []
