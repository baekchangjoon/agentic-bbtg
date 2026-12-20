#!/usr/bin/env python3
"""A scripted stand-in for ``kiro-cli acp`` (tests only; standard library only).

Run it through an executable named ``kiro-cli`` (a shim that execs this file):
``kiro-cli acp [--model M] [--agent NAME]``. It is an ACP server on stdio that
behaves as kiro-cli 2.37.1 was measured to (0단계 probe):

* With ``--agent NAME`` it reads ``<process cwd>/.kiro/agents/NAME.json``, starts
  the MCP server the profile declares (``mcpServers``: one server, ``command`` +
  ``args``) as a child and speaks MCP to it over stdio (``initialize``,
  ``notifications/initialized``, ``tools/list``, ``tools/call``).
* ``session/new`` answers ``modes.currentModeId`` (the script's ``mode_id``,
  default NAME) and sends ``_kiro.dev/mcp/server_initialized`` for the server.
* ``_kiro.dev/commands/execute`` with the ``tools`` command answers the tool
  list in kiro's shape: the profile's built-in tools, the MCP server's tools the
  profile refers to (``@server`` or ``@server/tool``), and the script's
  ``extra_tools``.
* ``session/prompt`` plays the script's steps in order, then answers
  ``stopReason: end_turn`` and sends one ``_kiro.dev/metadata`` metering message.
* It never sends ``session/request_permission`` (kiro runs its tools unasked).

The script is the JSON file named by ``SCRIPTED_AGENT_SCRIPT``::

    {"mode_id": "agentic-bbtg-guard",   # default: the --agent value
     "extra_tools": [],                 # more names in the /tools answer
     "credits": 0.5,                    # metering at the end; null sends none
     "mcp_ready_delay": 0,              # seconds the MCP server takes to start
     "no_server_initialized": false,    # never send the server_initialized message
     "ignore_cancel": false,            # do not answer session/cancel
     "steps": [
       {"call": "facts", "args": {"reason": "r", "alternatives": "a"}},
       {"acp_tool": {"kind": "execute", "title": "shell"}},
       {"read": "/abs/or/relative/path"},
       {"search": {"pattern": "x", "path": "."}},
       {"sleep": 0.2},
       {"hang": true}]}

Steps: ``call`` calls a tool of the MCP server and reports it as a tool call
(``tool_call`` then ``tool_call_update``; ``kind: "other"``, ``title:
"<server>/<tool>"``); ``acp_tool`` reports a tool call with the given fields and
calls nothing; ``read`` and ``search`` report a read (``locations`` +
``rawInput.operations``) or a search (``rawInput`` as given) that ran; ``sleep``
waits; ``hang`` waits until the session is cancelled or the process is killed.

``SCRIPTED_AGENT_LOG`` names a JSON file rewritten after every event (so a test
can read it while the agent hangs): ``pid``, ``argv``, ``mcp_pid``, ``methods``
(received), ``prompts`` (full text of every ``session/prompt``), ``mcp_results``
(``{"tool", "args", "result"}`` per ``tools/call``), ``cancelled``; and where it
ran: ``cwd`` (the process directory), ``session_cwd`` (the ``cwd`` of
``session/new``), ``mcp_command`` (the argv of the MCP server it started).

It exits at once on stdin EOF and after answering ``session/cancel``, ending its
MCP child first.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
import uuid

BUILT_IN_SOURCE = "built-in"
MCP_PROTOCOL_VERSION = "2024-11-05"


class McpClient:
    """The MCP server child and newline-delimited JSON-RPC to it."""

    def __init__(self, name: str, command: list[str]) -> None:
        self.name = name
        self.proc = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        self._next_id = 0
        self._lock = threading.Lock()

    def request(self, method: str, params: dict) -> dict:
        with self._lock:
            self._next_id += 1
            request_id = self._next_id
            self._send({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
            while True:
                line = self.proc.stdout.readline()
                if not line:
                    return {"error": {"code": -32000, "message": "MCP server closed"}}
                try:
                    message = json.loads(line)
                except ValueError:
                    continue
                if isinstance(message, dict) and message.get("id") == request_id \
                        and "method" not in message:
                    return message

    def notify(self, method: str) -> None:
        with self._lock:
            self._send({"jsonrpc": "2.0", "method": method})

    def _send(self, message: dict) -> None:
        try:
            self.proc.stdin.write((json.dumps(message) + "\n").encode("utf-8"))
            self.proc.stdin.flush()
        except (OSError, ValueError):
            pass

    def stop(self) -> None:
        try:
            self.proc.stdin.close()
        except (OSError, ValueError):
            pass
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(2)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(5)


class ScriptedAgent:
    def __init__(self, argv: list[str]) -> None:
        self.argv = argv
        self.agent_name = self._agent_name(argv)
        script_path = os.environ.get("SCRIPTED_AGENT_SCRIPT")
        self.script: dict = {}
        if script_path:
            with open(script_path, encoding="utf-8") as script_file:
                self.script = json.load(script_file)
        self.log_path = os.environ.get("SCRIPTED_AGENT_LOG")
        self.log: dict = {"pid": os.getpid(), "argv": argv, "mcp_pid": None, "methods": [],
                          "prompts": [], "mcp_results": [], "cancelled": False,
                          "cwd": os.getcwd(), "session_cwd": None, "mcp_command": None}
        self.profile: dict = {}
        self.mcp: McpClient | None = None
        self.mcp_tools: list[dict] = []
        self.mcp_ready = threading.Event()
        self.cancel = threading.Event()
        self.out_lock = threading.Lock()
        self.log_lock = threading.Lock()
        self.session_id = ""
        self.tool_call_count = 0

    @staticmethod
    def _agent_name(argv: list[str]) -> str | None:
        if argv[:1] != ["acp"]:
            sys.stderr.write("scripted agent: only 'acp' is supported\n")
            sys.exit(2)
        rest = argv[1:]
        name = None
        while rest:
            option = rest.pop(0)
            if option not in ("--model", "--agent") or not rest:
                sys.stderr.write(f"scripted agent: unknown option {option}\n")
                sys.exit(2)
            value = rest.pop(0)
            if option == "--agent":
                name = value
        return name

    # -- output ----------------------------------------------------------------

    def send(self, message: dict) -> None:
        with self.out_lock:
            sys.stdout.write(json.dumps(message) + "\n")
            sys.stdout.flush()

    def update(self, body: dict) -> None:
        self.send({"jsonrpc": "2.0", "method": "session/update",
                   "params": {"sessionId": self.session_id, "update": body}})

    def write_log(self) -> None:
        if not self.log_path:
            return
        with self.log_lock:
            temporary = f"{self.log_path}.{os.getpid()}.tmp"
            with open(temporary, "w", encoding="utf-8") as log_file:
                json.dump(self.log, log_file)
            os.replace(temporary, self.log_path)

    # -- MCP ---------------------------------------------------------------------

    def load_profile(self) -> None:
        if self.agent_name is None:
            return
        path = os.path.join(os.getcwd(), ".kiro", "agents", self.agent_name + ".json")
        try:
            with open(path, encoding="utf-8") as profile_file:
                self.profile = json.load(profile_file)
        except (OSError, ValueError):
            self.profile = {}

    def start_mcp(self) -> None:
        """Start the profile's MCP server, list its tools and tell the client."""
        delay = float(self.script.get("mcp_ready_delay") or 0)
        if delay:
            time.sleep(delay)
        servers = self.profile.get("mcpServers") or {}
        for name, server in servers.items():
            client = McpClient(name, [server["command"], *server.get("args", [])])
            self.mcp = client
            self.log["mcp_pid"] = client.proc.pid
            self.log["mcp_command"] = [server["command"], *server.get("args", [])]
            self.write_log()
            client.request("initialize", {"protocolVersion": MCP_PROTOCOL_VERSION,
                                          "capabilities": {},
                                          "clientInfo": {"name": "scripted-agent", "version": "0"}})
            client.notify("notifications/initialized")
            listed = client.request("tools/list", {})
            tools = (listed.get("result") or {}).get("tools") or []
            self.mcp_tools = [tool for tool in tools if isinstance(tool, dict)]
            break  # one server, as the guard profile declares
        self.mcp_ready.set()
        if self.mcp is not None and not self.script.get("no_server_initialized"):
            self.send({"jsonrpc": "2.0", "method": "_kiro.dev/mcp/server_initialized",
                       "params": {"sessionId": self.session_id, "serverName": self.mcp.name}})

    def tools_reply(self) -> dict:
        """The answer to the ``/tools`` command, in kiro-cli 2.37.1's shape."""
        declared = [tool for tool in self.profile.get("tools") or [] if isinstance(tool, str)]
        allowed = set(self.profile.get("allowedTools") or [])
        if self.agent_name is None:
            declared = ["read", "grep", "glob", "shell", "write"]
            allowed = {"read", "grep", "glob"}
        entries = []
        for name in declared:
            if not name.startswith("@"):
                entries.append({"name": name, "source": BUILT_IN_SOURCE, "description": name,
                                "status": "allowed" if name in allowed else "requires-approval"})
        if self.mcp is not None and self.mcp_ready.is_set():
            server = self.mcp.name
            for tool in self.mcp_tools:
                name = tool.get("name")
                references = {f"@{server}", f"@{server}/{name}"}
                if not references & set(declared):
                    continue
                entries.append({"name": name, "source": f"mcp:{server}",
                                "description": f"(MCP tool from {server}) "
                                               f"{tool.get('description', '')}",
                                "status": "allowed" if references & allowed
                                else "requires-approval"})
        for name in self.script.get("extra_tools") or []:
            entries.append({"name": name, "source": BUILT_IN_SOURCE, "description": name,
                            "status": "allowed"})
        return {"success": True, "message": f"{len(entries)} tools available",
                "data": {"tools": entries}}

    # -- the prompt --------------------------------------------------------------

    def next_call_id(self) -> str:
        self.tool_call_count += 1
        return f"tooluse_{self.tool_call_count}"

    def play(self, request_id: object) -> None:
        for step in self.script.get("steps") or []:
            if self.cancel.is_set():
                break
            if "call" in step:
                self.guard_call(step["call"], step.get("args") or {})
            elif "acp_tool" in step:
                call_id = self.next_call_id()
                self.update({"sessionUpdate": "tool_call", "toolCallId": call_id,
                             **step["acp_tool"]})
                self.update({"sessionUpdate": "tool_call_update", "toolCallId": call_id,
                             "status": "completed", **step["acp_tool"]})
            elif "read" in step:
                path = step["read"]
                self.update({"sessionUpdate": "tool_call_update",
                             "toolCallId": self.next_call_id(), "kind": "read",
                             "status": "completed", "title": "Reading a file",
                             "locations": [{"path": path}],
                             "rawInput": {"__tool_use_purpose": "why the model reads /this file",
                                          "operations": [{"mode": "Line", "path": path}]}})
            elif "search" in step:
                self.update({"sessionUpdate": "tool_call_update",
                             "toolCallId": self.next_call_id(), "kind": "search",
                             "status": "completed", "title": "Searching",
                             "rawInput": step["search"]})
            elif "sleep" in step:
                self.cancel.wait(float(step["sleep"]))
            elif step.get("hang"):
                self.cancel.wait()
        if self.cancel.is_set():
            self.send({"jsonrpc": "2.0", "id": request_id,
                       "result": {"stopReason": "cancelled"}})
            self.shutdown()
        self.send({"jsonrpc": "2.0", "id": request_id, "result": {"stopReason": "end_turn"}})
        credits = self.script.get("credits", 0.5)
        if credits is not None:
            self.send({"jsonrpc": "2.0", "method": "_kiro.dev/metadata",
                       "params": {"sessionId": self.session_id,
                                  "meteringUsage": [{"unit": "credit", "unitPlural": "credits",
                                                     "value": credits}]}})

    def guard_call(self, tool: str, arguments: dict) -> None:
        self.mcp_ready.wait()
        call_id = self.next_call_id()
        server = self.mcp.name if self.mcp is not None else "none"
        title = f"Running: @{server}/{tool}"   # as kiro-cli 2.37.1 was measured to send it
        self.update({"sessionUpdate": "tool_call", "toolCallId": call_id, "kind": "other",
                     "status": "pending", "title": title, "rawInput": arguments})
        if self.mcp is None:
            result: dict = {"error": {"code": -32000, "message": "no MCP server"}}
        else:
            result = self.mcp.request("tools/call", {"name": tool, "arguments": arguments})
        self.log["mcp_results"].append({"tool": tool, "args": arguments, "result": result})
        self.write_log()
        failed = "error" in result or bool((result.get("result") or {}).get("isError"))
        self.update({"sessionUpdate": "tool_call_update", "toolCallId": call_id, "kind": "other",
                     "status": "failed" if failed else "completed", "title": title})

    # -- the loop ----------------------------------------------------------------

    def shutdown(self) -> None:
        if self.mcp is not None:
            self.mcp.stop()
        self.write_log()
        sys.stdout.flush()
        os._exit(0)

    def handle(self, message: dict) -> None:
        method = message.get("method")
        request_id = message.get("id")
        params = message.get("params") if isinstance(message.get("params"), dict) else {}
        self.log["methods"].append(method)
        if method == "initialize":
            self.send({"jsonrpc": "2.0", "id": request_id,
                       "result": {"protocolVersion": 1, "agentCapabilities": {},
                                  "agentInfo": {"name": "scripted-agent", "version": "0"}}})
        elif method == "session/new":
            self.session_id = str(uuid.uuid4())
            self.log["session_cwd"] = params.get("cwd")
            self.load_profile()
            starter = threading.Thread(target=self.start_mcp, daemon=True)
            starter.start()
            if not self.script.get("mcp_ready_delay"):
                starter.join()  # kiro reports the server before it answers session/new
            mode_id = self.script.get("mode_id") or self.agent_name or "kiro_default"
            self.send({"jsonrpc": "2.0", "id": request_id,
                       "result": {"sessionId": self.session_id,
                                  "modes": {"currentModeId": mode_id,
                                            "availableModes": [{"id": mode_id, "name": mode_id}]}}})
        elif method == "_kiro.dev/commands/execute":
            command = (params.get("command") or {}).get("command")
            if command == "tools":
                self.send({"jsonrpc": "2.0", "id": request_id, "result": self.tools_reply()})
            else:
                self.send({"jsonrpc": "2.0", "id": request_id,
                           "result": {"success": False, "message": "unknown command"}})
        elif method == "session/prompt":
            blocks = params.get("prompt") or []
            self.log["prompts"].append("".join(
                block.get("text", "") for block in blocks if isinstance(block, dict)))
            self.write_log()
            threading.Thread(target=self.play, args=(request_id,), daemon=True).start()
            return
        elif method == "session/cancel":
            if not self.script.get("ignore_cancel"):
                self.log["cancelled"] = True
                self.cancel.set()  # the playing thread answers and exits
        elif request_id is not None:
            self.send({"jsonrpc": "2.0", "id": request_id,
                       "error": {"code": -32601, "message": "Method not found"}})
        self.write_log()

    def run(self) -> None:
        self.write_log()
        for line in sys.stdin:
            try:
                message = json.loads(line)
            except ValueError:
                continue
            if isinstance(message, dict):
                self.handle(message)
        self.shutdown()  # stdin EOF


def main() -> None:
    ScriptedAgent(sys.argv[1:]).run()


if __name__ == "__main__":
    main()
