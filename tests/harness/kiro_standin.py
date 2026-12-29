"""`bbtg run --runtime kiro` with a stand-in for `kiro-cli`: nothing real is run or paid for.

The stand-in has the layers of the real one: `kiro-cli`, its engine in a process group of its own, and the real tool
server, which the engine starts from the agent file. Like the real one it starts it twice: first only to ask which
version of MCP it speaks. The real one has `kiro-cli-chat` between the first two, in the group of `kiro-cli`: the key
`chat` adds it. The engine speaks ACP on the standard input and output it inherits, in the shapes recorded from the real
engine, and plays a scenario instead of asking a model.

A scenario is {"main": {...}, "sub": {...}}: how the main session goes and how a delegated one does. Which of the two
a session is, it reads from BBTG_AGENT in its agent file. What may be given is in DEFAULTS; anything else is refused,
so that no test passes because of a key that does nothing yet. To add a key: put it into DEFAULTS with the value that
changes nothing, and read it from `self.script` where the engine does that thing. To add a step: write `_step_<name>`.

This file is also what runs as the stand-in: `python kiro_standin.py cli|chat|engine ...`. It uses the standard library only.
"""
from __future__ import annotations

import json
import os
import queue
import re
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
import traceback
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
ANSWER_LIMIT_S = 30   # the engine's own: past it, whatever did not answer it is taken as stuck

DEFAULTS = {
    "steps": [["say", "끝"]],   # what happens in the turn, in order: see the _step_ methods
    "credits": [0.1],           # one entry of the report per number; None: no report
    "unit": "credit",           # of the report
    "file_credits": None,       # what the session file is told instead, also when the engine dies; None: the same
    "silent_reports": False,    # what the step "report" tells goes into the session file only
    "late_credits": None,       # seconds between the answer to the request and the report; None: the report comes first
    "stop_reason": "end_turn",
    "prompt_error": None,       # answer session/prompt with an error of this text
    "silent": None,             # the method that is never answered
    "session_id": "its own",    # in the answer to session/new; None: there is none
    "auth_error": False,        # answer session/new as the real engine does when nobody is logged in
    "mode": None,               # the session's mode; None: the one asked for, when there is an agent file for it
    "servers": ["bbtg"],        # the MCP servers told of; another one than bbtg never gets past "connecting"
    "server_status": "connected",   # what becomes of bbtg; its tools are told only when it is this
    "drop_tool": None,          # a tool of ours that is left out
    "tags": ["read"],           # the built-in ones
    "models": ["auto", "glm-5", "minimax-m2.5"],   # the whole list, which comes after a first one with only auto
    "late_models": None,        # seconds between our tools and the whole list; None: the list comes first
    "collection": "disabled",   # the option contentCollection
    "chat": None,               # kiro-cli-chat between kiro-cli and the engine: "ends" with the engine, or "stays" like
                                # the real one, with kiro-cli, when the input was closed during a tool call
    "ignore_eof": False,        # the engine does not end when its input closes
    "ignore_sigterm": False,    # nor on SIGTERM
    "die_in_start": False,      # the engine ends at once when it has started the tool server, which stays: it holds its
                                # own input open
}
STAYS = 17   # the engine's exit code that has kiro-cli-chat stay until it gets a signal
NOT_LOGGED_IN = ("Authentication required. Not logged in. Set the KIRO_API_KEY environment variable or run "
                 "`kiro-cli login` first. Then reconnect to start the Kiro agent.")


# --- the processes ---------------------------------------------------------------------------------------------------

VARIABLE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


def replaced(value: str) -> str:
    """What the real engine does with each value of a server entry; a name that is not set stays as it is."""
    return VARIABLE.sub(lambda found: os.environ.get(found[1], found[0]), value)


def note_pid(folder: Path, name: str, pid: int, file: str = "pids") -> None:
    """The PID at once, so that it is known whatever happens next, and then the start time, which `ps` has to tell.
    The first tool server, which is soon over, goes into a file of its own, "probes"."""
    with open(folder / file, "a") as out:
        out.write(f"{name} {pid}\n")
    note_start(folder, pid)


def note_start(folder: Path, pid: int) -> None:
    started = subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)], capture_output=True, text=True,
                             env={**os.environ, "LC_ALL": "C"}).stdout
    with open(folder / "starts", "a") as out:
        out.write(f"{pid} {' '.join(started.split())}\n")


def note_missing_start(folder: Path) -> None:
    """Of the tool server of an engine that ended before it could write it down (die_in_start)."""
    lines = (folder / "pids").read_text().splitlines()
    if lines[-1].startswith("tool_server") and f"\n{lines[-1].split()[1]} " not in (folder / "starts").read_text():
        note_start(folder, int(lines[-1].split()[1]))


def recorded_pids(records: Path, file: str = "pids") -> list[int]:
    """What note_pid wrote down in the folders of `records`."""
    return [int(line.split()[1]) for path in records.glob(f"*/{file}") for line in path.read_text().splitlines()]


def still_running(records: Path, certain: bool = False) -> list[int]:
    """The recorded processes still running. A PID with another start time is another process. One whose start
    time was not written down in time counts unless it has to be certain, as before a signal."""
    from harness.runtime.proctree import process_table   # not at the top: the stand-in runs without the harness

    starts = dict(line.split(" ", 1) for path in records.glob("*/starts") for line in path.read_text().splitlines())
    table, found = process_table(), []
    for pid in recorded_pids(records) + recorded_pids(records, "probes"):
        started = starts.get(str(pid), "").strip()
        if pid in table and not table[pid][2].startswith("Z") \
                and (table[pid][1] == started or (not started and not certain)):
            found.append(pid)
    return found


def kill_recorded(records: Path) -> None:
    for pid in still_running(records, certain=True):
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


def script_of(scenario: str, agent: dict) -> dict:
    """How the session with this agent file goes."""
    given = json.loads(Path(scenario).read_text(encoding="utf-8"))
    depth = json.loads(agent["mcpServers"]["bbtg"]["env"]["BBTG_AGENT"])["depth"]
    return {**DEFAULTS, **given.get("sub" if depth else "main", {})}


def read_agent_file() -> dict:
    return json.loads(Path(".kiro/agents/bbtg.json").read_text(encoding="utf-8"))


def cli(scenario: str, records: str, *argv: str) -> int:
    """The outermost layer: starts the next one and waits for it."""
    folder = Path(records) / f"{time.time_ns()}-{os.getpid()}"
    folder.mkdir()
    note_pid(folder, "kiro-cli", os.getpid())
    (folder / "argv.json").write_text(json.dumps(argv))
    if argv != ("acp", "--agent-engine", "v3"):
        print(f"stand-in kiro-cli: unexpected arguments {argv}", file=sys.stderr)
        return 2
    layer = "engine" if script_of(scenario, read_agent_file())["chat"] is None else "chat"
    return wait_for_layer(layer, scenario, folder)


def chat(scenario: str, folder: str) -> int:
    """kiro-cli-chat."""
    code = wait_for_layer("engine", scenario, Path(folder))
    if code == STAYS:
        (Path(folder) / "stayed").touch()
        while True:
            signal.pause()
    return code


def wait_for_layer(layer: str, scenario: str, folder: Path) -> int:
    """Starts the next layer, the engine in a group of its own, and returns its exit code. SIGTERM is handed on."""
    process = subprocess.Popen([sys.executable, __file__, layer, scenario, str(folder)],
                               start_new_session=layer == "engine")
    note_pid(folder, layer, process.pid)

    def end(_number, _frame):
        process.terminate()
        raise SystemExit(143)

    signal.signal(signal.SIGTERM, end)
    code = process.wait()
    note_missing_start(folder)
    return code


class Cancelled(Exception):
    pass


MCP_META = {"io.modelcontextprotocol/protocolVersion": "2026-07-28",
            "io.modelcontextprotocol/clientInfo": {"name": "kiro", "version": "0.0.0"},
            "io.modelcontextprotocol/clientCapabilities": {}}   # goes with every request; there is no handshake


class ToolServer:
    """The tool server of the agent file, spoken to over MCP, one message per line."""

    def __init__(self, server: dict, folder: Path, abandon: bool = False, probe: bool = False):
        """abandon: this process ends as soon as the tool server is started and written down.
        probe: it is the first one, which is only asked for the version."""
        given = {name: replaced(value) for name, value in server["env"].items()}
        (folder / "server_env.json").write_text(json.dumps(given, ensure_ascii=False), encoding="utf-8")
        read_end, write_end = os.pipe()
        self.process = subprocess.Popen([replaced(one) for one in (server["command"], *server["args"])],
                                        env={**os.environ, **given}, stdin=read_end, stdout=subprocess.PIPE,
                                        pass_fds=[write_end] if abandon else [])
        os.close(read_end)
        self.input = os.fdopen(write_end, "wb")
        if abandon:
            with open(folder / "pids", "a") as out:
                out.write(f"tool_server {self.process.pid}\n")
            os._exit(1)
        note_pid(folder, "tool_server", self.process.pid, "probes" if probe else "pids")
        self.answers: queue.Queue = queue.Queue()
        self.last_id = 0
        self.answered = 0   # the last request that was
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self) -> None:
        for line in self.process.stdout:
            message = json.loads(line)
            if "id" in message and "method" not in message:
                self.answered = message["id"]
                self.answers.put(message)
        self.answers.put(None)

    def _write(self, message: dict) -> None:
        self.input.write(json.dumps({"jsonrpc": "2.0", **message}).encode() + b"\n")
        self.input.flush()

    def request(self, method: str, params: dict, cancelled: threading.Event | None = None) -> dict:
        self.last_id += 1
        self._write({"id": self.last_id, "method": method, "params": {**params, "_meta": MCP_META}})
        while True:
            try:
                answer = self.answers.get(timeout=0.05)
            except queue.Empty:
                if cancelled is not None and cancelled.is_set():
                    raise Cancelled from None
                continue
            if answer is None:
                raise RuntimeError("the tool server ended")
            if answer["id"] == self.last_id:
                return answer["result"]

    @property
    def at_work(self) -> bool:
        """A call is under way, also one that was cancelled: the tool server goes on with it."""
        return self.answered != self.last_id

    def versions(self) -> list[str]:
        return self.request("server/discover", {})["supportedVersions"]

    def list_tools(self) -> list[dict]:
        return self.request("tools/list", {})["tools"]

    def end(self) -> None:
        """Like the real engine: also when a tool call is under way, which the end of its input would not end."""
        self.process.terminate()
        self.process.wait()


class Engine:
    """Reads its input on a thread, so that a cancellation or the end of the input is acted on during a step."""

    def __init__(self, scenario: str, folder: str):
        self.folder = Path(folder)
        self.agent_files = sorted(Path(".kiro/agents").glob("*.json"))
        agent = read_agent_file()
        self.server = agent["mcpServers"]["bbtg"]
        self.prompt = agent["prompt"]
        self.depth = json.loads(self.server["env"]["BBTG_AGENT"])["depth"]
        self.script = script_of(scenario, agent)
        self.home = Path(os.environ.get("KIRO_HOME") or Path(os.environ["HOME"]) / ".kiro")
        self.session_id = f"sess_00000000-0000-0000-0000-{os.getpid():012d}"
        self.requests: queue.Queue = queue.Queue()
        self.answers: queue.Queue = queue.Queue()
        self.cancelled = threading.Event()
        self.output = threading.Lock()
        self.tools: ToolServer | None = None
        self.connected = False
        self.ending = False
        self.last_id = 0
        self.tool_calls = 0
        if self.script["ignore_sigterm"]:   # by a handler: an ignored signal would be ignored by the tool server too
            signal.signal(signal.SIGTERM, self._stay)
        self._note_surroundings()

    def _stay(self, _number, _frame) -> None:
        self.ending = True   # the tool server has been ended: that is no failure
        while True:
            signal.pause()

    def _note_surroundings(self) -> None:
        settings = self.home / "settings/cli.json"
        for name, value in (
                ("agent.json", read_agent_file()),
                ("settings.json", json.loads(settings.read_text()) if settings.exists() else None),
                ("env.json", dict(os.environ)),
                ("files.json", sorted(str(path) for path in Path(".").rglob("*") if not path.is_dir()))):
            (self.folder / name).write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
        (self.folder / "cwd").write_text(os.getcwd(), encoding="utf-8")
        (self.folder / "depth").write_text(str(self.depth))

    # --- the input -------------------------------------------------------------------------------------------------

    def _read(self) -> None:
        with open(self.folder / "received.jsonl", "ab") as received:
            for line in sys.stdin.buffer:
                received.write(line)
                received.flush()
                message = json.loads(line)
                if "method" not in message:
                    self.answers.put(message)
                elif message["method"] == "session/cancel":
                    self.cancelled.set()
                else:
                    if message["method"] == "session/prompt" and not self.connected:
                        (self.folder / "early_prompt").touch()
                    self.requests.put(message)
        if not self.script["ignore_eof"]:
            stays = self.script["chat"] == "stays" and self.tools is not None and self.tools.at_work
            self._exit(STAYS if stays else 0)

    def _exit(self, code: int) -> None:
        self.ending = True   # what fails on the main thread from here on is no failure of the stand-in
        if self.tools is not None:
            self.tools.end()
        os._exit(code)

    # --- the output ------------------------------------------------------------------------------------------------

    def _raw(self, line: str) -> None:
        with self.output:
            sys.stdout.buffer.write(line.encode() + b"\n")
            sys.stdout.buffer.flush()

    def _send(self, message: dict) -> None:
        self._raw(json.dumps({"jsonrpc": "2.0", **message}, ensure_ascii=False))

    def _notify(self, method: str, params: dict) -> None:
        self._send({"method": method, "params": {"sessionId": self.session_id, **params}})

    def _update(self, kind: str, /, **fields) -> None:
        self._notify("session/update", {"update": {"sessionUpdate": kind, **fields}})

    def _info(self, kind: str, **fields) -> None:
        self._update("session_info_update", _meta={"kiro": {**fields, "kind": kind}})

    # --- the session -----------------------------------------------------------------------------------------------

    def run(self) -> None:
        threading.Thread(target=self._read, daemon=True).start()
        handlers = {"initialize": self._initialize, "session/new": self._new_session, "session/prompt": self._prompt}
        while True:
            message = self.requests.get()
            if message["method"] == self.script["silent"]:
                continue
            handler = handlers.get(message["method"])
            if handler is None:
                self._send({"id": message["id"], "error": {"code": -32601, "message": "Method not found"}})
            else:
                handler(message["id"], message["params"])

    def _initialize(self, number: int, params: dict) -> None:
        self._send({"id": number, "result": {"protocolVersion": params["protocolVersion"], "agentCapabilities": {
            "loadSession": True, "mcpCapabilities": {"http": True, "sse": True}}}})

    def _new_session(self, number: int, params: dict) -> None:
        if not os.path.isabs(params["cwd"]) or params["mcpServers"] != []:
            self._send({"id": number, "error": {"code": -32602, "message": "Invalid params"}})
            return
        if self.script["auth_error"]:
            self._send({"id": number, "error": {"code": -32000, "message": NOT_LOGGED_IN}})
            return
        chosen = params["_meta"]["kiro"]
        mode = self.script["mode"] or (
            chosen["modeId"] if chosen["modeId"] in [path.stem for path in self.agent_files] else "vibe")
        models, late = self.script["models"], self.script["late_models"]
        self._status("connecting")
        self._notify("_kiro/tools/didChange", {"tags": []})
        self._send({"id": number, "result": {
            "_meta": {"id": self.session_id, "agentMode": mode, "modelId": chosen["modelId"]},
            **self._told_session_id(),
            "modes": {"availableModes": [{"id": "vibe", "name": "Default"}], "currentModeId": mode},
            "configOptions": self._options(chosen["modelId"], [name for name in models if name == "auto"])}})
        self.tools = ToolServer(self.server, self.folder, probe=True)
        if MCP_META["io.modelcontextprotocol/protocolVersion"] not in self.tools.versions():
            raise RuntimeError("the tool server does not speak the version of MCP the real engine would choose")
        self.tools.end()
        self.tools = ToolServer(self.server, self.folder, abandon=self.script["die_in_start"])
        tools = [tool for tool in self.tools.list_tools() if tool["name"] != self.script["drop_tool"]]
        if late is None:
            self._update("config_option_update", configOptions=self._options(chosen["modelId"], models))
        if self.script["server_status"] != "connected":
            self._status(self.script["server_status"])
            return
        self.connected = True
        self._status("connected", tools=[{"name": tool["name"], "description": tool["description"], "disabled": False}
                                         for tool in tools], prompts=[], resources=[], resourceTemplates=[])
        self._notify("_kiro/tools/didChange", {"tags": [
            *({"source": "builtin", "tag": tag, "description": f"{tag} tools"} for tag in self.script["tags"]),
            *({"source": "mcp", "tag": f"@bbtg/{tool['name']}", "description": tool["description"]}
              for tool in tools)]})
        if late is not None:
            time.sleep(late)
            self._update("config_option_update", configOptions=self._options(chosen["modelId"], models))

    def _told_session_id(self) -> dict:
        told = self.script["session_id"]
        return {} if told is None else {"sessionId": self.session_id if told == "its own" else told}

    def _status(self, status: str, **fields) -> None:
        self._notify("_kiro/mcp/status", {"servers": [
            {"name": name, **({"status": status, **fields} if name == "bbtg" else {"status": "connecting"})}
            for name in self.script["servers"]]})

    def _options(self, model: str, models: list[str]) -> list[dict]:
        def option(name: str, value: str, values: list[str]) -> dict:
            return {"type": "select", "id": name, "name": name, "currentValue": value,
                    "options": [{"value": one, "name": one} for one in values]}

        return [option("model", model, models),
                option("contentCollection", self.script["collection"], ["enabled", "disabled"])]

    # --- the turn --------------------------------------------------------------------------------------------------

    def _prompt(self, number: int, params: dict) -> None:
        self._keep({"type": "user", "content": params["prompt"][0]["text"]})
        if self.script["prompt_error"] is not None:
            self._send({"id": number, "error": {"code": -32603, "message": self.script["prompt_error"]}})
            return
        self._info("turn_start", turnStart=True)
        try:
            for name, *arguments in self.script["steps"]:
                if self.cancelled.is_set():
                    raise Cancelled
                getattr(self, f"_step_{name}")(*arguments)
            stop_reason = self.script["stop_reason"]
        except Cancelled:
            stop_reason = "cancelled"
        late = self.script["late_credits"]
        if late is None:
            self._report(stop_reason)
        self._send({"id": number, "result": {"stopReason": stop_reason}})
        if late is not None:
            time.sleep(late)
            self._report(stop_reason)
        self._keep({"type": "session_start", "agentType": "bbtg", "content": self.prompt})

    def _report(self, stop_reason: str) -> None:
        status = "aborted" if stop_reason == "cancelled" else "success"
        self._keep_credits(status)
        if self.script["credits"] is not None:
            self._info("turn_completion", **self._summary(self.script["credits"], status))

    def _summary(self, credits: list[float], status: str, execution: str = "turn") -> dict:
        unit = self.script["unit"]
        return {"promptTurnSummaries": [{"unit": unit, "unitPlural": f"{unit}s", "usage": used, "usedTools": []}
                                        for used in credits], "elapsedTime": 1, "status": status,
                "executionId": execution, "turnId": "turn"}

    def _keep_credits(self, status: str) -> None:
        credits = self.script["credits"] if self.script["file_credits"] is None else self.script["file_credits"]
        if credits is not None:
            self._keep({"type": "usage_summary", **self._summary(credits, status)})

    def _keep(self, payload: dict) -> None:
        """What the engine leaves behind of a session, in its home folder."""
        path = self.home / "sessions/0123456789abcdef" / self.session_id / "messages.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as out:
            out.write(json.dumps({"id": "uuid", "payload": payload}, ensure_ascii=False) + "\n")

    def _step_report(self, execution: str, credits: list[float]) -> None:
        """What another execution within the turn cost."""
        summary = self._summary(credits, "success", execution)
        self._keep({"type": "usage_summary", **summary})
        if not self.script["silent_reports"]:
            self._info("turn_completion", **summary)

    def _step_say(self, text: str) -> None:
        """In two pieces, as a message comes in many."""
        for piece in (text[:len(text) // 2], text[len(text) // 2:]):
            self._update("agent_message_chunk", content={"type": "text", "text": piece})

    def _step_call(self, tool: str, arguments: dict) -> None:
        """The model loads the tool, which shows only as an update, and then calls it."""
        self.tool_calls += 1
        number, meta = f"toolu_{self.tool_calls}", {"kiro": {"serverName": "bbtg", "toolOrigin": "default"}}
        self._update("tool_call_update", toolCallId=f"{number}_load", status="completed", title="Tool Load",
                     rawInput={"tool_ids": [f"bbtg::{tool}"]}, _meta={"kiro": {"toolOrigin": "default"}})
        given = {"tool_id": f"bbtg::{tool}", "arguments": arguments}
        self._update("tool_call", toolCallId=number, title=f"@bbtg/{tool}", kind="other", status="pending",
                     rawInput=given, _meta=meta)
        self._update("tool_call_update", toolCallId=number, status="in_progress", rawInput=given, _meta=meta)
        text = self.tools.request("tools/call", {"name": tool, "arguments": arguments},
                                  self.cancelled)["content"][0]["text"]
        with open(self.folder / "calls.jsonl", "a", encoding="utf-8") as out:
            out.write(json.dumps([tool, text], ensure_ascii=False) + "\n")
        self._update("tool_call_update", toolCallId=number, status="completed", title=f"@bbtg/{tool}",
                     rawInput=given, rawOutput={"message": text},
                     content=[{"type": "content", "content": {"type": "text", "text": text}}], _meta=meta)

    def _step_permission(self, options: list[dict]) -> None:
        self._ask("session/request_permission", {"toolCall": {"toolCallId": "toolu_0", "title": "Shell"},
                                                 "options": options})

    def _step_ask(self, method: str) -> None:
        self._ask(method, {})

    def _ask(self, method: str, params: dict) -> None:
        """Waits for the answer. The numbers start at 1 like the client's own, which are another count."""
        self.last_id += 1
        self._send({"id": self.last_id, "method": method, "params": {"sessionId": self.session_id, **params}})
        answer = self.answers.get(timeout=ANSWER_LIMIT_S)
        if answer["id"] != self.last_id:
            raise RuntimeError(f"an answer to {answer['id']}, not to {self.last_id}")

    def _step_raw(self, line: str) -> None:
        self._raw(line)

    def _step_stderr(self, text: str) -> None:
        sys.stderr.write(text)
        sys.stderr.flush()

    def _step_sleep(self, seconds: float) -> None:
        if self.cancelled.wait(seconds):
            raise Cancelled

    def _step_die(self) -> None:
        if self.script["file_credits"] is not None:
            self._keep_credits("aborted")
        os._exit(1)   # at once, leaving the tool server to itself


STEPS = [name.removeprefix("_step_") for name in vars(Engine) if name.startswith("_step_")]


# --- the run ---------------------------------------------------------------------------------------------------------

@dataclass
class StandInSession:
    """What the stand-in wrote down about one session."""
    depth: int
    agent: dict             # the agent file
    settings: dict | None   # settings/cli.json of its home folder
    env: dict               # the engine's environment
    server_env: dict        # what it gave the tool server besides
    cwd: Path
    files: list[str]        # what was in the working folder
    received: list[dict]    # every message, in order
    calls: list[list[str]]  # [tool, the text of its answer]
    early_prompt: bool      # the request came before the tools were connected

    def sent(self, method: str) -> list[dict]:
        """The parameters of each message of this method that the adapter sent."""
        return [message["params"] for message in self.received if message.get("method") == method]

    @property
    def answers(self) -> list[dict]:
        """What the adapter answered the engine's own requests with."""
        return [message for message in self.received if "method" not in message]

    @property
    def model(self) -> str:
        return self.sent("session/new")[0]["_meta"]["kiro"]["modelId"]


@dataclass
class KiroRun:
    process: subprocess.Popen | None   # None: the adapter is called from the test's own process
    project_root: Path
    records_folder: Path   # the stand-in's
    home: Path             # $HOME of the run
    temp: Path             # $TMPDIR of the run
    exit_code: int | None = None
    stdout: str = ""
    stderr: str = ""

    def finish(self, timeout_s: float = 60) -> "KiroRun":
        try:
            self.stdout, self.stderr = self.process.communicate(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            self.process.send_signal(signal.SIGABRT)   # PYTHONFAULTHANDLER: it says on stderr where it hangs
            time.sleep(1)
            self.kill()
            stdout, stderr = self.process.communicate()
            raise AssertionError(f"the run did not end in {timeout_s} s: {stdout}\n{stderr}") from None
        self.exit_code = self.process.returncode
        failures = self.failures()
        assert not failures, "the stand-in failed:\n" + "\n".join(failures)
        return self

    def failures(self) -> list[str]:
        """What went wrong in the stand-in itself."""
        return [path.read_text(encoding="utf-8") for path in self.records_folder.glob("*/failure")]

    def kill(self) -> None:
        """Ends the harness and whatever the stand-ins wrote down; for a run that went wrong."""
        if self.process is not None:
            self.process.kill()
        kill_recorded(self.records_folder)

    def pids(self) -> list[int]:
        return recorded_pids(self.records_folder)

    def left_running(self) -> list[int]:
        return still_running(self.records_folder)

    def left_folders(self) -> list[Path]:
        return list(self.temp.glob("bbtg-kiro-*"))

    def commands(self) -> list[list[str]]:
        """The arguments of every kiro-cli that was started."""
        return [json.loads(path.read_text()) for path in self.records_folder.glob("*/argv.json")]

    @property
    def record(self) -> dict | None:
        """The harness's record of the run; None when no run started."""
        paths = list(self.project_root.glob(".run-state/*/runs/*.json"))
        assert len(paths) <= 1, paths
        return json.loads(paths[0].read_text(encoding="utf-8")) if paths else None

    def rows(self, kind: str) -> list[dict]:
        """The rows of this kind in the harness's record of decisions, tool calls and sessions."""
        rows = [json.loads(line) for path in self.project_root.glob(".run-state/*/decisions/*.jsonl")
                for line in path.read_text(encoding="utf-8").splitlines()]
        return [row for row in rows if row["kind"] == kind]

    @property
    def sessions(self) -> list[StandInSession]:
        """In the order they were started; those whose engine got as far as its agent file."""
        return [_read_session(path.parent) for path in sorted(self.records_folder.glob("*/depth"))]


def _read_session(folder: Path) -> StandInSession:
    def value(name: str):
        return json.loads((folder / name).read_text(encoding="utf-8"))

    def lines(name: str) -> list:
        path = folder / name
        return [json.loads(line) for line in path.read_text(encoding="utf-8").split("\n") if line] \
            if path.exists() else []

    return StandInSession(depth=int((folder / "depth").read_text()), agent=value("agent.json"),
                          settings=value("settings.json"), env=value("env.json"),
                          server_env=value("server_env.json") if (folder / "server_env.json").exists() else {},
                          cwd=Path((folder / "cwd").read_text(encoding="utf-8")), files=value("files.json"),
                          received=lines("received.jsonl"), calls=lines("calls.jsonl"),
                          early_prompt=(folder / "early_prompt").exists())


def install(tmp_path: Path, scenario: dict, kiro: bool = True) -> tuple[dict, Path]:
    """Puts stand-ins for kiro-cli, claude and docker first on PATH. Returns the environment for the run, with a HOME
    and a TMPDIR of its own, and the folder the stand-in writes to. The real commands cost money or are in use."""
    for name, script in scenario.items():
        assert name in ("main", "sub"), name
        assert set(script) <= set(DEFAULTS), f"the stand-in does not know {set(script) - set(DEFAULTS)}"
        assert all(step[0] in STEPS for step in script.get("steps", [])), script["steps"]
    fake_bin, records, home, temp = (tmp_path / name for name in ("fake-bin", "stand-in", "home", "temp"))
    for folder in (fake_bin, records, home, temp):
        folder.mkdir()
    (tmp_path / "scenario.json").write_text(json.dumps(scenario, ensure_ascii=False), encoding="utf-8")
    command = shlex.join([sys.executable, __file__, "cli", str(tmp_path / "scenario.json"), str(records)])
    commands = {"claude": "echo 'claude was started' >&2; exit 1", "docker": "exit 0"}
    if kiro:
        commands["kiro-cli"] = f'exec {command} "$@"'
    for name, body in commands.items():
        (fake_bin / name).write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
        (fake_bin / name).chmod(0o755)
    # without a stand-in kiro-cli, nothing but the system's own folders: the real one must not be found
    path = os.environ["PATH"] if kiro else f"/usr/bin{os.pathsep}/bin"
    env = {**os.environ, "PATH": f"{fake_bin}{os.pathsep}{path}", "HOME": str(home), "TMPDIR": str(temp),
           "PYTHONPATH": str(REPO_ROOT), "PYTHONFAULTHANDLER": "1"}
    # not from the environment the tests run in: the first two the harness has to set itself, the others only a test sets
    for name in ("KIRO_HOME", "BBTG_KIRO_RUN_FOLDER", "BBTG_KIRO_START_LIMIT_S", "BBTG_KIRO_MODEL_WAIT_S"):
        env.pop(name, None)
    for name in ("kiro-cli", "claude", "docker"):
        expected = str(fake_bin / name) if name in commands else None
        assert shutil.which(name, path=env["PATH"]) == expected, name
    return env, records


def signals_at_default() -> None:
    """A shell that started pytest with `&` hands down an ignored SIGINT, and the harness leaves it ignored."""
    for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(number, signal.SIG_DFL)


def run_bbtg(tmp_path: Path, workdir: Path, project_root: Path, scenario: dict, *args: str, env: dict | None = None,
             wait: bool = True, timeout_s: float = 60, kiro: bool = True) -> KiroRun:
    """Runs one request through the command line. args are added to the `bbtg run` arguments, env to its environment.

    With wait=False the run is returned while it goes on: call finish(), and kill() in a finally.
    """
    made, records = install(tmp_path, scenario, kiro)
    full = {**made, **(env or {})}
    assert full["PATH"] == made["PATH"]
    request = [] if {"--request", "--request-file"} & set(args) else ["--request", "요청"]
    process = subprocess.Popen(
        [sys.executable, "-m", "harness.cli", "run", "--workdir", str(workdir), *request,
         "--project-root", str(project_root), "--runtime", "kiro", *args],
        cwd=str(REPO_ROOT), env=full, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, start_new_session=True, preexec_fn=signals_at_default)
    run = KiroRun(process, project_root, records, Path(full["HOME"]), Path(full["TMPDIR"]))
    return run.finish(timeout_s) if wait else run


if __name__ == "__main__":
    if sys.argv[1] in ("cli", "chat"):
        raise SystemExit({"cli": cli, "chat": chat}[sys.argv[1]](*sys.argv[2:]))
    engine = None
    try:
        engine = Engine(*sys.argv[2:])
        engine.run()
    except BaseException:
        if engine is None or not engine.ending:
            Path(sys.argv[3], "failure").write_text(traceback.format_exc(), encoding="utf-8")
        os._exit(3)   # at once: an ordinary exit would abort on the reading thread
