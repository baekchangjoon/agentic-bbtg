"""Runner contract: structured request in, schema-checked JSON answer out.

Spec '연결 방식: ACP': every runner (kiro over ACP, local-http, a fake) takes one
job per prompt and returns one JSON answer. The orchestrator never trusts the
answer: :func:`ask_json` parses it as JSON only, validates it against the
request's ``schema_name``, and on a wrong answer asks again with the error
attached, at most ``retries`` more times (``runtime.json_retries``, default 2;
3 attempts in all). After that the target is abandoned and the caller records it.

Two kinds of failure, told apart by how they reach the caller:

* **The model's answer is bad** (not JSON only, wrong shape) or the turn was
  cancelled at a cap: :func:`ask_json` *returns* :class:`Abandoned`. It never
  raises for these.
* **The runner itself failed** (connection refused, server error, timeout,
  protocol violation such as a malformed turn envelope): the runner raises
  :class:`RunnerError` and :func:`ask_json` lets it through, after setting
  ``attempts`` and ``usage_so_far`` on it so the caller can still settle the cost
  of the turns that did finish.

Usage across turns (:meth:`Usage.total`): ``seconds`` always add up. ``credits``,
``input_tokens`` and ``output_tokens`` add up only when *every* turn reported
them; one unreported turn makes the total ``None`` (unknown). A partial sum
would understate the cost, and the budget treats unknown as "charge the
reservation" (spec '상한을 런타임 밖에서 지키는 법': measure, else stay
conservative).
"""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Protocol

from agentic_bbtg import schemas

DEFAULT_RETRIES = 2
_EXCERPT = 1000  # characters of a rejected answer echoed back in a retry

ProgressCallback = Callable[[dict], None]


class RunnerError(Exception):
    """The runner failed to produce a turn (transport, protocol, timeout).

    Not raised for a bad answer from the model. When raised out of
    :func:`ask_json`, ``attempts`` holds the turns that finished before the
    failure and ``usage_so_far`` their summed usage.
    """

    attempts: tuple["Attempt", ...] = ()
    usage_so_far: "Usage | None" = None


class ResponseFormatError(ValueError):
    """The answer text is not exactly one JSON value."""


@dataclass(frozen=True)
class Usage:
    """Cost of one turn (or a sum). ``None`` means the runtime did not report."""

    credits: float | None
    input_tokens: int | None
    output_tokens: int | None
    seconds: float

    @staticmethod
    def total(usages: Iterable["Usage"]) -> "Usage":
        """Sum turns; an optional field stays ``None`` unless every turn had it."""
        items = list(usages)

        def add(name: str):
            values = [getattr(u, name) for u in items]
            if not values or any(v is None for v in values):
                return None
            return sum(values)

        return Usage(credits=add("credits"), input_tokens=add("input_tokens"),
                     output_tokens=add("output_tokens"),
                     seconds=sum(u.seconds for u in items))


@dataclass(frozen=True)
class RunnerRequest:
    """One job for one prompt (schema ``runner-request``)."""

    task_kind: str
    schema_name: str
    instructions: str
    inputs: dict
    snapshot_dir: Path | None = None
    limits: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict:
        """Serialized form, validated against ``runner-request``."""
        d = {
            "task_kind": self.task_kind,
            "schema_name": self.schema_name,
            "instructions": self.instructions,
            "inputs": self.inputs,
            "snapshot_dir": None if self.snapshot_dir is None else str(self.snapshot_dir),
            "limits": dict(self.limits),
        }
        schemas.validate("runner-request", d)
        return d


@dataclass(frozen=True)
class RunnerTurn:
    """What a runner returns for one prompt (schema ``runner-response``)."""

    text: str
    usage: Usage
    read_requests: int = 0
    denied_requests: tuple[dict, ...] = ()
    cancelled: bool = False

    def to_dict(self) -> dict:
        """Serialized form, validated against ``runner-response``."""
        d = {
            "text": self.text,
            "usage": asdict(self.usage),
            "read_requests": self.read_requests,
            "denied_requests": [dict(r) for r in self.denied_requests],
            "cancelled": self.cancelled,
        }
        schemas.validate("runner-response", d)
        return d


class Runner(Protocol):
    """A model runtime behind the contract. Implementations: fake, local-http, kiro."""

    def start(self) -> None: ...

    def prompt(self, req: RunnerRequest,
               on_progress: ProgressCallback | None = None) -> RunnerTurn:
        """Send one job and wait for its turn. Raise :class:`RunnerError` on
        transport failure; return a turn with ``cancelled=True`` when
        :meth:`cancel` stopped it."""
        ...

    def cancel(self) -> None:
        """Stop the prompt in flight (safe to call from another thread)."""
        ...

    def close(self) -> None: ...


@dataclass(frozen=True)
class Attempt:
    """One prompt sent by :func:`ask_json`. ``error`` is ``None`` for the accepted one."""

    number: int
    turn: RunnerTurn
    error: str | None

    @property
    def usage(self) -> Usage:
        return self.turn.usage


@dataclass(frozen=True)
class JsonResult:
    value: Any
    attempts: tuple[Attempt, ...]
    usage: Usage


@dataclass(frozen=True)
class Abandoned:
    """The target is given up. ``reason``: ``invalid-response`` (every attempt
    was rejected) or ``cancelled`` (a cap stopped the turn; not retried)."""

    reason: str
    attempts: tuple[Attempt, ...]
    usage: Usage

    @property
    def last_error(self) -> str | None:
        return self.attempts[-1].error if self.attempts else None


_FENCE = re.compile(r"\A```(?:json)?[ \t]*\n(?P<body>.*)\n[ \t]*```\Z", re.DOTALL)


def _no_constant(name: str):
    raise ValueError(f"non-standard JSON constant {name}")


def parse_json_only(text: str) -> Any:
    """Parse an answer that is exactly one JSON value.

    Accepted: bare JSON, or one fenced block (```json or ```), with only
    whitespace around it. Anything else (prose before or after, two values,
    two blocks, NaN/Infinity) raises :class:`ResponseFormatError`.
    """
    stripped = text.strip()
    m = _FENCE.match(stripped)
    body = m.group("body") if m else stripped
    if not body.strip():
        raise ResponseFormatError("answer is not JSON only: it is empty")
    try:
        return json.loads(body, parse_constant=_no_constant)
    except ValueError as exc:  # JSONDecodeError is a ValueError
        raise ResponseFormatError(f"answer is not JSON only: {exc}") from None


def _check(req: RunnerRequest, text: str) -> tuple[Any, str | None]:
    try:
        value = parse_json_only(text)
        schemas.validate(req.schema_name, value)
    except (ResponseFormatError, schemas.SchemaError) as exc:
        return None, str(exc)
    return value, None


def _retry_request(req: RunnerRequest, text: str, error: str) -> RunnerRequest:
    excerpt = text if len(text) <= _EXCERPT else text[:_EXCERPT] + "…"
    note = (
        "\n\nYour previous answer was rejected.\n"
        f"Error: {error}\n"
        f"Previous answer (excerpt):\n{excerpt}\n"
        f"Answer again with only one JSON value that matches the schema "
        f"'{req.schema_name}', with no text before or after it."
    )
    return replace(req, instructions=req.instructions + note)


def ask_json(runner: Runner, req: RunnerRequest, retries: int = DEFAULT_RETRIES,
             on_progress: ProgressCallback | None = None) -> JsonResult | Abandoned:
    """Ask ``runner`` for a JSON answer to ``req`` that matches ``req.schema_name``.

    Returns :class:`JsonResult` on the first valid answer, :class:`Abandoned`
    after ``1 + retries`` rejected answers or a cancelled turn. Raises
    :class:`RunnerError` (from the runner) for runner failures, ``KeyError`` for
    an unknown schema and ``ValueError`` for an invalid request, both before
    anything is sent.
    """
    if retries < 0:
        raise ValueError("retries must be >= 0")
    schemas.load(req.schema_name)  # unknown schema: KeyError before any prompt
    try:
        req.to_dict()
    except schemas.SchemaError as exc:
        raise ValueError(f"invalid runner request: {exc}") from None

    attempts: list[Attempt] = []
    current = req
    for number in range(1, retries + 2):
        try:
            turn = runner.prompt(current, on_progress)
            try:
                turn.to_dict()
            except schemas.SchemaError as exc:
                raise RunnerError(f"runner returned a malformed turn: {exc}") from None
        except RunnerError as exc:
            exc.attempts = tuple(attempts)
            exc.usage_so_far = Usage.total(a.usage for a in attempts)
            raise
        if turn.cancelled:
            attempts.append(Attempt(number, turn, "turn cancelled"))
            break
        value, error = _check(req, turn.text)
        attempts.append(Attempt(number, turn, error))
        if error is None:
            return JsonResult(value, tuple(attempts),
                              Usage.total(a.usage for a in attempts))
        current = _retry_request(req, turn.text, error)

    reason = "cancelled" if attempts[-1].turn.cancelled else "invalid-response"
    return Abandoned(reason, tuple(attempts), Usage.total(a.usage for a in attempts))
