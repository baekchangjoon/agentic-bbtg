"""A fake OpenAI-compatible model server for the end-to-end tests.

The pipeline under test runs as the real ``agentic-bbtg`` command with the real
``local-http`` runner (org policy ``runtime.default: local-http``,
``LOCAL_LLM_URL`` pointing here). No test hook is needed in the product code:
the model is the only thing replaced. A *brain* decides each answer:

* :class:`ScriptBrain` (L0): answers queued per schema, in order.
* :class:`RuleBrain` (L0): a function per schema that computes the answer from
  the prompt's inputs (e.g. "pick the top two allowed targets").
* :class:`ReplayBrain` (L1): answers from a cassette of recorded real turns.
* :class:`ChaosBrain` (L2): seeded hostile answers (``harness.chaos``).

Every call is kept in :attr:`FakeModelServer.calls` with the parsed prompt, so a
test can assert what the pipeline asked (never the snapshot outside its inputs,
never a secret) as well as what it did.
"""

from __future__ import annotations

import json
import random
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable

from . import chaos
from .prompt import ParsedPrompt, PromptFormatError, parse


@dataclass
class Answer:
    text: str
    prompt_tokens: int = 100
    completion_tokens: int = 50
    delay_sec: float = 0.0
    status: int = 200


class NoAnswer(Exception):
    """The brain has nothing for this prompt; the server answers HTTP 500."""


Brain = Callable[[ParsedPrompt], Answer]


class ScriptBrain:
    def __init__(self, script: dict[str, list[str | Answer]]):
        self._queues = {k: list(v) for k, v in script.items()}
        self._lock = threading.Lock()

    def __call__(self, p: ParsedPrompt) -> Answer:
        with self._lock:
            queue = self._queues.get(p.schema_name)
            if not queue:
                raise NoAnswer(f"no scripted answer left for schema {p.schema_name}")
            entry = queue.pop(0)
        return entry if isinstance(entry, Answer) else Answer(entry)

    def leftover(self) -> dict[str, int]:
        return {k: len(v) for k, v in self._queues.items() if v}


class RuleBrain:
    def __init__(self, rules: dict[str, Callable[[ParsedPrompt], dict | str | Answer]]):
        self._rules = rules

    def __call__(self, p: ParsedPrompt) -> Answer:
        rule = self._rules.get(p.schema_name)
        if rule is None:
            raise NoAnswer(f"no rule for schema {p.schema_name}")
        out = rule(p)
        if isinstance(out, Answer):
            return out
        return Answer(out if isinstance(out, str) else json.dumps(out, ensure_ascii=False))


class ReplayBrain:
    """Strict replay: a prompt not in the cassette fails the test (a drifted prompt
    must be re-recorded on purpose, never answered by a guess)."""

    def __init__(self, cassette: "Cassette"):  # noqa: F821 (harness.cassette)
        self._cassette = cassette

    def __call__(self, p: ParsedPrompt) -> Answer:
        turn = self._cassette.lookup(p.key())
        if turn is None:
            raise NoAnswer(f"cassette miss for {p.schema_name} attempt {p.attempt} "
                           f"key {p.key()[:19]}; re-record with approval")
        return Answer(turn["text"], turn.get("prompt_tokens") or 0,
                      turn.get("completion_tokens") or 0)


class ChaosBrain:
    """Answers each prompt with a seeded hostile variant of ``valid[schema]``."""

    def __init__(self, valid: dict[str, Any], seed: int,
                 planner: Callable[[ParsedPrompt, random.Random], dict] | None = None,
                 schemas: dict[str, dict] | None = None):
        self._valid = valid
        self._schemas = schemas or {}
        self._rng = random.Random(seed)
        self._planner = planner
        self._lock = threading.Lock()
        self.served: list[tuple[str, str, bool]] = []  # (schema, label, acceptable)

    def __call__(self, p: ParsedPrompt) -> Answer:
        with self._lock:
            if self._planner is not None and p.schema_name == "plan":
                obj = self._planner(p, self._rng)
                self.served.append((p.schema_name, "planner-overreach", True))
                return Answer(json.dumps(obj))
            valid = self._valid.get(p.schema_name)
            if valid is None:
                raise NoAnswer(f"no valid sample for schema {p.schema_name}")
            schema = self._schemas.get(p.schema_name)
            pick = self._rng.choice(chaos.mutations(valid, self._rng, schema))
            self.served.append((p.schema_name, pick.label, pick.acceptable))
            return Answer(pick.text)


class ForwardBrain:
    """L3 with local-http: pass each request to a real OpenAI-compatible model and
    keep its answer, so live runs are recorded (and invariants see every prompt)."""

    def __init__(self, real_url: str, timeout: float = 600):
        self.real_url = real_url.rstrip("/")
        self.timeout = timeout

    def __call__(self, p: ParsedPrompt) -> Answer:  # pragma: no cover - forward is used
        raise NoAnswer("ForwardBrain answers through forward()")

    def forward(self, body: dict, p: ParsedPrompt) -> Answer:
        import urllib.request
        req = urllib.request.Request(f"{self.real_url}/v1/chat/completions",
                                     data=json.dumps(body).encode("utf-8"),
                                     headers={"Content-Type": "application/json"})
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(req, timeout=self.timeout) as resp:
                data = json.loads(resp.read())
        except Exception as exc:  # the real model failed: the pipeline sees a 500
            raise NoAnswer(f"real model failed: {exc}") from None
        usage = data.get("usage") or {}
        text = ((data.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
        return Answer(text, int(usage.get("prompt_tokens") or 0),
                      int(usage.get("completion_tokens") or 0))


@dataclass
class Call:
    parsed: ParsedPrompt | None
    body: dict
    answer: Answer | None
    error: str | None = None
    at: float = field(default_factory=time.time)


class FakeModelServer:
    """``with FakeModelServer(brain) as srv: env["LOCAL_LLM_URL"] = srv.url``."""

    def __init__(self, brain: Brain):
        self.brain = brain
        self.calls: list[Call] = []
        self._lock = threading.Lock()
        server = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):  # keep test output clean
                pass

            def do_POST(self):  # noqa: N802
                if self.path.rstrip("/") != "/v1/chat/completions":
                    self.send_error(404)
                    return
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}")
                server._answer(self, body)

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._httpd.daemon_threads = True
        self._thread = threading.Thread(target=self._httpd.serve_forever,
                                        kwargs={"poll_interval": 0.05}, daemon=True)

    @property
    def url(self) -> str:
        host, port = self._httpd.server_address[:2]
        return f"http://{host}:{port}"

    def __enter__(self) -> "FakeModelServer":
        self._thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()

    def _answer(self, handler: BaseHTTPRequestHandler, body: dict) -> None:
        messages = body.get("messages") or []
        system = next((m.get("content", "") for m in messages if m.get("role") == "system"), "")
        user = next((m.get("content", "") for m in messages if m.get("role") == "user"), "")
        call = Call(None, body, None)
        try:
            call.parsed = parse(user, system)
            forward = getattr(self.brain, "forward", None)
            call.answer = forward(body, call.parsed) if forward else self.brain(call.parsed)
        except (PromptFormatError, NoAnswer) as exc:
            call.error = str(exc)
        with self._lock:
            self.calls.append(call)
        if call.answer is None:
            payload = json.dumps({"error": {"message": call.error}}).encode()
            handler.send_response(500)
        else:
            if call.answer.delay_sec:
                time.sleep(call.answer.delay_sec)
            payload = json.dumps({
                "id": f"fake-{len(self.calls)}",
                "object": "chat.completion",
                "model": body.get("model") or "fake",
                "choices": [{"index": 0, "finish_reason": "stop",
                             "message": {"role": "assistant", "content": call.answer.text}}],
                "usage": {"prompt_tokens": call.answer.prompt_tokens,
                          "completion_tokens": call.answer.completion_tokens,
                          "total_tokens": call.answer.prompt_tokens
                          + call.answer.completion_tokens},
            }, ensure_ascii=False).encode("utf-8")
            handler.send_response(call.answer.status)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", str(len(payload)))
        handler.end_headers()
        try:
            handler.wfile.write(payload)
        except (BrokenPipeError, ConnectionResetError):  # the runner cancelled
            pass

    def errors(self) -> list[str]:
        return [c.error for c in self.calls if c.error]

    def schemas_asked(self) -> list[str]:
        return [c.parsed.schema_name for c in self.calls if c.parsed]
