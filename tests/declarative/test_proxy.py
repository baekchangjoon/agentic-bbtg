"""Guard server and MCP proxy (REQ-017, REQ-018, REQ-028).

The proxy is started as a subprocess, the way kiro starts it, and spoken to
over stdin/stdout in newline-delimited JSON-RPC 2.0. The guard behind the
socket is a real ``Guard`` over a ``FakeBackend``. No LLM, docker or network.

Every proxy subprocess comes from the ``start_proxy`` fixture, which keeps the
PID, stops the process on every path and asserts that it is gone.
"""
from __future__ import annotations

import ast
import json
import os
import queue
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest

from agentic_bbtg.declarative import mcp_proxy
from agentic_bbtg.declarative.guard import Guard
from agentic_bbtg.declarative.policy import Limits, load_policy
from agentic_bbtg.declarative.server import (
    MAX_REQUEST_BYTES,
    GuardServer,
    proxy_command,
    write_tools_file,
)

from .fakes import FakeBackend

VETS = "GET /stats/vets"
PETS = "GET /stats/owners/{ownerId}/pets"
TARGETS = [VETS, PETS]
LIMITS = Limits(runs_per_target=3, probes_per_target=5, tool_calls_per_run=80)
GUARD_TOOLS = {"facts", "probe-sut", "write-spec", "edit-spec", "render",
               "validate", "run", "defer", "finish"}
WHY = {"reason": "need this now", "alternatives": "considered the other tools"}
REPLY_TIMEOUT = 20.0


# ------------------------------------------------------------------ helpers

class Rig:
    """A guard over a FakeBackend, its files, and the tools file for the proxy."""

    def __init__(self, tmp_path: Path, backend: FakeBackend | None = None,
                 state_dir: Path | None = None) -> None:
        self.policy = load_policy(None, LIMITS)
        self.backend = backend or FakeBackend(TARGETS)
        state_dir = state_dir or tmp_path / "state"
        self.state_path = state_dir / "guard-state.json"
        self.log_path = state_dir / "guard-calls.jsonl"
        self.guard = Guard(self.policy, self.backend,
                           state_path=self.state_path, log_path=self.log_path)
        self.tools_file = tmp_path / "tools.json"
        write_tools_file(self.policy, self.tools_file)
        self.hook_calls: list[str] = []

    def log(self) -> list[dict]:
        if not self.log_path.exists():
            return []
        lines = self.log_path.read_text(encoding="utf-8").splitlines()
        return [json.loads(line) for line in lines if line.strip()]


class Proxy:
    """One proxy subprocess and a line-oriented JSON-RPC client for it."""

    def __init__(self, argv: list[str], stderr_path: Path) -> None:
        self.stderr_path = stderr_path
        self._stderr = open(stderr_path, "wb")
        self.process = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=self._stderr, env=_bare_environment())
        self.pid = self.process.pid
        self.lines: queue.Queue = queue.Queue()
        self.stdout_lines: list[bytes] = []
        self._next_id = 0
        self._replies: dict = {}
        self._reader = threading.Thread(target=self._read, daemon=True)
        self._reader.start()

    def _read(self) -> None:
        for raw_line in self.process.stdout:
            self.stdout_lines.append(raw_line)
            self.lines.put(raw_line)
        self.lines.put(None)

    def send_raw(self, data: bytes) -> None:
        self.process.stdin.write(data)
        self.process.stdin.flush()

    def send(self, method: str, params: dict | None = None, *, notification: bool = False):
        message = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            message["params"] = params
        if not notification:
            self._next_id += 1
            message["id"] = self._next_id
        self.send_raw(json.dumps(message).encode("utf-8") + b"\n")
        return message.get("id")

    def reply(self, request_id, timeout: float = REPLY_TIMEOUT) -> dict:
        """The response with this id. Every stdout line must be a JSON-RPC object."""
        deadline = time.monotonic() + timeout
        while request_id not in self._replies:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AssertionError(f"no reply to request {request_id} within {timeout}s")
            try:
                raw_line = self.lines.get(timeout=remaining)
            except queue.Empty:
                continue
            if raw_line is None:
                raise AssertionError(f"proxy closed stdout before replying to {request_id}")
            message = json.loads(raw_line)
            assert message["jsonrpc"] == "2.0", raw_line
            self._replies[message.get("id")] = message
        return self._replies.pop(request_id)

    def request(self, method: str, params: dict | None = None, timeout: float = REPLY_TIMEOUT) -> dict:
        return self.reply(self.send(method, params), timeout)

    def handshake(self) -> dict:
        answer = self.request("initialize", {
            "protocolVersion": "2025-03-26", "capabilities": {},
            "clientInfo": {"name": "test-client", "version": "0"}})
        self.send("notifications/initialized", notification=True)
        return answer

    def call_tool(self, name: str, arguments: dict | None = None, timeout: float = REPLY_TIMEOUT) -> dict:
        params = {"name": name}
        if arguments is not None:
            params["arguments"] = arguments
        return self.request("tools/call", params, timeout)

    def stop(self) -> None:
        try:
            try:
                self.process.stdin.close()
            except OSError:
                pass
            if self.process.poll() is None:
                self.process.terminate()
                try:
                    self.process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    self.process.kill()
                    self.process.wait(timeout=5)
        finally:
            self._reader.join(timeout=5)
            self.process.stdout.close()
            self._stderr.close()


def _bare_environment() -> dict:
    """The proxy must not need the package on its path."""
    return {key: value for key, value in os.environ.items() if key != "PYTHONPATH"}


def _process_is_gone(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    return False


def guard_text(answer: dict) -> dict:
    """The guard's reply carried in a ``tools/call`` result."""
    content = answer["result"]["content"]
    assert len(content) == 1 and content[0]["type"] == "text", content
    return json.loads(content[0]["text"])


def ask(socket_path: Path, payload: bytes, timeout: float = REPLY_TIMEOUT) -> dict:
    """One request straight to the guard socket, without the proxy."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(timeout)
        connection.connect(str(socket_path))
        try:
            connection.sendall(payload)
        except (BrokenPipeError, ConnectionResetError):
            pass  # the server may answer before it has read everything
        chunks = []
        while True:
            chunk = connection.recv(65536)
            if not chunk:
                break
            chunks.append(chunk)
    data = b"".join(chunks)
    assert data.endswith(b"\n") and data.count(b"\n") == 1, data[:200]
    return json.loads(data)


def request_line(tool, args) -> bytes:
    return json.dumps({"tool": tool, "args": args}).encode("utf-8") + b"\n"


def wait_until(condition, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "condition not met in time"
        time.sleep(0.01)


# ----------------------------------------------------------------- fixtures

@pytest.fixture
def rig(tmp_path: Path) -> Rig:
    return Rig(tmp_path)


@pytest.fixture
def start_server():
    """Start guard servers; all of them are closed at teardown."""
    servers: list[GuardServer] = []

    def start(rig: Rig, **kwargs) -> GuardServer:
        server = GuardServer(rig.guard, on_call=rig.hook_calls.append, **kwargs)
        servers.append(server)
        server.start()
        return server

    yield start
    for server in servers:
        server.close(timeout=10)


@pytest.fixture
def start_proxy(tmp_path: Path):
    """Start proxy subprocesses; each is stopped at teardown and checked to be gone."""
    started: list[Proxy] = []

    def start(socket_path: Path, tools_file: Path, *extra: str, python: str = sys.executable) -> Proxy:
        argv = proxy_command(Path(socket_path), Path(tools_file), python=python) + list(extra)
        proxy = Proxy(argv, tmp_path / f"proxy-{len(started)}.stderr")
        started.append(proxy)
        return proxy

    yield start
    failures = []
    for proxy in started:
        try:
            proxy.stop()
        except Exception as error:  # noqa: BLE001 - keep stopping the others
            failures.append(f"pid {proxy.pid}: {error!r}")
    leftover = [proxy.pid for proxy in started
                if proxy.process.poll() is None or not _process_is_gone(proxy.pid)]
    assert not failures, failures
    assert not leftover, f"proxy processes still alive: {leftover}"


# -------------------------------------------------------- the plan's five

def test_tools_list_matches_policy(rig, start_server, start_proxy):
    server = start_server(rig)
    proxy = start_proxy(server.socket_path, rig.tools_file)
    proxy.handshake()

    tools = proxy.request("tools/list")["result"]["tools"]

    assert {tool["name"] for tool in tools} == GUARD_TOOLS
    assert len(tools) == len(GUARD_TOOLS)
    assert tools == rig.policy.tool_definitions()


def test_tools_call_reaches_guard_and_is_recorded(rig, start_server, start_proxy):
    server = start_server(rig)
    proxy = start_proxy(server.socket_path, rig.tools_file)
    proxy.handshake()
    before = len(rig.log())

    answer = proxy.call_tool("facts", dict(WHY))

    assert answer["result"]["isError"] is False
    reply = guard_text(answer)
    assert reply["outcome"] == "ok"
    assert reply["detail"]["targets"] == TARGETS
    assert reply["unmet"] == []
    log = rig.log()
    assert len(log) == before + 1
    assert log[-1]["tool"] == "facts" and log[-1]["outcome"] == "ok"
    assert rig.hook_calls == ["facts"]


def test_rejection_is_returned_as_tool_error(rig, start_server, start_proxy):
    server = start_server(rig)
    proxy = start_proxy(server.socket_path, rig.tools_file)
    proxy.handshake()

    answer = proxy.call_tool("render", {"target": VETS, **WHY})

    assert answer["result"]["isError"] is True
    assert "has_spec" in answer["result"]["content"][0]["text"]
    reply = guard_text(answer)
    assert reply["outcome"] == "rejected"
    assert reply["unmet"] == ["has_spec"]
    assert rig.log()[-1]["outcome"] == "rejected"


def test_socket_opens_under_a_deep_state_dir(tmp_path, start_server, start_proxy):
    """Review Focus 3: a unix socket path is capped near 104 bytes on macOS."""
    deep = tmp_path
    for index in range(5):
        deep = deep / (f"level{index}-" + "d" * 50)
    assert len(str(deep)) > 200
    rig = Rig(tmp_path, state_dir=deep)

    server = start_server(rig)

    socket_path = server.socket_path
    assert len(os.fsencode(str(socket_path))) < 100
    assert socket_path.name == "g.sock"
    assert socket_path.parent.name.startswith("abg-")
    assert deep not in socket_path.parents and tmp_path not in socket_path.parents
    assert stat.S_IMODE(socket_path.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(socket_path.stat().st_mode) == 0o600
    assert stat.S_ISSOCK(socket_path.stat().st_mode)
    proxy = start_proxy(socket_path, rig.tools_file)
    proxy.handshake()
    assert guard_text(proxy.call_tool("facts", dict(WHY)))["outcome"] == "ok"
    assert rig.state_path.exists() and len(rig.log()) == 1


def test_proxy_answers_when_guard_is_gone(rig, start_server, start_proxy):
    """Review Focus 4: the proxy answers with a tool error instead of hanging."""
    server = start_server(rig)
    proxy = start_proxy(server.socket_path, rig.tools_file)
    proxy.handshake()
    assert proxy.call_tool("facts", dict(WHY))["result"]["isError"] is False
    server.close()
    before = len(rig.log())

    started = time.monotonic()
    answer = proxy.call_tool("facts", dict(WHY), timeout=5)
    elapsed = time.monotonic() - started

    assert elapsed < 5
    assert answer["result"]["isError"] is True
    reply = guard_text(answer)
    assert reply["outcome"] == "fail"
    assert reply["detail"] == {"error": "guard unavailable"}
    assert len(rig.log()) == before
    # The proxy is still there for the next request.
    assert "tools" in proxy.request("tools/list")["result"]


# ------------------------------------------------------------- MCP wire

def test_initialize_result_is_what_kiro_accepted(rig, start_server, start_proxy):
    server = start_server(rig)
    proxy = start_proxy(server.socket_path, rig.tools_file)

    answer = proxy.handshake()

    assert answer["result"] == {
        "protocolVersion": "2025-03-26",
        "capabilities": {"tools": {"listChanged": False}},
        "serverInfo": {"name": "bbtg-guard", "version": mcp_proxy.SERVER_VERSION},
    }
    assert mcp_proxy.MCP_SERVER_NAME == "bbtg-guard"
    assert proxy.request("ping")["result"] == {}


def test_tools_list_items_have_name_description_and_input_schema(rig, start_server, start_proxy):
    server = start_server(rig)
    proxy = start_proxy(server.socket_path, rig.tools_file)
    proxy.handshake()

    tools = proxy.request("tools/list")["result"]["tools"]

    assert tools
    for tool in tools:
        assert set(tool) == {"name", "description", "inputSchema"}
        assert isinstance(tool["name"], str) and tool["name"]
        assert isinstance(tool["description"], str) and tool["description"]
        assert tool["inputSchema"]["type"] == "object"
        assert {"reason", "alternatives"} <= set(tool["inputSchema"]["required"])


def test_unknown_method_gets_method_not_found_and_notifications_get_no_reply(
        rig, start_server, start_proxy):
    server = start_server(rig)
    proxy = start_proxy(server.socket_path, rig.tools_file)
    proxy.handshake()

    proxy.send("notifications/cancelled", {"requestId": 99}, notification=True)
    proxy.send("no/such-notification", notification=True)
    answer = proxy.request("resources/list")
    assert answer["error"]["code"] == -32601
    assert "result" not in answer
    assert proxy.request("ping")["result"] == {}

    # initialize, resources/list, ping: three replies, nothing for the notifications.
    assert len(proxy.stdout_lines) == 3


def test_proxy_survives_a_malformed_line_then_answers(rig, start_server, start_proxy):
    server = start_server(rig)
    proxy = start_proxy(server.socket_path, rig.tools_file)
    proxy.handshake()

    proxy.send_raw(b"this is not json\n")
    proxy.send_raw(b"\n")
    proxy.send_raw(b"[1, 2, 3]\n")
    proxy.send_raw(b'"just a string"\n')
    proxy.send_raw(b"\xff\xfe broken utf-8 {\n")
    answer = proxy.call_tool("facts", dict(WHY))

    assert guard_text(answer)["outcome"] == "ok"
    assert proxy.process.poll() is None
    assert len(proxy.stdout_lines) == 2  # initialize and the call; nothing else on stdout
    assert proxy.stderr_path.read_bytes()  # the bad lines were noted on stderr


def test_tool_name_outside_the_tools_file_is_still_forwarded(rig, start_server, start_proxy):
    server = start_server(rig)
    proxy = start_proxy(server.socket_path, rig.tools_file)
    proxy.handshake()

    answer = proxy.call_tool("shell", {"command": "ls", **WHY})

    assert answer["result"]["isError"] is True
    assert guard_text(answer)["outcome"] == "rejected"
    assert rig.log()[-1]["tool"] == "shell" and rig.log()[-1]["outcome"] == "rejected"
    assert rig.hook_calls == ["shell"]


def test_call_without_arguments_is_forwarded_as_an_empty_object(rig, start_server, start_proxy):
    server = start_server(rig)
    proxy = start_proxy(server.socket_path, rig.tools_file)
    proxy.handshake()

    answer = proxy.call_tool("facts")

    assert answer["result"]["isError"] is True
    assert guard_text(answer)["outcome"] == "rejected"  # no reason, no alternatives
    assert rig.log()[-1]["tool"] == "facts"


def test_call_without_a_tool_name_is_an_invalid_params_error(rig, start_server, start_proxy):
    server = start_server(rig)
    proxy = start_proxy(server.socket_path, rig.tools_file)
    proxy.handshake()

    answer = proxy.request("tools/call", {"arguments": dict(WHY)})

    assert answer["error"]["code"] == -32602
    assert rig.log() == []


def test_proxy_answers_when_the_socket_closes_mid_reply(rig, start_proxy):
    """Review Focus 4: something accepts the call, then goes away without a full reply."""
    listener_dir = Path(tempfile.mkdtemp(prefix="abg-test-", dir="/tmp"))  # short enough for a socket
    half_path = listener_dir / "half.sock"
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    stop = threading.Event()

    def serve() -> None:
        while not stop.is_set():
            try:
                connection, _ = listener.accept()
            except OSError:
                continue
            with connection:
                connection.settimeout(5)
                connection.recv(65536)
                connection.sendall(b'{"outcome": "ok", "det')  # no newline, then close

    thread = threading.Thread(target=serve, daemon=True)
    try:
        listener.bind(str(half_path))
        listener.listen(4)
        listener.settimeout(0.1)
        thread.start()
        proxy = start_proxy(half_path, rig.tools_file)
        proxy.handshake()
        started = time.monotonic()
        answer = proxy.call_tool("facts", dict(WHY), timeout=5)
        assert time.monotonic() - started < 5
        assert answer["result"]["isError"] is True
        assert guard_text(answer)["detail"] == {"error": "guard unavailable"}
    finally:
        stop.set()
        if thread.is_alive():
            thread.join(timeout=5)
        listener.close()
        shutil.rmtree(listener_dir, ignore_errors=True)
    assert not listener_dir.exists()


def test_proxy_gives_up_on_a_silent_guard_after_its_timeout(tmp_path, rig, start_server, start_proxy):
    """``--timeout`` bounds how long the proxy waits for a reply."""
    slow = Rig(tmp_path / "slow", backend=FakeBackend(TARGETS, delay=1.5))
    server = start_server(slow)
    proxy = start_proxy(server.socket_path, slow.tools_file, "--timeout", "0.3")
    proxy.handshake()

    started = time.monotonic()
    answer = proxy.call_tool("facts", dict(WHY), timeout=5)

    assert time.monotonic() - started < 1.4
    assert answer["result"]["isError"] is True
    assert guard_text(answer)["detail"] == {"error": "guard unavailable"}


def test_eight_parallel_calls_all_get_replies(rig, start_server, start_proxy):
    """Each ``tools/call`` gets its own connection; the guard handles them one at a time."""
    call_count = 8
    server = start_server(rig)
    proxy = start_proxy(server.socket_path, rig.tools_file)
    proxy.handshake()
    before = len(rig.log())

    request_ids = [proxy.send("tools/call", {"name": "facts", "arguments": dict(WHY)})
                   for _ in range(call_count)]
    answers = [proxy.reply(request_id) for request_id in request_ids]

    assert [guard_text(answer)["outcome"] for answer in answers] == ["ok"] * call_count
    assert len(rig.log()) == before + call_count
    assert len(rig.hook_calls) == call_count
    assert rig.backend.max_in_flight == 1


def test_a_ping_is_answered_while_a_call_is_in_flight(tmp_path, start_server, start_proxy):
    """A gate run takes minutes; the proxy must keep answering the client meanwhile."""
    rig = Rig(tmp_path, backend=FakeBackend(TARGETS, delay=1.0))
    server = start_server(rig)
    proxy = start_proxy(server.socket_path, rig.tools_file)
    proxy.handshake()

    slow_id = proxy.send("tools/call", {"name": "facts", "arguments": dict(WHY)})
    started = time.monotonic()
    assert proxy.request("ping", timeout=5)["result"] == {}
    assert time.monotonic() - started < 0.8
    assert guard_text(proxy.reply(slow_id))["outcome"] == "ok"


def test_proxy_uses_only_the_standard_library():
    source_path = Path(mcp_proxy.__file__)
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, "the proxy runs as a script; no relative imports"
            imported.add(node.module.split(".")[0])
    assert "agentic_bbtg" not in imported
    assert imported - {"__future__"} <= set(sys.stdlib_module_names)


def test_proxy_exits_with_an_error_when_the_tools_file_is_unusable(tmp_path, rig, start_proxy):
    missing = start_proxy(tmp_path / "no.sock", tmp_path / "missing-tools.json")
    assert missing.process.wait(timeout=10) != 0
    not_a_list = tmp_path / "bad-tools.json"
    not_a_list.write_text('{"tools": "nope"}', encoding="utf-8")
    bad = start_proxy(tmp_path / "no.sock", not_a_list)
    assert bad.process.wait(timeout=10) != 0
    assert missing.stdout_lines == [] and bad.stdout_lines == []
    assert missing.stderr_path.read_bytes() and bad.stderr_path.read_bytes()


# --------------------------------------------------------- the server alone

def test_server_answers_one_line_per_connection(rig, start_server):
    server = start_server(rig)

    reply = ask(server.socket_path, request_line("facts", dict(WHY)))

    assert set(reply) == {"outcome", "detail", "unmet"}
    assert reply["outcome"] == "ok" and reply["unmet"] == []
    assert rig.hook_calls == ["facts"]


@pytest.mark.parametrize("payload", [
    b"not json at all\n",
    b"[1, 2]\n",
    b'{"args": {}}\n',
    b'{"tool": "facts"}\n',
    b'{"tool": 7, "args": {}}\n',
    b"\xff\xfe\n",
    b"\n",
], ids=["not-json", "not-an-object", "no-tool", "no-args", "tool-not-a-string", "not-utf8", "empty"])
def test_malformed_request_is_rejected_without_calling_the_guard(rig, start_server, payload):
    server = start_server(rig)

    reply = ask(server.socket_path, payload)

    assert reply["outcome"] == "rejected"
    assert isinstance(reply["detail"]["error"], str) and reply["detail"]["error"]
    assert reply["unmet"] == []
    assert rig.log() == [] and rig.hook_calls == []
    assert rig.backend.count("facts") == 1  # only the guard's own start-up read


def test_two_mebibyte_request_is_refused_without_calling_the_guard(rig, start_server, start_proxy):
    server = start_server(rig)
    huge = {"target": VETS, "spec": {"blob": "x" * (2 * 1024 * 1024)}, **WHY}
    payload = request_line("write-spec", huge)
    assert len(payload) > 2 * MAX_REQUEST_BYTES > 0

    reply = ask(server.socket_path, payload)

    assert reply["outcome"] == "rejected"
    assert "too large" in reply["detail"]["error"]
    assert rig.log() == [] and rig.hook_calls == []

    # The same through the proxy: a tool error, the guard still not called.
    proxy = start_proxy(server.socket_path, rig.tools_file)
    proxy.handshake()
    answer = proxy.call_tool("write-spec", huge)
    assert answer["result"]["isError"] is True
    assert guard_text(answer)["outcome"] == "rejected"
    assert rig.log() == [] and rig.hook_calls == []
    # The server is still serving ordinary requests.
    assert ask(server.socket_path, request_line("facts", dict(WHY)))["outcome"] == "ok"


def test_a_failing_hook_does_not_stop_the_call(rig):
    def broken_hook(tool_name: str) -> None:
        raise RuntimeError("counter is broken")

    with GuardServer(rig.guard, on_call=broken_hook) as server:
        reply = ask(server.socket_path, request_line("facts", dict(WHY)))

    assert reply["outcome"] == "ok"
    assert len(rig.log()) == 1


def test_stop_accepting_lets_the_call_in_flight_finish_and_rejects_a_new_one(tmp_path, start_server):
    rig = Rig(tmp_path, backend=FakeBackend(TARGETS, delay=0.6))
    server = start_server(rig)
    replies: list[dict] = []
    in_flight = threading.Thread(
        target=lambda: replies.append(ask(server.socket_path, request_line("facts", dict(WHY)))))
    in_flight.start()
    wait_until(lambda: rig.backend.count("facts") == 2)  # 1 at guard start-up, 1 for this call

    server.stop_accepting()
    assert in_flight.is_alive()
    late = ask(server.socket_path, request_line("facts", dict(WHY)))
    in_flight.join(timeout=10)

    assert late == {"outcome": "rejected", "detail": {"error": "session is over"}, "unmet": []}
    assert [reply["outcome"] for reply in replies] == ["ok"]
    assert len(rig.log()) == 1
    assert rig.hook_calls == ["facts"]
    assert server.socket_path.exists()  # still there until close()


def test_close_waits_for_the_call_in_flight(tmp_path):
    rig = Rig(tmp_path, backend=FakeBackend(TARGETS, delay=0.6))
    server = GuardServer(rig.guard)
    socket_path = server.start()
    replies: list[dict] = []
    in_flight = threading.Thread(
        target=lambda: replies.append(ask(socket_path, request_line("facts", dict(WHY)))))
    in_flight.start()
    wait_until(lambda: rig.backend.count("facts") == 2)

    drained = server.close()
    in_flight.join(timeout=10)

    assert drained is True
    assert [reply["outcome"] for reply in replies] == ["ok"]
    assert len(rig.log()) == 1
    assert not socket_path.parent.exists()


def test_close_gives_up_waiting_after_its_timeout(tmp_path):
    rig = Rig(tmp_path, backend=FakeBackend(TARGETS, delay=1.0))
    server = GuardServer(rig.guard)
    socket_path = server.start()
    in_flight = threading.Thread(
        target=lambda: _swallow(lambda: ask(socket_path, request_line("facts", dict(WHY)))))
    in_flight.start()
    wait_until(lambda: rig.backend.count("facts") == 2)

    started = time.monotonic()
    drained = server.close(timeout=0.1)

    assert drained is False
    assert time.monotonic() - started < 0.9
    assert not socket_path.parent.exists()
    in_flight.join(timeout=10)
    assert not in_flight.is_alive()


def test_close_removes_the_temp_dir_and_is_safe_twice(rig):
    server = GuardServer(rig.guard)
    socket_path = server.start()
    assert isinstance(socket_path, Path) and socket_path == server.socket_path
    assert socket_path.exists()

    assert server.close() is True
    assert not socket_path.exists()
    assert not socket_path.parent.exists()
    assert server.close() is True
    server.stop_accepting()  # harmless after close
    with pytest.raises((ConnectionRefusedError, FileNotFoundError)):
        ask(socket_path, request_line("facts", dict(WHY)))


def test_close_before_start_and_start_twice(rig):
    never_started = GuardServer(rig.guard)
    assert never_started.close() is True

    server = GuardServer(rig.guard)
    try:
        server.start()
        with pytest.raises(RuntimeError):
            server.start()
    finally:
        server.close()
    with pytest.raises(RuntimeError):
        server.start()


def test_context_manager_starts_and_closes(rig):
    with GuardServer(rig.guard) as server:
        socket_path = server.socket_path
        assert ask(socket_path, request_line("facts", dict(WHY)))["outcome"] == "ok"
    assert not socket_path.parent.exists()


def test_an_idle_connection_does_not_block_close(rig):
    server = GuardServer(rig.guard)
    socket_path = server.start()
    idle = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        idle.connect(str(socket_path))
        started = time.monotonic()
        assert server.close(timeout=5) is True
        assert time.monotonic() - started < 3
    finally:
        idle.close()
    assert not socket_path.parent.exists()


def test_req041_calls_queued_when_the_session_ends_are_not_executed(tmp_path, start_server):
    """REQ-041 (D-40): one call is inside the backend, two wait behind it; the
    session ends. The first ends normally, the two never reach the backend."""
    rig = Rig(tmp_path, backend=FakeBackend(TARGETS, delay=1.0))
    server = start_server(rig)
    replies: list[dict] = []
    lock = threading.Lock()

    def client() -> None:
        reply = ask(server.socket_path, request_line("facts", dict(WHY)))
        with lock:
            replies.append(reply)

    first = threading.Thread(target=client)
    first.start()
    wait_until(lambda: rig.backend.count("facts") == 2)  # 1 at guard start-up, 1 inside the backend now
    queued = [threading.Thread(target=client) for _ in range(2)]
    for thread in queued:
        thread.start()
    wait_until(lambda: len(rig.hook_calls) == 3)         # all three were passed on to the guard
    assert server.received == 3

    server.stop_accepting()
    started = time.monotonic()
    drained = server.close(timeout=10)
    waited = time.monotonic() - started
    for thread in (first, *queued):
        thread.join(timeout=10)

    assert drained is True and waited < 1.8              # not three runs of one second each
    over = {"outcome": "rejected", "detail": {"error": "session is over"}, "unmet": []}
    assert sorted(reply["outcome"] for reply in replies) == ["ok", "rejected", "rejected"]
    assert [reply for reply in replies if reply["outcome"] == "rejected"] == [over, over]
    assert rig.backend.count("facts") == 2               # the backend saw exactly one call
    assert len(rig.log()) == 1                           # D-21: not recorded
    assert json.loads(rig.state_path.read_text("utf-8"))["tool_calls"] == 1   # and not counted


def test_received_counts_calls_whatever_the_hook_does(rig):
    def broken_hook(tool_name: str) -> None:
        raise RuntimeError("counter is broken")

    server = GuardServer(rig.guard, on_call=broken_hook)
    assert server.received == 0
    with server:
        for _ in range(3):
            assert ask(server.socket_path, request_line("facts", dict(WHY)))["outcome"] == "ok"
        assert ask(server.socket_path, b"not json\n")["outcome"] == "rejected"   # never a call
    assert server.received == 3
    assert not hasattr(server, "hook_failures")


def test_close_interrupted_during_the_wait_still_removes_the_socket_directory(rig, monkeypatch):
    server = GuardServer(rig.guard)
    socket_path = server.start()
    real_wait = server._idle.wait_for
    interrupts = [KeyboardInterrupt()]

    def wait_for(predicate, timeout=None):
        if interrupts:
            raise interrupts.pop()
        return real_wait(predicate, timeout)

    monkeypatch.setattr(server._idle, "wait_for", wait_for)
    with pytest.raises(KeyboardInterrupt):
        server.close()
    assert not socket_path.parent.exists()
    with pytest.raises((ConnectionRefusedError, FileNotFoundError)):
        ask(socket_path, request_line("facts", dict(WHY)))
    # the wait never ended: nobody knows the calls were done
    assert server.close() is False


def test_close_again_finishes_cleanup_that_was_interrupted(rig, monkeypatch):
    from agentic_bbtg.declarative import server as server_module
    server = GuardServer(rig.guard)
    socket_path = server.start()
    real_rmtree = shutil.rmtree
    interrupts = [KeyboardInterrupt()]

    def rmtree(path, *args, **kwargs):
        if interrupts:
            raise interrupts.pop()
        return real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(server_module.shutil, "rmtree", rmtree)
    with pytest.raises(KeyboardInterrupt):
        server.close()
    assert socket_path.parent.exists()
    assert server.close() is True
    assert not socket_path.parent.exists()
    assert server.close() is True


def test_proxy_exits_when_stdin_closes_with_a_call_in_flight(tmp_path, start_server, start_proxy):
    """The client is gone: a reply would have nowhere to go, so the proxy does
    not stay for the call it is waiting on."""
    rig = Rig(tmp_path, backend=FakeBackend(TARGETS, delay=3.0))
    server = start_server(rig)
    proxy = start_proxy(server.socket_path, rig.tools_file)
    proxy.handshake()
    proxy.send("tools/call", {"name": "facts", "arguments": dict(WHY)})
    wait_until(lambda: rig.backend.count("facts") == 2)

    started = time.monotonic()
    proxy.process.stdin.close()
    assert proxy.process.wait(timeout=2) == 0
    assert time.monotonic() - started < 2


# ------------------------------------------------------------------ helpers

def test_proxy_command_and_tools_file(tmp_path, rig):
    socket_path = tmp_path / "g.sock"
    tools_file = tmp_path / "nested" / "tools.json"

    write_tools_file(rig.policy, tools_file)
    argv = proxy_command(socket_path, tools_file)

    assert json.loads(tools_file.read_text(encoding="utf-8")) == rig.policy.tool_definitions()
    script = Path(mcp_proxy.__file__).resolve()
    assert argv == [sys.executable, str(script), "--socket", str(socket_path), "--tools", str(tools_file)]
    assert Path(argv[1]).is_absolute() and Path(argv[1]).is_file()
    assert proxy_command(socket_path, tools_file, python="/usr/bin/python3")[0] == "/usr/bin/python3"
    relative = proxy_command(Path("g.sock"), Path("tools.json"))
    assert Path(relative[3]).is_absolute() and Path(relative[5]).is_absolute()


def _swallow(action) -> None:
    try:
        action()
    except Exception:  # noqa: BLE001 - the reply may be cut off when close() gives up
        pass
