"""Budget ledger: reservations on one ref per run, summed on read (``per_run_ref``).

Each run writes its own ``refs/heads/agentic-bbtg/ledger-runs/<run-id>`` holding a
``ledger.json`` (schema ``ledger``) with the run's reservations. Nobody else writes
there except ``reclaim_expired``, which uses compare-and-swap like the owner does.
The 0단계 PoC measured a single shared ledger ref losing about 46% of pushes after 5
retries on GitHub; per-run refs plus 20 retries removed that contention.

Reserving is check, push, check again:

1. Read every run ref and sum what counts against each cap in the reservation's
   ``scope`` (``per_run``: this run's entries; ``daily``/``monthly``: all runs'
   entries created that UTC day/month). Over a cap: refuse, nothing written.
2. Push the reservation to the run's own ref.
3. Read every run ref again (fresh from the remote, never the snapshot the push
   returned, which may already lag). Over a cap now: withdraw the reservation and
   refuse. Two runs that pass step 1 together may both be refused here; that is
   the intended conservative outcome, never both granted over the cap.

Counting: a settled entry counts its actual amount and never expires; an unsettled
entry counts its reserved amount until ``expires_at`` (created + ``lease_min``) and
nothing after. ``reclaim_expired`` removes expired unsettled entries from the refs.

Days and months are UTC calendar days and months of ``created_at``: an entry made at
23:30 UTC counts against that UTC day even while its lease runs into the next day.

Units are ``usd`` (amounts in ``budget.currency``; the name is the schema's) and
``credits``. When ``budget.rates.kiro_credit`` is above 0, credits also count against
the money caps at that rate; at 0 they count only against the credit caps.

Fail-closed: any failure to read or write the ledger refuses the reservation
(``ReserveRefused("ledger-unavailable")``) after ``budget.ledger.push_retries``
retries with jittered backoff (one try plus 20 retries by default, 0단계 PoC item
13). When a push failed and its landing could not be verified, the refusal carries
the reservation as ``pending``: it may be on the remote and then counts until it
expires; the run can ``release`` it once the ledger is reachable again. ``settle``
and ``release`` raise ``LedgerUnavailable`` instead: the run must stop.
"""

from __future__ import annotations

import json
import math
import random
import re
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, NamedTuple

from agentic_bbtg import schemas
from agentic_bbtg.config.load import LoadedConfig, cap_key
from agentic_bbtg.gitstore import (
    GitStoreError,
    GitStoreOutcomeUnknown,
    RefStore,
    Snapshot,
)

RUNS_PREFIX = "refs/heads/agentic-bbtg/ledger-runs/"
UNITS = ("usd", "credits")
SCOPES = ("per_run", "daily", "monthly")

_RUN_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,199}$")
_EPS = 1e-9
_LOST = object()  # a compare-and-swap step lost the race; try again


class LedgerUnavailable(RuntimeError):
    """The ledger could not be read or written; no paid work may start.

    ``maybe_written`` is True when a push failed and whether it landed is unknown.
    """

    def __init__(self, message: str, maybe_written: bool = False):
        super().__init__(message)
        self.maybe_written = maybe_written


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        raise ValueError("ledger times must be timezone-aware")
    return value.astimezone(timezone.utc)


def _stamp(value: datetime) -> str:
    return _utc(value).isoformat().replace("+00:00", "Z")


def _parse_time(text: str) -> datetime:
    return _utc(datetime.fromisoformat(text))


@dataclass(frozen=True)
class Reservation:
    id: str
    run_id: str
    unit: str
    amount: float
    scope: frozenset[str]
    created_at: datetime
    expires_at: datetime
    settled_amount: float | None = None
    settled_at: datetime | None = None

    def counted(self, now: datetime) -> float:
        """Amount that counts against caps at ``now`` (in this entry's own unit)."""
        if self.settled_amount is not None:
            return self.settled_amount
        return self.amount if self.expires_at > now else 0.0

    def expired(self, now: datetime) -> bool:
        return self.settled_amount is None and self.expires_at <= now

    def to_json(self) -> dict:
        out = {
            "id": self.id, "run_id": self.run_id, "unit": self.unit, "amount": self.amount,
            "scope": [s for s in SCOPES if s in self.scope],
            "created_at": _stamp(self.created_at), "expires_at": _stamp(self.expires_at),
            "settled_amount": self.settled_amount,
        }
        if self.settled_at is not None:
            out["settled_at"] = _stamp(self.settled_at)
        return out

    @classmethod
    def from_json(cls, obj: dict) -> "Reservation":
        return cls(
            id=obj["id"], run_id=obj["run_id"], unit=obj["unit"], amount=float(obj["amount"]),
            scope=frozenset(obj["scope"]),
            created_at=_parse_time(obj["created_at"]), expires_at=_parse_time(obj["expires_at"]),
            settled_amount=None if obj["settled_amount"] is None else float(obj["settled_amount"]),
            settled_at=_parse_time(obj["settled_at"]) if "settled_at" in obj else None,
        )


@dataclass(frozen=True)
class ReserveRefused:
    """A reservation was not granted; paid work must not start.

    ``reason`` is ``over-limit`` or ``ledger-unavailable``; ``detail`` says which cap
    or which failure, for people. ``pending`` is the reservation when it may have
    been written anyway (push outcome unknown, or a withdrawal that could not be
    written). For ``over-limit``, ``scope`` (``per_run``, ``daily`` or ``monthly``)
    and ``unit`` (``usd`` or ``credits``; ``usd`` also when credits counted as
    money) name the cap that refused; code reads these, never ``detail``.
    """

    reason: str
    detail: str = ""
    pending: Reservation | None = None
    scope: str | None = None
    unit: str | None = None


class _Over(NamedTuple):
    """The cap a reservation would exceed."""

    scope: str
    unit: str
    detail: str


Entries = tuple[Reservation, ...]


class Ledger:
    def __init__(self, remote: str, cfg: Any, workdir: Path | None = None, *,
                 clock: Callable[[], datetime] | None = None, backoff_ms: int = 200):
        """``cfg`` is the loaded configuration (``LoadedConfig`` or its ``values``).

        ``workdir`` is a private object store for git (a temporary one when None).
        ``clock`` returns the current time, timezone-aware. ``backoff_ms`` scales the
        jittered sleep between retries (try n waits up to n x backoff_ms).
        """
        values = cfg.values if isinstance(cfg, LoadedConfig) else cfg
        self._budget = values["budget"]
        ledger_cfg = self._budget["ledger"]
        if ledger_cfg.get("write", "per_run_ref") != "per_run_ref":
            raise ValueError(f"unsupported budget.ledger.write: {ledger_cfg['write']!r}")
        self._path = ledger_cfg.get("path", "ledger.json")
        self._lease = timedelta(minutes=ledger_cfg["lease_min"])
        self._retries = int(ledger_cfg["push_retries"])
        self._rate = float(self._budget.get("rates", {}).get("kiro_credit") or 0)
        self._remote = remote
        self._workdir = Path(workdir) if workdir else Path(
            tempfile.mkdtemp(prefix="agentic-bbtg-ledger-"))
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._backoff_ms = backoff_ms
        self._lock = threading.Lock()
        self._stores: dict[str, RefStore] = {}
        self._parsed: dict[str, Entries] = {}  # commit sha -> entries (commits never change)

    # ---------------------------------------------------------------- public
    def reserve(self, run_id: str, unit: str, amount: float, scope: Iterable[str], *,
                trigger: str | None = None) -> Reservation | ReserveRefused:
        """Reserve ``amount`` of ``unit`` for ``run_id`` against the caps in ``scope``.

        ``trigger`` (pr, schedule, release_tag, manual) picks the per-run cap and is
        required when ``per_run`` is in ``scope``.
        """
        scope = frozenset(scope)
        self._check_args(run_id, unit, amount, scope, trigger)
        now = self._now()
        res = Reservation(id=f"{run_id}-{uuid.uuid4().hex[:12]}", run_id=run_id, unit=unit,
                          amount=float(amount), scope=scope, created_at=now,
                          expires_at=now + self._lease)
        try:
            over = self._over_cap(self._all_entries() + (res,), res, trigger, now)
        except LedgerUnavailable as exc:
            return ReserveRefused("ledger-unavailable", str(exc))
        if over:
            return ReserveRefused("over-limit", over.detail, scope=over.scope, unit=over.unit)

        try:
            self._write(run_id, lambda items: None if any(r.id == res.id for r in items)
                        else items + (res,), f"ledger: reserve {res.id}")
        except LedgerUnavailable as exc:
            return ReserveRefused("ledger-unavailable", str(exc),
                                  pending=res if exc.maybe_written else None)

        try:
            after = self._all_entries()
            if not any(r.id == res.id for r in after):  # landed, but read from a lagging copy
                after += (res,)
            over = self._over_cap(after, res, trigger, self._now())
            refused = (None if over is None else
                       ReserveRefused("over-limit", over.detail, scope=over.scope,
                                      unit=over.unit))
        except LedgerUnavailable as exc:
            refused = ReserveRefused("ledger-unavailable", str(exc))
        if refused is not None:
            try:
                self.release(res)
            except LedgerUnavailable:
                return replace(refused, pending=res)
            return refused
        return res

    def settle(self, reservation: Reservation, actual: float) -> Reservation:
        """Record what was actually spent; it replaces the reserved amount in totals.

        Also restores the entry if it was reclaimed meanwhile. Raises
        ``LedgerUnavailable`` when it cannot be written (the run must stop).
        """
        self._check_amount(actual)
        settled = replace(reservation, settled_amount=float(actual), settled_at=self._now())

        def apply(items: Entries) -> Entries:
            return tuple(r for r in items if r.id != settled.id) + (settled,)

        self._write(reservation.run_id, apply, f"ledger: settle {reservation.id}")
        return settled

    def release(self, reservation: Reservation) -> None:
        """Withdraw an unsettled reservation. A missing or settled one is left as is."""
        def apply(items: Entries) -> Entries | None:
            kept = tuple(r for r in items
                         if not (r.id == reservation.id and r.settled_amount is None))
            return kept if len(kept) != len(items) else None

        self._write(reservation.run_id, apply, f"ledger: release {reservation.id}")

    def totals(self, day: date | str | None = None,
               month: str | None = None) -> dict[str, float]:
        """Amounts that count now, per unit, summed over all runs.

        With ``day`` ("YYYY-MM-DD", UTC) only entries in daily scope created that day;
        with ``month`` ("YYYY-MM", UTC) only entries in monthly scope created that
        month; with neither, every entry. ``usd`` includes credits at the
        ``kiro_credit`` rate, as the money caps do. Raises ``LedgerUnavailable``.
        """
        now = self._now()
        day = day.isoformat() if isinstance(day, date) else day
        chosen = [r for r in self._all_entries()
                  if (day is None or ("daily" in r.scope and _day(r) == day))
                  and (month is None or ("monthly" in r.scope and _month(r) == month))]
        return {u: round(sum(self._value(r, u, now) for r in chosen), 9) for u in UNITS}

    def run_entries(self, run_id: str) -> tuple[Reservation, ...]:
        """The entries of one run's ref (none when it has no ref yet).
        LedgerUnavailable when the ref cannot be read."""
        ref = RUNS_PREFIX + run_id
        try:
            snap = self._store(ref).read()
        except GitStoreError as exc:
            raise LedgerUnavailable(f"cannot read {ref}: {exc}") from exc
        if not snap.sha:
            return ()
        return self._parse(snap.files.get(self._path), ref)

    def reclaim_expired(self, now: datetime | None = None) -> int:
        """Remove expired unsettled reservations from all run refs; returns how many.

        A run ref left with no entries is deleted (leased: only if unchanged since read).
        Raises ``LedgerUnavailable`` listing the refs that could not be cleaned.
        """
        now = _utc(now) if now else self._now()
        removed, failed = 0, []
        for ref, entries in self._scan().items():
            if entries and not any(r.expired(now) for r in entries):
                continue
            try:
                removed += self._retrying(f"reclaim {ref}",
                                          lambda: self._reclaim_once(ref, now))
            except LedgerUnavailable as exc:
                failed.append(str(exc))
        if failed:
            raise LedgerUnavailable("; ".join(failed))
        return removed

    # -------------------------------------------------------------- internal
    def _now(self) -> datetime:
        return _utc(self._clock())

    def _check_amount(self, amount: Any) -> None:
        if (isinstance(amount, bool) or not isinstance(amount, (int, float))
                or not math.isfinite(amount) or amount < 0):
            raise ValueError(f"amount must be a finite number >= 0: {amount!r}")

    def _check_args(self, run_id, unit, amount, scope, trigger) -> None:
        if not isinstance(run_id, str) or not _RUN_ID.match(run_id) or ".." in run_id \
                or run_id.endswith(".lock"):
            raise ValueError(f"invalid run id: {run_id!r}")
        if unit not in UNITS:
            raise ValueError(f"unknown unit: {unit!r}")
        self._check_amount(amount)
        if not scope or not scope <= set(SCOPES):
            raise ValueError(f"scope must be a non-empty subset of {SCOPES}: {sorted(scope)}")
        if "per_run" in scope:
            if trigger is None:
                raise ValueError("per_run scope needs the trigger")
            try:
                cap_key(trigger)
            except KeyError:
                raise ValueError(f"unknown trigger: {trigger!r}") from None

    def _caps(self, unit: str, trigger: str | None) -> dict[str, float]:
        node = self._budget if unit == "usd" else self._budget["credits"]
        caps = {"daily": node["daily"], "monthly": node["monthly"]}
        if trigger is not None:
            caps["per_run"] = node["per_run"][cap_key(trigger)]
        return caps

    def _value(self, r: Reservation, unit: str, now: datetime) -> float:
        if r.unit == unit:
            return r.counted(now)
        if unit == "usd" and r.unit == "credits":
            return r.counted(now) * self._rate
        return 0.0

    def _over_cap(self, entries: Entries, new: Reservation, trigger: str | None,
                  now: datetime) -> _Over | None:
        """Which cap ``entries`` (including ``new``) exceed for ``new``'s scope, if any."""
        units = [new.unit] + (["usd"] if new.unit == "credits" and self._rate > 0 else [])
        same = {
            "per_run": lambda r: r.run_id == new.run_id,
            "daily": lambda r: _day(r) == _day(new),
            "monthly": lambda r: _month(r) == _month(new),
        }
        for unit in units:
            caps = self._caps(unit, trigger)
            for scope in SCOPES:
                if scope not in new.scope:
                    continue
                used = sum(self._value(r, unit, now) for r in entries
                           if scope in r.scope and same[scope](r))
                if used > caps[scope] + _EPS:
                    return _Over(scope, unit,
                                 f"{scope} {unit} cap {caps[scope]:g} exceeded: {used:g}")
        return None

    def _store(self, ref: str) -> RefStore:
        with self._lock:
            if ref not in self._stores:
                self._stores[ref] = RefStore(self._remote, ref, self._workdir,
                                             jitter_ms=self._backoff_ms)
            return self._stores[ref]

    def _parse(self, raw: bytes | None, where: str) -> Entries:
        if raw is None:
            raise LedgerUnavailable(f"{where}: no {self._path}")
        try:
            doc = json.loads(raw)
            schemas.validate("ledger", doc)
            return tuple(Reservation.from_json(r) for r in doc["reservations"])
        except (ValueError, schemas.SchemaError) as exc:
            raise LedgerUnavailable(f"{where}: unreadable {self._path}: {exc}") from exc

    def _scan(self) -> dict[str, Entries]:
        """Entries of every run ref, freshly fetched in one round trip."""
        store = self._store(RUNS_PREFIX.rstrip("/"))
        try:
            refs = store.fetch_prefix(RUNS_PREFIX)
            out = {}
            for ref, sha in refs.items():
                if sha not in self._parsed:
                    self._parsed[sha] = self._parse(store.read_file(sha, self._path), ref)
                out[ref] = self._parsed[sha]
            return out
        except GitStoreError as exc:
            raise LedgerUnavailable(f"cannot read the ledger: {exc}") from exc

    def _all_entries(self) -> Entries:
        return tuple(r for entries in self._scan().values() for r in entries)

    def _doc(self, run_id: str, entries: Entries) -> bytes:
        doc = {"schema_version": 1, "run_id": run_id,
               "reservations": [r.to_json() for r in entries]}
        schemas.validate("ledger", doc)
        return (json.dumps(doc, indent=1, sort_keys=True) + "\n").encode()

    def _write(self, run_id: str, apply: Callable[[Entries], Entries | None],
               message: str) -> None:
        ref = RUNS_PREFIX + run_id
        store = self._store(ref)

        def change(snap: Snapshot):
            entries = self._parse(snap.files.get(self._path), ref) if snap.sha else ()
            new = apply(entries)
            return None if new is None else {self._path: self._doc(run_id, new)}

        # update() retries=0: the retry loop, with its backoff, is ours.
        self._retrying(message, lambda: store.update(change, retries=0, message=message))

    def _reclaim_once(self, ref: str, now: datetime):
        store = self._store(ref)
        snap = store.read()
        if snap.sha is None:
            return 0
        entries = self._parse(snap.files.get(self._path), ref)
        kept = tuple(r for r in entries if not r.expired(now))
        removed = len(entries) - len(kept)
        if kept and not removed:
            return 0
        if not kept:
            return removed if store.delete_ref(ref, expect=snap.sha) else _LOST
        run_id = ref[len(RUNS_PREFIX):]
        ok = store.commit_and_push(snap.sha, {self._path: self._doc(run_id, kept)},
                                   "ledger: reclaim expired")
        return removed if ok else _LOST

    def _retrying(self, what: str, op: Callable[[], Any]) -> Any:
        """Run ``op`` up to 1 + push_retries times; ``_LOST`` or a git error retries."""
        maybe_written, last = False, None
        for attempt in range(self._retries + 1):
            try:
                result = op()
                if result is not _LOST:
                    return result
                last = "lost the compare-and-swap race"
            except GitStoreOutcomeUnknown as exc:
                maybe_written, last = True, exc
            except GitStoreError as exc:  # RefConflictError included
                last = exc
            if attempt < self._retries:
                time.sleep(random.uniform(0, self._backoff_ms * (attempt + 1)) / 1000)
        raise LedgerUnavailable(f"{what}: {self._retries + 1} tries failed; last: {last}",
                                maybe_written=maybe_written)


def _day(r: Reservation) -> str:
    return r.created_at.date().isoformat()


def _month(r: Reservation) -> str:
    return r.created_at.strftime("%Y-%m")
