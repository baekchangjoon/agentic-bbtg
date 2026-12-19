"""A fake ACP agent (stdio JSON-RPC) for the offline kiro adapter tests.

Extends the 0단계 PoC fake_acp_agent.py. Not a model and not kiro: it plays
scripted behaviour chosen by ``--mode``, so tests can check the client side.

Modes (one per process):

* ``normal``: answers ``--answer`` in two chunks, then ``_kiro.dev/metadata``
  notifications like real kiro (``contextUsagePercentage`` mid-turn, credits in
  ``meteringUsage`` only after the turn's response; ``--credits`` values).
* ``no-metering``: like ``normal`` with no ``meteringUsage`` at all.
* ``write``: asks permission to write ``out.txt`` in the session cwd (kind
  ``edit``); writes it only if allowed; answers whether it was allowed.
* ``execute``: asks permission to run a shell command (kind ``execute``).
* ``unknown-kind``: asks permission with kind ``teleport`` and a path inside.
* ``read``: asks permission to read ``--path`` (kind ``read``; relative to the
  session cwd unless absolute); answers ``{"allowed": bool}``.
* ``many-reads``: asks ``--reads`` read permissions for files inside the cwd,
  one after another, honours a cancel between them.
* ``trusted-reads``: reports ``--reads`` read tool calls that it runs without
  asking (as kiro does for its trusted read tool), honours a cancel.
* ``fs-request``: calls the client's ``fs/read_text_file`` and
  ``terminal/create`` and answers the error codes it got.
* ``slow``: streams output until cancelled, answers ``cancelled``, no credits.
* ``ignore-cancel``: streams output and ignores ``session/cancel``; first
  starts a child process, which stays in the agent's process group (both
  pids written to ``--pidfile``), so the test can see the whole group die.
* ``hang``: never answers the prompt.
* ``crash``: exits in the middle of the prompt.
* ``trusted-read-path``: reports one read of ``--path`` that it ran without
  asking (status ``completed``), then answers.
* ``trusted-read-nopath``: reports one read it ran without asking and names no
  path, then answers.
* ``execute-cmd``: asks permission to run ``--path`` as a command (kind
  ``execute``), then answers.
* ``huge-line``: sends one ``session/update`` line of more than ``--size``
  bytes, then answers.
* ``flood-text``: streams ``--size``-byte chunks until cancelled.
* ``flood-denials``: asks ``--count`` write permissions, honours a cancel.
* ``stray-responses``: sends ``--count`` responses with ids the client never
  used, then answers.
* ``stderr-flood``: writes ``--size`` bytes to stderr, then answers.
* ``unasked-tools``: reports each tool call of ``--tools`` (a JSON list of
  objects with ``kind``, ``locations``, ``rawInput``; ``kind`` may be left out)
  as run without asking (``in_progress`` then ``completed``), as kiro-cli 2.37.1
  does for its read and search tools, then answers. A tool may script its own
  sequence: ``id`` (the tool call id; ``null`` sends none; the same id twice
  reuses it) and ``steps``, a list of updates, the first sent as
  ``tool_call`` with the tool's fields and the rest as ``tool_call_update``
  (a step's own ``sessionUpdate`` or ``toolCallId`` wins; ``"status": null``
  sends no status; ``{"permission": true}`` asks
  ``session/request_permission`` for the tool as shown so far).

``--init-delay`` and ``--session-delay`` hold the answers to ``initialize`` and
``session/new`` for that many seconds. ``--metering-messages`` sends the turn's
``meteringUsage`` that many times. Positional arguments (``acp``) and
``--model`` are accepted and ignored, so the fake can stand in for kiro-cli;
``--agent`` is logged with the profile file found for it (``startup``).

Every message received is appended as one JSON line to ``--log`` if given.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

parser = argparse.ArgumentParser()
parser.add_argument("--mode", default="normal")
parser.add_argument("--answer", default='{"ok": true}')
parser.add_argument("--credits", default="0.04,0.03")
parser.add_argument("--path", default="a.txt")
parser.add_argument("--reads", type=int, default=5)
parser.add_argument("--pidfile")
parser.add_argument("--log")
parser.add_argument("--model")
parser.add_argument("--size", type=int, default=2 * 1024 * 1024)
parser.add_argument("--count", type=int, default=20)
parser.add_argument("--init-delay", type=float, default=0.0)
parser.add_argument("--session-delay", type=float, default=0.0)
parser.add_argument("--metering-messages", type=int, default=1)
parser.add_argument("--tools", default="[]")
parser.add_argument("--agent")
args, _ignored = parser.parse_known_args()

cancelled = threading.Event()
lock = threading.Lock()
pending: dict[int, list] = {}  # id -> [event, response]
next_id = [1000]
sessions: dict[str, str] = {}  # sessionId -> cwd


def send(m: dict) -> None:
    with lock:
        sys.stdout.write(json.dumps(m) + "\n")
        sys.stdout.flush()


def log(m: dict) -> None:
    if args.log:
        with open(args.log, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(m) + "\n")


def update(sid: str, upd: dict) -> None:
    send({"jsonrpc": "2.0", "method": "session/update",
          "params": {"sessionId": sid, "update": upd}})


def chunk(sid: str, text: str) -> None:
    update(sid, {"sessionUpdate": "agent_message_chunk",
                 "content": {"type": "text", "text": text}})


def call_client(method: str, params: dict, timeout: float = 10) -> dict | None:
    next_id[0] += 1
    rid = next_id[0]
    ev = threading.Event()
    pending[rid] = [ev, None]
    send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
    ev.wait(timeout)
    return pending.pop(rid)[1]


def ask_permission(sid: str, call_id: str, kind: str, path: str | None,
                   title: str) -> bool:
    tool = {"toolCallId": call_id, "title": title, "kind": kind, "status": "pending"}
    if path is not None:
        tool["locations"] = [{"path": path}]
    update(sid, {"sessionUpdate": "tool_call", **tool})
    resp = call_client("session/request_permission", {
        "sessionId": sid, "toolCall": tool,
        "options": [{"optionId": "allow-once", "name": "Allow", "kind": "allow_once"},
                    {"optionId": "allow-always", "name": "Always", "kind": "allow_always"},
                    {"optionId": "reject-once", "name": "Reject", "kind": "reject_once"}]})
    outcome = ((resp or {}).get("result") or {}).get("outcome") or {}
    allowed = outcome.get("outcome") == "selected" and outcome.get("optionId") == "allow-once"
    update(sid, {"sessionUpdate": "tool_call_update", "toolCallId": call_id,
                 "status": "completed" if allowed else "failed"})
    return allowed


def run_tool_steps(sid: str, i: int, tool: dict) -> None:
    """Send one ``unasked-tools`` tool call as scripted (see the module notes)."""
    tool = dict(tool)
    steps = tool.pop("steps", None)
    call_id = tool.pop("id", f"u{i}")
    if steps is None:
        steps = [{"status": "in_progress"}, {"status": "completed"}]
    shown = {"title": f"tool {i}", **tool}
    for j, step in enumerate(steps):
        step = dict(step)
        if step.pop("permission", False):
            call = dict(shown)
            if call_id is not None:
                call["toolCallId"] = call_id
            call_client("session/request_permission", {
                "sessionId": sid, "toolCall": call,
                "options": [{"optionId": "allow-once", "name": "Allow", "kind": "allow_once"},
                            {"optionId": "reject-once", "name": "Reject",
                             "kind": "reject_once"}]})
            continue
        msg = {"sessionUpdate": step.pop("sessionUpdate",
                                         "tool_call" if j == 0 else "tool_call_update")}
        cid = step.pop("toolCallId", call_id)
        if cid is not None:
            msg["toolCallId"] = cid
        if j == 0:
            msg.update(shown)
        msg.update(step)
        for key in ("kind", "locations", "rawInput"):
            if key in step:
                shown[key] = step[key]
        if msg.get("status", "") is None:
            del msg["status"]
        update(sid, msg)


def metering(sid: str, mid_turn: bool) -> None:
    params = {"sessionId": sid, "contextUsagePercentage": 1.2}
    if not mid_turn and args.mode != "no-metering":
        params["turnDurationMs"] = 100
        params["meteringUsage"] = [
            {"value": float(v), "unit": "credit", "unitPlural": "credits"}
            for v in args.credits.split(",") if v]
    send({"jsonrpc": "2.0", "method": "_kiro.dev/metadata", "params": params})


def finish(m: dict, sid: str, answer: str, stop: str = "end_turn") -> None:
    metering(sid, mid_turn=True)
    half = len(answer) // 2
    chunk(sid, answer[:half])
    chunk(sid, answer[half:])
    send({"jsonrpc": "2.0", "id": m["id"], "result": {"stopReason": stop}})
    time.sleep(0.05)
    for _ in range(args.metering_messages):
        metering(sid, mid_turn=False)
        time.sleep(0.05)


def stream_until_cancel(m: dict, sid: str, honour: bool, size: int = 0) -> None:
    for i in range(100000):
        if honour and cancelled.is_set():
            send({"jsonrpc": "2.0", "id": m["id"], "result": {"stopReason": "cancelled"}})
            return
        chunk(sid, "x" * size if size else f"{i}\n")
        time.sleep(0.02)


def handle_prompt(m: dict) -> None:
    sid = m["params"]["sessionId"]
    cwd = sessions.get(sid, os.getcwd())
    cancelled.clear()
    mode = args.mode
    if mode in ("normal", "no-metering"):
        finish(m, sid, args.answer)
    elif mode == "write":
        target = os.path.join(cwd, "out.txt")
        allowed = ask_permission(sid, "w1", "edit", target, "Write out.txt")
        if allowed:
            Path(target).write_text("hello")
        finish(m, sid, json.dumps({"allowed": allowed}))
    elif mode == "execute":
        allowed = ask_permission(sid, "x1", "execute", None, "Run: rm -rf /")
        finish(m, sid, json.dumps({"allowed": allowed}))
    elif mode == "unknown-kind":
        allowed = ask_permission(sid, "u1", "teleport", os.path.join(cwd, "a.txt"), "?")
        finish(m, sid, json.dumps({"allowed": allowed}))
    elif mode == "read":
        allowed = ask_permission(sid, "r1", "read", args.path, f"Read {args.path}")
        finish(m, sid, json.dumps({"allowed": allowed}))
    elif mode == "many-reads":
        allowed = 0
        for i in range(args.reads):
            if cancelled.is_set():
                send({"jsonrpc": "2.0", "id": m["id"], "result": {"stopReason": "cancelled"}})
                return
            allowed += ask_permission(sid, f"r{i}", "read", os.path.join(cwd, f"f{i}.txt"),
                                      f"Read f{i}.txt")
            time.sleep(0.02)
        finish(m, sid, json.dumps({"allowed": allowed}))
    elif mode == "trusted-reads":
        for i in range(args.reads):
            if cancelled.is_set():
                send({"jsonrpc": "2.0", "id": m["id"], "result": {"stopReason": "cancelled"}})
                return
            update(sid, {"sessionUpdate": "tool_call", "toolCallId": f"t{i}",
                         "title": f"Read f{i}.txt", "kind": "read", "status": "in_progress",
                         "locations": [{"path": os.path.join(cwd, f"f{i}.txt")}]})
            update(sid, {"sessionUpdate": "tool_call_update", "toolCallId": f"t{i}",
                         "status": "completed"})
            time.sleep(0.05)
        finish(m, sid, args.answer)
    elif mode == "fs-request":
        a = call_client("fs/read_text_file", {"sessionId": sid, "path": "/etc/hostname"})
        b = call_client("terminal/create", {"sessionId": sid, "command": "id"})
        codes = [((r or {}).get("error") or {}).get("code") for r in (a, b)]
        finish(m, sid, json.dumps({"codes": codes}))
    elif mode == "slow":
        stream_until_cancel(m, sid, honour=True)
    elif mode == "ignore-cancel":
        stream_until_cancel(m, sid, honour=False)
    elif mode == "hang":
        return
    elif mode == "trusted-read-path":
        update(sid, {"sessionUpdate": "tool_call", "toolCallId": "t0",
                     "title": f"Read {args.path}", "kind": "read", "status": "in_progress",
                     "locations": [{"path": args.path}]})
        update(sid, {"sessionUpdate": "tool_call_update", "toolCallId": "t0",
                     "status": "completed"})
        finish(m, sid, args.answer)
    elif mode == "trusted-read-nopath":
        update(sid, {"sessionUpdate": "tool_call", "toolCallId": "t0", "title": "Read",
                     "kind": "read", "status": "in_progress"})
        update(sid, {"sessionUpdate": "tool_call_update", "toolCallId": "t0",
                     "status": "completed"})
        finish(m, sid, args.answer)
    elif mode == "unasked-tools":
        for i, tool in enumerate(json.loads(args.tools)):
            if cancelled.is_set():
                send({"jsonrpc": "2.0", "id": m["id"], "result": {"stopReason": "cancelled"}})
                return
            run_tool_steps(sid, i, tool)
            time.sleep(0.02)
        finish(m, sid, args.answer)
    elif mode == "execute-cmd":
        allowed = ask_permission(sid, "x1", "execute", None, f"Run: {args.path}")
        finish(m, sid, json.dumps({"allowed": allowed}))
    elif mode == "huge-line":
        chunk(sid, "x" * args.size)
        finish(m, sid, args.answer)
    elif mode == "flood-text":
        stream_until_cancel(m, sid, honour=True, size=args.size)
    elif mode == "flood-denials":
        denied = 0
        for i in range(args.count):
            if cancelled.is_set():
                send({"jsonrpc": "2.0", "id": m["id"], "result": {"stopReason": "cancelled"}})
                return
            denied += not ask_permission(sid, f"w{i}", "edit", os.path.join(cwd, f"o{i}"),
                                         f"Write o{i}")
        finish(m, sid, json.dumps({"denied": denied}))
    elif mode == "stray-responses":
        for i in range(args.count):
            send({"jsonrpc": "2.0", "id": 900000 + i, "result": {"junk": "x" * 100}})
        finish(m, sid, args.answer)
    elif mode == "stderr-flood":
        sys.stderr.write("e" * args.size)
        sys.stderr.flush()
        finish(m, sid, args.answer)
    elif mode == "crash":
        chunk(sid, "partial")
        sys.stdout.flush()
        os._exit(3)


def report_startup() -> None:
    """With ``--agent``, log the agent profile name and the profile file found
    where kiro-cli looks for a local agent (``.kiro/agents/<name>.json`` under
    the process directory), or ``null``."""
    if not args.agent:
        return
    path = Path.cwd() / ".kiro" / "agents" / f"{args.agent}.json"
    profile = json.loads(path.read_text()) if path.is_file() else None
    log({"startup": {"agent": args.agent, "profile": profile}})


def main() -> None:
    report_startup()
    if args.mode == "ignore-cancel" and args.pidfile:
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
        Path(args.pidfile).write_text(f"{os.getpid()} {child.pid}")
    for line in sys.stdin:
        m = json.loads(line)
        log(m)
        if "method" not in m:
            if m.get("id") in pending:
                pending[m["id"]][1] = m
                pending[m["id"]][0].set()
            continue
        method = m["method"]
        if method == "initialize":
            time.sleep(args.init_delay)
            send({"jsonrpc": "2.0", "id": m["id"],
                  "result": {"protocolVersion": 1, "agentCapabilities": {}}})
        elif method == "session/new":
            time.sleep(args.session_delay)
            sid = f"s{len(sessions) + 1}"
            sessions[sid] = m["params"].get("cwd", os.getcwd())
            send({"jsonrpc": "2.0", "id": m["id"], "result": {"sessionId": sid}})
        elif method == "session/cancel":
            cancelled.set()
        elif method == "session/prompt":
            threading.Thread(target=handle_prompt, args=(m,), daemon=True).start()
        elif "id" in m:
            send({"jsonrpc": "2.0", "id": m["id"],
                  "error": {"code": -32601, "message": "method not found"}})


if __name__ == "__main__":
    main()
