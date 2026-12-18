"""Cassettes: recorded real model turns, replayed offline (layer L1).

Why: a live model answers differently each time, so a failure seen once may
never come back. Recording every turn of a live run (with the owner's approval, since
it spends credits) turns that run into a deterministic regression test that
costs nothing to repeat, and keeps the exact model output that broke something.

Format (JSON Lines, one file per scenario and runner):

* line 1, header: ``{"cassette_version": 1, "scenario", "runner", "model",
  "recorded_at", "package_version"}``
* then one turn per line: ``{"key", "schema", "attempt", "text",
  "prompt_tokens", "completion_tokens", "credits", "metering"}``

Keys come from :meth:`harness.prompt.ParsedPrompt.key`, so a prompt that changes
(new instructions, new inputs) misses on replay and the test fails: re-record on
purpose. Nothing that looks like a secret may be saved (:func:`assert_no_secrets`).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from .prompt import PromptFormatError, parse

CASSETTE_VERSION = 1

SECRET_PATTERNS = (
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"gh[pousr]_[A-Za-z0-9]{30,}"),
    re.compile(r"xox[baprs]-[A-Za-z0-9-]{10,}"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"(?i)(?:password|passwd|secret|token|api[_-]?key)\s*[\"']?\s*[:=]\s*[\"'][^\"'\s]{8,}"),
)


class SecretInCassette(ValueError):
    pass


def assert_no_secrets(text: str, extra: tuple[str, ...] = ()) -> None:
    """Refuse text that matches a secret pattern or contains a known secret value."""
    for pattern in SECRET_PATTERNS:
        if pattern.search(text):
            raise SecretInCassette(f"secret-like value matches {pattern.pattern!r}")
    for value in extra:
        if value and value in text:
            raise SecretInCassette("a known secret value is in the cassette")


@dataclass
class Cassette:
    header: dict
    turns: dict[str, dict] = field(default_factory=dict)

    @classmethod
    def new(cls, scenario: str, runner: str, model: str, recorded_at: str,
            package_version: str) -> "Cassette":
        return cls({"cassette_version": CASSETTE_VERSION, "scenario": scenario,
                    "runner": runner, "model": model, "recorded_at": recorded_at,
                    "package_version": package_version})

    @classmethod
    def load(cls, path: Path) -> "Cassette":
        lines = [json.loads(line) for line in path.read_text("utf-8").splitlines() if line.strip()]
        if not lines or lines[0].get("cassette_version") != CASSETTE_VERSION:
            raise ValueError(f"{path}: not a version {CASSETTE_VERSION} cassette")
        c = cls(lines[0])
        for turn in lines[1:]:
            c.turns[turn["key"]] = turn
        return c

    def lookup(self, key: str) -> dict | None:
        return self.turns.get(key)

    def add(self, key: str, schema: str, attempt: int, text: str, *,
            prompt_tokens: int | None = None, completion_tokens: int | None = None,
            credits: float | None = None, metering: list | None = None,
            known_secrets: tuple[str, ...] = ()) -> None:
        assert_no_secrets(text, known_secrets)
        self.turns[key] = {"key": key, "schema": schema, "attempt": attempt, "text": text,
                           "prompt_tokens": prompt_tokens,
                           "completion_tokens": completion_tokens,
                           "credits": credits, "metering": metering or []}

    def save(self, path: Path, known_secrets: tuple[str, ...] = ()) -> None:
        lines = [json.dumps(self.header, ensure_ascii=False, sort_keys=True)]
        lines += [json.dumps(t, ensure_ascii=False, sort_keys=True)
                  for _, t in sorted(self.turns.items())]
        blob = "\n".join(lines) + "\n"
        assert_no_secrets(blob, known_secrets)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(blob, "utf-8")


def from_acp_tap(tap_log: Path, cassette: Cassette,
                 known_secrets: tuple[str, ...] = ()) -> int:
    """Fill ``cassette`` from an ACP tap log (``harness/acp_tap.py``). Returns turns added.

    A turn is one ``session/prompt`` request, the ``agent_message_chunk`` texts
    streamed for its session until the response, and the ``_kiro.dev/metadata``
    notifications seen meanwhile (kept raw: the credit field is read by the
    adapter, not guessed here).
    """
    open_prompts: dict[object, dict] = {}   # request id -> turn being built
    by_session: dict[str, dict] = {}
    added = 0
    for raw in tap_log.read_text("utf-8").splitlines():
        if not raw.strip():
            continue
        entry = json.loads(raw)
        msg = entry.get("msg") or {}
        direction = entry.get("dir")
        method = msg.get("method")
        if direction == "c2a" and method == "session/prompt":
            params = msg.get("params") or {}
            text = "".join(p.get("text", "") for p in params.get("prompt") or []
                           if isinstance(p, dict))
            turn = {"prompt": text, "chunks": [], "metering": []}
            open_prompts[msg.get("id")] = turn
            by_session[params.get("sessionId", "")] = turn
        elif direction == "a2c" and method == "session/update":
            params = msg.get("params") or {}
            update = params.get("update") or {}
            turn = by_session.get(params.get("sessionId", ""))
            if turn is not None and update.get("sessionUpdate") == "agent_message_chunk":
                content = update.get("content") or {}
                if content.get("type") == "text":
                    turn["chunks"].append(content.get("text", ""))
        elif direction == "a2c" and method == "_kiro.dev/metadata":
            for turn in by_session.values():
                turn["metering"].append(msg.get("params"))
        elif direction == "a2c" and "id" in msg and msg.get("id") in open_prompts \
                and method is None:
            turn = open_prompts.pop(msg["id"])
            if "error" in msg or (msg.get("result") or {}).get("stopReason") == "cancelled":
                continue  # a cancelled or failed turn is not a reusable answer
            try:
                parsed = parse(turn["prompt"])
            except PromptFormatError:
                continue
            cassette.add(parsed.key(), parsed.schema_name, parsed.attempt,
                         "".join(turn["chunks"]), metering=turn["metering"],
                         known_secrets=known_secrets)
            added += 1
    return added
