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

Turns of unknown cost (``Usage.unknown_turns``): a turn that was sent but whose
cost was never reported (a transport failure or timeout mid-turn, a turn
cancelled after it was sent) counts as one unknown turn, with ``None`` credits
and tokens. ``unknown_turns`` adds up across turns and ``Usage.complete`` is
false while it is above 0. A failed turn's usage reaches ``usage_so_far`` too:
the runner attaches it as ``RunnerError.usage`` when it knows it, and
:func:`ask_json` counts the turn as unknown when it does not. The budget (Task
12) must read an incomplete total as "charge the reservation in full", never as
the full cost.

Metered units (:attr:`Runner.metered_units`): every runner declares the budget
units its turns can cost, ``credits`` (kiro) or ``usd`` (priced from tokens:
local-http). The budget refuses an estimate that does not reserve each of them,
and treats a cost reported in a unit it did not reserve as an overrun.

Running metering (:func:`usage_event`): a runner that learns the cost while a
turn is still running passes ``{"usage": {...}}`` progress events to
``on_progress``. The value holds the fields of :class:`Usage` (``credits``,
``input_tokens``, ``output_tokens``, ``seconds``, ``unknown_turns``) and is
**cumulative**: the turn's total so far, never a delta since the last event.
The budget compares it with the prompt's reservation and cancels the turn once
it passes, so the overrun stays within one metering interval. Runners that
meter only at the end of a turn (kiro, local-http today) send none; their
bound is the per-turn reservation.

Cancel is sticky: after :meth:`Runner.cancel` the runner sends no more prompts
(``prompt`` returns a cancelled turn at once, and :func:`ask_json` checks
``cancel_requested`` before every attempt and returns ``Abandoned("cancelled")``)
until the caller calls :meth:`Runner.reset_cancel` (or ``start``) at the start of
a new top-level request. :func:`ask_json` never resets it.
"""

from __future__ import annotations

import json
import math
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

    Not raised for a bad answer from the model. ``usage`` is the failed turn's
    own usage when the runner knows it (``None``: unknown, counted as one
    unknown turn). When raised out of :func:`ask_json`, ``attempts`` holds the
    turns that finished before the failure and ``usage_so_far`` their summed
    usage plus the failed turn's.
    """

    attempts: tuple["Attempt", ...] = ()
    usage_so_far: "Usage | None" = None

    def __init__(self, *args: object, usage: "Usage | None" = None) -> None:
        super().__init__(*args)
        self.usage = usage


class RunnerTransportError(RunnerError):
    """The runtime could not be reached, died, or broke its protocol."""


class RunnerTimeout(RunnerError):
    """The prompt passed its deadline; the turn was aborted."""


class ResponseFormatError(ValueError):
    """The answer text is not exactly one JSON value."""


@dataclass(frozen=True)
class Usage:
    """Cost of one turn (or a sum). ``None`` means the runtime did not report.

    ``unknown_turns`` counts turns that were sent but whose cost is unknown; a
    total with any is incomplete (``complete`` false).
    """

    credits: float | None
    input_tokens: int | None
    output_tokens: int | None
    seconds: float
    unknown_turns: int = 0

    @property
    def complete(self) -> bool:
        """True only when every turn's cost is known: no unknown turns, and the
        cost itself was reported (credits, or both token counts). A budget must
        charge the full reservation when this is false."""
        if self.unknown_turns != 0:
            return False
        if self.credits is not None:
            return True
        return self.input_tokens is not None and self.output_tokens is not None

    @staticmethod
    def unknown(seconds: float = 0.0) -> "Usage":
        """One sent turn whose cost was never reported."""
        return Usage(None, None, None, seconds, unknown_turns=1)

    @staticmethod
    def total(usages: Iterable["Usage"]) -> "Usage":
        """Sum turns; an optional field stays ``None`` unless every turn had it.

        No turns at all is zero spent.
        """
        items = list(usages)
        if not items:
            return Usage(0.0, 0, 0, 0.0)

        def add(name: str):
            values = [getattr(u, name) for u in items]
            if any(v is None for v in values):
                return None
            return sum(values)

        return Usage(credits=add("credits"), input_tokens=add("input_tokens"),
                     output_tokens=add("output_tokens"),
                     seconds=sum(u.seconds for u in items),
                     unknown_turns=sum(u.unknown_turns for u in items))


USAGE_EVENT_KEY = "usage"
_USAGE_COUNTS = ("credits", "input_tokens", "output_tokens")


def usage_event(usage: Usage) -> dict:
    """The progress event that reports a turn's running usage (cumulative)."""
    return {USAGE_EVENT_KEY: asdict(usage)}


def usage_from_event(event: Any) -> Usage | None:
    """The running usage in a progress event, or None when ``event`` is not a
    well-formed usage event (callers ignore those)."""
    raw = event.get(USAGE_EVENT_KEY) if isinstance(event, Mapping) else None
    if not isinstance(raw, Mapping):
        return None
    values = {}
    for name in _USAGE_COUNTS:
        v = raw.get(name)
        if v is not None and (isinstance(v, bool) or not isinstance(v, (int, float))
                              or not math.isfinite(v) or v < 0):
            return None
        values[name] = v
    seconds, unknown = raw.get("seconds") or 0.0, raw.get("unknown_turns") or 0
    if (isinstance(seconds, bool) or not isinstance(seconds, (int, float))
            or not math.isfinite(seconds) or seconds < 0
            or isinstance(unknown, bool) or not isinstance(unknown, int) or unknown < 0):
        return None
    return Usage(credits=values["credits"], input_tokens=values["input_tokens"],
                 output_tokens=values["output_tokens"], seconds=float(seconds),
                 unknown_turns=unknown)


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
    # Why the turn's answer must not be used (the agent read, or tried to read,
    # outside the snapshot); its text is then empty. See :func:`ask_json`.
    dropped: str | None = None

    def to_dict(self) -> dict:
        """Serialized form, validated against ``runner-response``."""
        d = {
            "text": self.text,
            "usage": asdict(self.usage),
            "read_requests": self.read_requests,
            "denied_requests": [dict(r) for r in self.denied_requests],
            "cancelled": self.cancelled,
        }
        if self.dropped is not None:
            d["dropped"] = self.dropped
        schemas.validate("runner-response", d)
        return d


class Runner(Protocol):
    """A model runtime behind the contract. Implementations: fake, local-http, kiro."""

    #: Budget units a turn can cost (``"credits"``, ``"usd"``); see the module notes.
    metered_units: tuple[str, ...]

    def start(self) -> None:
        """Get ready; also clears a previous cancel."""
        ...

    def prompt(self, req: RunnerRequest,
               on_progress: ProgressCallback | None = None) -> RunnerTurn:
        """Send one job and wait for its turn. Raise :class:`RunnerError` on
        transport failure; return a turn with ``cancelled=True`` when
        :meth:`cancel` stopped it."""
        ...

    def cancel(self) -> None:
        """Stop the prompt in flight and refuse further prompts until
        :meth:`reset_cancel` (safe to call from another thread)."""
        ...

    @property
    def cancel_requested(self) -> bool:
        """True from :meth:`cancel` until :meth:`reset_cancel` or ``start``."""
        ...

    def reset_cancel(self) -> None:
        """Clear a cancel; the caller does this at the start of a new top-level request."""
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
    was rejected) or ``cancelled`` (a cap stopped the turn or came before the
    next attempt; not retried). ``attempts`` is empty when the runner was
    already cancelled before the first prompt."""

    reason: str
    attempts: tuple[Attempt, ...]
    usage: Usage

    @property
    def last_error(self) -> str | None:
        return self.attempts[-1].error if self.attempts else None


_FENCE = re.compile(r"\A```(?:json)?[ \t]*\n(?P<body>.*)\n[ \t]*```\Z", re.DOTALL)


def _no_constant(name: str):
    raise ValueError(f"non-standard JSON constant {name}")


def _finite_float(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise ValueError(f"number out of range: {text[:40]}")
    return value


def _no_duplicates(pairs: list[tuple[str, Any]]) -> dict:
    out: dict = {}
    for key, value in pairs:
        if key in out:
            raise ValueError(f"duplicate key {key[:80]!r}")
        out[key] = value
    return out


def strict_json_loads(data: str | bytes) -> Any:
    """``json.loads`` that rejects NaN/Infinity, non-finite numbers and duplicate
    keys. Raises ``ValueError``; too-deep nesting raises ``RecursionError``."""
    return json.loads(data, parse_constant=_no_constant, parse_float=_finite_float,
                      object_pairs_hook=_no_duplicates)


def parse_json_only(text: str) -> Any:
    """Parse an answer that is exactly one JSON value.

    Accepted: bare JSON, or one fenced block (```json or ```), with only
    whitespace around it. Anything else (prose before or after, two values,
    two blocks, NaN/Infinity, numbers that overflow to infinity, duplicate keys,
    nesting too deep to parse) raises :class:`ResponseFormatError`.
    """
    stripped = text.strip()
    m = _FENCE.match(stripped)
    body = m.group("body") if m else stripped
    if not body.strip():
        raise ResponseFormatError("answer is not JSON only: it is empty")
    try:
        return strict_json_loads(body)
    except ValueError as exc:  # JSONDecodeError is a ValueError
        raise ResponseFormatError(f"answer is not JSON only: {exc}") from None
    except RecursionError:
        raise ResponseFormatError("answer is not JSON only: nested too deeply") from None
    except Exception as exc:  # any other parser failure is a bad answer, not a crash
        raise ResponseFormatError(
            f"answer is not JSON only: {type(exc).__name__}") from None


def _check(req: RunnerRequest, text: str) -> tuple[Any, str | None]:
    try:
        value = parse_json_only(text)
        schemas.validate(req.schema_name, value)
    except (ResponseFormatError, schemas.SchemaError) as exc:
        return None, str(exc)
    except RecursionError:
        return None, "answer is nested too deeply to validate"
    return value, None


def _turn_usage(turn: RunnerTurn) -> Usage:
    """Usage of a turn whose envelope failed validation: kept when the usage part
    itself is valid, else one unknown turn."""
    usage = turn.usage
    if type(usage) is not Usage:
        return Usage.unknown(0.0)
    try:
        schemas.validate("runner-response", {"text": "", "usage": asdict(usage),
                                             "read_requests": 0, "denied_requests": []})
    except (schemas.SchemaError, TypeError):
        seconds = usage.seconds if isinstance(usage.seconds, (int, float)) and \
            math.isfinite(usage.seconds) and usage.seconds >= 0 else 0.0
        return Usage.unknown(float(seconds))
    return usage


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
    after ``1 + retries`` rejected answers or a cancelled turn. A dropped turn
    (``RunnerTurn.dropped``: the agent read, or tried to read, outside the
    snapshot) is never used: it counts as one rejected answer (error
    ``guardrail-block: ...``), even when it was also cancelled, and the next
    try is a new prompt; when the last try was dropped the reason is
    ``guardrail-block``. Raises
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
    cancelled = False
    for number in range(1, retries + 2):
        if runner.cancel_requested:  # sticky cancel: no further prompt
            cancelled = True
            break
        try:
            turn = runner.prompt(current, on_progress)
            try:
                turn.to_dict()
            except (schemas.SchemaError, TypeError) as exc:
                raise RunnerError(f"runner returned a malformed turn: {exc}",
                                  usage=_turn_usage(turn)) from None
        except RunnerError as exc:
            failed = exc.usage if exc.usage is not None else Usage.unknown()
            exc.attempts = tuple(attempts)
            exc.usage_so_far = Usage.total([*(a.usage for a in attempts), failed])
            raise
        if turn.dropped is not None:
            # never read the answer of a turn that read outside the snapshot
            attempts.append(Attempt(number, turn, f"guardrail-block: {turn.dropped}"))
            current = _retry_request(req, "", f"guardrail-block: {turn.dropped}")
            continue
        if turn.cancelled:
            attempts.append(Attempt(number, turn, "turn cancelled"))
            cancelled = True
            break
        value, error = _check(req, turn.text)
        attempts.append(Attempt(number, turn, error))
        if error is None:
            return JsonResult(value, tuple(attempts),
                              Usage.total(a.usage for a in attempts))
        current = _retry_request(req, turn.text, error)

    if cancelled:
        reason = "cancelled"
    elif attempts and attempts[-1].turn.dropped is not None:
        reason = "guardrail-block"
    else:
        reason = "invalid-response"
    return Abandoned(reason, tuple(attempts), Usage.total(a.usage for a in attempts))
