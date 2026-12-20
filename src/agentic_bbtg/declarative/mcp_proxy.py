#!/usr/bin/env python3
"""The MCP proxy: the stdio MCP server that kiro starts for the guard tools.

A stand-alone script. It uses the standard library only and does not import
``agentic_bbtg``, so any Python 3.9+ interpreter can run it by path:

    <python> mcp_proxy.py --socket <guard socket> --tools <tool definitions JSON>

It speaks JSON-RPC 2.0 with one JSON object per line on stdin and stdout.
Nothing but JSON-RPC is written to stdout; notes go to stderr.

The proxy decides nothing. ``tools/list`` answers with the tools file as it
is. ``tools/call`` is passed to the guard over the unix socket, one connection
per call, as ``{"tool": name, "args": arguments}``, and the guard's reply line
comes back as the text of the result; ``isError`` is true unless the guard's
outcome is ``ok``. When the guard cannot be reached, or goes away before it
has replied, the call is answered with a tool error instead of hanging.

The proxy ends when its stdin closes: the client is gone, and the reply to a
call that is still waiting for the guard would have nowhere to go. Calls run
on daemon threads, so they do not keep the process alive; the guard finishes
or refuses them on its own side.
"""
import argparse
import json
import socket
import sys
import threading
import time

MCP_SERVER_NAME = "bbtg-guard"
SERVER_VERSION = "0.1.0"
DEFAULT_PROTOCOL_VERSION = "2024-11-05"
CONNECT_TIMEOUT_SECONDS = 3.0
DEFAULT_REPLY_TIMEOUT_SECONDS = 1800.0  # a gate run can take minutes
MAX_REPLY_BYTES = 16 * 1024 * 1024
UNAVAILABLE_TEXT = json.dumps(
    {"outcome": "fail", "detail": {"error": "guard unavailable"}, "unmet": []},
    separators=(",", ":"),
)

METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602

_stdout_lock = threading.Lock()
_stdout_closed = False  # set, under the lock, when stdin has closed


def note(text):
    """A diagnostic line on stderr. Never carries argument values."""
    try:
        sys.stderr.write("mcp_proxy: %s\n" % text)
        sys.stderr.flush()
    except (OSError, ValueError):
        pass


def send_message(message):
    line = json.dumps(message).encode("utf-8") + b"\n"
    with _stdout_lock:
        if _stdout_closed:
            return  # the client is gone and the process is ending
        try:
            sys.stdout.buffer.write(line)
            sys.stdout.buffer.flush()
        except (OSError, ValueError):
            note("could not write to stdout; the client is gone")


def send_result(request_id, result):
    send_message({"jsonrpc": "2.0", "id": request_id, "result": result})


def send_error(request_id, code, text):
    send_message({"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": text}})


def load_tools(tools_path):
    """The ``tools/list`` entries. Raises ``ValueError`` or ``OSError`` when the file is unusable."""
    with open(tools_path, "r", encoding="utf-8") as tools_file:
        tools = json.load(tools_file)
    if not isinstance(tools, list) or not all(
            isinstance(tool, dict) and isinstance(tool.get("name"), str) for tool in tools):
        raise ValueError("the tools file must be a JSON list of tool definitions")
    return tools


def ask_guard(socket_path, tool_name, arguments, reply_timeout):
    """One call to the guard. Returns its reply line as text, or ``None`` when
    the guard could not be reached or did not give a whole reply in time."""
    request = json.dumps({"tool": tool_name, "args": arguments}).encode("utf-8") + b"\n"
    deadline = time.monotonic() + reply_timeout
    connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        connection.settimeout(CONNECT_TIMEOUT_SECONDS)
        connection.connect(socket_path)
        connection.settimeout(max(0.001, deadline - time.monotonic()))
        try:
            connection.sendall(request)
        except (BrokenPipeError, ConnectionResetError):
            pass  # the guard may have answered without reading all of it
        received = bytearray()
        while b"\n" not in received:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or len(received) > MAX_REPLY_BYTES:
                return None
            connection.settimeout(remaining)
            chunk = connection.recv(65536)
            if not chunk:
                return None  # closed before the end of the reply line
            received.extend(chunk)
        return bytes(received).split(b"\n", 1)[0].decode("utf-8")
    except (OSError, ValueError) as error:  # missing, refused, reset, timed out, not UTF-8
        note("guard call failed: %s" % type(error).__name__)
        return None
    finally:
        connection.close()


def tool_result(reply_text):
    """The ``tools/call`` result for a guard reply line (``None``: no reply)."""
    outcome = None
    if reply_text is not None:
        try:
            reply = json.loads(reply_text)
        except (ValueError, RecursionError):
            reply = None
        if isinstance(reply, dict) and isinstance(reply.get("outcome"), str):
            outcome = reply["outcome"]
    if outcome is None:
        return {"content": [{"type": "text", "text": UNAVAILABLE_TEXT}], "isError": True}
    return {"content": [{"type": "text", "text": reply_text}], "isError": outcome != "ok"}


def call_tool(request_id, socket_path, tool_name, arguments, reply_timeout):
    try:
        result = tool_result(ask_guard(socket_path, tool_name, arguments, reply_timeout))
    except Exception as error:  # noqa: BLE001 - the client must always get an answer
        note("tools/call failed: %s" % type(error).__name__)
        result = tool_result(None)
    send_result(request_id, result)


def handle_message(message, tools, socket_path, reply_timeout):
    method_name = message.get("method")
    if not isinstance(method_name, str):
        note("ignored a message without a method")
        return
    if message.get("id") is None:
        return  # a notification (for example notifications/initialized): no reply
    request_id = message["id"]
    params = message.get("params")
    if not isinstance(params, dict):
        params = {}
    if method_name == "initialize":
        asked_version = params.get("protocolVersion")
        send_result(request_id, {
            "protocolVersion": asked_version if isinstance(asked_version, str) else DEFAULT_PROTOCOL_VERSION,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": MCP_SERVER_NAME, "version": SERVER_VERSION},
        })
    elif method_name == "ping":
        send_result(request_id, {})
    elif method_name == "tools/list":
        send_result(request_id, {"tools": tools})
    elif method_name == "tools/call":
        tool_name = params.get("name")
        if not isinstance(tool_name, str):
            send_error(request_id, INVALID_PARAMS, "Invalid params: name must be a string")
            return
        arguments = params.get("arguments")
        if arguments is None:
            arguments = {}
        # Each call has its own thread, so a long gate run does not keep the
        # proxy from answering pings and other calls.
        threading.Thread(
            target=call_tool,
            args=(request_id, socket_path, tool_name, arguments, reply_timeout),
            daemon=True,  # must not outlive stdin: see the module notes
        ).start()
    else:
        send_error(request_id, METHOD_NOT_FOUND, "Method not found")


def serve(tools, socket_path, reply_timeout):
    for raw_line in sys.stdin.buffer:
        raw_line = raw_line.strip()
        if not raw_line:
            continue
        try:
            message = json.loads(raw_line.decode("utf-8"))
        except (ValueError, RecursionError):
            note("ignored a line that is not JSON")
            continue
        if not isinstance(message, dict):
            note("ignored a line that is not a JSON object")
            continue
        try:
            handle_message(message, tools, socket_path, reply_timeout)
        except Exception as error:  # noqa: BLE001 - one bad message must not end the server
            note("could not handle a message: %s" % type(error).__name__)


def main(argv=None):
    parser = argparse.ArgumentParser(description="MCP stdio proxy for the bbtg guard.")
    parser.add_argument("--socket", required=True, help="path of the guard's unix socket")
    parser.add_argument("--tools", required=True, help="JSON file with the tool definitions")
    parser.add_argument("--timeout", type=float, default=DEFAULT_REPLY_TIMEOUT_SECONDS,
                        help="seconds to wait for the guard's reply to one call")
    options = parser.parse_args(argv)
    if options.timeout <= 0:
        parser.error("--timeout must be positive")
    try:
        tools = load_tools(options.tools)
    except (OSError, ValueError) as error:
        note("cannot use the tools file: %s" % error)
        return 2
    serve(tools, options.socket, options.timeout)
    # stdin closed. No call thread may be in the middle of a write to stdout
    # while the interpreter shuts down, and none may start one after this.
    global _stdout_closed
    with _stdout_lock:
        _stdout_closed = True
    return 0


if __name__ == "__main__":
    sys.exit(main())
