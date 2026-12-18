"""Decision records (판단 기록) and their index on the records ref.

One md file per decision on ``refs/heads/agentic-bbtg/records`` (configurable via
``records.refs.records``), at ``decisions/<YYYY-MM-DD>/<run-id>-<seq>-<kind>.md``:
YAML front matter (schema ``decision-record``) for sorting and filtering, then a
body of five fixed sections in this order: 배경, 맥락, 근거, 판단 결과, 기각한 대안과
이유. ``<YYYY-MM-DD>`` is the date of ``created_at`` in its own offset, as in the
spec example (21:40+09:00 on 12-17 -> ``2026-12-17``).

The record and the updated ``decisions/index.json`` are written in one commit
through ``RefStore.update``, so concurrent runs cannot leave the index without one
of their records: a writer that lost the compare-and-swap race re-reads, takes the
next free seq and rebuilds its index entry on top of the winner's commit.

``seq`` is per run, at least three digits, and comes from the files already on the
ref for that run id (every date), so a resumed run continues where it stopped.

``confidence`` is never passed in: the writer computes it with ``confidence_from``
from the record's ``EvidenceStats`` and kind, under the ``ConfidencePolicy`` it was
given once from the config (``triage.confidence``). ``llm_confidence`` is what the
agent said; it is written and indexed for display and plays no part in ``confidence``.

Records are append-only for ``RecordWriter``: it never rewrites a record, and its
index update reuses the cached ``index.json`` entries whenever the set of record
paths is unchanged. Anything that edits a record in place (e.g. the receiver setting
``approval`` to human-approved/-rejected, spec 114) must call ``rebuild_index``
afterwards, which re-reads every record; otherwise the edited record's index entry
stays stale.

Writes are fail-closed: any failure raises ``RecordWriteError`` and callers must
stop rather than carry on without the record.
"""

from __future__ import annotations

import dataclasses
import json
import math
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Mapping

import yaml

from agentic_bbtg import schemas
from agentic_bbtg.gitstore import GitStoreError, GitStoreOutcomeUnknown, RefStore

DECISIONS_DIR = "decisions"
INDEX_PATH = f"{DECISIONS_DIR}/index.json"
INDEX_VERSION = 1

# Body fields and their headings, in the order the spec fixes.
SECTION_TITLES = {
    "배경": "background",
    "맥락": "context",
    "근거": "evidence",
    "판단 결과": "outcome",
    "기각한 대안과 이유": "rejected",
}

KINDS: tuple[str, ...] = tuple(schemas.load("decision-record")["properties"]["kind"]["enum"])

_RUN_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,199}$")
_RECORD_PATH = re.compile(
    rf"^{DECISIONS_DIR}/(\d{{4}}-\d{{2}}-\d{{2}})/(.+)-(\d{{3,}})-({'|'.join(map(re.escape, KINDS))})\.md$")
# Lines that would start a new h1/h2 heading (ATX or setext) or a front matter fence.
_STRUCTURE_LINE = re.compile(r"^ {0,3}(#{1,2}(\s|$)|-{3,}\s*$|={3,}\s*$)", re.MULTILINE)


class RecordWriteError(RuntimeError):
    """A decision record could not be written; the caller must stop (fail-closed).

    ``maybe_written`` is True when a push failed and whether it landed is unknown.
    """

    def __init__(self, message: str, maybe_written: bool = False):
        super().__init__(message)
        self.maybe_written = maybe_written


# --------------------------------------------------------------- confidence
STRONG_BASIS = frozenset({"contract", "marker", "human"})
"""Contract diff, spec-change marker, human confirmation (E8)."""
PR_DESCRIPTION = "pr-description"
OBSERVED = "observed"
"""The actual response only: "what comes out now is right"."""
CODE = "code"
"""Decided by deterministic code alone; no LLM judgment and no expected value."""
BASIS_KINDS = STRONG_BASIS | {PR_DESCRIPTION, OBSERVED, CODE}

DETERMINISTIC_KINDS = frozenset({"guardrail-block", "cap-reached", "config-change"})
"""Kinds the spec has decided by code alone, so a code-only basis is certain:
guardrail-block (a denied agent tool request or failed pre-run check, spec 4(c)),
cap-reached (a budget cap stopped the run, spec cap table) and config-change (an
ignored override or an approval-mode switch, spec 114/536). Every other kind
involves an LLM judgment or choice (action-select: the LLM orders and scopes the
table's candidates; triage kinds: the blind judgment) and follows the normal rule."""

HUMAN_ROLES = ("confirmer", "author")
"""Who gave a ``human`` (E8) confirmation: a configured confirmer other than the PR
author, or the PR author alone (``role: author``, spec 634)."""

WILSON_Z = 1.96  # 95%


def wilson_lower(hits: int, samples: int, z: float = WILSON_Z) -> float:
    """Lower bound of the Wilson score interval for ``hits`` out of ``samples``."""
    if samples <= 0:
        return 0.0
    p = hits / samples
    z2 = z * z
    centre = p + z2 / (2 * samples)
    margin = z * math.sqrt(p * (1 - p) / samples + z2 / (4 * samples * samples))
    return (centre - margin) / (1 + z2 / samples)


def _no_subclass(cls: type) -> None:
    raise TypeError(f"{cls.__mro__[1].__name__} cannot be subclassed")


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


@dataclass(frozen=True)
class ConfidencePolicy:
    """``triage.confidence.*`` from the merged config, bound once per writer.

    ``high_floor``: the bundle's Wilson 95% lower bound must reach it (0 < x <= 1).
    ``min_samples``: fewer samples never give high (int >= 1). The thresholds are
    not taken from records, so no caller can lower them for one decision.
    """

    high_floor: float
    min_samples: int

    def __init_subclass__(cls, **kw: Any) -> None:
        _no_subclass(cls)

    def __post_init__(self) -> None:
        if not _is_number(self.high_floor) or not math.isfinite(self.high_floor):
            raise TypeError("high_floor must be a number")
        if not 0.0 < self.high_floor <= 1.0:
            raise ValueError("high_floor must be within (0, 1]")
        if not isinstance(self.min_samples, int) or isinstance(self.min_samples, bool):
            raise TypeError("min_samples must be an int")
        if self.min_samples < 1:
            raise ValueError("min_samples must be at least 1")

    @classmethod
    def from_config(cls, config: Any) -> ConfidencePolicy:
        """From the merged config (``LoadedConfig`` or its ``values`` dict).

        Missing keys fail closed (``ValueError``); the merged config always has them
        from defaults.yaml.
        """
        values = config if isinstance(config, Mapping) else getattr(config, "values", None)
        try:
            section = values["triage"]["confidence"]
            high_floor, min_samples = section["high_floor"], section["min_samples"]
        except (KeyError, TypeError) as exc:
            raise ValueError(f"config has no usable triage.confidence: {exc!r}") from exc
        return cls(high_floor=high_floor, min_samples=min_samples)


@dataclass(frozen=True)
class EvidenceStats:
    """What ``confidence_from`` looks at, per decision.

    ``basis``: kinds of ground for the result (``BASIS_KINDS``). ``human_role``:
    with ``human`` in ``basis`` (and only then), who confirmed (``HUMAN_ROLES``).
    ``candidates``: how many candidates the rule/judgment table left. ``two_keys``:
    the blind LLM judgment matched the table's candidate (True), differed (False),
    or there was none (None). ``hits``/``samples``: the hit record of this bundle
    (judgment kind x basis kind) from human confirmations and targets with known
    answers. Thresholds are not here: see ``ConfidencePolicy``.
    """

    basis: frozenset[str]
    candidates: int
    two_keys: bool | None = None
    hits: int = 0
    samples: int = 0
    human_role: str | None = None

    def __init_subclass__(cls, **kw: Any) -> None:
        _no_subclass(cls)

    def __post_init__(self) -> None:
        if type(self.basis) is not frozenset:
            raise TypeError("basis must be a frozenset")
        unknown = self.basis - BASIS_KINDS
        if unknown:
            raise ValueError(f"unknown basis kinds: {sorted(unknown)}")
        if self.two_keys is not None and type(self.two_keys) is not bool:
            raise TypeError("two_keys must be True, False or None")
        for name in ("candidates", "hits", "samples"):
            value = getattr(self, name)
            if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                raise ValueError(f"{name} must be a non-negative int")
        if self.hits > self.samples:
            raise ValueError("hits cannot exceed samples")
        if ("human" in self.basis) != (self.human_role is not None):
            raise ValueError("human_role is required with a human basis and only then")
        if self.human_role is not None and self.human_role not in HUMAN_ROLES:
            raise ValueError(f"human_role must be one of {HUMAN_ROLES}")


def confidence_from(stats: EvidenceStats, kind: str, policy: ConfidencePolicy) -> str:
    """``high`` | ``medium`` | ``low`` by the spec's rule (원인 분석과 예상값 제시 절 3, 5).

    - low whenever the table left other than one candidate, or the only basis is
      the observed response (or there is none).
    - a code-only basis with one candidate is high for ``DETERMINISTIC_KINDS``; for
      any other kind it gets no special case and so ends low below.
    - a confirmation by a non-author confirmer replaces the two keys, also when
      the LLM disagreed: "사람 확인(E8)이 있으면 두 열쇠 대신 확인을 따른다" (spec 109,
      650) and "사람 확인이 있는 행(3·4행)은 LLM이 바꿀 수 없다" (spec 600). An
      author-only confirmation counts as human (strong) basis, since the author's
      confirmation is accepted as evidence, but "판정 표 3행의 '사람 확인 우선'은
      작성자가 아닌 확인자에게만 적용한다" (spec 634): it still needs the two keys.
    - otherwise low when the two keys disagree.
    - high: a strong basis, the keys agree (or a confirmer stands in), and the
      bundle's Wilson 95% lower bound is at least ``policy.high_floor`` over at
      least ``policy.min_samples`` (>= 1) samples; zero samples never give high
      ("표본이 모일 때까지 high가 나오지 않는다", spec 608).
    - medium: that, but with too few samples or a lower bound under the floor; or
      the PR description as basis.
    - anything else is low.
    """
    if type(stats) is not EvidenceStats:
        raise TypeError("confidence_from takes EvidenceStats")
    if type(policy) is not ConfidencePolicy:
        raise TypeError("confidence_from takes a ConfidencePolicy")
    if kind not in KINDS:
        raise ValueError(f"unknown kind: {kind!r}")
    if stats.candidates != 1:
        return "low"
    basis = stats.basis
    if not basis or basis <= {OBSERVED}:
        return "low"
    if basis == {CODE} and kind in DETERMINISTIC_KINDS:
        return "high"
    confirmer = "human" in basis and stats.human_role == "confirmer"
    if stats.two_keys is False and not confirmer:
        return "low"
    if basis & STRONG_BASIS and (stats.two_keys is True or confirmer):
        if (stats.samples > 0 and stats.samples >= policy.min_samples
                and wilson_lower(stats.hits, stats.samples) >= policy.high_floor):
            return "high"
        return "medium"
    if PR_DESCRIPTION in basis:
        return "medium"
    return "low"


# ------------------------------------------------------------------ record
@dataclass(frozen=True)
class DecisionRecord:
    """Fields of the spec's front matter. ``confidence`` is derived, not a field:
    ``confidence_under(policy)`` computes it from ``evidence_stats`` and ``kind``.

    ``run_id`` and ``decision_id`` are assigned by ``RecordWriter``; ``created_at``
    defaults to the writer's clock and must carry an offset. Not subclassable, so
    the derivation cannot be overridden.
    """

    trigger: str
    requester: str
    repo: str
    commit: str
    kind: str
    result: str
    approval: str
    evidence_stats: EvidenceStats
    service: str | None = None
    llm_confidence: float | None = None
    predicted_expected: dict | None = None
    failure_signature: str | None = None
    confirmed_by: dict = field(default_factory=dict)
    evidence: list[str] = field(default_factory=list)
    context_cache: dict | None = None
    cost: dict | None = None
    iterations: int | None = None
    links: dict | None = None
    created_at: datetime | None = None
    run_id: str | None = None
    decision_id: str | None = None

    def __init_subclass__(cls, **kw: Any) -> None:
        _no_subclass(cls)

    def __post_init__(self) -> None:
        if type(self.evidence_stats) is not EvidenceStats:
            raise TypeError("evidence_stats must be EvidenceStats")
        # Spec 634: who confirmed decides whether the confirmation stands in
        # for the two keys, so the recorded confirmer and the role used for
        # confidence must be the same.
        human_role = self.evidence_stats.human_role
        recorded_role = (self.confirmed_by or {}).get("role")
        if human_role != recorded_role:
            raise ValueError(
                "confirmed_by.role must match evidence_stats.human_role "
                f"({recorded_role!r} != {human_role!r})")

    def confidence_under(self, policy: ConfidencePolicy) -> str:
        return confidence_from(self.evidence_stats, self.kind, policy)


@dataclass(frozen=True)
class Body:
    """The five body sections; each must have text and may not open a new h1/h2."""

    background: str
    context: str
    evidence: str
    outcome: str
    rejected: str

    def __post_init__(self) -> None:
        for title, name in SECTION_TITLES.items():
            text = getattr(self, name)
            if not isinstance(text, str) or not text.strip():
                raise ValueError(f"section {title!r} is empty")
            if _STRUCTURE_LINE.search(text):
                raise ValueError(f"section {title!r} contains a heading or fence line")


class _NoAliasDumper(yaml.SafeDumper):
    def ignore_aliases(self, data: Any) -> bool:
        return True


def _stamp(value: datetime) -> str:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("created_at must be timezone-aware")
    text = value.isoformat(timespec="seconds")
    return text[:-6] + "Z" if text.endswith("+00:00") else text


def front_matter(record: DecisionRecord, *, policy: ConfidencePolicy) -> dict:
    """The front matter dict, in the spec's field order, validated against the schema."""
    if type(record) is not DecisionRecord:
        raise TypeError("front_matter takes a DecisionRecord")
    if record.created_at is None:
        raise ValueError("created_at is not set")
    fm: dict[str, Any] = {
        "decision_id": record.decision_id,
        "run_id": record.run_id,
        "trigger": record.trigger,
        "requester": record.requester,
        "repo": record.repo,
    }
    if record.service is not None:
        fm["service"] = record.service
    fm.update(commit=record.commit, kind=record.kind, result=record.result,
              confidence=record.confidence_under(policy))
    optional_head = {"llm_confidence": record.llm_confidence,
                     "predicted_expected": record.predicted_expected,
                     "failure_signature": record.failure_signature}
    fm.update({k: v for k, v in optional_head.items() if v is not None})
    fm["confirmed_by"] = dict(record.confirmed_by)
    fm["approval"] = record.approval
    fm["evidence"] = list(record.evidence)
    optional_tail = {"context_cache": record.context_cache, "cost": record.cost,
                     "iterations": record.iterations, "links": record.links}
    fm.update({k: v for k, v in optional_tail.items() if v is not None})
    fm["created_at"] = _stamp(record.created_at)
    schemas.validate("decision-record", fm)
    return fm


def render(record: DecisionRecord, body: Body, *, policy: ConfidencePolicy) -> str:
    """The record as md: ``---`` front matter ``---`` then the five sections."""
    if type(body) is not Body:
        raise TypeError("render takes a Body")
    head = yaml.dump(front_matter(record, policy=policy), Dumper=_NoAliasDumper,
                     sort_keys=False, allow_unicode=True, default_flow_style=False)
    sections = "\n".join(f"## {title}\n\n{getattr(body, name).strip()}\n"
                         for title, name in SECTION_TITLES.items())
    return f"---\n{head}---\n\n{sections}"


def parse_front_matter(text: str) -> dict:
    """Front matter of a record md, validated against the schema."""
    if not text.startswith("---\n") or "\n---\n" not in text[3:]:
        raise ValueError("no front matter")
    head = text[4:].split("\n---\n", 1)[0]
    fm = yaml.safe_load(head)
    if not isinstance(fm, dict):
        raise ValueError("front matter is not a mapping")
    if isinstance(fm.get("created_at"), datetime):
        fm["created_at"] = _stamp(fm["created_at"])
    schemas.validate("decision-record", fm)
    return fm


# ------------------------------------------------------------------- index
def _entry(path: str, fm: dict) -> dict:
    cost = fm.get("cost") or {}
    return {
        "path": path,
        "decision_id": fm["decision_id"],
        "run_id": fm["run_id"],
        "date": fm["created_at"][:10],
        "created_at": fm["created_at"],
        "trigger": fm["trigger"],
        "requester": fm["requester"],
        "repo": fm["repo"],
        "service": fm.get("service"),
        "kind": fm["kind"],
        "result": fm["result"],
        "confidence": fm["confidence"],
        "llm_confidence": fm.get("llm_confidence"),
        "cost_usd": cost.get("usd"),
        "cost_credits": cost.get("credits"),
        "iterations": fm.get("iterations"),
        "approval": fm["approval"],
    }


def _sort_key(entry: dict) -> tuple:
    created = datetime.fromisoformat(entry["created_at"].replace("Z", "+00:00"))
    return (created.astimezone(timezone.utc), entry["path"])


def _record_paths(files: dict[str, bytes]) -> list[str]:
    return sorted(p for p in files if _RECORD_PATH.match(p))


def _read_entry(path: str, content: bytes) -> dict:
    fm = parse_front_matter(content.decode("utf-8"))
    date, run_id, seq, kind = _RECORD_PATH.match(path).groups()
    if (fm["run_id"], fm["kind"], fm["decision_id"]) != (run_id, kind, f"{date}-{run_id}-{seq}"):
        raise ValueError("path does not match decision_id, run_id or kind")
    return _entry(path, fm)


def _index_doc(entries: list[dict], invalid: list[dict]) -> dict:
    entries = sorted(entries, key=_sort_key)
    return {"version": INDEX_VERSION, "count": len(entries), "records": entries,
            "invalid": sorted(invalid, key=lambda e: e["path"])}


def _build_index(files: dict[str, bytes]) -> dict:
    entries, invalid = [], []
    for path in _record_paths(files):
        try:
            entries.append(_read_entry(path, files[path]))
        except (ValueError, UnicodeDecodeError, yaml.YAMLError) as exc:
            invalid.append({"path": path, "error": str(exc)[:200]})
    return _index_doc(entries, invalid)


def _current_index(files: dict[str, bytes]) -> dict | None:
    """The index on the ref if it lists exactly the record files there, else None.

    Only the path set is compared, not content: records are append-only for the
    writer, and in-place edits must be followed by ``rebuild_index``.
    """
    try:
        doc = json.loads(files[INDEX_PATH])
        entries, invalid = doc["records"], doc.get("invalid", [])
        indexed = [e["path"] for e in entries] + [e["path"] for e in invalid]
        _ = [_sort_key(e) for e in entries]
    except (KeyError, TypeError, ValueError, AttributeError):
        return None
    if doc.get("version") != INDEX_VERSION or sorted(indexed) != _record_paths(files):
        return None
    return doc


def _dump_index(doc: dict) -> bytes:
    return (json.dumps(doc, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def rebuild_index(store: RefStore, retries: int = 20) -> dict:
    """Recompute the index from every record on the ref and write it if it changed.

    Records that cannot be read are listed under ``invalid`` instead of failing the
    rebuild. Raises ``RecordWriteError`` when the ref cannot be read or written.
    """
    result: dict[str, dict] = {}

    def fn(snap):
        doc = _build_index(snap.files)
        result["index"] = doc
        data = _dump_index(doc)
        if snap.files.get(INDEX_PATH) == data or (not doc["records"] and not doc["invalid"]
                                                  and INDEX_PATH not in snap.files):
            return None
        return {INDEX_PATH: data}

    _guarded(lambda: store.update(fn, retries=retries, message="rebuild decision index"))
    return result["index"]


def _guarded(call: Callable[[], Any]) -> Any:
    try:
        return call()
    except GitStoreOutcomeUnknown as exc:
        raise RecordWriteError(f"records ref write outcome unknown: {exc}",
                               maybe_written=True) from exc
    except GitStoreError as exc:
        raise RecordWriteError(f"records ref unavailable: {exc}") from exc


# ------------------------------------------------------------------ writer
def check_run_id(run_id: str) -> str:
    if not isinstance(run_id, str) or not _RUN_ID.fullmatch(run_id) or ".." in run_id:
        raise ValueError(f"invalid run id: {run_id!r}")
    return run_id


class RecordWriter:
    """Writes one run's decision records to the records ref."""

    def __init__(self, store: RefStore, run_id: str, *, policy: ConfidencePolicy,
                 retries: int = 20, clock: Callable[[], datetime] | None = None):
        if type(policy) is not ConfidencePolicy:
            raise TypeError("policy must be a ConfidencePolicy (ConfidencePolicy.from_config)")
        self.policy = policy
        self.store = store
        self.run_id = check_run_id(run_id)
        self.retries = retries
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self._own = re.compile(
            rf"^{DECISIONS_DIR}/\d{{4}}-\d{{2}}-\d{{2}}/{re.escape(self.run_id)}-(\d{{3,}})-"
            rf"(?:{'|'.join(map(re.escape, KINDS))})\.md$")

    def _next_seq(self, files: dict[str, bytes]) -> int:
        seqs = [int(m.group(1)) for p in files if (m := self._own.match(p))]
        return max(seqs, default=0) + 1

    def write(self, record: DecisionRecord, body: Body) -> str:
        """Write ``record`` and the updated index in one commit; return the record's path.

        Raises ``ValueError`` (``SchemaError`` included) for an invalid record before
        anything is written, and ``RecordWriteError`` when the write fails.
        """
        if type(record) is not DecisionRecord or type(body) is not Body:
            raise TypeError("write takes a DecisionRecord and a Body")
        if record.kind not in KINDS:
            raise ValueError(f"unknown kind: {record.kind!r}")
        if record.run_id not in (None, self.run_id):
            raise ValueError(f"record run_id {record.run_id!r} is not this run's")
        if record.decision_id is not None:
            raise ValueError("decision_id is assigned by the writer")
        created = record.created_at if record.created_at is not None else self.clock()
        _stamp(created)  # rejects naive times
        date = created.date().isoformat()

        def at(seq: int) -> tuple[str, DecisionRecord]:
            rec = dataclasses.replace(record, created_at=created, run_id=self.run_id,
                                      decision_id=f"{date}-{self.run_id}-{seq:03d}")
            return f"{DECISIONS_DIR}/{date}/{self.run_id}-{seq:03d}-{record.kind}.md", rec

        render(at(1)[1], body, policy=self.policy)  # validate before any I/O
        written: dict[str, str] = {}

        def fn(snap):
            path, rec = at(self._next_seq(snap.files))
            doc = _current_index(snap.files) or _build_index(snap.files)
            entries = [e for e in doc["records"] if e["path"] != path]
            entries.append(_entry(path, front_matter(rec, policy=self.policy)))
            written["path"] = path
            return {path: render(rec, body, policy=self.policy).encode("utf-8"),
                    INDEX_PATH: _dump_index(_index_doc(entries, doc["invalid"]))}

        _guarded(lambda: self.store.update(
            fn, retries=self.retries, message=f"record {self.run_id} {record.kind}"))
        return written["path"]
