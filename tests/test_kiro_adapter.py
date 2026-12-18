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


def make(workdir: Path, mode: str, *extra: str, log: Path | None = None,
         **kw) -> AcpRunner:
    cmd = [sys.executable, FAKE, "--mode", mode, *extra]
    if log is not None:
        cmd += ["--log", str(log)]
    kw.setdefault("cancel_grace_sec", 1.0)
    kw.setdefault("metering_wait_sec", 1.0)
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
    except FileNotFoundError:
        return False
    return state != "Z"


def acp_threads() -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t.name.startswith("acp-") and t.is_alive()]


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
    assert json.loads(turn.text) == {"allowed": False}
    assert turn.read_requests == 0
    assert len(blocks.items) == 1 and blocks.items[0]["kind"] == "read"
    assert "outside" in blocks.items[0]["reason"]


def test_read_without_snapshot_denied(workdir):
    blocks = Blocks()
    runner = make(workdir, "read", "--path", "a.txt", on_block=blocks)
    try:
        runner.start()
        turn = runner.prompt(req(None))
    finally:
        runner.close()
    assert json.loads(turn.text) == {"allowed": False} and len(blocks.items) == 1


def test_client_fs_and_terminal_methods_refused(workdir, snap):
    blocks = Blocks()
    runner = make(workdir, "fs-request", on_block=blocks)
    try:
        runner.start()
        turn = runner.prompt(req(snap))
    finally:
        runner.close()
    assert json.loads(turn.text) == {"codes": [-32601, -32601]}
    assert [b["kind"] for b in blocks.items] == ["fs/read_text_file", "terminal/create"]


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
    assert policy.decide(_perm("read", "a.txt")) == "allow"
    assert policy.decide(_perm("read", str(snap))) == "allow"
    assert policy.decide(_perm("read", "a.txt", "../outside/secret.txt")) == "reject"
    assert policy.decide(_perm("read")) == "reject"  # no target known
    assert policy.decide(_perm("read", "a.txt",
                               raw={"operations": [{"path": "/etc/shadow"}]})) == "reject"
    assert policy.decide(_perm("read", "a.txt", raw={"path": "sub/b.txt"})) == "allow"
    assert policy.decide(_perm("edit", "a.txt")) == "reject"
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
    assert policy.decide(_perm("read", "late/b.txt")) == "allow"
    (snap / "late").unlink()
    (snap / "late").symlink_to(tmp_path / "outside")
    assert policy.decide(_perm("read", "late/secret.txt")) == "reject"


# -- read-request cap -----------------------------------------------------------

def test_read_cap_cancels_the_prompt(workdir, snap, tmp_path):
    log = tmp_path / "log.jsonl"
    blocks = Blocks()
    runner = make(workdir, "many-reads", "--reads", "10", on_block=blocks, log=log)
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
    runner = make(workdir, "many-reads", "--reads", "10", read_requests_per_prompt=2)
    try:
        runner.start()
        turn = runner.prompt(req(snap))
    finally:
        runner.close()
    assert turn.cancelled and turn.read_requests == 2


def test_unasked_reads_are_counted_and_capped(workdir, snap):
    runner = make(workdir, "trusted-reads", "--reads", "3")
    try:
        runner.start()
        ok = runner.prompt(req(snap))
        capped = runner.prompt(req(snap, read_requests_per_prompt=1))
    finally:
        runner.close()
    assert not ok.cancelled and ok.read_requests == 3
    assert capped.cancelled and capped.read_requests == 2  # overrun by at most one


# -- cancel, timeout, failures --------------------------------------------------

def test_cancel_honoured_within_grace(workdir, snap):
    runner = make(workdir, "slow", cancel_grace_sec=5.0, metering_wait_sec=0.2)
    try:
        runner.start()
        threading.Timer(0.3, runner.cancel).start()
        t0 = time.monotonic()
        turn = runner.prompt(req(snap))
        elapsed = time.monotonic() - t0
        assert turn.cancelled and elapsed < 3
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
        threading.Timer(0.3, runner.cancel).start()
        t0 = time.monotonic()
        turn = runner.prompt(req(snap))
        elapsed = time.monotonic() - t0
        assert turn.cancelled
        assert turn.usage.credits is None and turn.usage.unknown_turns == 1
        assert elapsed < 4  # 0.3 + grace 0.5 + term 0.5, with slack
        assert any(m.get("method") == "session/cancel" for m in received(log))
        deadline = time.monotonic() + 3
        while (alive(agent_pid) or alive(child_pid)) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert not alive(agent_pid) and not alive(child_pid)
        assert not runner.process_alive
    finally:
        runner.close()


def test_restart_after_kill(workdir, snap, tmp_path):
    runner = make(workdir, "hang", cancel_grace_sec=0.2, term_grace_sec=0.2)
    try:
        runner.start()
        with pytest.raises(RunnerTimeout):
            runner.prompt(req(snap, prompt_timeout_sec=0.3))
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
            runner.prompt(req(snap, prompt_timeout_sec=0.5))
        assert time.monotonic() - t0 < 4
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


def test_close_during_prompt(workdir, snap):
    runner = make(workdir, "ignore-cancel", cancel_grace_sec=5.0)
    runner.start()
    pid = runner.pid
    threading.Timer(0.3, runner.close).start()
    t0 = time.monotonic()
    turn = runner.prompt(req(snap))
    assert turn.cancelled and time.monotonic() - t0 < 4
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
    assert trust_flags_in(["kiro-cli", "acp", "--agent", "trust-all-tools-docs"]) == []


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


def test_kiro_runner_runs_against_fake(snap):
    cfg = load_defaults()
    cfg["runtime"]["runners"]["kiro"]["command"] = [sys.executable, FAKE, "--mode", "normal"]
    runner = KiroRunner(cfg, cancel_grace_sec=0.5, metering_wait_sec=1.0)
    try:
        runner.start()
        turn = runner.prompt(req(snap))
    finally:
        runner.close()
    assert turn.text == '{"ok": true}' and turn.usage.credits == pytest.approx(0.07)


@pytest.mark.kiro
def test_real_kiro_short_turn(snap):
    """One short real turn. Spends kiro credits: run only with Baek's approval."""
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
