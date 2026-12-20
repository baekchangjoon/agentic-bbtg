"""The guard on a unix socket: how the MCP proxy reaches the guard.

The guard lives in the orchestrator process; the proxy is a child of kiro.
``GuardServer`` listens on a socket in a private temporary directory (never in
the state directory or the snapshot, so the path stays short and the agent
cannot see it). One connection carries one call: a request line
``{"tool": str, "args": ...}`` and a reply line
``{"outcome", "detail", "unmet"}``; then the server closes the connection.

The server decides nothing about the call itself. It refuses what is not a
request at all (not JSON, no ``tool``, no ``args``, larger than
:data:`MAX_REQUEST_BYTES`) and everything that arrives once the session is
over; the rest goes to :meth:`Guard.call`, which handles one call at a time.

When the session ends (:meth:`GuardServer.stop_accepting`) the guard is shut as
well (:meth:`Guard.shut`): a call that had arrived and was waiting for its turn
behind a running one is answered ``session is over`` and never reaches a tool
(decision D-40). Only the call that was already inside a tool ends normally, so
:meth:`GuardServer.close` waits for one call at most.
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Callable

from .guard import SESSION_OVER, Guard
from .policy import Policy

SOCKET_NAME = "g.sock"
SOCKET_DIR_PREFIX = "abg-"
# sun_path holds 104 bytes on macOS and 108 on Linux, including the final NUL.
MAX_SOCKET_PATH_BYTES = 100
MAX_REQUEST_BYTES = 1024 * 1024
DEFAULT_CLOSE_TIMEOUT_SECONDS = 600.0

_DRAIN_LIMIT_BYTES = 64 * 1024 * 1024  # how much of an oversized request is read and thrown away
_ACCEPT_POLL_SECONDS = 0.2


class GuardServer:
    """Serves ``guard`` on a unix socket from :meth:`start` until :meth:`close`.

    ``received`` is the number of calls passed to the guard so far. The server
    counts them itself, before anything else is done with a call, so the count
    does not depend on ``on_call``.

    ``on_call(tool_name)`` runs for every call that is passed to the guard,
    just before the guard; what it raises is ignored. Usable as a context
    manager: entering starts the server, leaving closes it.
    """

    def __init__(self, guard: Guard, *, on_call: Callable[[str], None] | None = None,
                 close_timeout: float = DEFAULT_CLOSE_TIMEOUT_SECONDS,
                 request_timeout: float = 30.0) -> None:
        """``close_timeout``: how long :meth:`close` waits for calls in flight.
        ``request_timeout``: how long a connection may take to send its request
        line, and how long the server tries to send the reply."""
        self._guard = guard
        self._on_call = on_call
        self._close_timeout = close_timeout
        self._request_timeout = request_timeout
        self._received = 0
        self._socket_path: Path | None = None
        self._listener: socket.socket | None = None
        self._accept_thread: threading.Thread | None = None
        self._stopped = threading.Event()  # the accept loop must end
        self._idle = threading.Condition()  # guards the four fields below
        self._accepting = False
        self._in_flight = 0
        self._connections: set[socket.socket] = set()
        self._lifecycle = threading.Lock()  # start and close, one at a time
        self._started = False
        self._closed = False
        self._waited = False      # the wait for calls in flight has ended
        self._torn_down = False   # listener, connections and directory are gone
        self._drained = True

    # ---------------------------------------------------------- lifecycle

    @property
    def socket_path(self) -> Path:
        if self._socket_path is None:
            raise RuntimeError("the guard server is not running")
        return self._socket_path

    def start(self) -> Path:
        """Open the socket and start answering. Returns the socket path."""
        with self._lifecycle:
            if self._started or self._closed:
                raise RuntimeError("a guard server can be started once")
            directory = _make_socket_directory()
            path = directory / SOCKET_NAME
            listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                assert len(os.fsencode(str(path))) < MAX_SOCKET_PATH_BYTES, path
                listener.bind(str(path))
                os.chmod(path, 0o600)  # the directory is already 0700
                listener.listen(64)
                listener.settimeout(_ACCEPT_POLL_SECONDS)
            except BaseException:
                listener.close()
                shutil.rmtree(directory, ignore_errors=True)
                raise
            self._listener, self._socket_path = listener, path
            self._started = True
            with self._idle:
                self._accepting = True
            self._accept_thread = threading.Thread(target=self._accept_loop, name="guard-server-accept",
                                                   daemon=True)
            self._accept_thread.start()
            return path

    @property
    def received(self) -> int:
        """Calls passed to the guard so far (a request that was refused as not
        being a call, or that arrived after the session, is not one)."""
        with self._idle:
            return self._received

    def stop_accepting(self) -> None:
        """From now on a new call is answered ``rejected`` (``session is over``)
        without reaching the guard, and the guard is shut: a call that waits
        for its turn is answered the same way. The call that is inside a tool
        right now finishes normally."""
        with self._idle:
            self._accepting = False
        self._guard.shut()

    def close(self, timeout: float | None = None) -> bool:
        """Stop accepting, wait for the calls in flight (at most ``timeout``
        seconds; the constructor's ``close_timeout`` when ``None``), then
        remove the socket and its directory. Returns ``False`` when a call was
        still in flight at the end of the wait, or when the wait was
        interrupted. Safe to call again.

        The socket and its directory are removed even when the wait is
        interrupted (a second Ctrl-C, say); the interrupt is raised after
        that. If the removal itself was interrupted, the next ``close()``
        finishes it.

        Must not be called from ``on_call`` or from inside a tool: it would
        wait for the very call it is part of."""
        with self._lifecycle:
            self._closed = True
            if not self._started:
                return True
            if self._torn_down:
                return self._drained
            self.stop_accepting()
            try:
                if not self._waited:
                    self._drained = False   # until the wait says otherwise
                    wait = self._close_timeout if timeout is None else timeout
                    with self._idle:
                        self._drained = self._idle.wait_for(lambda: self._in_flight == 0,
                                                            timeout=max(0.0, wait))
                    self._waited = True
            finally:
                self._tear_down()
            return self._drained

    def _tear_down(self) -> None:
        """Listener, accept thread, open connections, socket directory. Every
        step can be done again."""
        self._waited = True   # never wait a second time
        self._stopped.set()
        self._listener.close()
        if self._accept_thread is not threading.current_thread():
            self._accept_thread.join(timeout=5)
        with self._idle:
            open_connections = list(self._connections)
        for connection in open_connections:  # idle ones, and calls that outlived the wait
            try:
                connection.shutdown(socket.SHUT_RDWR)  # its own thread closes it
            except OSError:
                pass
        shutil.rmtree(self._socket_path.parent, ignore_errors=True)
        self._torn_down = True

    def __enter__(self) -> "GuardServer":
        if not self._started:
            self.start()
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()

    # ------------------------------------------------------------ serving

    def _accept_loop(self) -> None:
        while not self._stopped.is_set():
            try:
                connection, _ = self._listener.accept()
            except socket.timeout:
                continue
            except OSError:
                if self._stopped.is_set():
                    return
                time.sleep(0.05)  # e.g. out of file descriptors; try again
                continue
            with self._idle:
                self._connections.add(connection)
            threading.Thread(target=self._serve, args=(connection,), name="guard-server-call",
                             daemon=True).start()

    def _serve(self, connection: socket.socket) -> None:
        counted = False
        try:
            connection.settimeout(self._request_timeout)
            request, problem = _read_request(connection)
            if problem is None:
                with self._idle:
                    if self._accepting:
                        self._in_flight += 1
                        self._received += 1
                        counted = True
                    else:
                        problem = SESSION_OVER
            reply = _rejected(problem) if problem is not None else self._call(*request)
            connection.settimeout(self._request_timeout)
            connection.sendall(reply)
        except OSError:
            pass  # the other side went away; there is nobody to tell
        finally:
            _shut(connection)
            with self._idle:
                self._connections.discard(connection)
                if counted:  # in flight until the reply has been sent
                    self._in_flight -= 1
                    self._idle.notify_all()

    def _call(self, tool: str, args) -> bytes:
        if self._on_call is not None:
            try:
                self._on_call(tool)
            except Exception:  # noqa: BLE001 - a broken hook must not block the call
                pass
        try:
            reply = self._guard.call(tool, args)
            return _line({"outcome": reply.outcome, "detail": reply.detail, "unmet": list(reply.unmet)})
        except Exception as error:  # noqa: BLE001 - Guard.call does not raise; this is the last net
            return _line({"outcome": "fail", "unmet": [],
                          "detail": {"error": f"guard server error: {type(error).__name__}"}})


# ------------------------------------------------------------------ helpers

def proxy_command(socket_path: Path, tools_file: Path, python: str = sys.executable) -> list[str]:
    """The argv that starts the MCP proxy for the guard at ``socket_path``.

    This is what goes into the agent profile as the MCP server command. Add
    ``--timeout <seconds>`` to change how long the proxy waits for one reply
    (1800 by default)."""
    script = Path(__file__).resolve().with_name("mcp_proxy.py")
    return [python, str(script), "--socket", str(Path(socket_path).absolute()),
            "--tools", str(Path(tools_file).absolute())]


def write_tools_file(policy: Policy, path: Path) -> None:
    """Write ``policy.tool_definitions()`` as JSON: the proxy's ``--tools`` file."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(policy.tool_definitions(), ensure_ascii=False, indent=2) + "\n",
                         encoding="utf-8")
    os.replace(temporary, path)


def _make_socket_directory() -> Path:
    """A fresh 0700 directory whose socket path fits in ``sun_path``. The
    system temporary directory can itself be long (macOS: /var/folders/...);
    ``/tmp`` is the fallback."""
    for base in (None, "/tmp"):
        directory = Path(tempfile.mkdtemp(prefix=SOCKET_DIR_PREFIX, dir=base))
        if len(os.fsencode(str(directory / SOCKET_NAME))) < MAX_SOCKET_PATH_BYTES:
            return directory
        shutil.rmtree(directory, ignore_errors=True)
    raise RuntimeError(f"no temporary directory gives a socket path under {MAX_SOCKET_PATH_BYTES} bytes")


def _read_request(connection: socket.socket) -> tuple[tuple[str, object] | None, str | None]:
    """Read one request line. Returns ``((tool, args), None)`` or ``(None, problem)``."""
    received = bytearray()
    seen = 0
    too_large = False
    while True:
        chunk = connection.recv(65536)
        if not chunk:
            break
        seen += len(chunk)
        end = chunk.find(b"\n")
        if not too_large:
            received.extend(chunk if end < 0 else chunk[:end])
            if len(received) > MAX_REQUEST_BYTES:
                # Keep reading, and throw it away, so that the sender is not
                # cut off in the middle of its write before it reads the reply.
                too_large = True
                received.clear()
        if end >= 0 or seen > _DRAIN_LIMIT_BYTES:
            break
    if too_large:
        return None, f"request too large (limit {MAX_REQUEST_BYTES} bytes)"
    try:
        request = json.loads(bytes(received).decode("utf-8"))
    except (ValueError, RecursionError):
        return None, "bad request: not a JSON line"
    if not isinstance(request, dict):
        return None, "bad request: must be a JSON object"
    if not isinstance(request.get("tool"), str):
        return None, "bad request: tool must be a string"
    if "args" not in request:
        return None, "bad request: args is missing"
    return (request["tool"], request["args"]), None


def _rejected(problem: str) -> bytes:
    return _line({"outcome": "rejected", "detail": {"error": problem}, "unmet": []})


def _line(reply: dict) -> bytes:
    return json.dumps(reply, ensure_ascii=False).encode("utf-8") + b"\n"


def _shut(connection: socket.socket) -> None:
    try:
        connection.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    connection.close()
