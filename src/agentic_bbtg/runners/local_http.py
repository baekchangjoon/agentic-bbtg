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
  flight; :meth:`prompt` then returns a turn with ``cancelled=True`` and unknown
  cost (the server may have spent tokens). A cancel that arrives while the TCP
  connect itself is blocked takes effect when the connect returns (bounded by
  ``timeout``). Cancel is sticky: later prompts return a cancelled turn without
  sending anything until :meth:`reset_cancel` or :meth:`start`.
* **No redirects.** Any 3xx answer is refused as :class:`RunnerTransportError`;
  a redirect is never followed (it could send the turn to another host).
* **Size.** A response body over ``max_response_bytes`` (default 4 MiB) is a
  :class:`RunnerTransportError`.

Failures of the server or the connection raise :class:`RunnerTransportError`
(a server body nested too deeply to parse included); whatever the model wrote,
JSON or not, is returned as the turn's text for
:func:`~agentic_bbtg.runners.base.ask_json` to judge. Every failure after the
request was sent carries ``usage``: the counts from the body when it had them,
else one unknown turn with the wall time. Prompts are not logged.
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
                                       RunnerRequest, RunnerTurn, Usage,
                                       strict_json_loads)

ENV_BASE_URL = "LOCAL_LLM_URL"
DEFAULT_MAX_RESPONSE_BYTES = 4 * 1024 * 1024
_NOTHING_SENT = Usage(None, 0, 0, 0.0)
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
                 timeout: float = 120.0, response_format: str | None = None,
                 max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES) -> None:
        url = base_url or os.environ.get(ENV_BASE_URL, "")
        if not url:
            raise ValueError(f"local-http needs base_url or {ENV_BASE_URL}")
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            # Host only: the URL may carry user:password.
            raise ValueError("local-http base_url must be http(s)://host[:port] "
                             f"(host {parsed.hostname!r})")
        if response_format not in RESPONSE_FORMATS:
            raise ValueError(f"response_format must be one of {RESPONSE_FORMATS}")
        if timeout <= 0:
            raise ValueError("timeout must be > 0")
        if not isinstance(max_response_bytes, int) or max_response_bytes <= 0:
            raise ValueError("max_response_bytes must be a positive integer")
        self.base_url = url.rstrip("/")
        self.model = model
        self.timeout = float(timeout)
        self.response_format = response_format
        self.max_response_bytes = max_response_bytes
        self._lock = threading.Lock()
        self._conn: http.client.HTTPConnection | None = None
        self._cancelled = False  # sticky until reset_cancel() / start()
        self._timed_out = False  # for the prompt in flight
        self._closed = False
        self._opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            _NoRedirectHandler(),
            _TrackingHTTPHandler(self._track),
            _TrackingHTTPSHandler(self._track),
        )

    # -- Runner protocol -------------------------------------------------------

    def start(self) -> None:
        self.reset_cancel()

    @property
    def cancel_requested(self) -> bool:
        with self._lock:
            return self._cancelled

    def reset_cancel(self) -> None:
        if self._closed:
            return  # a closed runner stays cancelled
        with self._lock:
            self._cancelled = False

    def prompt(self, req: RunnerRequest,
               on_progress: ProgressCallback | None = None) -> RunnerTurn:
        if self._closed:
            raise RunnerError("local-http runner is closed", usage=_NOTHING_SENT)
        with self._lock:
            if self._cancelled:  # sticky cancel: send nothing
                return RunnerTurn(text="", usage=_NOTHING_SENT, cancelled=True)
            self._timed_out = False
            self._conn = None
        deadline = self.timeout
        limit = req.limits.get("prompt_timeout_sec") if req.limits else None
        if limit is not None:
            deadline = min(deadline, float(limit))
        if deadline <= 0:  # a time cap of 0 allows nothing: send nothing
            raise RunnerTimeout("local-http prompt has no time left (deadline 0)",
                                usage=_NOTHING_SENT)
        body = json.dumps(self._body(req), ensure_ascii=False).encode("utf-8")
        http_req = urllib.request.Request(
            self.base_url + "/v1/chat/completions", data=body, method="POST",
            headers={"Content-Type": "application/json", "Accept": "application/json"})

        started = time.monotonic()
        timer = threading.Timer(deadline, self._shut, args=("timeout",))
        timer.daemon = True
        timer.start()
        failure: str | None = None
        timed_out = False
        raw = b""
        try:
            with self._opener.open(http_req, timeout=deadline) as resp:
                raw = resp.read(self.max_response_bytes + 1)
            if len(raw) > self.max_response_bytes:
                failure = (f"local-http response too large "
                           f"(over {self.max_response_bytes} bytes)")
        except urllib.error.HTTPError as exc:
            exc.close()
            if 300 <= exc.code < 400:
                failure = f"local-http server answered HTTP {exc.code}; redirects are refused"
            else:
                failure = f"local-http server answered HTTP {exc.code}"
        except (OSError, http.client.HTTPException, _Aborted) as exc:
            reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
            if isinstance(reason, TimeoutError):  # socket.timeout is TimeoutError
                timed_out = True
            else:
                failure = f"local-http request failed: {exc}"
        finally:
            timer.cancel()
            with self._lock:
                self._conn = None
                cancelled = self._cancelled
                timed_out = timed_out or self._timed_out
        seconds = time.monotonic() - started
        # When the whole body arrived, its usage counts even if an abort then won.
        turn: RunnerTurn | None = None
        turn_error: RunnerTransportError | None = None
        if failure is None and not timed_out and raw:
            try:
                turn = self._turn(raw, seconds)
            except RunnerTransportError as exc:
                turn_error = exc
        known = turn.usage if turn is not None else Usage.unknown(seconds)
        # An abort decides the outcome whatever error the closed socket caused.
        if cancelled:
            return RunnerTurn(text="", usage=known, cancelled=True)
        if timed_out:
            raise RunnerTimeout(f"local-http prompt passed {deadline:g}s", usage=known)
        if failure is not None:
            raise RunnerTransportError(failure, usage=Usage.unknown(seconds))
        if turn_error is not None:
            raise turn_error
        if turn is None:
            raise RunnerTransportError("local-http response is empty",
                                       usage=Usage.unknown(seconds))
        return turn

    def cancel(self) -> None:
        """Stop the prompt in flight and refuse prompts until :meth:`reset_cancel`."""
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
            payload = strict_json_loads(raw)
        except RecursionError:
            raise RunnerTransportError("local-http response is nested too deeply",
                                       usage=Usage.unknown(seconds)) from None
        except Exception as exc:  # ValueError (incl. decode) or any parser failure
            raise RunnerTransportError(
                f"local-http response is not JSON: {type(exc).__name__}",
                usage=Usage.unknown(seconds)) from None
        usage = payload.get("usage") if isinstance(payload, dict) else None
        if isinstance(usage, dict):
            known = Usage(credits=None,
                          input_tokens=_count(usage.get("prompt_tokens")),
                          output_tokens=_count(usage.get("completion_tokens")),
                          seconds=seconds)
        else:
            known = Usage(None, None, None, seconds)
        try:
            message = payload["choices"][0]["message"]
            content = message.get("content") or ""
            if not isinstance(content, str):
                raise TypeError("message.content is not a string")
        except (ValueError, KeyError, IndexError, TypeError, AttributeError) as exc:
            # The body parsed, so whatever usage it reported is this turn's cost.
            raise RunnerTransportError(
                f"local-http response is not a chat completion: {exc!r}",
                usage=known) from None
        return RunnerTurn(text=content, usage=known)

    def _track(self, conn: http.client.HTTPConnection) -> None:
        with self._lock:
            self._conn = conn
            aborted = self._cancelled or self._timed_out
        if aborted:
            raise _Aborted("cancel" if self._cancelled else "timeout")

    def _shut(self, why: str) -> None:
        with self._lock:
            if why == "cancel":
                self._cancelled = True
            else:
                self._timed_out = True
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


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Never follow a redirect: the 3xx reaches the default error handler as an
    ``HTTPError``, which :meth:`LocalHttpRunner.prompt` turns into a transport error."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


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
