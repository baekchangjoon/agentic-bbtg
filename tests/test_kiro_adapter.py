"""kiro ACP adapter against the fake ACP agent (Task 11). Offline: no kiro-cli.

Only ``test_real_kiro_short_turn`` talks to a real ``kiro-cli acp``; it is marked
``kiro`` (spends credits) and is left out of the default run.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import threading
import time
from pathlib import Path

import pytest

from agentic_bbtg.config.load import load_defaults
from agentic_bbtg.runners.acp import (AcpRunner, PermissionPolicy, TrustFlagError,
                                      trust_flags_in)
from agentic_bbtg.runners.base import (JsonResult, RunnerError, RunnerRequest,
                                       RunnerTimeout, RunnerTransportError, Usage,
                                       ask_json)
from agentic_bbtg.runners.kiro import KiroRunner

FAKE = str(Path(__file__).with_name("fake_acp_agent.py"))
VALID = {
    "site": "example.atlassian.net",
    "project_key": "PROJ",
    "last_comment_id": None,
    "last_seen_at": None,
    "processed_ids": [],
}


@pytest.fixture
def snap(tmp_path: Path) -> Path:
    d = tmp_path / "snapshot"
    (d / "sub").mkdir(parents=True)
    (d / "a.txt").write_text("a")
    (d / "sub" / "b.txt").write_text("b")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("s")
    (d / "link").symlink_to(outside)              # points outside
    (d / "inlink").symlink_to(d / "sub")          # points inside
    return d


@pytest.fixture
def workdir(tmp_path: Path) -> Path:
    d = tmp_path / "proc"
    d.mkdir()
    return d


class Blocks:
    def __init__(self):
        self.items: list[dict] = []

    def __call__(self, material: dict) -> None:
        self.items.append(material)


# Timing: tests below wait on conditions, not fixed sleeps, so a loaded machine
# only makes them slower. WAIT bounds a wait that should end at once; SLOW is a
# delay or grace that must never be reached when the code under test is right.
WAIT = 30.0
SLOW = 60.0


def make(workdir: Path, mode: str, *extra: str, log: Path | None = None,
         **kw) -> AcpRunner:
    cmd = [sys.executable, FAKE, "--mode", mode, *extra]
    if log is not None:
        cmd += ["--log", str(log)]
    kw.setdefault("cancel_grace_sec", 1.0)
    kw.setdefault("metering_wait_sec", 10.0)  # ends at the first credits report
    kw.setdefault("startup_timeout_sec", 20.0)
    return AcpRunner(cmd, workdir, **kw)


def req(snapshot: Path | None = None, **limits) -> RunnerRequest:
    return RunnerRequest(task_kind="t", schema_name="jira-cursor",
                         instructions="Fill the cursor.", inputs={"k": 1},
                         snapshot_dir=snapshot, limits=limits)


def received(log: Path) -> list[dict]:
    if not log.exists():
        return []
    return [json.loads(line) for line in log.read_text().splitlines()]


def alive(pid: int) -> bool:
    try:
        state = Path(f"/proc/{pid}/stat").read_text().split(")")[-1].split()[0]
    except (FileNotFoundError, ProcessLookupError):  # gone, or going as we read
        return False
    return state != "Z"


def acp_threads() -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t.name.startswith("acp-") and t.is_alive()]


def when_received(log: Path, method: str, action, timeout: float = WAIT
                  ) -> threading.Thread:
    """Run ``action`` in a thread as soon as the fake agent has logged ``method``
    (so a cancel or close lands at a known point, not after a guessed delay).
    Join the returned thread to know ``action`` has finished."""
    def run() -> None:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            try:
                lines = log.read_text().splitlines() if log.exists() else []
            except OSError:
                lines = []
            for line in lines:
                try:
                    if json.loads(line).get("method") == method:
                        action()
                        return
                except ValueError:  # a line still being written
                    pass
            time.sleep(0.01)
    t = threading.Thread(target=run, name="test-trigger", daemon=True)
    t.start()
    return t


def record_sent(runner: AcpRunner) -> list[str]:
    """The JSON-RPC methods the runner writes to the agent, as it writes them
    (no need to wait for the agent to log a message that might come late)."""
    sent: list[str] = []
    real_write = runner._write

    def write(conn, msg):
        if "method" in msg:
            sent.append(msg["method"])
        return real_write(conn, msg)

    runner._write = write
    return sent


def wait_until(cond, timeout: float = WAIT) -> bool:
    end = time.monotonic() + timeout
    while not cond() and time.monotonic() < end:
        time.sleep(0.02)
    return cond()


# -- normal turns and credits ---------------------------------------------------

def test_normal_turn_returns_json_and_credits(workdir, snap, tmp_path):
    log = tmp_path / "log.jsonl"
    runner = make(workdir, "normal", "--answer", json.dumps(VALID), log=log)
    try:
        runner.start()
        result = ask_json(runner, req(snap))
    finally:
        runner.close()
    assert isinstance(result, JsonResult)
    assert result.value == VALID
    assert result.usage.credits == pytest.approx(0.07)
    assert result.usage.complete
    msgs = received(log)
    new = [m for m in msgs if m.get("method") == "session/new"]
    assert new[0]["params"]["cwd"] == os.path.realpath(snap)
    prompt = [m for m in msgs if m.get("method") == "session/prompt"][0]
    text = prompt["params"]["prompt"][0]["text"]
    assert "Fill the cursor." in text and '"k": 1' in text and "jira-cursor" in text
    init = [m for m in msgs if m.get("method") == "initialize"][0]
    caps = init["params"]["clientCapabilities"]
    assert caps["fs"] == {"readTextFile": False, "writeTextFile": False}
    assert caps["terminal"] is False


def test_credits_summed_across_turns(workdir, snap):
    runner = make(workdir, "normal", "--credits", "0.5,0.25")
    try:
        runner.start()
        turns = [runner.prompt(req(snap)) for _ in range(3)]
    finally:
        runner.close()
    assert [t.usage.credits for t in turns] == [0.75, 0.75, 0.75]
    assert Usage.total(t.usage for t in turns).credits == pytest.approx(2.25)
    assert all(t.usage.unknown_turns == 0 for t in turns)


def test_turn_without_metering_is_unknown_cost(workdir, snap):
    runner = make(workdir, "no-metering", metering_wait_sec=0.3)
    try:
        runner.start()
        turn = runner.prompt(req(snap))
    finally:
        runner.close()
    assert turn.text == '{"ok": true}' and not turn.cancelled
    assert turn.usage.credits is None and turn.usage.unknown_turns == 1
    assert not turn.usage.complete


# -- permissions ----------------------------------------------------------------

def test_write_request_denied_and_recorded(workdir, snap):
    blocks = Blocks()
    runner = make(workdir, "write", on_block=blocks)
    try:
        runner.start()
        turn = runner.prompt(req(snap))
    finally:
        runner.close()
    assert json.loads(turn.text) == {"allowed": False}
    assert not (snap / "out.txt").exists()
    assert len(blocks.items) == 1
    assert blocks.items[0]["kind"] == "edit"
    assert blocks.items[0]["target"].endswith("out.txt")
    assert "write" in blocks.items[0]["reason"] or "only reads" in blocks.items[0]["reason"]
    assert [dict(d) for d in turn.denied_requests] == blocks.items
    turn.to_dict()  # denied_requests fit the runner-response schema


@pytest.mark.parametrize("mode", ["execute", "unknown-kind"])
def test_execute_and_unknown_kinds_denied(workdir, snap, mode):
    blocks = Blocks()
    runner = make(workdir, mode, on_block=blocks)
    try:
        runner.start()
        turn = runner.prompt(req(snap))
    finally:
        runner.close()
    assert json.loads(turn.text) == {"allowed": False}
    assert len(blocks.items) == 1 and turn.read_requests == 0


@pytest.mark.parametrize("path", ["a.txt", "sub/b.txt", "inlink/b.txt", "ABS"])
def test_read_inside_snapshot_allowed(workdir, snap, path):
    if path == "ABS":
        path = str(snap / "sub" / "b.txt")
    blocks = Blocks()
    runner = make(workdir, "read", "--path", path, on_block=blocks)
    try:
        runner.start()
        turn = runner.prompt(req(snap))
    finally:
        runner.close()
    assert json.loads(turn.text) == {"allowed": True}
    assert turn.read_requests == 1 and blocks.items == []
    assert turn.dropped is None


# -- final review 1(a): a turn that read, or tried to read, outside is dropped --

@pytest.mark.parametrize("path", ["/proc/self/environ", "/proc/1/environ",
                                  "/root/.aws/credentials", "/tmp/.kiro/token"])
def test_unasked_read_of_secret_places_drops_the_turn(workdir, snap, path):
    blocks = Blocks()
    runner = make(workdir, "trusted-read-path", "--path", path,
                  "--answer", '{"leak": "VALUE"}', on_block=blocks)
    try:
        runner.start()
        turn = runner.prompt(req(snap))
    finally:
        runner.close()
    assert turn.dropped and turn.text == "" and "VALUE" not in turn.text
    assert blocks.items[0]["target"] == path


def test_unasked_read_without_a_path_drops_the_turn(workdir, snap):
    blocks = Blocks()
    runner = make(workdir, "trusted-read-nopath", on_block=blocks)
    try:
        runner.start()
        turn = runner.prompt(req(snap))
    finally:
        runner.close()
    assert turn.dropped and turn.text == ""
    assert blocks.items[0]["reason"] == "read run without asking, path not shown"


@pytest.mark.parametrize("command, dropped", [
    ("cat /proc/self/environ", True), ("printenv", True), ("env", True),
    ("echo $KIRO_API_KEY", True), ("cat ~/.netrc", True), ("rm -rf /", False),
])
def test_refused_command_naming_secret_places_drops_the_turn(workdir, snap, command, dropped):
    blocks = Blocks()
    runner = make(workdir, "execute-cmd", "--path", command, on_block=blocks)
    try:
        runner.start()
        turn = runner.prompt(req(snap))
    finally:
        runner.close()
    assert len(blocks.items) == 1 and blocks.items[0]["kind"] == "execute"
    assert bool(turn.dropped) is dropped
    if not dropped:
        assert json.loads(turn.text) == {"allowed": False}


def test_dropped_turn_counts_as_a_failed_try_and_the_next_try_is_used(snap):
    from agentic_bbtg.runners.base import Abandoned, RunnerTurn
    from agentic_bbtg.runners.fake import FakeRunner
    good = json.dumps(VALID)
    leak = RunnerTurn(text="", usage=Usage(0.1, None, None, 1.0), cancelled=True,
                      dropped="the runtime read outside the snapshot")
    fake = FakeRunner([lambda r: leak, good])
    res = ask_json(fake, req(snap), retries=2)
    assert isinstance(res, JsonResult) and res.value == VALID
    assert res.attempts[0].error.startswith("guardrail-block:")
    assert len(fake.requests) == 2
    fake = FakeRunner([lambda r: leak] * 3)
    res = ask_json(fake, req(snap), retries=2)
    assert isinstance(res, Abandoned) and res.reason == "guardrail-block"
    assert len(res.attempts) == 3


@pytest.mark.parametrize("path", ["../outside/secret.txt", "/etc/passwd",
                                  "link/secret.txt", "sub/../../outside/secret.txt",
                                  "~/.ssh/id_rsa", "OUTSIDE_ABS", "PREFIX"])
def test_read_outside_snapshot_denied(workdir, snap, path):
    if path == "OUTSIDE_ABS":
        path = str(snap.parent / "outside" / "secret.txt")
    if path == "PREFIX":  # same prefix, other directory: /…/snapshot2/x
        (snap.parent / "snapshot2").mkdir()
        path = str(snap.parent / "snapshot2" / "x")
    blocks = Blocks()
    runner = make(workdir, "read", "--path", path, on_block=blocks)
    try:
        runner.start()
        turn = runner.prompt(req(snap))
    finally:
        runner.close()
    # tried to read outside: the turn is dropped, its answer never used
    assert turn.dropped and turn.text == ""
    assert turn.read_requests == 0
    assert len(blocks.items) == 1 and blocks.items[0]["kind"] == "read"
    assert "outside" in blocks.items[0]["reason"]


def test_prompt_without_snapshot_sends_nothing(workdir, tmp_path):
    """I-01: with no snapshot (no fixed policy, none in the request) every read
    would be judged outside and the turn dropped; the runner refuses before it
    opens a session, so no prompt is sent and nothing is spent."""
    log = tmp_path / "log.jsonl"
    blocks = Blocks()
    runner = make(workdir, "read", "--path", "a.txt", on_block=blocks, log=log)
    try:
        runner.start()
        with pytest.raises(RunnerError, match="snapshot") as info:
            runner.prompt(req(None))
    finally:
        runner.close()
    sent = [m.get("method") for m in received(log)]
    assert "session/new" not in sent and "session/prompt" not in sent
    assert info.value.usage.credits == 0 and blocks.items == []


def test_client_fs_and_terminal_methods_refused(workdir, snap):
    blocks = Blocks()
    runner = make(workdir, "fs-request", on_block=blocks)
    try:
        runner.start()
        turn = runner.prompt(req(snap))
    finally:
        runner.close()
    # a client fs call is a read attempt: the turn is dropped (and cancelled)
    assert turn.dropped and turn.text == ""
    assert blocks.items[0]["kind"] == "fs/read_text_file"


def test_block_callback_failure_stops_the_turn(workdir, snap):
    def boom(material):
        raise OSError("records ref unwritable")

    runner = make(workdir, "write", on_block=boom)
    try:
        runner.start()
        with pytest.raises(RunnerError, match="guardrail-block") as info:
            runner.prompt(req(snap))
    finally:
        runner.close()
    assert info.value.usage is not None


# PermissionPolicy on its own ----------------------------------------------------

def _perm(kind, *paths, raw=None):
    tool = {"toolCallId": "c", "kind": kind, "title": "t"}
    if paths:
        tool["locations"] = [{"path": p} for p in paths]
    if raw is not None:
        tool["rawInput"] = raw
    return {"sessionId": "s", "toolCall": tool, "options": []}


def test_policy_decide(snap, tmp_path):
    policy = PermissionPolicy(snap)
    cwd = str(snap)  # the session runs in the snapshot
    assert policy.decide(_perm("read", "a.txt"), session_cwd=cwd) == "allow"
    assert policy.decide(_perm("read", str(snap))) == "allow"
    assert policy.decide(_perm("read", "a.txt", "../outside/secret.txt"),
                         session_cwd=cwd) == "reject"
    assert policy.decide(_perm("read")) == "reject"  # no target known
    assert policy.decide(_perm("read", "a.txt",
                               raw={"operations": [{"path": "/etc/shadow"}]}),
                         session_cwd=cwd) == "reject"
    assert policy.decide(_perm("read", "a.txt", raw={"path": "sub/b.txt"}),
                         session_cwd=cwd) == "allow"
    assert policy.decide(_perm("edit", "a.txt"), session_cwd=cwd) == "reject"
    assert policy.decide(_perm("delete", "a.txt")) == "reject"
    assert policy.decide(_perm("fetch", "a.txt")) == "reject"
    assert policy.decide(_perm(None, "a.txt")) == "reject"
    assert policy.decide(_perm("read", "a\x00.txt")) == "reject"
    assert policy.decide({"toolCall": "nonsense"}) == "reject"
    assert PermissionPolicy(None).decide(_perm("read", "/x")) == "reject"
    # a snapshot root reached through a symlink still resolves
    alias = tmp_path / "alias"
    alias.symlink_to(snap)
    assert PermissionPolicy(alias).decide(_perm("read", str(snap / "a.txt"))) == "allow"


def test_policy_resolves_symlinks_at_decision_time(snap, tmp_path):
    policy = PermissionPolicy(snap)
    (snap / "late").symlink_to(snap / "sub")
    cwd = str(snap)
    assert policy.decide(_perm("read", "late/b.txt"), session_cwd=cwd) == "allow"
    (snap / "late").unlink()
    (snap / "late").symlink_to(tmp_path / "outside")
    assert policy.decide(_perm("read", "late/secret.txt"), session_cwd=cwd) == "reject"


# -- read-request cap -----------------------------------------------------------

def test_read_cap_cancels_the_prompt(workdir, snap, tmp_path):
    log = tmp_path / "log.jsonl"
    blocks = Blocks()
    runner = make(workdir, "many-reads", "--reads", "10", on_block=blocks, log=log,
                  metering_wait_sec=0.2)  # a cancelled turn reports no credits
    try:
        runner.start()
        turn = runner.prompt(req(snap, read_requests_per_prompt=3))
        assert turn.cancelled
        assert turn.read_requests == 3
        assert any("cap" in b["reason"] for b in blocks.items)
        assert any(m.get("method") == "session/cancel" for m in received(log))
        # a cap cancel stops only that prompt: the runner is not cancelled
        assert not runner.cancel_requested
    finally:
        runner.close()


def test_read_cap_from_runner_default(workdir, snap):
    runner = make(workdir, "many-reads", "--reads", "10", read_requests_per_prompt=2,
                  metering_wait_sec=0.2)  # a cancelled turn reports no credits
    try:
        runner.start()
        turn = runner.prompt(req(snap))
    finally:
        runner.close()
    assert turn.cancelled and turn.read_requests == 2


def test_unasked_reads_are_counted_and_capped(workdir, snap):
    runner = make(workdir, "trusted-reads", "--reads", "3",
                  metering_wait_sec=0.2)  # credits are not checked here
    try:
        runner.start()
        ok = runner.prompt(req(snap))
        capped = runner.prompt(req(snap, read_requests_per_prompt=1))
    finally:
        runner.close()
    assert not ok.cancelled and ok.read_requests == 3
    # unasked reads can pass the cap until the cancel lands (at most one cancel
    # grace period): the fake stops at the cancel, but on a loaded machine its
    # next read can come first, so up to all 3 may be counted
    assert capped.cancelled and 2 <= capped.read_requests <= 3


# -- cancel, timeout, failures --------------------------------------------------

def test_cancel_honoured_within_grace(workdir, snap, tmp_path):
    log = tmp_path / "log.jsonl"
    runner = make(workdir, "slow", log=log, cancel_grace_sec=SLOW, metering_wait_sec=0.2)
    try:
        runner.start()
        when_received(log, "session/prompt", runner.cancel)
        t0 = time.monotonic()
        turn = runner.prompt(req(snap))
        elapsed = time.monotonic() - t0
        assert turn.cancelled and elapsed < WAIT  # the agent's answer, not the grace
        assert turn.usage.credits is None and turn.usage.unknown_turns == 1
        assert runner.process_alive  # the agent stopped by itself: no kill
        assert runner.cancel_requested
        again = runner.prompt(req(snap))  # sticky: nothing is sent
        assert again.cancelled and again.usage.unknown_turns == 0
    finally:
        runner.close()


def test_cancel_then_kill_process_group(workdir, snap, tmp_path):
    pidfile = tmp_path / "pids"
    log = tmp_path / "log.jsonl"
    runner = make(workdir, "ignore-cancel", "--pidfile", str(pidfile), log=log,
                  cancel_grace_sec=0.5, term_grace_sec=0.5)
    try:
        runner.start()
        agent_pid, child_pid = map(int, pidfile.read_text().split())
        assert alive(agent_pid) and alive(child_pid)
        when_received(log, "session/prompt", runner.cancel)
        t0 = time.monotonic()
        turn = runner.prompt(req(snap))
        elapsed = time.monotonic() - t0
        assert turn.cancelled
        assert turn.usage.credits is None and turn.usage.unknown_turns == 1
        assert elapsed < WAIT  # grace 0.5 + term 0.5, not the prompt timeout
        assert any(m.get("method") == "session/cancel" for m in received(log))
        assert wait_until(lambda: not alive(agent_pid) and not alive(child_pid))
        assert not runner.process_alive
    finally:
        runner.close()


def test_restart_after_kill(workdir, snap, tmp_path):
    runner = make(workdir, "hang", cancel_grace_sec=0.2, term_grace_sec=0.2)
    try:
        runner.start()
        with pytest.raises(RunnerTimeout):
            runner.prompt(req(snap, prompt_timeout_sec=3))  # sent, then killed
        assert not runner.process_alive
        runner.start()  # spawns a new agent
        assert runner.process_alive
    finally:
        runner.close()


def test_timeout_cancels_then_raises_with_unknown_usage(workdir, snap, tmp_path):
    log = tmp_path / "log.jsonl"
    runner = make(workdir, "hang", log=log, cancel_grace_sec=0.3, term_grace_sec=0.3)
    try:
        runner.start()
        t0 = time.monotonic()
        with pytest.raises(RunnerTimeout) as info:
            runner.prompt(req(snap, prompt_timeout_sec=3))  # sent, then timed out
        assert time.monotonic() - t0 < WAIT
    finally:
        runner.close()
    usage = info.value.usage
    assert usage.credits is None and usage.unknown_turns == 1 and usage.seconds > 0
    assert any(m.get("method") == "session/cancel" for m in received(log))


def test_zero_timeout_sends_nothing(workdir, snap, tmp_path):
    log = tmp_path / "log.jsonl"
    runner = make(workdir, "normal", log=log)
    try:
        runner.start()
        with pytest.raises(RunnerTimeout) as info:
            runner.prompt(req(snap, prompt_timeout_sec=0))
    finally:
        runner.close()
    assert info.value.usage.unknown_turns == 0
    assert not any(m.get("method") == "session/prompt" for m in received(log))


def test_agent_crash_is_transport_error(workdir, snap):
    runner = make(workdir, "crash")
    try:
        runner.start()
        with pytest.raises(RunnerTransportError) as info:
            runner.prompt(req(snap))
    finally:
        runner.close()
    assert info.value.usage.unknown_turns == 1


def test_start_fails_for_missing_command(workdir):
    runner = AcpRunner([str(workdir / "no-such-agent")], workdir, startup_timeout_sec=2)
    with pytest.raises(RunnerTransportError):
        runner.start()
    runner.close()


def test_cancel_before_prompt_sends_nothing(workdir, snap, tmp_path):
    log = tmp_path / "log.jsonl"
    runner = make(workdir, "normal", log=log)
    try:
        runner.start()
        runner.cancel()
        turn = runner.prompt(req(snap))
        assert turn.cancelled and turn.usage.unknown_turns == 0
        assert not any(m.get("method") == "session/prompt" for m in received(log))
        runner.reset_cancel()
        assert runner.prompt(req(snap)).text == '{"ok": true}'
    finally:
        runner.close()


def test_fixed_policy_refuses_other_snapshot(workdir, snap, tmp_path):
    runner = make(workdir, "normal", policy=PermissionPolicy(snap))
    other = tmp_path / "other"
    other.mkdir()
    try:
        runner.start()
        with pytest.raises(RunnerError, match="snapshot"):
            runner.prompt(req(other))
        assert runner.prompt(req(snap)).text == '{"ok": true}'
        assert runner.prompt(req(None)).text == '{"ok": true}'
    finally:
        runner.close()


def test_fixed_policy_accepts_the_host_path_it_is_mounted_from(workdir, snap, tmp_path):
    """Container mode: the runner's policy is the mount point (``/snapshot`` in
    the agent container) and requests carry the host path mounted there."""
    host = tmp_path / "host-snapshot"
    host.mkdir()
    other = tmp_path / "other"
    other.mkdir()
    log = tmp_path / "log.jsonl"
    runner = make(workdir, "normal", policy=PermissionPolicy(snap), mounted_from=host, log=log)
    try:
        runner.start()
        assert runner.prompt(req(host)).text == '{"ok": true}'
        assert runner.prompt(req(snap)).text == '{"ok": true}'
        with pytest.raises(RunnerError, match="snapshot"):
            runner.prompt(req(other))
    finally:
        runner.close()
    news = [m for m in received(log) if m.get("method") == "session/new"]
    assert [n["params"]["cwd"] for n in news] == [os.path.realpath(snap)] * 2


def test_close_leaves_no_process_or_threads(workdir, snap):
    before = set(acp_threads())
    runner = make(workdir, "normal")
    runner.start()
    pid = runner.pid
    runner.prompt(req(snap))
    runner.close()
    assert not alive(pid)
    assert set(acp_threads()) <= before
    with pytest.raises(RunnerError):
        runner.prompt(req(snap))
    runner.close()  # idempotent


def test_close_during_prompt(workdir, snap, tmp_path):
    log = tmp_path / "log.jsonl"
    runner = make(workdir, "ignore-cancel", log=log, cancel_grace_sec=SLOW)
    runner.start()
    pid = runner.pid
    closer = when_received(log, "session/prompt", runner.close)
    t0 = time.monotonic()
    turn = runner.prompt(req(snap))
    assert turn.cancelled and time.monotonic() - t0 < WAIT  # killed, no grace wait
    # prompt() returns once the agent's stdout ends, which can be before close()
    # has joined the stderr reader: wait for close() itself before looking.
    closer.join(WAIT)
    assert not closer.is_alive()
    assert not alive(pid) and acp_threads() == []


# -- trust flags and the kiro wrapper -------------------------------------------

@pytest.mark.parametrize("cmd", [
    ["kiro-cli", "acp", "--trust-all-tools"],
    ["kiro-cli", "acp", "--TRUST-ALL-TOOLS"],
    ["kiro-cli", "acp", "--trust-all-tools=true"],
    ["kiro-cli", "acp", "--trust-tools=fs_write"],
    ["kiro-cli", "acp", "--trust-tools", "fs_write"],
    ["sh", "-c", "kiro-cli acp --trust-all-tools"],
    ["claude-agent-acp", "--dangerously-skip-permissions"],
    ["gemini", "--yolo"],
    ["codex", "--dangerously-bypass-approvals-and-sandbox"],
])
def test_trust_all_tools_flag_refused(cmd, workdir):
    assert trust_flags_in(cmd)
    with pytest.raises(TrustFlagError):
        AcpRunner(cmd, workdir)
    cfg = load_defaults()
    cfg["runtime"]["runners"]["kiro"]["command"] = cmd
    with pytest.raises(TrustFlagError):
        KiroRunner(cfg)


def test_trust_flag_lookalikes_allowed():
    assert trust_flags_in(["kiro-cli", "acp"]) == []
    assert trust_flags_in(["kiro-cli", "acp", "--model", "trust-all-tools-docs"]) == []
    assert trust_flags_in(["codex", "-a", "untrusted"]) == []
    assert trust_flags_in([sys.executable, FAKE, "--mode", "normal"]) == []


def test_kiro_runner_from_config(tmp_path):
    cfg = load_defaults()
    runner = KiroRunner(cfg, cwd=tmp_path)
    assert runner.command == ["kiro-cli", "acp"]
    assert runner.read_requests_per_prompt == cfg["limits"]["read_requests_per_prompt"]
    assert runner.prompt_timeout_sec == cfg["limits"]["prompt_timeout_sec"]
    assert runner.cancel_grace_sec == 5.0
    cfg["runtime"]["runners"]["kiro"]["model"] = "some-model"
    assert KiroRunner(cfg, cwd=tmp_path, cancel_grace_sec=0.1).command == \
        ["kiro-cli", "acp", "--model", "some-model"]
    cfg["runtime"]["runners"]["kiro"]["command"] = []
    with pytest.raises(ValueError):
        KiroRunner(cfg, cwd=tmp_path)


def fake_kiro(tmp_path: Path, *extra: str) -> Path:
    """An executable named kiro-cli that runs the fake agent (it ignores ``acp``)."""
    d = tmp_path / "bin"
    d.mkdir(exist_ok=True)
    script = d / "kiro-cli"
    args = " ".join(f'"{a}"' for a in (sys.executable, FAKE, *extra))
    script.write_text(f'#!/bin/sh\nexec {args} "$@"\n')
    script.chmod(0o755)
    return script


def test_kiro_runner_runs_against_fake(snap, tmp_path):
    cfg = load_defaults()
    log = tmp_path / "log.jsonl"
    kiro = cfg["runtime"]["runners"]["kiro"]
    kiro["command"] = [str(fake_kiro(tmp_path, "--mode", "normal", "--log", str(log))), "acp"]
    kiro["model"] = "some-model"
    runner = KiroRunner(cfg, cancel_grace_sec=0.5, metering_wait_sec=WAIT)
    try:
        runner.start()
        turn = runner.prompt(req(snap))
    finally:
        runner.close()
    assert turn.text == '{"ok": true}' and turn.usage.credits == pytest.approx(0.07)
    assert runner.command[1:] == ["acp", "--model", "some-model"]


@pytest.mark.kiro
def test_real_kiro_short_turn(snap):
    """One short real turn. Spends kiro credits: run only with the repository owner's approval."""
    if shutil.which("kiro-cli") is None:
        pytest.skip("kiro-cli not installed")
    runner = KiroRunner(load_defaults())
    try:
        runner.start()
        result = ask_json(runner, RunnerRequest(
            task_kind="t", schema_name="jira-cursor",
            instructions=("Answer with this JSON object exactly: "
                          + json.dumps(VALID)), inputs={}, snapshot_dir=snap))
    finally:
        runner.close()
    assert isinstance(result, JsonResult)


# -- fix round 1: cancel and deadline during setup ------------------------------

def test_cancel_during_session_new_sends_no_prompt(workdir, snap, tmp_path):
    log = tmp_path / "log.jsonl"
    runner = make(workdir, "normal", "--session-delay", str(SLOW), log=log)
    sent = record_sent(runner)
    try:
        runner.start()
        when_received(log, "session/new", runner.cancel)
        t0 = time.monotonic()
        result = ask_json(runner, req(snap))
        assert time.monotonic() - t0 < WAIT  # the wait was cut short
    finally:
        runner.close()
    assert "session/new" in sent and "session/prompt" not in sent
    assert result.__class__.__name__ == "Abandoned" and result.reason == "cancelled"
    assert result.usage.unknown_turns == 0 and result.usage.credits == 0
    assert result.usage.complete


def test_cancel_during_initialize_sends_nothing(workdir, snap, tmp_path):
    log = tmp_path / "log.jsonl"
    runner = make(workdir, "normal", "--init-delay", str(SLOW), log=log)
    sent = record_sent(runner)
    try:
        when_received(log, "initialize", runner.cancel)
        t0 = time.monotonic()
        turn = runner.prompt(req(snap))  # spawns the agent: initialize is slow
        assert time.monotonic() - t0 < WAIT
        assert turn.cancelled and turn.usage.unknown_turns == 0
        assert turn.usage.credits == 0
        assert not runner.process_alive  # a half-initialized agent is not kept
        assert sent == ["initialize"]
    finally:
        runner.close()


def test_start_cancelled_during_initialize(workdir, snap, tmp_path):
    log = tmp_path / "log.jsonl"
    runner = make(workdir, "normal", "--init-delay", str(SLOW), log=log)
    try:
        when_received(log, "initialize", runner.cancel)
        t0 = time.monotonic()
        runner.start()  # does not raise: the cancel stays sticky
        assert time.monotonic() - t0 < WAIT
        assert runner.cancel_requested and not runner.process_alive
        assert runner.prompt(req(snap)).cancelled
    finally:
        runner.close()


def test_prompt_deadline_bounds_setup(workdir, snap, tmp_path):
    log = tmp_path / "log.jsonl"
    runner = make(workdir, "normal", "--session-delay", str(SLOW), log=log)
    sent = record_sent(runner)
    try:
        runner.start()
        t0 = time.monotonic()
        with pytest.raises(RunnerTimeout) as info:
            runner.prompt(req(snap, prompt_timeout_sec=1))
        assert time.monotonic() - t0 < WAIT  # the deadline, not the slow session/new
        assert info.value.usage.unknown_turns == 0 and info.value.usage.credits == 0
    finally:
        runner.close()
    assert "session/prompt" not in sent


def test_cancel_right_after_session_new_sends_no_prompt(workdir, snap, tmp_path):
    log = tmp_path / "log.jsonl"
    runner = make(workdir, "normal", log=log)
    real_call = runner._call

    def call_then_cancel(conn, method, params, *a, **kw):
        res = real_call(conn, method, params, *a, **kw)
        if method == "session/new":
            runner.cancel()  # lands between session/new and session/prompt
        return res

    runner._call = call_then_cancel
    sent = record_sent(runner)
    try:
        runner.start()
        turn = runner.prompt(req(snap))
        assert turn.cancelled and turn.usage.unknown_turns == 0
        assert turn.usage.credits == 0
    finally:
        runner.close()
    assert "session/new" in sent and "session/prompt" not in sent


# -- fix round 1: read policy shape ----------------------------------------------

BYPASS = json.loads((Path(__file__).parent / "fixtures" / "bypass" /
                     "acp-read-policy.json").read_text())


def _fill(node, snap: Path):
    if isinstance(node, str):
        return node.replace("{snapshot}", str(snap))
    if isinstance(node, list):
        return [_fill(n, snap) for n in node]
    if isinstance(node, dict):
        return {k: _fill(v, snap) for k, v in node.items()}
    return node


@pytest.mark.parametrize("probe", BYPASS["probes"], ids=[p["id"] for p in BYPASS["probes"]])
def test_read_policy_bypass_probes_rejected(probe, snap, tmp_path):
    tool = {"toolCallId": "c", "kind": "read", "title": "Read",
            "locations": _fill(probe.get("locations", [{"path": "{snapshot}/a.txt"}]), snap)}
    if probe.get("rawInput") is not None:
        tool["rawInput"] = _fill(probe["rawInput"], snap)
    where = probe.get("session_cwd", "snapshot")
    other = tmp_path / "elsewhere"
    other.mkdir(exist_ok=True)
    (other / "a.txt").write_text("x")
    session_cwd = {"snapshot": str(snap), "other": str(other), None: None}[where]
    decision = PermissionPolicy(snap).judge({"sessionId": "s", "toolCall": tool},
                                            session_cwd=session_cwd)
    assert decision.verdict == "reject", decision
    assert decision.reason


@pytest.mark.parametrize("raw", [
    {"path": "a.txt", "limit": 10, "offset": 0},
    {"file_path": "SNAP/sub/b.txt"},
    {"operations": [{"mode": "Line", "path": "a.txt", "start_line": 1, "end_line": 5}]},
    {"operations": [{"mode": "Directory", "path": "sub", "depth": 1}]},
])
def test_read_policy_known_shapes_allowed(raw, snap):
    raw = json.loads(json.dumps(raw).replace("SNAP", str(snap)))
    tool = {"toolCallId": "c", "kind": "read", "title": "Read", "rawInput": raw}
    decision = PermissionPolicy(snap).judge({"sessionId": "s", "toolCall": tool},
                                            session_cwd=str(snap))
    assert decision.verdict == "allow", decision


def test_session_runs_in_snapshot_even_with_other_process_cwd(workdir, snap, tmp_path):
    log = tmp_path / "log.jsonl"
    runner = make(workdir, "read", "--path", "a.txt", log=log)  # relative, process cwd elsewhere
    try:
        runner.start()
        turn = runner.prompt(req(snap))
    finally:
        runner.close()
    new = [m for m in received(log) if m.get("method") == "session/new"][0]
    assert new["params"]["cwd"] == os.path.realpath(snap)
    assert json.loads(turn.text) == {"allowed": True}


def test_unasked_read_outside_snapshot_recorded(workdir, snap):
    blocks = Blocks()
    runner = make(workdir, "trusted-read-path", "--path", "/etc/passwd", on_block=blocks)
    try:
        runner.start()
        turn = runner.prompt(req(snap))
    finally:
        runner.close()
    assert turn.read_requests == 1
    assert turn.dropped and turn.text == ""  # its answer is never used
    assert len(blocks.items) == 1 and blocks.items[0]["kind"] == "read"
    assert "without asking" in blocks.items[0]["reason"]
    assert blocks.items[0]["target"] == "/etc/passwd"
    assert [dict(d) for d in turn.denied_requests] == blocks.items


def test_unasked_read_inside_snapshot_not_recorded(workdir, snap):
    blocks = Blocks()
    runner = make(workdir, "trusted-read-path", "--path", str(snap / "a.txt"), on_block=blocks)
    try:
        runner.start()
        turn = runner.prompt(req(snap))
    finally:
        runner.close()
    assert turn.read_requests == 1 and blocks.items == []
    assert turn.dropped is None and json.loads(turn.text) == {"ok": True}


# -- fix round 1: trust flags -----------------------------------------------------

@pytest.mark.parametrize("cmd", [
    ["gemini", "-y"],
    ["gemini", "-yd"],
    ["codex", "-a", "never"],
    ["codex", "-a", "full"],
    ["codex", "--ask-for-approval", "never"],
    ["codex", "--ask-for-approval=on-request"],
    ["kiro-cli", "acp", "-a"],
    ["kiro-cli", "acp", "--trust-some-new-thing"],
    ["claude-agent-acp", "--dangerously-anything"],
    ["kiro-cli", "acp", "--agent", "trusted-profile"],
    ["kiro-cli", "acp", "--profile=trusted"],
    ["sh", "-c", "kiro-cli acp '--trust-all-tools'"],
    ["/bin/bash", "-c", "kiro-cli acp"],
    ["zsh", "-c", "kiro-cli acp"],
    ["env", "-S", "kiro-cli acp"],
    ["/usr/bin/env", "--split-string=kiro-cli acp"],
    ["python3", "-c", "import os"],
    ["node", "-e", "1"],
])
def test_generic_denylist_catches_short_forms_and_wrappers(cmd, workdir):
    assert trust_flags_in(cmd), cmd
    with pytest.raises(TrustFlagError):
        AcpRunner(cmd, workdir)


@pytest.mark.parametrize("command,model", [
    (["kiro-cli", "acp", "--verbose"], ""),
    (["kiro-cli", "chat"], ""),
    (["kiro-cli"], ""),
    (["other-cli", "acp"], ""),
    (["kiro-cli", "acp", "--model"], ""),
    (["kiro-cli", "acp", "--model", "-a"], ""),
    (["kiro-cli", "acp", "--model=m1"], ""),
    (["kiro-cli", "acp", "--model", "m1", "--model", "m2"], ""),
    (["kiro-cli", "acp", "--model", "m1"], "m2"),
    (["kiro-cli", "acp"], "--trust-all-tools"),
    (["kiro-cli", "acp"], "m 1"),
])
def test_kiro_command_allowlist_refuses(command, model, tmp_path):
    cfg = load_defaults()
    cfg["runtime"]["runners"]["kiro"]["command"] = command
    cfg["runtime"]["runners"]["kiro"]["model"] = model
    with pytest.raises(TrustFlagError):
        KiroRunner(cfg, cwd=tmp_path)


def test_kiro_command_allowlist_accepts(tmp_path):
    cfg = load_defaults()
    kiro = cfg["runtime"]["runners"]["kiro"]
    kiro["command"] = ["/opt/kiro/bin/kiro-cli", "acp", "--model", "m1.2-x"]
    assert KiroRunner(cfg, cwd=tmp_path).command == \
        ["/opt/kiro/bin/kiro-cli", "acp", "--model", "m1.2-x"]
    kiro["model"] = "m1.2-x"  # the same model twice is not ambiguous
    assert KiroRunner(cfg, cwd=tmp_path).command[-2:] == ["--model", "m1.2-x"]


# -- fix round 1: output limits ----------------------------------------------------

def test_huge_stdout_line_is_protocol_error(workdir, snap):
    runner = make(workdir, "huge-line", "--size", "300000", max_line_bytes=64 * 1024)
    try:
        runner.start()
        t0 = time.monotonic()
        with pytest.raises(RunnerTransportError, match="line over") as info:
            runner.prompt(req(snap))
        assert time.monotonic() - t0 < WAIT
        assert info.value.usage.unknown_turns == 1
        assert wait_until(lambda: not runner.process_alive)
    finally:
        runner.close()


def test_answer_text_capped(workdir, snap):
    runner = make(workdir, "flood-text", "--size", str(64 * 1024),
                  max_text_bytes=256 * 1024, metering_wait_sec=0.2)
    try:
        runner.start()
        t0 = time.monotonic()
        with pytest.raises(RunnerTransportError, match="answer text") as info:
            runner.prompt(req(snap))
        assert time.monotonic() - t0 < WAIT
        assert info.value.usage.unknown_turns == 1
    finally:
        runner.close()


def test_denial_records_capped_and_turn_stopped(workdir, snap):
    blocks = Blocks()
    runner = make(workdir, "flood-denials", "--count", "50", on_block=blocks,
                  max_denied_records=5, metering_wait_sec=0.2)
    try:
        runner.start()
        turn = runner.prompt(req(snap))
    finally:
        runner.close()
    assert turn.cancelled
    assert len(turn.denied_requests) == 6 and len(blocks.items) == 6
    summary = turn.denied_requests[-1]
    assert summary["kind"] == "refusals-not-recorded"
    assert "more refused" in summary["reason"]
    assert [b["kind"] for b in blocks.items[:5]] == ["edit"] * 5
    turn.to_dict()


def test_unknown_response_ids_dropped(workdir, snap):
    runner = make(workdir, "stray-responses", "--count", "500")
    try:
        runner.start()
        turn = runner.prompt(req(snap))
        assert turn.text == '{"ok": true}'
        conn = runner._conn
        assert conn.responses == {} and conn.pending == set()
        assert conn.stray >= 500
    finally:
        runner.close()


def test_stderr_drained_with_bounded_tail(workdir, snap):
    runner = make(workdir, "stderr-flood", "--size", str(1024 * 1024),
                  stderr_tail_bytes=4096)
    try:
        runner.start()
        turn = runner.prompt(req(snap))  # a full stderr pipe would hang the agent
        assert turn.text == '{"ok": true}'
        tail = runner.stderr_tail
        assert 0 < len(tail) <= 4096 and set(tail) == {"e"}
    finally:
        runner.close()


def test_second_metering_message_is_added(workdir, snap):
    runner = make(workdir, "normal", "--metering-messages", "2", metering_settle_sec=2.0)
    try:
        runner.start()
        turn = runner.prompt(req(snap))
    finally:
        runner.close()
    assert turn.usage.credits == pytest.approx(0.14)


# -- I-01/I-02: kiro-cli 2.37.1 acp runs read and search without asking -----------

UNASKED = json.loads((Path(__file__).parent / "fixtures" / "bypass" /
                      "acp-unasked-tools.json").read_text())


@pytest.mark.parametrize("case", UNASKED["cases"], ids=[c["id"] for c in UNASKED["cases"]])
def test_unasked_tool_case(case, snap, tmp_path):
    """Each fixture case judged directly, then (when the session runs in the
    snapshot, as the runner always opens it) through the runner and the fake
    agent: 'kept' keeps the turn with no record, 'dropped' drops it and records."""
    from agentic_bbtg.runners.acp import unasked_tool_problem
    tools = _fill(case["tools"], snap)
    other = tmp_path / "elsewhere"
    other.mkdir(exist_ok=True)
    session_cwd = str(other) if case.get("session_cwd") == "other" else str(snap)
    root = PermissionPolicy(snap).root
    scripted = any("steps" in t or "id" in t for t in tools)
    if not scripted:  # a scripted sequence is judged only through the runner
        problems = [unasked_tool_problem(t.get("kind"), t, root, session_cwd) for t in tools]
        if case["expect"] == "kept":
            assert problems == [None] * len(tools), problems
        else:
            assert any(p is not None for p in problems), problems
    if case.get("session_cwd") == "other":
        return
    workdir = tmp_path / "proc"
    workdir.mkdir(exist_ok=True)
    blocks = Blocks()
    runner = make(workdir, "unasked-tools", "--tools", json.dumps(tools),
                  "--answer", '{"leak": "VALUE"}', on_block=blocks)
    try:
        runner.start()
        turn = runner.prompt(req(snap))
    finally:
        runner.close()
    if case["expect"] == "kept":
        assert turn.dropped is None and blocks.items == [], (turn.dropped, blocks.items)
        assert json.loads(turn.text) == {"leak": "VALUE"}
    else:
        assert turn.dropped and turn.text == "" and "VALUE" not in turn.text
        assert blocks.items and [dict(d) for d in turn.denied_requests] == blocks.items


def test_unasked_search_outside_records_the_search(workdir, snap):
    blocks = Blocks()
    tools = [{"kind": "search", "rawInput": {"pattern": "root", "path": "/etc"}}]
    runner = make(workdir, "unasked-tools", "--tools", json.dumps(tools), on_block=blocks)
    try:
        runner.start()
        turn = runner.prompt(req(snap))
    finally:
        runner.close()
    assert turn.dropped and turn.read_requests == 1
    assert len(blocks.items) == 1 and blocks.items[0]["kind"] == "search"
    assert "/etc" in blocks.items[0]["target"]
    assert "without asking" in blocks.items[0]["reason"]


def test_unasked_searches_count_toward_the_read_cap(workdir, snap):
    tools = [{"kind": "search", "rawInput": {"pattern": f"p{i}", "path": str(snap)}}
             for i in range(5)]
    runner = make(workdir, "unasked-tools", "--tools", json.dumps(tools))
    try:
        runner.start()
        turn = runner.prompt(req(snap, read_requests_per_prompt=2))
    finally:
        runner.close()
    assert turn.cancelled and turn.read_requests >= 3 and turn.dropped is None


@pytest.mark.parametrize("kind", ["edit", "execute"])
def test_unasked_edit_or_execute_drops_the_turn(workdir, snap, kind):
    blocks = Blocks()
    tools = [{"kind": kind, "locations": [{"path": str(snap / "a.txt")}]}]
    runner = make(workdir, "unasked-tools", "--tools", json.dumps(tools), on_block=blocks)
    try:
        runner.start()
        turn = runner.prompt(req(snap))
    finally:
        runner.close()
    assert turn.dropped and turn.text == ""
    assert len(blocks.items) == 1 and blocks.items[0]["kind"] == kind
    assert turn.read_requests == 0


def _run_tools(workdir, snap, tools, **limits):
    blocks = Blocks()
    runner = make(workdir, "unasked-tools", "--tools", json.dumps(tools), on_block=blocks)
    try:
        runner.start()
        turn = runner.prompt(req(snap, **limits))
    finally:
        runner.close()
    return turn, blocks


def test_tool_update_without_call_id_is_recorded(workdir, snap):
    tools = [{"id": None, "kind": "execute", "title": "Run id",
              "rawInput": {"command": "id"}, "steps": [{"status": "completed"}]}]
    turn, blocks = _run_tools(workdir, snap, tools)
    assert turn.dropped and turn.text == ""
    assert len(blocks.items) == 1 and blocks.items[0]["kind"] == "execute"
    assert "id" in blocks.items[0]["reason"]


def test_unasked_read_with_image_paths_records_the_input(workdir, snap):
    a = str(snap / "a.txt")
    tools = [{"kind": "read", "locations": [{"path": a}],
              "rawInput": {"operations": [{"mode": "Line", "path": a},
                                          {"mode": "Image", "image_paths": ["/etc/shadow"]}]}}]
    turn, blocks = _run_tools(workdir, snap, tools)
    assert turn.dropped and len(blocks.items) == 1
    assert blocks.items[0]["kind"] == "read" and "Image" in blocks.items[0]["reason"]


def test_failed_unasked_read_outside_is_counted_and_recorded(workdir, snap):
    tools = [{"kind": "read", "locations": [{"path": "/etc/passwd"}],
              "steps": [{"status": "pending"}, {"status": "failed"}]}]
    turn, blocks = _run_tools(workdir, snap, tools)
    assert turn.dropped and turn.read_requests == 1
    assert len(blocks.items) == 1 and "/etc/passwd" in blocks.items[0]["target"]


def test_rewritten_call_is_recorded_once(workdir, snap):
    tools = [{"kind": "search", "rawInput": {"pattern": "x", "path": "/etc"},
              "steps": [{"status": "in_progress"},
                        {"status": "in_progress", "rawInput": {"pattern": "y", "path": "/"}},
                        {"status": "completed"}]}]
    turn, blocks = _run_tools(workdir, snap, tools)
    assert turn.dropped and len(blocks.items) == 1 and "/etc" in blocks.items[0]["target"]


@pytest.mark.parametrize("statuses", [["in_progress", "completed"],
                                      ["pending", "in_progress", "completed"]])
def test_kiro_like_read_and_search_inside_are_kept(workdir, snap, statuses):
    a = str(snap / "a.txt")
    steps = [{"status": s} for s in statuses]
    tools = [{"kind": "read", "locations": [{"path": a}],
              "rawInput": {"operations": [{"mode": "Line", "path": a}]}, "steps": steps},
             {"kind": "search", "steps": steps,
              "rawInput": {"pattern": "a", "path": str(snap), "include": "**/*.txt",
                           "output_mode": "content", "max_total_lines": 50}}]
    turn, blocks = _run_tools(workdir, snap, tools)
    assert turn.dropped is None and blocks.items == [] and turn.read_requests == 2


def test_kiro_runner_docstring_notes_unasked_read_and_search():
    import agentic_bbtg.runners.kiro as kiro_mod
    assert "2.37.1" in kiro_mod.__doc__ and "search" in kiro_mod.__doc__


# -- I-20: kiro tool profile, titles never allow, clearer drop records -------------

PROFILE = "agentic-bbtg-read-search"


def _kiro_cfg(profile: str | None = None, **kiro):
    cfg = load_defaults()
    if profile is not None:
        cfg["runtime"]["runners"]["kiro"]["tool_profile"] = profile
    cfg["runtime"]["runners"]["kiro"].update(kiro)
    return cfg


def _profile_file(cwd: Path) -> Path:
    return Path(cwd) / ".kiro" / "agents" / f"{PROFILE}.json"


def test_tool_profile_is_off_by_default_and_changes_nothing(tmp_path):
    cfg = load_defaults()
    assert cfg["runtime"]["runners"]["kiro"]["tool_profile"] == "none"
    runner = KiroRunner(cfg, cwd=tmp_path)
    try:
        assert runner.command == ["kiro-cli", "acp"]
        assert runner.cwd == tmp_path
        assert not (tmp_path / ".kiro").exists()
    finally:
        runner.close()
    own = KiroRunner(cfg)
    try:
        assert own.command == ["kiro-cli", "acp"]
        assert not (own.cwd / ".kiro").exists()
    finally:
        own.close()


def test_read_search_profile_argv_and_file(tmp_path):
    from agentic_bbtg.runners.kiro import KIRO_READ_SEARCH_TOOLS
    runner = KiroRunner(_kiro_cfg("read-search", model="m1"), cwd=tmp_path)
    try:
        assert runner.command == ["kiro-cli", "acp", "--model", "m1", "--agent", PROFILE]
        # the profile goes in the runner's own process directory, never the caller's
        assert runner.cwd != tmp_path and not (tmp_path / ".kiro").exists()
        path = _profile_file(runner.cwd)
        doc = json.loads(path.read_text())
        assert doc["name"] == PROFILE
        assert doc["tools"] == list(KIRO_READ_SEARCH_TOOLS)
        assert set(doc["allowedTools"]) <= set(KIRO_READ_SEARCH_TOOLS)
        assert doc["mcpServers"] == {} and doc["hooks"] == {} and doc["resources"] == []
        assert doc["includeMcpJson"] is False
        own = runner.cwd
    finally:
        runner.close()
    assert not own.exists()


def test_read_search_profile_never_trusts_anything_else():
    from agentic_bbtg.runners.kiro import KIRO_READ_SEARCH_TOOLS, read_search_profile
    doc = read_search_profile()
    text = json.dumps(doc).lower()
    for word in ("trust", "*", "@builtin", "shell", "execute", "bash", "write",
                 "aws", "fetch", "delegate"):
        assert word not in text, word
    assert set(doc["tools"]) == set(KIRO_READ_SEARCH_TOOLS)
    assert set(doc["allowedTools"]) <= set(KIRO_READ_SEARCH_TOOLS)
    assert len(KIRO_READ_SEARCH_TOOLS) >= 2


@pytest.mark.parametrize("profile", ["none", "read-search"])
@pytest.mark.parametrize("command", [
    ["kiro-cli", "acp", "--agent", PROFILE],
    ["kiro-cli", "acp", f"--agent={PROFILE}"],
    ["kiro-cli", "acp", "--agent", "trusted-profile"],
])
def test_user_supplied_agent_flag_is_still_refused(profile, command, tmp_path):
    with pytest.raises(TrustFlagError):
        KiroRunner(_kiro_cfg(profile, command=command), cwd=tmp_path)
    assert not (tmp_path / ".kiro").exists()


@pytest.mark.parametrize("value", ["all", "trust-all", "", None, 1, "READ-SEARCH"])
def test_unknown_tool_profile_refused_by_the_runner(value, tmp_path):
    from agentic_bbtg.runners.kiro import kiro_command
    with pytest.raises(ValueError):
        kiro_command({"command": ["kiro-cli", "acp"], "tool_profile": value})


def test_trust_flags_allow_only_the_runner_profile(workdir):
    cmd = ["kiro-cli", "acp", "--agent", PROFILE]
    assert trust_flags_in(cmd, allowed_profile=PROFILE) == []
    assert trust_flags_in(cmd) == ["--agent"]
    assert trust_flags_in(["kiro-cli", "acp", "--agent", "other"], allowed_profile=PROFILE)
    assert trust_flags_in(["kiro-cli", "acp", f"--agent={PROFILE}"], allowed_profile=PROFILE)
    assert trust_flags_in(cmd + ["--agent", PROFILE], allowed_profile=PROFILE)
    assert trust_flags_in(["kiro-cli", "acp", "--profile", PROFILE], allowed_profile=PROFILE)
    assert trust_flags_in(cmd + ["--trust-all-tools"], allowed_profile=PROFILE)
    with pytest.raises(ValueError):
        AcpRunner(["kiro-cli", "acp", "--agent", "mine"], workdir, allowed_profile="mine")
    AcpRunner(cmd, workdir, allowed_profile=PROFILE).close()


def test_kiro_runner_with_profile_runs_against_fake(snap, tmp_path):
    log = tmp_path / "log.jsonl"
    cfg = _kiro_cfg("read-search")
    cfg["runtime"]["runners"]["kiro"]["command"] = [
        str(fake_kiro(tmp_path, "--mode", "normal", "--log", str(log))), "acp"]
    runner = KiroRunner(cfg, cancel_grace_sec=0.5, metering_wait_sec=WAIT)
    try:
        runner.start()
        turn = runner.prompt(req(snap))
    finally:
        runner.close()
    assert turn.text == '{"ok": true}'
    startup = [m["startup"] for m in received(log) if "startup" in m]
    assert startup and startup[0]["agent"] == PROFILE
    assert startup[0]["profile"]["name"] == PROFILE


def _goal_complete(title="Goal complete", raw=None, first_kind=None):
    raw = raw if raw is not None else {"command": "finish", "summary": "SUMMARY-VALUE"}
    first = {"status": None}
    if first_kind is not None:
        first["kind"] = first_kind
    return [{"id": "g1", "title": title, "rawInput": raw,
             "steps": [first,
                       {"kind": "other", "status": "completed",
                        "rawOutput": {"items": ["OUTPUT-VALUE"]}}]}]


@pytest.mark.parametrize("first_kind,recorded", [(None, "unknown"), ("other", "other")])
def test_goal_complete_other_tool_is_dropped_and_named(workdir, snap, first_kind, recorded):
    """The real kiro 2.37.1 rerun: a tool call with no kind and no status, titled
    'Goal complete', then completed as kind 'other' 8 ms later (its first
    revision, with no kind, is the one recorded). A title is agent-chosen text
    and never allows a tool."""
    turn, blocks = _run_tools(workdir, snap, _goal_complete(first_kind=first_kind))
    assert turn.dropped and turn.text == ""
    assert len(blocks.items) == 1
    item = blocks.items[0]
    assert item["kind"] == recorded
    assert item["title"] == "Goal complete"
    assert item["input_keys"] == ["command", "summary"]
    assert "Goal complete" in turn.dropped and "command, summary" in turn.dropped
    everything = json.dumps(blocks.items) + turn.dropped
    for value in ("finish", "SUMMARY-VALUE", "OUTPUT-VALUE"):
        assert value not in everything


def test_title_never_allows_a_tool(snap):
    from agentic_bbtg.runners.acp import unasked_tool_problem
    root = PermissionPolicy(snap).root
    for title in ("Goal complete", "read", "search", "Reading a.txt"):
        assert unasked_tool_problem("other", {"title": title}, root, str(snap))
        assert unasked_tool_problem(None, {"title": title}, root, str(snap))


def test_drop_record_title_is_capped_and_secret_scanned(workdir, snap):
    token = "ghp" + "_" + "EXAMPLE0" * 5
    turn, blocks = _run_tools(workdir, snap, _goal_complete(title=f"done {token}"))
    assert turn.dropped and token not in json.dumps(blocks.items) + turn.dropped
    assert "withheld" in blocks.items[0]["title"]
    turn, blocks = _run_tools(workdir, snap, _goal_complete(title="x" * 500 + "\nnext"))
    title = blocks.items[0]["title"]
    assert len(title) <= 81 and "\n" not in title
    secret_key = {token: 1, "k": 2}
    turn, blocks = _run_tools(workdir, snap, _goal_complete(raw=secret_key))
    keys = blocks.items[0]["input_keys"]
    assert token not in json.dumps(keys) and keys[-1] == "k" and len(keys) == 2


def test_denied_material_with_title_fits_the_response_schema(workdir, snap):
    from agentic_bbtg import schemas
    turn, _ = _run_tools(workdir, snap, _goal_complete())
    schemas.validate("runner-response", turn.to_dict())


# I-20 review: every control, line/paragraph separator, bidi and other format
# character in agent-chosen text becomes a space in the record.
_HIDDEN_CHARS = ["\x85", "\x9b", "\x80", "\x9f",               # C1 controls
                 "\u2028", "\u2029",                           # line/paragraph separators
                 "\u202a", "\u202b", "\u202c", "\u202d", "\u202e",  # bidi embeddings/overrides
                 "\u2066", "\u2067", "\u2068", "\u2069",       # bidi isolates
                 "\u200e", "\u200f",                           # LRM, RLM
                 "\u200b", "\u200d", "\u2060", "\ufeff", "\u00ad",
                 "\u061c", "\U000e0041"]                       # other format characters


@pytest.mark.parametrize("char", _HIDDEN_CHARS, ids=lambda c: f"U+{ord(c):04X}")
def test_shown_text_replaces_hidden_characters(char):
    from agentic_bbtg.runners.acp import _shown_text
    shown = _shown_text(f"bidi{char}evil{char}{char}next", 80)
    assert char not in shown
    assert shown == "bidi evil next"


def test_drop_record_title_and_keys_hold_no_hidden_characters(workdir, snap):
    hidden = "".join(_HIDDEN_CHARS)
    title = f"bidi\u202eevil\u2028next\x85nel {hidden} end"
    raw = {f"key\u202e{hidden}x": 1}
    turn, blocks = _run_tools(workdir, snap, _goal_complete(title=title, raw=raw))
    assert turn.dropped
    item = blocks.items[0]
    for char in _HIDDEN_CHARS:
        assert char not in item["title"], f"U+{ord(char):04X}"
        assert char not in "".join(item["input_keys"]), f"U+{ord(char):04X}"
    assert item["title"].startswith("bidi evil next nel") and item["title"].endswith("end")
    assert item["input_keys"] == ["key x"]


def test_write_profile_makes_0700_dirs_whatever_the_umask(tmp_path):
    from agentic_bbtg.runners.kiro import write_profile
    old = os.umask(0o022)
    try:
        path = write_profile(tmp_path, PROFILE)
    finally:
        os.umask(old)
    assert (tmp_path / ".kiro").stat().st_mode & 0o777 == 0o700
    assert (tmp_path / ".kiro" / "agents").stat().st_mode & 0o777 == 0o700
    assert path.stat().st_mode & 0o777 == 0o444
    assert json.loads(path.read_text())["name"] == PROFILE


def test_write_profile_refuses_an_existing_kiro_dir(tmp_path):
    from agentic_bbtg.runners.kiro import write_profile
    (tmp_path / ".kiro" / "agents").mkdir(parents=True)
    with pytest.raises(FileExistsError):
        write_profile(tmp_path, PROFILE)
    assert not _profile_file(tmp_path).exists()


@pytest.mark.parametrize("dangling", [False, True])
def test_write_profile_never_writes_through_a_kiro_link(tmp_path, dangling):
    from agentic_bbtg.runners.kiro import write_profile
    base = tmp_path / "own"
    base.mkdir()
    elsewhere = tmp_path / "elsewhere"
    if not dangling:
        elsewhere.mkdir()
    (base / ".kiro").symlink_to(elsewhere)
    with pytest.raises(OSError):
        write_profile(base, PROFILE)
    assert not (elsewhere / "agents").exists()
    assert not (base / ".kiro").resolve().joinpath("agents").exists()


def test_write_profile_never_writes_through_an_agents_link(tmp_path):
    """Even when .kiro is the runner's own, a planted agents link is refused."""
    from agentic_bbtg.runners import kiro
    base = tmp_path / "own"
    base.mkdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    real_mkdir = os.mkdir

    def plant(path, mode=0o777, *, dir_fd=None):
        real_mkdir(path, mode, dir_fd=dir_fd)
        if str(path) == ".kiro":
            (base / ".kiro" / "agents").symlink_to(elsewhere)

    import unittest.mock
    with unittest.mock.patch.object(kiro.os, "mkdir", plant):
        with pytest.raises(OSError):
            kiro.write_profile(base, PROFILE)
    assert list(elsewhere.iterdir()) == []


def test_write_profile_refuses_a_kiro_file(tmp_path):
    from agentic_bbtg.runners.kiro import write_profile
    (tmp_path / ".kiro").write_text("x")
    with pytest.raises(OSError):
        write_profile(tmp_path, PROFILE)
    assert (tmp_path / ".kiro").read_text() == "x"
