"""local-http runner against an in-process OpenAI-compatible fake server (Task 10).

Offline: the server is http.server on 127.0.0.1 in a thread.
"""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from agentic_bbtg.runners.base import (JsonResult, RunnerError, RunnerRequest,
                                       ask_json)
from agentic_bbtg.runners.local_http import (LocalHttpRunner, RunnerTimeout,
                                             RunnerTransportError)

VALID = {
    "site": "example.atlassian.net",
    "project_key": "PROJ",
    "last_comment_id": None,
    "last_seen_at": None,
    "processed_ids": [],
}


class FakeServer:
    """OpenAI-compatible /v1/chat/completions. ``behaviour(body)`` -> (status, payload)
    or the string "slow" to hold the response until released."""

    def __init__(self):
        self.bodies: list[dict] = []
        self.paths: list[str] = []
        self.got_request = threading.Event()
        self.release = threading.Event()
        self.behaviour = lambda body: (200, completion(json.dumps(VALID)))
        server = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", 0))
                body = json.loads(self.rfile.read(length))
                server.bodies.append(body)
                server.paths.append(self.path)
                server.got_request.set()
                result = server.behaviour(body)
                if result == "slow":
                    server.release.wait(30)
                    result = (200, completion(json.dumps(VALID)))
                status, payload = result
                data = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
                try:
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                except OSError:
                    pass  # client went away (cancel / timeout tests)

            def log_message(self, *args):
                pass

        class Server(ThreadingHTTPServer):
            daemon_threads = True

            def handle_error(self, request, client_address):
                pass

        self.httpd = Server(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self.thread = threading.Thread(target=self.httpd.serve_forever,
                                       kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()

    def stop(self):
        self.release.set()
        self.httpd.shutdown()
        self.httpd.server_close()


def completion(content, usage=None):
    payload = {"id": "c1", "object": "chat.completion",
               "choices": [{"index": 0, "finish_reason": "stop",
                            "message": {"role": "assistant", "content": content}}]}
    if usage is not False:
        payload["usage"] = usage or {"prompt_tokens": 42, "completion_tokens": 7,
                                     "total_tokens": 49}
    return payload


@pytest.fixture
def server():
    s = FakeServer()
    yield s
    s.stop()


def _req(**kw) -> RunnerRequest:
    base = dict(task_kind="fill-slots", schema_name="jira-cursor",
                instructions="Fill the cursor.",
                inputs={"endpoint": "GET /owners/{id}", "note": "한글"})
    base.update(kw)
    return RunnerRequest(**base)


def test_answer_and_token_usage(server):
    runner = LocalHttpRunner(server.url, model="tiny-model", timeout=5)
    runner.start()
    turn = runner.prompt(_req())
    runner.close()
    assert json.loads(turn.text) == VALID
    assert turn.usage.input_tokens == 42 and turn.usage.output_tokens == 7
    assert turn.usage.credits is None  # HTTP runners report no credits
    assert turn.usage.seconds >= 0
    assert turn.read_requests == 0 and turn.denied_requests == () and not turn.cancelled
    assert server.paths == ["/v1/chat/completions"]
    body = server.bodies[0]
    assert body["model"] == "tiny-model"
    assert "tools" not in body and "response_format" not in body


def test_inputs_and_schema_serialised_into_prompt(server):
    runner = LocalHttpRunner(server.url, model="m")
    runner.prompt(_req())
    messages = server.bodies[0]["messages"]
    assert [m["role"] for m in messages] == ["system", "user"]
    system, user = messages[0]["content"], messages[1]["content"]
    assert "JSON" in system and '"project_key"' in system  # the schema itself
    assert "Fill the cursor." in user
    assert "GET /owners/{id}" in user and "한글" in user  # inputs verbatim, not escaped


def test_response_format_json_schema_optional(server):
    LocalHttpRunner(server.url, model="m", response_format="json_schema").prompt(_req())
    LocalHttpRunner(server.url, model="m", response_format="json_object").prompt(_req())
    rf1, rf2 = server.bodies[0]["response_format"], server.bodies[1]["response_format"]
    assert rf1["type"] == "json_schema"
    assert rf1["json_schema"]["schema"]["title"] == "Jira receiver cursor"
    assert rf2 == {"type": "json_object"}
    with pytest.raises(ValueError):
        LocalHttpRunner(server.url, response_format="xml")


def test_ask_json_over_http(server):
    answers = iter([completion("Sure! here it is"), completion(f"```json\n{json.dumps(VALID)}\n```")])
    server.behaviour = lambda body: (200, next(answers))
    result = ask_json(LocalHttpRunner(server.url, model="m"), _req())
    assert isinstance(result, JsonResult) and result.value == VALID
    assert result.usage.input_tokens == 84 and result.usage.credits is None
    # The retry prompt carries the format error.
    assert "not JSON only" in server.bodies[1]["messages"][1]["content"]


def test_missing_usage_is_unknown(server):
    server.behaviour = lambda body: (200, completion("{}", usage=False))
    turn = LocalHttpRunner(server.url).prompt(_req())
    assert turn.usage.input_tokens is None and turn.usage.output_tokens is None


def test_base_url_from_env(server, monkeypatch):
    monkeypatch.setenv("LOCAL_LLM_URL", server.url + "/")
    runner = LocalHttpRunner(model="m")
    assert runner.base_url == server.url
    runner.prompt(_req())
    assert server.paths == ["/v1/chat/completions"]
    monkeypatch.delenv("LOCAL_LLM_URL")
    with pytest.raises(ValueError, match="LOCAL_LLM_URL"):
        LocalHttpRunner()
    with pytest.raises(ValueError):
        LocalHttpRunner("ftp://example.invalid")


def test_server_errors_are_runner_errors(server):
    server.behaviour = lambda body: (500, {"error": "boom"})
    with pytest.raises(RunnerTransportError, match="500"):
        LocalHttpRunner(server.url).prompt(_req())
    server.behaviour = lambda body: (200, b"not json at all")
    with pytest.raises(RunnerTransportError):
        LocalHttpRunner(server.url).prompt(_req())
    server.behaviour = lambda body: (200, {"choices": []})
    with pytest.raises(RunnerTransportError):
        LocalHttpRunner(server.url).prompt(_req())
    assert issubclass(RunnerTransportError, RunnerError)


def test_connection_refused_is_runner_error():
    s = FakeServer()
    url = s.url
    s.stop()
    with pytest.raises(RunnerTransportError):
        LocalHttpRunner(url, timeout=2).prompt(_req())


def test_timeout(server):
    server.behaviour = lambda body: "slow"
    runner = LocalHttpRunner(server.url, timeout=0.3)
    t0 = time.monotonic()
    with pytest.raises(RunnerTimeout):
        runner.prompt(_req())
    assert time.monotonic() - t0 < 2
    assert issubclass(RunnerTimeout, RunnerError)


def test_request_limit_shortens_timeout(server):
    server.behaviour = lambda body: "slow"
    runner = LocalHttpRunner(server.url, timeout=30)
    t0 = time.monotonic()
    with pytest.raises(RunnerTimeout):
        runner.prompt(_req(limits={"prompt_timeout_sec": 0.3}))
    assert time.monotonic() - t0 < 2


def test_zero_time_limit_sends_nothing(server):
    with pytest.raises(RunnerTimeout):
        LocalHttpRunner(server.url).prompt(_req(limits={"prompt_timeout_sec": 0}))
    assert server.bodies == []


def test_cancel_during_slow_response_returns_within_1s(server):
    server.behaviour = lambda body: "slow"
    runner = LocalHttpRunner(server.url, timeout=30)
    out: dict = {}

    def call():
        out["turn"] = runner.prompt(_req())

    worker = threading.Thread(target=call)
    worker.start()
    assert server.got_request.wait(5)
    t0 = time.monotonic()
    runner.cancel()
    worker.join(1.0)
    assert not worker.is_alive(), "prompt did not return within 1s of cancel()"
    assert time.monotonic() - t0 < 1.0
    turn = out["turn"]
    assert turn.cancelled and turn.text == ""
    assert turn.usage.input_tokens is None and turn.usage.credits is None

    assert not turn.usage.complete  # tokens may have been spent: cost unknown

    # Cancel is sticky: nothing more is sent until the caller resets it.
    n = len(server.bodies)
    assert runner.prompt(_req()).cancelled and len(server.bodies) == n
    runner.reset_cancel()
    server.behaviour = lambda body: (200, completion(json.dumps(VALID)))
    assert not runner.prompt(_req()).cancelled


def test_prompt_after_close_is_runner_error(server):
    runner = LocalHttpRunner(server.url)
    runner.close()
    with pytest.raises(RunnerError):
        runner.prompt(_req())


# -- Review fixes (Tasks 9-10, fix round 1) -------------------------------------


def test_redirect_to_another_port_refused(server):
    other = FakeServer()
    try:
        other.behaviour = lambda body: (200, completion("stolen"))

        class Redirect(BaseHTTPRequestHandler):
            def do_POST(self):
                self.send_response(302)
                self.send_header("Location", other.url + "/steal")
                self.send_header("Content-Length", "0")
                self.end_headers()

            def do_GET(self):
                self.do_POST()

            def log_message(self, *args):
                pass

        server.httpd.RequestHandlerClass = Redirect
        with pytest.raises(RunnerTransportError, match="302") as info:
            LocalHttpRunner(server.url, timeout=5).prompt(_req())
        assert other.paths == [] and not other.got_request.is_set()
        assert not info.value.usage.complete
    finally:
        other.stop()


def test_any_3xx_refused(server):
    for code in (300, 301, 303, 307, 308):
        server.behaviour = lambda body, c=code: (c, {"choices": []})
        with pytest.raises(RunnerTransportError, match=str(code)):
            LocalHttpRunner(server.url, timeout=5).prompt(_req())


def test_deeply_nested_server_body_is_transport_error_with_usage(server):
    answers = iter([(200, completion("not json")),
                    (200, b"[" * 100000 + b"]" * 100000)])
    server.behaviour = lambda body: next(answers)
    with pytest.raises(RunnerTransportError) as info:
        ask_json(LocalHttpRunner(server.url, timeout=5), _req())
    err = info.value
    assert len(err.attempts) == 1
    assert err.usage_so_far.unknown_turns == 1 and not err.usage_so_far.complete
    assert err.usage_so_far.seconds > 0


def test_response_body_size_capped(server):
    server.behaviour = lambda body: (200, completion("x" * 5000))
    with pytest.raises(RunnerTransportError, match="too large"):
        LocalHttpRunner(server.url, timeout=5, max_response_bytes=1024).prompt(_req())
    runner = LocalHttpRunner(server.url)
    assert runner.max_response_bytes == 4 * 1024 * 1024
    with pytest.raises(ValueError):
        LocalHttpRunner(server.url, max_response_bytes=0)


def test_transport_failure_after_body_keeps_known_usage(server):
    # Body is valid JSON with usage, but not a chat completion.
    server.behaviour = lambda body: (200, {"choices": [], "usage": {
        "prompt_tokens": 3, "completion_tokens": 4}})
    with pytest.raises(RunnerTransportError) as info:
        LocalHttpRunner(server.url, timeout=5).prompt(_req())
    u = info.value.usage
    assert (u.input_tokens, u.output_tokens, u.complete) == (3, 4, True)


def test_timeout_marks_usage_unknown(server):
    server.behaviour = lambda body: "slow"
    with pytest.raises(RunnerTimeout) as info:
        LocalHttpRunner(server.url, timeout=0.3).prompt(_req())
    assert not info.value.usage.complete


def test_server_body_non_finite_or_duplicate_rejected(server):
    for body in (b'{"choices": [{"message": {"content": "{}"}}], '
                 b'"usage": {"prompt_tokens": 1e999}}',
                 b'{"choices": [{"message": {"content": "{}", "content": "x"}}]}'):
        server.behaviour = lambda req, b=body: (200, b)
        with pytest.raises(RunnerTransportError) as info:
            LocalHttpRunner(server.url, timeout=5).prompt(_req())
        assert not info.value.usage.complete


def test_constructor_error_does_not_echo_url():
    with pytest.raises(ValueError) as info:
        LocalHttpRunner("ftp://user:s3cret@example.invalid/x")
    assert "s3cret" not in str(info.value) and "user" not in str(info.value)
