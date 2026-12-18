"""Budget: reserve before every prompt, meter while it runs, cut at the cap.

Spec '상한' and '상한을 런타임 밖에서 지키는 법'. The orchestrator, not the runtime,
keeps the caps, the same way for every runner:

* **Units.** ``usd`` (money in ``budget.currency``), ``credits``, ``prompts``
  (``limits.prompts_per_run``), ``read_requests`` (``limits.read_requests_per_prompt``
  and ``read_requests_per_run``) and ``seconds`` (``limits.run_timeout_min`` of the
  trigger; ``manual`` counts as ``schedule``, ``release_tag`` as ``release``). Each
  has its own cap; the first one reached stops the run.
* **Reserve first.** :meth:`Budget.before_prompt` reserves the prompt's expected
  maximum cost (``estimate``: ``{"usd": x}`` and/or ``{"credits": y}``) on the
  ledger, one reservation per unit and per prompt (never one per run), against the
  run's, the day's and the month's caps. No reservation, no prompt: a refusal or an
  unreachable ledger returns :class:`CapReached` and nothing may be sent
  (fail-closed). :class:`BudgetedRunner` wraps a runner so that every prompt,
  retries of :func:`~agentic_bbtg.runners.base.ask_json` included, goes through it.
* **Leases.** A reservation counts against the caps only until its lease
  (``budget.ledger.lease_min``) runs out, after which another run may reclaim it.
  Because a reservation is per prompt, keeping it alive means ending the prompt
  first: the prompt's time limit is the smallest of ``limits.prompt_timeout_sec``,
  the run's remaining time, and the lease less a margin (a tenth of it, at most
  five minutes, left for metering, cancel and settle). The next prompt gets a fresh
  reservation and lease, so a 240-minute run never outlives a 60-minute lease.
* **Every metered unit is reserved.** A runner declares the units it meters
  (``metered_units``: kiro ``credits``, local-http ``usd`` from tokens).
  :class:`BudgetedRunner` refuses an estimate that leaves out one of them, so no
  spend can bypass its caps (a cap of 0 included). A cost that still arrives in a
  unit the prompt did not reserve is an overrun of a reservation of 0: the turn is
  cut, the run stops and ``cap-reached`` material is recorded, since that spend
  cannot be put on the ledger.
* **Meter while it runs.** :meth:`Budget.on_usage` takes the turn's running usage
  (runners that meter mid-turn send the running-usage progress events of the
  runner contract, :func:`~agentic_bbtg.runners.base.usage_event`, which
  :class:`BudgetedRunner` forwards). Past the reservation, or past the run's time,
  it calls the cancel hook of the prompt in flight once (the prompting runner's
  ``cancel``, given to :meth:`Budget.before_prompt`), so the overrun stays within
  one metering interval. kiro meters only at the end of a turn: there the per-turn
  reservation at the expected maximum is the bound.
* **Settle.** :meth:`Budget.after_prompt` settles each reservation with what the
  turn cost. When the cost is not fully known (``Usage.complete`` false, or ``usd``
  with no token price for the model) the full reservation is charged, or the known
  part when it is higher; never a guess below the reservation. Actual above
  reserved is settled as is and flagged as ``cap-reached`` material (scope
  ``reservation``); the ledger then refuses the next reservation past the cap.
* **Caps of 0** allow nothing: no prompt is reserved under a 0 money, credit or
  prompt cap (credits also under a 0 money cap when ``budget.rates.kiro_credit`` is
  above 0, since the ledger counts them there); a read cap of 0 is passed to the
  runner as 0 reads.
* **What a cap does.** A per-run cap, the run's time, or a ledger failure stops the
  run (``mode`` ``stopped``). The daily or monthly cap follows
  ``budget.on_exceed``: ``run-only`` (default) stops generation and judging but lets
  test execution go on (``mode`` ``run-only``); ``stop`` stops the run. A read cap
  per prompt cancels that prompt only (the runner does it) and is recorded. The
  run's read cap is passed on as the prompt's read limit, so the runner cancels
  the prompt that reaches it; the run then switches to ``run-only`` (no more
  prompts, test execution goes on).

Every cap reached is kept as ``cap-reached`` record material in
:attr:`Budget.materials` (deterministic kind; the pipeline writes the records).
:meth:`Budget.summary` gives ``runs/<run-id>/cost.json``. A settle that cannot be
written raises :class:`~agentic_bbtg.ledger.LedgerUnavailable` after stopping the
run. Reservations a refused reserve may have written anyway, and those a failed
settle left unsettled, are kept in :attr:`Budget.pending` (they expire with their
lease).
"""

from __future__ import annotations

import math
import threading
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any, Callable, Iterable, Mapping

from agentic_bbtg import schemas
from agentic_bbtg.config.load import LoadedConfig, cap_key
from agentic_bbtg.ledger import Ledger, LedgerUnavailable, Reservation, ReserveRefused
from agentic_bbtg.runners.base import (ProgressCallback, Runner, RunnerError,
                                       RunnerRequest, RunnerTurn, Usage,
                                       usage_from_event)

MONEY_UNITS = ("usd", "credits")
LEDGER_SCOPES = ("per_run", "daily", "monthly")
MAX_LEASE_MARGIN_SEC = 300.0
_EPS = 1e-9
_NOTHING = Usage(0.0, 0, 0, 0.0)


@dataclass(frozen=True)
class CapReached:
    """A cap that refused a prompt or cut a turn.

    ``scope``: ``run`` (a per-run cap or the run's time), ``daily``, ``monthly``,
    ``prompt`` (one prompt's read cap), ``reservation`` (a turn cost more than its
    reservation) or ``ledger`` (the ledger could not be used; not a cap, but no
    prompt may be sent either). ``effect``: ``stop`` (the run stops), ``run-only``
    (generation and judging stop, test execution goes on) or ``none``.
    """

    unit: str
    scope: str
    limit: float | None
    used: float | None
    detail: str
    effect: str


@dataclass(frozen=True)
class PromptReservation:
    """What one prompt may spend: ledger reservations per money unit, and the
    read and time limits to pass to the runner (lower ones in a request stay)."""

    ledger_reservations: tuple[Reservation, ...]
    limits: Mapping[str, Any]
    cancel: Callable[[], None] | None = field(default=None, compare=False)
    cut: list = field(default_factory=list, compare=False)  # set once the turn was cut
    # Highest running cost seen per unit while metering (None: spent, amount unknown).
    seen: dict = field(default_factory=dict, compare=False)

    def reserved(self, unit: str) -> float | None:
        for r in self.ledger_reservations:
            if r.unit == unit:
                return r.amount
        return None


def _check_estimate(estimate: Mapping[str, Any]) -> dict[str, float]:
    if not isinstance(estimate, Mapping) or not estimate:
        raise ValueError("estimate must name at least one of usd, credits")
    out = {}
    for unit, amount in estimate.items():
        if unit not in MONEY_UNITS:
            raise ValueError(f"unknown estimate unit: {unit!r}")
        if (isinstance(amount, bool) or not isinstance(amount, (int, float))
                or not math.isfinite(amount) or amount < 0):
            raise ValueError(f"estimate for {unit} must be a finite number >= 0: {amount!r}")
        out[unit] = float(amount)
    return out


class Budget:
    def __init__(self, run_id: str, trigger: str, cfg: Any, ledger: Ledger | None,
                 clock: Callable[[], datetime], *, model: str | None = None) -> None:
        """``cfg`` is the loaded configuration (or its values); ``clock`` returns the
        current time, timezone-aware (the run's time counts from here). ``model``
        picks the token prices in ``budget.rates.tokens`` for ``usd``."""
        values = cfg.values if isinstance(cfg, LoadedConfig) else cfg
        self.run_id = run_id
        self.trigger = trigger
        self._key = cap_key(trigger)  # KeyError for an unknown trigger
        self._budget = values["budget"]
        self._limits = values["limits"]
        self._ledger = ledger
        self._clock = clock
        self._start = clock()
        rates = self._budget.get("rates") or {}
        self._credit_rate = float(rates.get("kiro_credit") or 0)
        self._token_price = (rates.get("tokens") or {}).get(model) if model else None
        self._lease_sec = float(self._budget["ledger"]["lease_min"]) * 60
        self._on_exceed = self._budget.get("on_exceed", "run-only")
        self._lock = threading.RLock()
        self._active: PromptReservation | None = None
        self.mode = "full"
        self.refusal: CapReached | None = None
        self.materials: list[dict] = []
        self.pending: list[Reservation] = []
        self.prompts = 0
        self.read_requests = 0
        self.charged = {u: 0.0 for u in MONEY_UNITS}
        self.unknown: set[str] = set()  # units with spend of unknown amount

    def seed(self, *, prompts: int = 0, read_requests: int = 0, seconds: float = 0.0,
             charged: Mapping[str, float] | None = None,
             unknown: Iterable[str] = ()) -> None:
        """Carry an earlier attempt of the same run (resume): its prompts, read
        requests, run time and spend count against this attempt's caps and go
        into its ``cost.json``. Call before the first prompt."""
        with self._lock:
            if self._active is not None:
                raise RuntimeError("seed before the first prompt")
            self.prompts = max(self.prompts, int(prompts))
            self.read_requests = max(self.read_requests, int(read_requests))
            if seconds and seconds > 0:
                self._start = self._start - timedelta(seconds=float(seconds))
            for unit, amount in (charged or {}).items():
                if unit in MONEY_UNITS and amount is not None:
                    self.charged[unit] = max(self.charged[unit], float(amount))
            self.unknown |= {u for u in unknown if u in MONEY_UNITS}

    # ------------------------------------------------------------ state
    @property
    def agent_allowed(self) -> bool:
        """Generation and judging (anything that prompts) may go on."""
        return self.mode == "full"

    @property
    def tests_allowed(self) -> bool:
        """Test execution may go on (also in ``run-only``)."""
        return self.mode != "stopped"

    def _elapsed(self) -> float:
        return (self._clock() - self._start).total_seconds()

    def _run_seconds(self) -> float:
        return float(self._limits["run_timeout_min"][self._key]) * 60

    def _money_caps(self, unit: str) -> dict[str, float]:
        node = self._budget if unit == "usd" else self._budget["credits"]
        return {"per_run": node["per_run"][self._key], "daily": node["daily"],
                "monthly": node["monthly"]}

    def _material(self, cap: CapReached) -> None:
        self.materials.append({
            "kind": "cap-reached", "run_id": self.run_id, "unit": cap.unit,
            "scope": cap.scope, "limit": cap.limit, "used": cap.used,
            "detail": cap.detail, "effect": cap.effect,
            "at": self._clock().isoformat(),
        })

    def _refuse(self, cap: CapReached) -> CapReached:
        """Record ``cap`` and apply its effect; returns what now refuses prompts."""
        with self._lock:
            self._material(cap)
            if cap.effect == "stop" and self.mode != "stopped":
                self.mode, self.refusal = "stopped", cap
            elif cap.effect == "run-only" and self.mode == "full":
                self.mode, self.refusal = "run-only", cap
            return self.refusal or cap

    def _scoped(self, unit: str, scope: str, limit: float | None, used: float | None,
                detail: str) -> CapReached:
        if scope in ("daily", "monthly"):
            effect = "stop" if self._on_exceed == "stop" else "run-only"
        else:
            scope, effect = "run", "stop"
        return CapReached(unit, scope, limit, used, detail, effect)

    # ------------------------------------------------------------ time
    def check_time(self) -> CapReached | None:
        """The run's time cap, once reached (it then stops the run)."""
        with self._lock:
            if self.mode == "stopped" and self.refusal and self.refusal.unit == "seconds":
                return self.refusal
            limit, used = self._run_seconds(), self._elapsed()
            if used < limit:
                return None
            return self._refuse(CapReached("seconds", "run", limit, used,
                                           f"run time {limit:g}s reached", "stop"))

    # ------------------------------------------------------------ prompts
    def unreserved_units(self, estimate: Mapping[str, Any],
                         metered_units: Any) -> list[str]:
        """Units a runner meters (``metered_units``) that have a cap but that
        ``estimate`` does not reserve. ValueError for a unit the budget cannot cap."""
        amounts = _check_estimate(estimate)
        if isinstance(metered_units, (str, bytes)) or not isinstance(
                metered_units, (tuple, list, set, frozenset)):
            raise ValueError(f"metered_units must be a sequence of units: {metered_units!r}")
        missing = []
        for unit in metered_units:
            if unit not in MONEY_UNITS:
                raise ValueError(f"runner meters a unit the budget cannot cap: {unit!r}")
            capped = any(v is not None for v in self._money_caps(unit).values())
            if capped and unit not in amounts and unit not in missing:
                missing.append(unit)
        return missing

    def before_prompt(self, estimate: Mapping[str, Any], *,
                      cancel: Callable[[], None] | None = None
                      ) -> PromptReservation | CapReached:
        """Reserve ``estimate`` (expected maximum per unit) for the next prompt.

        ``cancel`` stops the prompt in flight (the prompting runner's ``cancel``);
        :meth:`on_usage` calls it when the turn has to be cut. It is kept with this
        prompt only and dropped by :meth:`after_prompt`.

        Returns the reservation, or :class:`CapReached` when no prompt may be sent.
        One prompt at a time: :meth:`after_prompt` must come first.
        """
        amounts = _check_estimate(estimate)
        with self._lock:
            if self._active is not None:
                raise RuntimeError("the previous prompt was not settled (after_prompt)")
            if self.mode != "full":
                return self.refusal
            cap = self.check_time()
            if cap is not None:
                return cap
            cap_prompts = self._limits["prompts_per_run"]
            if self.prompts >= cap_prompts:
                return self._refuse(CapReached("prompts", "run", cap_prompts, self.prompts,
                                               f"prompt cap {cap_prompts} reached", "stop"))
            deadline = min(float(self._limits["prompt_timeout_sec"]),
                           self._run_seconds() - self._elapsed())
            if deadline <= 0:
                return self._refuse(CapReached("seconds", "run", self._run_seconds(),
                                               self._elapsed(),
                                               "no time left for a prompt", "stop"))
            for unit in amounts:
                cap = self._zero_cap(unit)
                if cap is not None:
                    return self._refuse(cap)
            granted, refused = self._reserve(amounts)
            if refused is not None:
                return self._refuse(refused)
            # End the prompt before the first lease runs out (reserving took time).
            margin = min(MAX_LEASE_MARGIN_SEC, self._lease_sec / 10)
            now = self._clock()
            for r in granted:
                deadline = min(deadline, (r.expires_at - now).total_seconds() - margin)
            if deadline <= 0:
                self._withdraw(granted)
                return self._refuse(CapReached("seconds", "run", self._run_seconds(),
                                               self._elapsed(), "no time left for a prompt "
                                               "within the reservation lease", "stop"))
            reads = max(0, min(int(self._limits["read_requests_per_prompt"]),
                               int(self._limits["read_requests_per_run"]) - self.read_requests))
            self.prompts += 1
            self._active = PromptReservation(
                tuple(granted), {"read_requests_per_prompt": reads,
                                 "prompt_timeout_sec": deadline}, cancel=cancel)
            return self._active

    def _zero_cap(self, unit: str) -> CapReached | None:
        units = [unit] + (["usd"] if unit == "credits" and self._credit_rate > 0 else [])
        for u in units:
            for scope, limit in self._money_caps(u).items():
                if limit == 0:
                    return self._scoped(u, scope, 0, 0, f"{scope} {u} cap is 0")
        return None

    def _reserve(self, amounts: dict[str, float]):
        granted: list[Reservation] = []
        for unit, amount in amounts.items():
            res = self._ledger.reserve(self.run_id, unit, amount, LEDGER_SCOPES,
                                       trigger=self.trigger)
            if isinstance(res, Reservation):
                granted.append(res)
                continue
            if res.pending is not None:
                self.pending.append(res.pending)
            self._withdraw(granted)  # what this prompt already holds
            return [], self._from_refusal(unit, amount, res)
        return granted, None

    def _withdraw(self, granted: list[Reservation]) -> None:
        for r in granted:
            try:
                self._ledger.release(r)
            except LedgerUnavailable:
                self.pending.append(r)

    def _from_refusal(self, unit: str, amount: float, res: ReserveRefused) -> CapReached:
        if res.reason != "over-limit":
            return CapReached(unit, "ledger", None, None, f"{res.reason}: {res.detail}", "stop")
        scope = getattr(res, "scope", None)
        cap_unit = getattr(res, "unit", None)
        if scope not in LEDGER_SCOPES or cap_unit not in MONEY_UNITS:
            scope, cap_unit = "per_run", unit  # not stated: the stricter reading (stop)
        limit = self._money_caps(cap_unit)[scope]
        return self._scoped(cap_unit, scope, limit, None,
                            f"reserving {amount:g} {unit}: {res.detail}")

    def on_usage(self, usage: Usage) -> None:
        """Running usage of the turn in flight (cumulative). Past the reservation or
        the run's time, cut the turn: call the cancel hook once."""
        with self._lock:
            active = self._active
            if active is None:
                return
            # Keep metering after a cut: the settle takes the larger of the last
            # running usage seen and the turn-end usage (a turn may keep spending
            # until the cancel lands).
            already_cut = bool(active.cut)
            cut: CapReached | None = None
            for r in active.ledger_reservations:
                running = self._cost(usage, r.unit)
                if running is not None:
                    active.seen[r.unit] = max(running, active.seen.get(r.unit) or 0.0)
                if not already_cut and cut is None and running is not None \
                        and running > r.amount + _EPS:
                    cut = CapReached(r.unit, "reservation", r.amount, running,
                                     f"running {r.unit} {running:g} passed the reservation "
                                     f"{r.amount:g}; turn cancelled", "none")
            for unit, amount in self._unreserved_spend(usage, active).items():
                known = active.seen.get(unit)
                active.seen[unit] = (None if amount is None and known is None
                                     else max(amount or 0.0, known or 0.0))
                if not already_cut and cut is None:
                    cut = CapReached(unit, "reservation", 0, amount,
                                     f"running {unit} {_fmt(amount)} with no {unit} "
                                     "reserved; turn cancelled", "none")
            if already_cut:
                return
            if cut is not None:
                self._material(cut)
            elif self._elapsed() >= self._run_seconds():
                cut = self.check_time()
            if cut is None:
                return
            active.cut.append(cut)
            hook = active.cancel
        if hook is not None:
            hook()

    def _unreserved_spend(self, usage: Usage,
                          active: PromptReservation) -> dict[str, float | None]:
        """Cost ``usage`` reports in units ``active`` did not reserve (None: some
        was spent, amount unknown, e.g. tokens with no price)."""
        reserved = {r.unit for r in active.ledger_reservations}
        out: dict[str, float | None] = {}
        if "credits" not in reserved and usage.credits is not None and usage.credits > _EPS:
            out["credits"] = float(usage.credits)
        if "usd" not in reserved and ((usage.input_tokens or 0)
                                      + (usage.output_tokens or 0)) > 0:
            cost = self._cost(usage, "usd")
            if cost is None or cost > _EPS:
                out["usd"] = cost
        return out

    def after_prompt(self, turn: RunnerTurn) -> None:
        """Settle the prompt's reservations with the turn's cost and count its reads.

        Raises :class:`LedgerUnavailable` (after stopping the run) when a settle
        cannot be written.
        """
        with self._lock:
            active = self._active
            if active is None:
                raise RuntimeError("after_prompt without before_prompt")
            self._active = None
            usage = turn.usage if isinstance(turn.usage, Usage) else Usage.unknown()

            reads = turn.read_requests if isinstance(turn.read_requests, int) else 0
            self.read_requests += reads
            limit = active.limits["read_requests_per_prompt"]
            if reads > 0 and (reads > limit or (reads >= limit and turn.cancelled)):
                self._material(CapReached("read_requests", "prompt", limit, reads,
                                          f"prompt read cap {limit} reached; prompt "
                                          "cancelled", "none"))
            run_limit = int(self._limits["read_requests_per_run"])
            if self.read_requests > 0 and self.read_requests >= run_limit:
                self._refuse(CapReached("read_requests", "run", run_limit, self.read_requests,
                                        f"run read cap {run_limit} reached; no more "
                                        "prompts, test execution goes on", "run-only"))

            # Spend in a unit no reservation covers cannot go on the ledger: stop.
            unreserved = dict(self._unreserved_spend(usage, active))
            for unit in MONEY_UNITS:
                if unit in active.seen and all(r.unit != unit
                                               for r in active.ledger_reservations):
                    a, b = unreserved.get(unit), active.seen[unit]
                    unreserved[unit] = None if a is None and b is None else max(a or 0.0,
                                                                                b or 0.0)
            for unit, amount in unreserved.items():
                self.charged[unit] += amount or 0.0
                if amount is None:
                    self.unknown.add(unit)  # spent, amount unknown: cost.json says null
                self._refuse(CapReached(unit, "reservation", 0, amount,
                                        f"turn cost {_fmt(amount)} {unit} with no {unit} "
                                        "reserved; not on the ledger, run stopped", "stop"))

            actuals = []
            for r in active.ledger_reservations:
                cost = self._cost(usage, r.unit)
                if usage.complete and cost is not None:
                    actual = cost
                else:  # unknown: charge the reservation, or the known part if higher
                    actual = max(r.amount, cost or 0.0)
                actual = max(actual, active.seen.get(r.unit) or 0.0)  # never below metered
                actuals.append((r, actual))
            for i, (r, actual) in enumerate(actuals):
                try:
                    self._ledger.settle(r, actual)
                except LedgerUnavailable as exc:
                    for left, amount in actuals[i:]:  # this one and the rest: unsettled
                        self.charged[left.unit] += amount
                        self.pending.append(left)
                    self._refuse(CapReached(r.unit, "ledger", None, None,
                                            f"settle failed: {exc}", "stop"))
                    raise
                self.charged[r.unit] += actual
                if actual > r.amount + _EPS:
                    self._material(CapReached(r.unit, "reservation", r.amount, actual,
                                              f"turn cost {actual:g} {r.unit}, reserved "
                                              f"{r.amount:g}", "none"))
            # A turn cut past its reservation may still leave the run over its own
            # cap (the ledger allowed the reservation, not the overrun): stop.
            for unit in sorted({r.unit for r, _ in actuals}):
                cap = self._money_caps(unit)["per_run"]
                if cap is not None and self.charged[unit] > float(cap) + _EPS:
                    self._refuse(CapReached(unit, "run", cap, self.charged[unit],
                                            f"run {unit} {self.charged[unit]:g} is over the "
                                            f"per-run cap {cap:g} after a turn; run stopped",
                                            "stop"))

    def _cost(self, usage: Usage, unit: str) -> float | None:
        """Cost of ``usage`` in ``unit``, or None when it cannot be measured."""
        if unit == "credits":
            return usage.credits
        price = self._token_price
        if price and usage.input_tokens is not None and usage.output_tokens is not None:
            return (usage.input_tokens * float(price.get("input") or 0)
                    + usage.output_tokens * float(price.get("output") or 0))
        return None

    # ------------------------------------------------------------ report
    def summary(self) -> dict:
        """``runs/<run-id>/cost.json`` (schema ``cost``)."""
        with self._lock:
            cap = self.refusal if self.refusal and self.refusal.scope != "ledger" else None
            doc = {
                "run_id": self.run_id,
                "trigger": self.trigger,
                "totals": {
                    "usd": None if "usd" in self.unknown or (
                        "credits" in self.unknown and self._credit_rate > 0)
                    else round(self.charged["usd"]
                               + self.charged["credits"] * self._credit_rate, 9),
                    "credits": None if "credits" in self.unknown
                    else round(self.charged["credits"], 9),
                    "prompts": self.prompts,
                    "read_requests": self.read_requests,
                    "seconds": max(0.0, self._elapsed()),
                },
                "caps": {
                    "usd": self._money_caps("usd")["per_run"],
                    "credits": self._money_caps("credits")["per_run"],
                    "prompts": self._limits["prompts_per_run"],
                    "read_requests": self._limits["read_requests_per_run"],
                    "seconds": self._run_seconds(),
                },
                "cap_reached": cap.unit if cap else None,
            }
            schemas.validate("cost", doc)
            return doc


def _fmt(amount: float | None) -> str:
    return "of unknown amount" if amount is None else f"{amount:g}"


class BudgetedRunner:
    """A runner whose every prompt is reserved, metered and settled by ``budget``.

    ``estimate`` must reserve every unit the runner meters (``metered_units``)
    that has a cap; otherwise ValueError, and nothing is sent. Several wrappers may
    share one budget: each prompt's cut cancels the runner that is prompting.

    A refused reservation sends nothing: the inner runner is cancelled (sticky, so
    :func:`~agentic_bbtg.runners.base.ask_json` stops) and a cancelled turn of zero
    cost is returned; ``budget.refusal`` says why.
    """

    def __init__(self, runner: Runner, budget: Budget, estimate: Mapping[str, Any]) -> None:
        self._estimate = _check_estimate(estimate)
        metered = getattr(runner, "metered_units", None)
        if metered is None:
            raise ValueError("the runner does not declare metered_units")
        missing = budget.unreserved_units(self._estimate, metered)
        if missing:
            raise ValueError(f"the estimate does not reserve {', '.join(missing)}, which "
                             "the runner meters; its spend would escape the caps")
        self._runner = runner
        self._budget = budget

    @property
    def metered_units(self) -> tuple[str, ...]:
        return tuple(self._runner.metered_units)

    def start(self) -> None:
        self._runner.start()

    def cancel(self) -> None:
        self._runner.cancel()

    @property
    def cancel_requested(self) -> bool:
        return self._runner.cancel_requested

    def reset_cancel(self) -> None:
        self._runner.reset_cancel()

    def close(self) -> None:
        self._runner.close()

    def prompt(self, req: RunnerRequest,
               on_progress: ProgressCallback | None = None) -> RunnerTurn:
        if self._runner.cancel_requested:  # sticky cancel: nothing to reserve or send
            return RunnerTurn(text="", usage=_NOTHING, cancelled=True)
        res = self._budget.before_prompt(self._estimate, cancel=self._runner.cancel)
        if isinstance(res, CapReached):
            self._runner.cancel()
            return RunnerTurn(text="", usage=_NOTHING, cancelled=True)
        limits = dict(req.limits or {})
        for key, value in res.limits.items():
            limits[key] = value if limits.get(key) is None else min(limits[key], value)
        budget = self._budget

        def progress(event: dict) -> None:
            usage = usage_from_event(event)
            if usage is not None:
                budget.on_usage(usage)
            if on_progress is not None:
                on_progress(event)

        try:
            turn = self._runner.prompt(replace(req, limits=limits), progress)
        except RunnerError as exc:
            usage = exc.usage if isinstance(exc.usage, Usage) else Usage.unknown()
            budget.after_prompt(RunnerTurn(text="", usage=usage, cancelled=True))
            raise
        except BaseException:
            budget.after_prompt(RunnerTurn(text="", usage=Usage.unknown(), cancelled=True))
            raise
        budget.after_prompt(turn)
        return turn
