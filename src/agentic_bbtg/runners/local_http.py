"""``local-http`` runner: an OpenAI-compatible ``/v1/chat/completions`` server.

Spec '연결 방식: ACP', runner table: a local LLM behind OpenAI-compatible
serving, cost from the response's token counts. Plain ``urllib`` only, no model
vendor SDK.

* **No tools.** The runner cannot read the snapshot, so the request's
  ``inputs`` are serialised into the prompt as JSON, together with the answer
  schema. ``snapshot_dir`` is ignored; ``read_requests`` is always 0.
* **Address.** ``base_url`` argument, else the ``LOCAL_LLM_URL`` environment
  variable (``runtime.runners.local-http.base_url_env``). The runner POSTs to
  ``{base_url}/v1/chat/completions``. Environment proxies are not used: the
  server is meant to be local, and prompts should not leave through a proxy.
* **Usage.** ``usage.prompt_tokens`` / ``completion_tokens`` from the response
  (``None`` when absent); ``credits`` is always ``None``; ``seconds`` is wall time.
* **Time.** The prompt's deadline is ``timeout``, or the request's
  ``limits.prompt_timeout_sec`` when smaller. Past it the socket is closed and
  :class:`RunnerTimeout` is raised.
* **Cancel.** :meth:`cancel` (from any thread) shuts the socket of the request in
  flight; :meth:`prompt` then returns a turn with ``cancelled=True``. A cancel
  that arrives while the TCP connect itself is blocked takes effect when the
  connect returns (bounded by ``timeout``).

Failures of the server or the connection raise :class:`RunnerTransportError`;
whatever the model wrote, JSON or not, is returned as the turn's text for
:func:`~agentic_bbtg.runners.base.ask_json` to judge. Prompts are not logged.
"""

from __future__ import annotations

import http.client
import json
import os
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from agentic_bbtg import schemas
from agentic_bbtg.runners.base import (ProgressCallback, RunnerError,
                                       RunnerRequest, RunnerTurn, Usage)

ENV_BASE_URL = "LOCAL_LLM_URL"
RESPONSE_FORMATS = (None, "json_object", "json_schema")

_SYSTEM = (
    "You are a reasoning component of a test generator. You have no tools. "
    "Answer with exactly one JSON value that matches the JSON Schema below, "
    "with no text before or after it.\n\nJSON Schema:\n{schema}"
)


class RunnerTransportError(RunnerError):
    """The server could not be reached or did not answer like an OpenAI-compatible API."""


class RunnerTimeout(RunnerError):
    """The prompt passed its deadline; the request was aborted."""


class _Aborted(Exception):
    pass


class LocalHttpRunner:
    def __init__(self, base_url: str | None = None, model: str = "",
                 timeout: float = 120.0, response_format: str | None = None) -> None:
        url = base_url or os.environ.get(ENV_BASE_URL, "")
        if not url:
            raise ValueError(f"local-http needs base_url or {ENV_BASE_URL}")
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError(f"local-http base_url must be http(s)://host[:port]: {url!r}")
        if response_format not in RESPONSE_FORMATS:
            raise ValueError(f"response_format must be one of {RESPONSE_FORMATS}")
        if timeout <= 0:
            raise ValueError("timeout must be > 0")
        self.base_url = url.rstrip("/")
        self.model = model
        self.timeout = float(timeout)
        self.response_format = response_format
        self._lock = threading.Lock()
        self._conn: http.client.HTTPConnection | None = None
        self._abort: str | None = None  # "cancel" | "timeout" for the prompt in flight
        self._closed = False
        self._opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            _TrackingHTTPHandler(self._track),
            _TrackingHTTPSHandler(self._track),
        )

    # -- Runner protocol -------------------------------------------------------

    def start(self) -> None:
        pass

    def prompt(self, req: RunnerRequest,
               on_progress: ProgressCallback | None = None) -> RunnerTurn:
        if self._closed:
            raise RunnerError("local-http runner is closed")
        with self._lock:
            self._abort = None
            self._conn = None
        deadline = self.timeout
        limit = req.limits.get("prompt_timeout_sec") if req.limits else None
        if limit is not None:
            deadline = min(deadline, float(limit))
        if deadline <= 0:  # a time cap of 0 allows nothing: send nothing
            raise RunnerTimeout("local-http prompt has no time left (deadline 0)")
        body = json.dumps(self._body(req), ensure_ascii=False).encode("utf-8")
        http_req = urllib.request.Request(
            self.base_url + "/v1/chat/completions", data=body, method="POST",
            headers={"Content-Type": "application/json", "Accept": "application/json"})

        started = time.monotonic()
        timer = threading.Timer(deadline, self._shut, args=("timeout",))
        timer.daemon = True
        timer.start()
        failure: RunnerError | None = None
        raw = b""
        try:
            with self._opener.open(http_req, timeout=deadline) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            exc.close()
            failure = RunnerTransportError(f"local-http server answered HTTP {exc.code}")
        except (OSError, http.client.HTTPException, _Aborted) as exc:
            reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
            if isinstance(reason, TimeoutError):  # socket.timeout is TimeoutError
                failure = RunnerTimeout(f"local-http prompt passed {deadline:g}s")
            else:
                failure = RunnerTransportError(f"local-http request failed: {exc}")
        finally:
            timer.cancel()
            with self._lock:
                self._conn = None
                aborted = self._abort
        # An abort decides the outcome whatever error the closed socket caused.
        if aborted == "cancel":
            return RunnerTurn(text="", usage=Usage(None, None, None,
                                                   time.monotonic() - started),
                              cancelled=True)
        if aborted == "timeout":
            raise RunnerTimeout(f"local-http prompt passed {deadline:g}s")
        if failure is not None:
            raise failure
        return self._turn(raw, time.monotonic() - started)

    def cancel(self) -> None:
        self._shut("cancel")

    def close(self) -> None:
        self._closed = True
        self._shut("cancel")

    # -- internals -------------------------------------------------------------

    def _body(self, req: RunnerRequest) -> dict:
        schema = schemas.load(req.schema_name)
        user = (f"{req.instructions}\n\nInputs (JSON):\n"
                + json.dumps(req.inputs, ensure_ascii=False, indent=2, sort_keys=True))
        body: dict = {
            "model": self.model,
            "messages": [
                {"role": "system",
                 "content": _SYSTEM.format(schema=json.dumps(schema, ensure_ascii=False))},
                {"role": "user", "content": user},
            ],
            "temperature": 0,
            "stream": False,
        }
        if self.response_format == "json_object":
            body["response_format"] = {"type": "json_object"}
        elif self.response_format == "json_schema":
            body["response_format"] = {"type": "json_schema", "json_schema": {
                "name": req.schema_name.replace("-", "_"), "schema": schema}}
        return body

    def _turn(self, raw: bytes, seconds: float) -> RunnerTurn:
        try:
            payload = json.loads(raw)
            message = payload["choices"][0]["message"]
            content = message.get("content") or ""
            if not isinstance(content, str):
                raise TypeError("message.content is not a string")
        except (ValueError, KeyError, IndexError, TypeError, AttributeError) as exc:
            raise RunnerTransportError(
                f"local-http response is not a chat completion: {exc!r}") from None
        usage = payload.get("usage") if isinstance(payload, dict) else None
        usage = usage if isinstance(usage, dict) else {}
        return RunnerTurn(text=content, usage=Usage(
            credits=None,
            input_tokens=_count(usage.get("prompt_tokens")),
            output_tokens=_count(usage.get("completion_tokens")),
            seconds=seconds))

    def _track(self, conn: http.client.HTTPConnection) -> None:
        with self._lock:
            self._conn = conn
            aborted = self._abort
        if aborted:
            raise _Aborted(aborted)

    def _shut(self, why: str) -> None:
        with self._lock:
            if self._abort is None:
                self._abort = why
            conn = self._conn
        if conn is None:
            return
        sock = conn.sock
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)  # wakes a recv blocked in another thread
            except OSError:
                pass
        conn.close()


def _count(value) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _tracking_connect(conn_cls, track):
    class Conn(conn_cls):
        def connect(self):
            super().connect()
            track(self)  # registers the live socket; raises if already aborted
    return Conn


class _TrackingHTTPHandler(urllib.request.HTTPHandler):
    def __init__(self, track) -> None:
        super().__init__()
        self._conn_cls = _tracking_connect(http.client.HTTPConnection, track)

    def http_open(self, req):
        return self.do_open(self._conn_cls, req)


class _TrackingHTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, track) -> None:
        super().__init__()
        self._conn_cls = _tracking_connect(http.client.HTTPSConnection, track)

    def https_open(self, req):
        return self.do_open(self._conn_cls, req, context=self._context)
