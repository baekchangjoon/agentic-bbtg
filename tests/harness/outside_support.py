"""A stand-in for the outside services the store adapters read: a small HTTP server on this computer that answers what
a test registered and keeps what it was asked."""
from __future__ import annotations

import json
import threading
from collections.abc import Callable
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler
from socketserver import ThreadingTCPServer
from urllib.parse import parse_qsl

import pytest

THREAD_PREFIX = "bbtg-fake-"


@dataclass(frozen=True)
class Seen:
    method: str
    path: str                  # as it was sent, percent signs and all, without the query
    query: dict[str, str]
    headers: dict[str, str]    # names in lower case
    body: bytes


@dataclass(frozen=True)
class Drip:
    """A reply written to the connection as it is: `at_once`, then `slowly` byte by byte."""
    at_once: bytes
    slowly: bytes
    every_s: float = 0.05


class FakeClock:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


Answer = tuple[int, dict, object] | Drip   # status, headers, and a body: bytes as they are, anything else as JSON


class _Server(ThreadingTCPServer):
    allow_reuse_address = True

    def __init__(self, fake: "FakeOutside") -> None:
        self.fake = fake
        self.workers: list[threading.Thread] = []
        super().__init__(("127.0.0.1", 0), _Handler)

    def process_request(self, request, client_address) -> None:
        worker = threading.Thread(target=self.process_request_thread, args=(request, client_address),
                                  name=f"{THREAD_PREFIX}request")
        self.workers.append(worker)
        worker.start()


class _Handler(BaseHTTPRequestHandler):
    timeout = 5   # a client that connects and says nothing does not keep the thread

    def _answer(self) -> None:
        path, _, query = self.path.partition("?")
        seen = Seen(self.command, path, dict(parse_qsl(query, keep_blank_values=True)),
                    {name.lower(): value for name, value in self.headers.items()},
                    self.rfile.read(int(self.headers.get("Content-Length") or 0)))
        fake = self.server.fake
        fake.requests.append(seen)
        reply = fake.replies.get((seen.method, seen.path), (404, {}, {"message": "not registered"}))
        if callable(reply):
            reply = reply(seen)
        try:
            self._send(reply, fake.stopping)
        except (BrokenPipeError, ConnectionResetError):   # the client had enough
            pass

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_CONNECT = _answer

    def _send(self, reply: Answer, stopping: threading.Event) -> None:
        if isinstance(reply, Drip):
            self.wfile.write(reply.at_once)
            for index in range(len(reply.slowly)):
                if stopping.wait(reply.every_s):
                    return
                self.wfile.write(reply.slowly[index:index + 1])
            return
        status, headers, body = reply
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(status)
        for name, value in {"Content-Type": "application/json", "Content-Length": str(len(data)), **headers}.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args) -> None:
        pass


class FakeOutside:
    """`with FakeOutside() as service:`. A path nobody registered is answered 404. Leaving the block stops the threads
    and closes the port, also after a failure."""

    def __init__(self) -> None:
        self.requests: list[Seen] = []
        self.replies: dict[tuple[str, str], Answer | Callable[[Seen], Answer]] = {}
        self.stopping = threading.Event()

    def on(self, method: str, path: str, reply: Answer | Callable[[Seen], Answer]) -> None:
        """`path` without the query, percent-encoded as it will be sent."""
        self.replies[(method, path)] = reply

    def __enter__(self) -> "FakeOutside":
        self._server = _Server(self)
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"
        self._thread = threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.02},
                                        name=f"{THREAD_PREFIX}server")
        self._thread.start()
        return self

    def __exit__(self, *_) -> None:
        self.stopping.set()
        self._server.shutdown()
        self._server.server_close()
        for thread in (self._thread, *self._server.workers):
            thread.join()


@pytest.fixture
def outside():
    with FakeOutside() as service:
        yield service
