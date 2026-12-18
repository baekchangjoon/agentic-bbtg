"""Deterministic rule table: context snapshot -> allowed actions and their ranks.

Spec '판단 규칙 초안' (design rev 142, table rows 71-84 and the ordering paragraph
at 86). The table lives here as data (:data:`SIGNAL_TABLE`, :data:`RULE_TABLE`,
:data:`SLOTS`) and :func:`allowed_actions` is a small interpreter over it:

1. **Signals** (``SIGNAL_TABLE``) turn on from the context and forbid kinds of
   action (README '신호별 금지 행동' in tests/fixtures/scenarios). Forbidden kinds
   are never allowed, never reserved and never sent to the backlog.
2. **Rules** (``RULE_TABLE``) each match some triggers and produce candidate
   actions with targets. Each candidate sits in a slot; slots follow line 86:
   environment stop > rejected instruction > triage > runs (release full run,
   TIA run, sandbox run, fault suite) > manifest backfill > new targets >
   restore / coverage-drop augment > below-80% and input-combination augment.
   Inside a slot, backlog items take one rank ahead of new targets (row 80).
3. **Ranks** are dense, 1 first. Kinds in the same slot share a rank; the
   planner may reorder and narrow within a rank, never across ranks.
4. **Budget** is reserved here, once: in rank order, and in hotspot order within
   a rank, ``ctx.budget.estimate[kind]`` per target, compared exactly
   (:class:`~fractions.Fraction`). Reservation stops at the first target that
   does not fit, so nothing lower jumps ahead of a deferred higher item. What
   does not fit goes to ``backlog`` with reason ``budget`` (``cap`` when a cap
   is 0); a deferred ``augment`` keeps its ``origin`` so it returns to the same
   slot (row 80). Run actions, environment stop, manifest backfill and rejected
   instructions cost nothing and are never cut. A paid kind with no estimate,
   or a negative or non-finite estimate or remaining budget, raises
   :class:`RulesError` (fail-closed and loud: a collector bug is not a budget
   shortfall). Failed tests left out of ``triage`` were not judged for lack of
   budget: they are listed in ``unjudged``; the pipeline keeps them failed and
   records ``cap-reached`` (README Q9). The planner (Task 15) does not cut again;
   its own prompt is paid from :attr:`AllowedPlan.budget_left`, what is left after
   the kept targets, so it never takes their money.
5. **Caps of 0** (money, credits, prompts) allow no paid action at all; the
   free run actions stay.
6. **Instructions** (row 84). An accepted instruction adds its own targets; it
   replaces only the first-adoption scope (row 83, "사용자 지시가 있으면 그 범위").
   The first-adoption targets it leaves out go to ``backlog`` with reason
   ``instruction-scope``, never dropped. Every other row still applies. A
   rejected instruction is a ``rejected-instruction`` action unless a signal
   forbids it (external PR); either way ``AllowedPlan.rejected_instruction``
   carries it so the pipeline records it.

Rule results depend only on the context and the config. The failure ratio and
coverage drop are exact fraction comparisons; the TIA baseline age is the elapsed
time between two time-zone-aware instants, ``> tia.max_baseline_age_days`` days.
When test results arrive mid-run, the pipeline evaluates the table again.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from fractions import Fraction
from typing import Any, Callable, Iterable, Iterator, Mapping

from agentic_bbtg.config.load import LoadedConfig, cap_key

# Action vocabulary, exactly the names of tests/fixtures/scenarios/README.md.
ACTIONS = frozenset({
    "environment-stop",
    "rejected-instruction",
    "triage",
    "run-all",
    "run-selected",
    "run-existing-sandbox",
    "fault-suite",
    "manifest-backfill",
    "generate",
    "restore",
    "augment",
    "quarantine",
    "regenerate",
    "delete",
    "bug-report",
    "confirm-request",
})

# Kinds that spend LLM budget and are reserved per target.
PAID = frozenset({"triage", "generate", "augment", "restore"})
# Kinds the planner may narrow or leave out; it must keep every other kind.
OPTIONAL = frozenset({"generate", "augment", "restore"})
# Kinds a trusted instruction may ask for (row 84: compared with allowed actions).
INSTRUCTABLE = frozenset({"generate", "augment"})
# Backlog kinds and the slot each returns to (row 80: its original place).
BACKLOG_SLOTS = {"generate": "generate", "restore": "drop"}
AUGMENT_ORIGIN_SLOTS = {"drop": "drop", "below-target": "low", "input-combo": "low"}

# Line 86 order. Slot names are internal; ranks come from this order.
SLOTS = (
    "environment-stop",
    "rejected-instruction",
    "triage",
    "run",
    "manifest-backfill",
    "generate",
    "drop",
    "low",
)
BACKLOG, NEW = 0, 1  # sub-slot: backlog items one rank ahead of new targets

ALL_TRIGGERS = frozenset({"pr", "schedule", "release_tag", "manual"})


class RulesError(ValueError):
    """The context cannot be judged (for example a time with no time zone)."""


@dataclass(frozen=True)
class Rank:
    rank: int
    kind: str
    targets: tuple[str, ...]
    required: bool
    # augment only: (target, origin) of each target, so a target the planner
    # leaves out goes back to the same slot (backlog.json ``origin``).
    origins: tuple[tuple[str, str], ...] = field(default=(), compare=False)


@dataclass(frozen=True)
class BacklogEntry:
    target: str
    kind: str
    reason: str  # budget | cap | instruction-scope (planner: planner-scope)
    # augment only: drop | below-target | input-combo (backlog.json ``origin``)
    origin: str | None = None


@dataclass(frozen=True)
class Skipped:
    target: str
    kind: str


@dataclass(frozen=True)
class RejectedInstruction:
    author: str | None
    kind: str | None
    targets: tuple[str, ...]


@dataclass(frozen=True)
class AllowedPlan:
    ranks: list[Rank]
    forbidden: frozenset[str]
    backlog: list[BacklogEntry]
    skipped: list[Skipped]
    # Failed tests that could not be reserved for triage (budget or a cap of 0);
    # the pipeline keeps them failed and records cap-reached (README Q9).
    unjudged: list[str] = field(default_factory=list)
    # Row 84: an instruction that is not carried out, recorded even where a
    # signal forbids the rejected-instruction action (external PR).
    rejected_instruction: RejectedInstruction | None = None
    # Budget (ctx.budget.unit, capped by the per-run cap) left after the paid
    # targets kept here; 0 under a zero cap. Other paid work in this run, such as
    # the plan prompt (Task 15), must fit in it or take money from kept targets.
    budget_left: Fraction | None = field(default=None, compare=False)


# --- table ------------------------------------------------------------------


@dataclass(frozen=True)
class Signal:
    id: str
    when: str  # key of _PREDICATES
    forbids: frozenset[str]
    spec: tuple[int, ...]


# Delete only follows an expired quarantine, so whatever bars quarantine bars it.
_QUARANTINE_AND_AFTER = frozenset({"quarantine", "regenerate", "delete"})

SIGNAL_TABLE = (
    Signal("pr", "is_pr", frozenset({"fault-suite"}), (81,)),
    Signal(
        "bot", "is_bot",
        frozenset({"generate", "augment", "restore", "bug-report", "fault-suite"}) | _QUARANTINE_AND_AFTER,
        (72, 81, 110),
    ),
    Signal("external", "is_external", ACTIONS - {"run-existing-sandbox"}, (71,)),
    Signal(
        "release", "is_release",
        frozenset({"generate", "augment", "restore"}) | _QUARANTINE_AND_AFTER,
        (82, 264, 110),
    ),
    Signal("release-fault-off", "is_release_fault_off", frozenset({"fault-suite"}), (82, 465)),
    Signal(
        "environment-stop", "is_environment_stop",
        frozenset({"triage", "bug-report", "confirm-request", "generate", "augment", "restore"})
        | _QUARANTINE_AND_AFTER,
        (75, 457, 570, 651, 110, 647),
    ),
)


@dataclass(frozen=True)
class Rule:
    row: int  # spec line of the table row
    triggers: frozenset[str]
    kinds: tuple[str, ...]  # kinds the rule may produce
    produce: str  # key of _PRODUCERS
    scoped: bool = False  # an accepted instruction of the same kind replaces its scope (row 83 only)


RULE_TABLE = (
    Rule(75, ALL_TRIGGERS, ("environment-stop",), "environment_stop"),
    Rule(84, ALL_TRIGGERS, ("rejected-instruction",), "rejected_instruction"),
    # Row 75 names PR and schedule; a release run with failures under the
    # env ratio is judged too (line 86 orders triage before the release run;
    # row 82 only rules out generation and quarantine).
    Rule(75, frozenset({"pr", "schedule", "release_tag"}), ("triage",), "triage"),
    Rule(73, frozenset({"pr"}), ("run-existing-sandbox", "run-all", "run-selected"), "tia_run"),
    Rule(97, frozenset({"schedule"}), ("run-all",), "suite_run"),
    Rule(82, frozenset({"release_tag"}), ("run-all",), "suite_run"),
    Rule(81, frozenset({"schedule", "release_tag"}), ("fault-suite",), "fault_suite"),
    Rule(83, ALL_TRIGGERS, ("manifest-backfill",), "manifest_backfill"),
    Rule(80, frozenset({"schedule"}), ("generate", "augment", "restore"), "backlog"),
    Rule(74, frozenset({"pr"}), ("generate",), "new_targets"),
    Rule(76, frozenset({"schedule"}), ("generate",), "new_targets"),
    Rule(83, ALL_TRIGGERS, ("generate",), "first_adoption", scoped=True),
    Rule(84, ALL_TRIGGERS, tuple(sorted(INSTRUCTABLE)), "instruction"),
    Rule(77, frozenset({"schedule"}), ("restore", "augment"), "coverage_drop"),
    Rule(78, frozenset({"schedule"}), ("augment",), "below_target"),
    Rule(79, frozenset({"schedule"}), ("augment",), "input_combo"),
)


# --- facts ------------------------------------------------------------------


def _num(value: Any, what: str = "value") -> Fraction:
    """An exact finite number; anything else (None, bool, nan, inf, text) raises."""
    if isinstance(value, bool) or value is None:
        raise RulesError(f"{what}: not a number: {value!r}")
    if isinstance(value, Fraction):
        return value
    try:
        return Fraction(str(value))
    except (ValueError, TypeError, ZeroDivisionError) as exc:
        raise RulesError(f"{what}: not a finite number: {value!r}") from exc


def _on(value: Any) -> bool:
    # PyYAML reads bare on/off as booleans; accept either form.
    return value is True or value == "on"


def _get(tree: Any, *path: str) -> Any:
    for key in path:
        if not isinstance(tree, Mapping) or key not in tree:
            return None
        tree = tree[key]
    return tree


def _instant(value: Any, field: str) -> datetime:
    try:
        moment = datetime.fromisoformat(value)
    except (TypeError, ValueError) as exc:
        raise RulesError(f"{field}: not an ISO 8601 time: {value!r}") from exc
    if moment.utcoffset() is None:
        raise RulesError(f"{field}: time zone missing in {value!r}")
    return moment


@dataclass(frozen=True)
class Target:
    name: str
    key: Fraction | None  # hotspot rank, backlog score or gap rank; None = unranked
    origin: str | None = None  # augment only, written to the backlog when deferred


@dataclass(frozen=True)
class Candidate:
    slot: str
    sub: int
    kind: str
    targets: tuple[Target, ...]
    origin: str | None = None  # augment only: drop | below-target | input-combo


class Facts:
    """Context and config with the derived values the rules share."""

    def __init__(self, ctx: Mapping, cfg: Mapping):
        self.ctx = ctx
        self.cfg = cfg
        self.trigger = ctx["trigger"]
        self.requester = ctx["requester"]
        self.hotspot: dict[str, Fraction] = {}
        for item in ctx.get("hotspot") or []:
            rank = _num(item["rank"])
            if item["target"] not in self.hotspot or rank < self.hotspot[item["target"]]:
                self.hotspot[item["target"]] = rank
        self.signals = [s for s in SIGNAL_TABLE if _PREDICATES[s.when](self)]
        self.forbidden = frozenset().union(*(s.forbids for s in self.signals))
        self.instruction = self._judge_instruction()

    def ranked(self, names: Iterable[str]) -> tuple[Target, ...]:
        return tuple(Target(n, self.hotspot.get(n)) for n in names)

    def environment_stop(self) -> bool:
        res = self.ctx.get("test_results") or {}
        executed, failed = int(res.get("executed") or 0), int(res.get("failed") or 0)
        if executed <= 0:
            return False
        return Fraction(failed, executed) > _num(_get(self.cfg, "limits", "env_failure_ratio"))

    def external_unapproved(self) -> bool:
        return self.requester == "external" and not self.ctx.get("run_approved_by_writer")

    def _judge_instruction(self):
        """Row 84: None, ("accepted", kind, targets) or ("rejected", targets, record)."""
        instr = self.ctx.get("instruction")
        if not instr:
            return None
        request = instr.get("request") or {}
        targets = tuple(t for t in request.get("targets") or [] if isinstance(t, str) and t)
        trusted = instr.get("author") in (_get(self.cfg, "triggers", "trust", "instructors") or [])
        kind = request.get("kind")
        if (
            trusted
            and not instr.get("exceeds_limits")
            and kind in INSTRUCTABLE
            and kind not in self.forbidden
            and targets
        ):
            return ("accepted", kind, targets)
        author = instr.get("author")
        record = RejectedInstruction(
            author=author if isinstance(author, str) else None,
            kind=kind if isinstance(kind, str) else None,
            targets=targets,
        )
        return ("rejected", targets, record)

    def accepted_kind(self) -> str | None:
        if self.instruction and self.instruction[0] == "accepted":
            return self.instruction[1]
        return None

    def coverage_drop(self) -> bool:
        base = _get(self.ctx, "baseline_coverage", "branch")
        now = _get(self.ctx, "coverage", "branch")
        if base is None or now is None:
            return False
        allowance = _num(_get(self.cfg, "coverage", "drop_threshold_pp")) / 100
        return _num(base) - _num(now) > allowance  # exactly the allowance is no drop

    def exhausted_backlog(self, item: Mapping) -> bool:
        return item.get("attempts", 0) >= int(_get(self.cfg, "limits", "backlog_max_attempts"))

    def schedule_backlog(self) -> list[Mapping]:
        return list(self.ctx.get("backlog") or []) if self.trigger == "schedule" else []


_PREDICATES: dict[str, Callable[[Facts], bool]] = {
    "is_pr": lambda f: f.trigger == "pr",
    "is_bot": lambda f: f.requester == "bot",
    "is_external": Facts.external_unapproved,
    "is_release": lambda f: f.trigger == "release_tag",
    "is_release_fault_off": lambda f: f.trigger == "release_tag"
    and not _on(_get(f.cfg, "gates", "fault", "release")),
    "is_environment_stop": Facts.environment_stop,
}


# --- producers: one per rule kind, each yields candidates ---------------------


def _environment_stop(f: Facts) -> Iterator[Candidate]:
    if f.environment_stop():
        yield Candidate("environment-stop", NEW, "environment-stop", ())


def _rejected_instruction(f: Facts) -> Iterator[Candidate]:
    if f.instruction and f.instruction[0] == "rejected":
        yield Candidate("rejected-instruction", NEW, "rejected-instruction", f.ranked(f.instruction[1]))


def _triage(f: Facts) -> Iterator[Candidate]:
    failed = (f.ctx.get("test_results") or {}).get("failed_tests") or []
    if failed:
        yield Candidate("triage", NEW, "triage", f.ranked(failed))


def baseline_too_old(started_at: Any, built_at: Any, cfg: Mapping | LoadedConfig) -> bool:
    """Row 73: the TIA baseline cannot be used (no baseline, or older than
    ``tia.max_baseline_age_days``). Times are ISO 8601 strings with a zone (naive
    raises :class:`RulesError`); age is the elapsed time between the two instants,
    and exactly the maximum is not too old. The collector (Task 15) uses this same
    function, so the two can never disagree."""
    if built_at is None:
        return True
    if isinstance(cfg, LoadedConfig):
        cfg = cfg.values
    age = _instant(started_at, "started_at") - _instant(built_at, "tia.baseline_built_at")
    max_age = timedelta(days=float(_num(_get(cfg, "tia", "max_baseline_age_days"))))
    return age > max_age


def _tia_run(f: Facts) -> Iterator[Candidate]:
    tia = f.ctx.get("tia") or {}
    run_all = bool(tia.get("run_all_reasons")) or baseline_too_old(
        f.ctx.get("started_at"), tia.get("baseline_built_at"), f.cfg)
    if run_all:
        kind = "run-all"
        targets = [f"module:{m}" for m in tia.get("modules") or []] or ["suite"]
    else:
        kind = "run-selected"
        targets = list(dict.fromkeys((tia.get("selected") or []) + (tia.get("fallback_added") or [])))
    if f.external_unapproved():
        kind = "run-existing-sandbox"  # row 71: same scope, no agent, no secrets
    if targets:
        yield Candidate("run", NEW, kind, tuple(Target(t, None) for t in targets))


def _suite_run(f: Facts) -> Iterator[Candidate]:
    yield Candidate("run", NEW, "run-all", (Target("suite", None),))


def _fault_suite(f: Facts) -> Iterator[Candidate]:
    infra = f.ctx.get("fault_infra") or []
    if infra and _on(_get(f.cfg, "gates", "fault", cap_key(f.trigger))):
        yield Candidate("run", NEW, "fault-suite", tuple(Target(t, None) for t in infra))


def _manifest_backfill(f: Facts) -> Iterator[Candidate]:
    tests = [t["test"] for t in f.ctx.get("existing_name_rule_tests") or []]
    if not f.ctx.get("manifest_present", True) and tests:
        yield Candidate("manifest-backfill", NEW, "manifest-backfill", tuple(Target(t, None) for t in tests))


def _backlog(f: Facts) -> Iterator[Candidate]:
    for item in f.schedule_backlog():
        if f.exhausted_backlog(item):
            continue  # reported as skipped
        kind = item["kind"]
        if kind == "augment":
            origin = item.get("origin") or "below-target"
            slot = AUGMENT_ORIGIN_SLOTS[origin]
        elif kind in BACKLOG_SLOTS:
            origin, slot = None, BACKLOG_SLOTS[kind]
        else:
            continue  # only deferred paid work comes back from the backlog
        score = item.get("score")
        target = Target(item["target"], None if score is None else _num(score, "backlog.score"))
        yield Candidate(slot, BACKLOG, kind, (target,), origin)


def _new_targets(f: Facts) -> Iterator[Candidate]:
    added = (f.ctx.get("inventory_diff") or {}).get("added") or []
    if added:
        yield Candidate("generate", NEW, "generate", f.ranked(added))


def _first_adoption(f: Facts) -> Iterator[Candidate]:
    if f.ctx.get("manifest_present", True):
        return
    covered = {t["target"] for t in f.ctx.get("existing_name_rule_tests") or []}
    pool = list((f.ctx.get("inventory_diff") or {}).get("added") or []) + list(f.ctx.get("inventory") or [])
    targets = [t for t in dict.fromkeys(pool) if t not in covered]
    if targets:
        yield Candidate("generate", NEW, "generate", f.ranked(targets))


def _instruction(f: Facts) -> Iterator[Candidate]:
    if f.instruction and f.instruction[0] == "accepted":
        _, kind, targets = f.instruction
        if kind == "generate":
            yield Candidate("generate", NEW, kind, f.ranked(targets))
        else:
            yield Candidate("low", NEW, kind, f.ranked(targets), "below-target")


def _coverage_drop(f: Facts) -> Iterator[Candidate]:
    targets = _get(f.ctx, "coverage", "drop_targets") or []
    if f.coverage_drop() and targets:
        cause = _get(f.ctx, "coverage", "drop_cause")
        if cause in ("test-deleted", "quarantined"):
            yield Candidate("drop", NEW, "restore", f.ranked(targets))
        else:
            yield Candidate("drop", NEW, "augment", f.ranked(targets), "drop")


def _gap_targets(f: Facts, kinds: set[str]) -> tuple[Target, ...]:
    return tuple(
        Target(g["target"], None if g.get("rank") is None else _num(g["rank"]))
        for g in f.ctx.get("gaps") or []
        if g["kind"] in kinds and not str(g.get("reason") or "").strip()  # reasoned gaps are excluded
    )


def _below_target(f: Facts) -> Iterator[Candidate]:
    now = _get(f.ctx, "coverage", "branch")
    if now is None or f.coverage_drop():
        return
    if _num(now) < _num(_get(f.cfg, "coverage", "branch_target")):
        targets = _gap_targets(f, {"branch"})
        if targets:
            yield Candidate("low", NEW, "augment", targets, "below-target")


def _input_combo(f: Facts) -> Iterator[Candidate]:
    targets = _gap_targets(f, {"input_combo", "pairwise"})
    if targets:
        yield Candidate("low", NEW, "augment", targets, "input-combo")


_PRODUCERS: dict[str, Callable[[Facts], Iterable[Candidate]]] = {
    "environment_stop": _environment_stop,
    "rejected_instruction": _rejected_instruction,
    "triage": _triage,
    "tia_run": _tia_run,
    "suite_run": _suite_run,
    "fault_suite": _fault_suite,
    "manifest_backfill": _manifest_backfill,
    "backlog": _backlog,
    "new_targets": _new_targets,
    "first_adoption": _first_adoption,
    "instruction": _instruction,
    "coverage_drop": _coverage_drop,
    "below_target": _below_target,
    "input_combo": _input_combo,
}


# --- budget -----------------------------------------------------------------


def _zero_cap(f: Facts) -> bool:
    key = cap_key(f.trigger)
    caps = [
        _get(f.cfg, "budget", "per_run", key),
        _get(f.cfg, "budget", "daily"),
        _get(f.cfg, "budget", "monthly"),
        _get(f.cfg, "budget", "credits", "per_run", key),
        _get(f.cfg, "budget", "credits", "daily"),
        _get(f.cfg, "budget", "credits", "monthly"),
        _get(f.cfg, "limits", "prompts_per_run"),
    ]
    return any(c is not None and _num(c) <= 0 for c in caps)


def _remaining(f: Facts) -> Fraction:
    budget = f.ctx.get("budget") or {}
    remaining = _num(budget.get("remaining", 0), "budget.remaining")
    if remaining < 0:
        raise RulesError(f"budget.remaining: negative {budget.get('remaining')!r}")
    key = cap_key(f.trigger)
    if budget.get("unit") == "credits":
        run_cap = _get(f.cfg, "budget", "credits", "per_run", key)
    else:
        run_cap = _get(f.cfg, "budget", "per_run", key)
    if run_cap is not None:
        remaining = min(remaining, _num(run_cap, "per-run cap"))
    return remaining


def _estimates(ctx: Mapping, kinds: Iterable[str]) -> dict[str, Fraction]:
    """Per-target estimate of each paid kind in the plan; fail closed and loud."""
    given = (ctx.get("budget") or {}).get("estimate") or {}
    out: dict[str, Fraction] = {}
    for kind in sorted(set(kinds)):
        if given.get(kind) is None:
            raise RulesError(f"budget.estimate.{kind}: missing for a paid kind in the plan")
        cost = _num(given[kind], f"budget.estimate.{kind}")
        if cost < 0:
            raise RulesError(f"budget.estimate.{kind}: negative {given[kind]!r}")
        out[kind] = cost
    return out


# --- interpreter ------------------------------------------------------------


def allowed_actions(ctx: Mapping, cfg: Mapping | LoadedConfig) -> AllowedPlan:
    """Allowed actions with ranks, forbidden kinds, backlog and skipped items.

    ``ctx`` is a context.json dict (what Task 15 ``collect()`` returns); ``cfg``
    the loaded config, as its ``values`` dict or the :class:`LoadedConfig`.
    """
    if isinstance(cfg, LoadedConfig):
        cfg = cfg.values
    f = Facts(ctx, cfg)

    # Backlog items that failed too often leave the backlog and are reported.
    skipped = [Skipped(i["target"], i["kind"]) for i in f.schedule_backlog() if f.exhausted_backlog(i)]

    # Candidates from every matching rule, minus forbidden kinds. An accepted
    # instruction replaces only a scoped rule's scope (row 83); what that rule
    # would have produced is displaced to the backlog, not lost.
    instructed = f.accepted_kind()
    candidates: list[Candidate] = []
    displaced: list[Candidate] = []
    for rule in RULE_TABLE:
        if f.trigger not in rule.triggers:
            continue
        scoped_out = rule.scoped and instructed in rule.kinds
        for cand in _PRODUCERS[rule.produce](f):
            if cand.kind not in rule.kinds:
                raise RulesError(f"rule {rule.produce} produced {cand.kind}")
            if cand.kind not in f.forbidden:
                (displaced if scoped_out else candidates).append(cand)

    # Group by (slot, sub), highest slot first, so a target listed by two rules
    # stays in the higher slot; a target appears once per kind in the whole plan.
    candidates.sort(key=lambda c: (SLOTS.index(c.slot), c.sub))  # stable
    seen = {(s.kind, s.target) for s in skipped}
    groups: dict[tuple[int, int], dict[str, list[Target]]] = {}
    for cand in candidates:
        targets = groups.setdefault((SLOTS.index(cand.slot), cand.sub), {}).setdefault(cand.kind, [])
        for t in cand.targets:
            if (cand.kind, t.name) not in seen:
                seen.add((cand.kind, t.name))
                targets.append(replace(t, origin=cand.origin))
    ordered: list[list[tuple[str, list[Target]]]] = []
    for group_key in sorted(groups):
        entries = [
            # Ranked targets first, smaller rank first; unranked keep input order.
            (kind, sorted(targets, key=lambda t: (t.key is None, t.key or 0)))
            for kind, targets in groups[group_key].items()
            if targets or kind not in PAID
        ]
        if entries:
            ordered.append(entries)

    # Reserve paid targets in rank order, hotspot order within a rank.
    zero = _zero_cap(f)
    remaining = _remaining(f)  # checked even under a zero cap
    left = Fraction(0) if zero else remaining
    # A zero cap reserves nothing, so it needs no estimates.
    estimate = {} if zero else _estimates(
        ctx, (kind for entries in ordered for kind, targets in entries
              if kind in PAID and targets))
    exhausted = zero
    backlog: list[BacklogEntry] = []
    unjudged: list[str] = []
    kept: set[tuple[int, str, str]] = set()
    for i, entries in enumerate(ordered):
        paid = sorted(
            (t.key is None, t.key or 0, j, n, kind, t.name, t.origin)
            for j, (kind, targets) in enumerate(entries) if kind in PAID
            for n, t in enumerate(targets)
        )
        for *_, kind, name, origin in paid:
            if not exhausted and estimate[kind] <= left:
                cost = estimate[kind]
                left -= cost
                kept.add((i, kind, name))
                continue
            exhausted = True  # nothing lower is reserved ahead of this one
            if kind == "triage":  # unjudged failures stay failed, not backlogged (README Q9)
                unjudged.append(name)
            else:
                backlog.append(BacklogEntry(name, kind, "cap" if zero else "budget", origin))

    # First-adoption targets an instruction left out of this run's scope.
    for cand in displaced:
        for t in sorted(cand.targets, key=lambda t: (t.key is None, t.key or 0)):
            if (cand.kind, t.name) not in seen:
                seen.add((cand.kind, t.name))
                backlog.append(BacklogEntry(t.name, cand.kind, "instruction-scope", cand.origin))

    ranks: list[Rank] = []
    rank = 0
    for i, entries in enumerate(ordered):
        rows = []
        for kind, targets in entries:
            shown = [t for t in targets if kind not in PAID or (i, kind, t.name) in kept]
            names = tuple(t.name for t in shown)
            origins = tuple((t.name, t.origin) for t in shown if t.origin is not None)
            if names or kind not in PAID:
                rows.append((kind, names, origins))
        if rows:
            rank += 1
            ranks += [Rank(rank, kind, names, kind not in OPTIONAL, origins)
                      for kind, names, origins in rows]
    rejected = f.instruction[2] if f.instruction and f.instruction[0] == "rejected" else None
    return AllowedPlan(
        ranks=ranks, forbidden=f.forbidden, backlog=backlog, skipped=skipped,
        unjudged=unjudged, rejected_instruction=rejected, budget_left=left,
    )
