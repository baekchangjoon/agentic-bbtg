"""Decision records and index.json on the records ref (Task 6).

Every decision is one md file (YAML front matter + five fixed body sections) on
``refs/heads/agentic-bbtg/records``; the record and the updated ``index.json`` go
in one commit. ``confidence`` is derived by code from the evidence, never passed.
"""

from __future__ import annotations

import dataclasses
import functools
import json
import subprocess
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml

from agentic_bbtg import records, schemas
from agentic_bbtg.config.load import LoadedConfig, load_defaults
from agentic_bbtg.gitstore import GitStoreError, RefConflictError, RefStore
from agentic_bbtg.records import (
    INDEX_PATH,
    SECTION_TITLES,
    DETERMINISTIC_KINDS,
    Body,
    ConfidencePolicy,
    DecisionRecord,
    EvidenceStats,
    RecordWriteError,
    confidence_from,
    rebuild_index,
    wilson_lower,
)

REF = "agentic-bbtg/records"
KST = timezone(timedelta(hours=9))
T0 = datetime(2026, 12, 17, 21, 40, tzinfo=KST)
# Thresholds come once from the merged config (triage.confidence), never per record.
POLICY = ConfidencePolicy.from_config(load_defaults())
RecordWriter = functools.partial(records.RecordWriter, policy=POLICY)
render = functools.partial(records.render, policy=POLICY)
STRONG_OK = EvidenceStats(basis=frozenset({"contract"}), candidates=1, two_keys=True,
                          hits=40, samples=40)


def _store(remote: str, tmp_path: Path, name: str = "a") -> RefStore:
    return RefStore(remote, REF, tmp_path / f"w-{name}", jitter_ms=5)


def _record(**kw) -> DecisionRecord:
    base = dict(
        trigger="pr", requester="member", repo="example-msa", service="order-service",
        commit="3f2a9c1", kind="failure-triage", result="regenerate", approval="auto",
        evidence_stats=EvidenceStats(basis=frozenset({"pr-description"}), candidates=1,
                                     two_keys=True),
        llm_confidence=0.8,
        predicted_expected={"assertion": "$.status", "value": "REFUND_PENDING"},
        failure_signature="9b1e",
        evidence=["E1", "E3", "E5"],
        context_cache={"test-env": "hit", "hotspot": "refresh"},
        cost={"usd": 0.41, "credits": 3.2},
        iterations=2,
        links={"pr": "", "jira": "", "run": ""},
        created_at=T0,
    )
    base.update(kw)
    return DecisionRecord(**base)


def _body(**kw) -> Body:
    base = dict(background="PR #12 트리거", context="commit 3f2a9c1, OrderService 변경",
                evidence="E1 항상 실패, E3 교집합, E5 PR 설명", outcome="재생성",
                rejected="Jira 버그: PR 설명이 상태 변경을 밝힘")
    base.update(kw)
    return Body(**base)


def _split(text: str) -> tuple[dict, str]:
    assert text.startswith("---\n")
    head, body = text[4:].split("\n---\n", 1)
    return yaml.safe_load(head), body


def _remote_files(remote: str, tmp_path: Path) -> dict[str, bytes]:
    return _store(remote, tmp_path, "reader").read().files


# ------------------------------------------------------------------ paths
def test_path_rule_and_decision_id(bare_remote, tmp_path):
    path = RecordWriter(_store(bare_remote, tmp_path), "r0142").write(_record(), _body())
    assert path == "decisions/2026-12-17/r0142-001-failure-triage.md"
    fm, _ = _split(_remote_files(bare_remote, tmp_path)[path].decode())
    assert fm["decision_id"] == "2026-12-17-r0142-001"
    assert fm["run_id"] == "r0142"


def test_seq_increments_within_run(bare_remote, tmp_path):
    w = RecordWriter(_store(bare_remote, tmp_path), "r1")
    paths = [w.write(_record(kind=k), _body()) for k in ("action-select", "generate", "generate")]
    assert [p.rsplit("/", 1)[1] for p in paths] == [
        "r1-001-action-select.md", "r1-002-generate.md", "r1-003-generate.md"]


def test_seq_resumes_from_ref_not_memory(bare_remote, tmp_path):
    RecordWriter(_store(bare_remote, tmp_path, "a"), "r1").write(_record(), _body())
    RecordWriter(_store(bare_remote, tmp_path, "a"), "r1").write(_record(), _body())
    # A resumed run: new process, new object store, same run id.
    path = RecordWriter(_store(bare_remote, tmp_path, "b"), "r1").write(_record(), _body())
    assert path.endswith("/r1-003-failure-triage.md")


def test_seq_counts_across_dates(bare_remote, tmp_path):
    w = RecordWriter(_store(bare_remote, tmp_path), "r1")
    w.write(_record(created_at=T0), _body())
    path = w.write(_record(created_at=T0 + timedelta(hours=3)), _body())
    assert path == "decisions/2026-12-18/r1-002-failure-triage.md"


def test_other_run_with_prefixed_id_not_counted(bare_remote, tmp_path):
    store = _store(bare_remote, tmp_path)
    RecordWriter(store, "r1-005").write(_record(), _body())
    RecordWriter(store, "r1-005").write(_record(), _body())
    assert RecordWriter(store, "r1").write(_record(), _body()).endswith("/r1-001-failure-triage.md")


@pytest.mark.parametrize("run_id", ["", "../x", "a/b", "a\\b", "a..b", "..", ".hidden",
                                    "a\nb", "a\x00b", "a b", "x" * 201,
                                    "r1\n"])  # trailing newline: fullmatch, not match+$
def test_unsafe_run_id_rejected(bare_remote, tmp_path, run_id):
    with pytest.raises(ValueError):
        RecordWriter(_store(bare_remote, tmp_path), run_id)


@pytest.mark.parametrize("kind", ["../../evil", "generate/x", "foo", "generate\n"])
def test_unsafe_or_unknown_kind_rejected_before_write(bare_remote, tmp_path, kind):
    with pytest.raises(ValueError):
        RecordWriter(_store(bare_remote, tmp_path), "r1").write(_record(kind=kind), _body())
    assert _remote_files(bare_remote, tmp_path) == {}


def test_naive_created_at_rejected(bare_remote, tmp_path):
    with pytest.raises(ValueError):
        RecordWriter(_store(bare_remote, tmp_path), "r1").write(
            _record(created_at=datetime(2026, 12, 17, 21, 40)), _body())


def test_created_at_defaults_to_clock(bare_remote, tmp_path):
    now = datetime(2026, 12, 18, 1, 2, 3, tzinfo=timezone.utc)
    w = RecordWriter(_store(bare_remote, tmp_path), "r1", clock=lambda: now)
    path = w.write(_record(created_at=None), _body())
    assert path.startswith("decisions/2026-12-18/")
    fm, _ = _split(_remote_files(bare_remote, tmp_path)[path].decode())
    assert fm["created_at"] == "2026-12-18T01:02:03Z"


def test_caller_cannot_choose_ids(bare_remote, tmp_path):
    w = RecordWriter(_store(bare_remote, tmp_path), "r1")
    with pytest.raises(ValueError):
        w.write(_record(run_id="r2"), _body())
    with pytest.raises(ValueError):
        w.write(_record(decision_id="2026-12-17-r1-999"), _body())


# ------------------------------------------------------------ front matter
def test_front_matter_matches_schema_and_spec_fields(bare_remote, tmp_path):
    path = RecordWriter(_store(bare_remote, tmp_path), "r0142").write(_record(), _body())
    fm, _ = _split(_remote_files(bare_remote, tmp_path)[path].decode())
    schemas.validate("decision-record", fm)
    spec = yaml.safe_load(Path("tests/fixtures/spec_examples/decision-record.yaml").read_text())
    assert set(fm) == set(spec)  # every field of the spec example is written
    assert fm["confirmed_by"] == {}
    assert fm["created_at"] == "2026-12-17T21:40:00+09:00"


def test_optional_fields_omitted_when_unset(bare_remote, tmp_path):
    rec = DecisionRecord(trigger="manual", requester="instructor", repo="example", commit="abc",
                         kind="guardrail-block", result="denied: write outside snapshot",
                         approval="auto",
                         evidence_stats=EvidenceStats(basis=frozenset({"code"}), candidates=1),
                         created_at=T0)
    path = RecordWriter(_store(bare_remote, tmp_path), "r1").write(rec, _body())
    fm, _ = _split(_remote_files(bare_remote, tmp_path)[path].decode())
    schemas.validate("decision-record", fm)
    assert "llm_confidence" not in fm and "service" not in fm
    assert fm["confidence"] == "high"


def test_schema_invalid_record_rejected_before_write(bare_remote, tmp_path):
    with pytest.raises(schemas.SchemaError):
        RecordWriter(_store(bare_remote, tmp_path), "r1").write(
            _record(evidence=["E9"]), _body())
    assert _remote_files(bare_remote, tmp_path) == {}


# -------------------------------------------------------------------- body
def test_body_has_five_sections_in_order(bare_remote, tmp_path):
    path = RecordWriter(_store(bare_remote, tmp_path), "r1").write(_record(), _body())
    _, body = _split(_remote_files(bare_remote, tmp_path)[path].decode())
    headings = [line[3:] for line in body.splitlines() if line.startswith("## ")]
    assert headings == ["배경", "맥락", "근거", "판단 결과", "기각한 대안과 이유"]
    assert list(SECTION_TITLES) == headings
    assert "PR #12 트리거" in body.split("## 맥락")[0]


@pytest.mark.parametrize("field", ["background", "context", "evidence", "outcome", "rejected"])
@pytest.mark.parametrize("value", ["", "   \n\t"])
def test_empty_section_rejected(bare_remote, tmp_path, field, value):
    with pytest.raises(ValueError):
        RecordWriter(_store(bare_remote, tmp_path), "r1").write(_record(), _body(**{field: value}))
    assert _remote_files(bare_remote, tmp_path) == {}


@pytest.mark.parametrize("text", ["ok\n## 판단 결과\nfake", "# title", "---\nx: 1"])
def test_section_cannot_forge_structure(text):
    with pytest.raises(ValueError):
        _body(evidence=text)


def test_render_round_trip():
    rec = dataclasses.replace(_record(), run_id="r1", decision_id="2026-12-17-r1-001")
    fm, body = _split(render(rec, _body()))
    assert fm["kind"] == "failure-triage"
    assert body.count("## ") == 5


# -------------------------------------------------------------- confidence
def test_confidence_cannot_be_passed_by_caller():
    with pytest.raises(TypeError):
        _record(confidence="high")
    with pytest.raises(TypeError):
        dataclasses.replace(_record(), confidence="high")
    with pytest.raises(AttributeError):
        _record().confidence = "high"


def test_written_confidence_comes_from_evidence(bare_remote, tmp_path):
    path = RecordWriter(_store(bare_remote, tmp_path), "r1").write(
        _record(evidence_stats=EvidenceStats(basis=frozenset({"observed"}), candidates=1,
                                             two_keys=True)), _body())
    fm, _ = _split(_remote_files(bare_remote, tmp_path)[path].decode())
    assert fm["confidence"] == "low"


def test_evidence_stats_must_be_typed(bare_remote, tmp_path):
    with pytest.raises(TypeError):
        _record(evidence_stats={"basis": ["human"], "candidates": 1, "human_role": "confirmer"})


def test_llm_confidence_is_display_only(bare_remote, tmp_path):
    stats = EvidenceStats(basis=frozenset({"pr-description"}), candidates=1, two_keys=True)
    low_said = _record(evidence_stats=stats, llm_confidence=0.05)
    high_said = _record(evidence_stats=stats, llm_confidence=0.99)
    assert (low_said.confidence_under(POLICY) == high_said.confidence_under(POLICY)
            == "medium")
    w = RecordWriter(_store(bare_remote, tmp_path), "r1")
    w.write(high_said, _body())
    index = json.loads(_remote_files(bare_remote, tmp_path)[INDEX_PATH])
    assert index["records"][0]["llm_confidence"] == 0.99
    assert index["records"][0]["confidence"] == "medium"


def test_policy_comes_from_config_defaults():
    assert POLICY == ConfidencePolicy(high_floor=0.90, min_samples=30)
    values = load_defaults()
    values["triage"]["confidence"] = {"high_floor": 0.7, "min_samples": 50}
    assert ConfidencePolicy.from_config(values) == ConfidencePolicy(0.7, 50)
    loaded = LoadedConfig(values=values)
    assert ConfidencePolicy.from_config(loaded) == ConfidencePolicy(0.7, 50)


@pytest.mark.parametrize("values", [
    {}, {"triage": {}}, {"triage": {"confidence": {"high_floor": 0.9}}},
    {"triage": {"confidence": {"min_samples": 30}}},
])
def test_policy_missing_keys_fail_closed(values):
    with pytest.raises(ValueError):
        ConfidencePolicy.from_config(values)


@pytest.mark.parametrize("kw", [
    dict(high_floor=True, min_samples=30), dict(high_floor=0.9, min_samples=True),
    dict(high_floor=0.0, min_samples=30), dict(high_floor=-0.1, min_samples=30),
    dict(high_floor=1.01, min_samples=30), dict(high_floor=float("nan"), min_samples=30),
    dict(high_floor="0.9", min_samples=30), dict(high_floor=0.9, min_samples=0),
    dict(high_floor=0.9, min_samples=-1), dict(high_floor=0.9, min_samples=30.0),
])
def test_policy_validated(kw):
    with pytest.raises((ValueError, TypeError)):
        ConfidencePolicy(**kw)


def test_thresholds_are_not_per_record():
    for name in ("high_floor", "min_samples"):
        with pytest.raises(TypeError):
            EvidenceStats(basis=frozenset({"contract"}), candidates=1, two_keys=True,
                          **{name: 0})


def test_zero_samples_never_high():
    for policy in (POLICY, ConfidencePolicy(high_floor=1e-9, min_samples=1)):
        for basis in ({"contract"}, {"marker"}, {"human"}):
            stats = EvidenceStats(basis=frozenset(basis), candidates=1, two_keys=True,
                                  hits=0, samples=0,
                                  human_role="confirmer" if basis == {"human"} else None)
            assert confidence_from(stats, "failure-triage", policy) != "high"
    # 0 of 1 hit is no evidence of accuracy either
    stats = dataclasses.replace(STRONG_OK, hits=0, samples=1)
    assert confidence_from(stats, "failure-triage", ConfidencePolicy(1e-9, 1)) != "high"


HUMAN_OK = EvidenceStats(basis=frozenset({"human"}), candidates=1, hits=40, samples=40,
                         human_role="confirmer")
AUTHOR = dataclasses.replace(HUMAN_OK, human_role="author")


@pytest.mark.parametrize("stats,expected", [
    # high: one candidate, two keys agree, strong basis, Wilson lower >= 0.90, n >= 30
    (STRONG_OK, "high"),
    (dataclasses.replace(STRONG_OK, basis=frozenset({"marker"})), "high"),
    # a non-author human confirmation (E8) replaces the two keys (spec 600, 650)...
    (HUMAN_OK, "high"),
    # ...also when the LLM disagrees: it cannot change a human-confirmed row (spec 600)
    (dataclasses.replace(HUMAN_OK, two_keys=False), "high"),
    (dataclasses.replace(HUMAN_OK, two_keys=False, basis=frozenset({"human", "observed"})),
     "high"),
    (dataclasses.replace(HUMAN_OK, two_keys=False, hits=10, samples=10), "medium"),
    # author-only confirmation is a human basis but does not stand in for the keys (634)
    (AUTHOR, "low"),
    (dataclasses.replace(AUTHOR, two_keys=False), "low"),
    (dataclasses.replace(AUTHOR, two_keys=True), "high"),
    (dataclasses.replace(AUTHOR, two_keys=True, hits=10, samples=10), "medium"),
    (dataclasses.replace(AUTHOR, two_keys=False, basis=frozenset({"human", "contract"})), "low"),
    # sample count is the only thing short -> medium
    (dataclasses.replace(STRONG_OK, hits=10, samples=10), "medium"),
    (dataclasses.replace(STRONG_OK, hits=0, samples=0), "medium"),
    # 30/30 hits: Wilson lower bound 0.886 < 0.90 -> medium
    (dataclasses.replace(STRONG_OK, hits=30, samples=30), "medium"),
    # bundle's lower bound fell below the floor -> medium
    (dataclasses.replace(STRONG_OK, hits=80, samples=100), "medium"),
    # PR description as basis -> medium
    (EvidenceStats(basis=frozenset({"pr-description"}), candidates=1, two_keys=True), "medium"),
    (EvidenceStats(basis=frozenset({"pr-description", "observed"}), candidates=1), "medium"),
    # observed only -> always low, even with a perfect bundle
    (EvidenceStats(basis=frozenset({"observed"}), candidates=1, two_keys=True,
                   hits=100, samples=100), "low"),
    # two or more candidates -> always low
    (dataclasses.replace(STRONG_OK, candidates=2), "low"),
    (dataclasses.replace(HUMAN_OK, candidates=2), "low"),
    # keys disagree -> low
    (dataclasses.replace(STRONG_OK, two_keys=False), "low"),
    # strong basis but no blind judgment and no human -> low
    (dataclasses.replace(STRONG_OK, two_keys=None), "low"),
    (EvidenceStats(basis=frozenset(), candidates=1, two_keys=True), "low"),
    # code-only basis for a judgment kind: normal rule -> low, never high
    (EvidenceStats(basis=frozenset({"code"}), candidates=1), "low"),
    (EvidenceStats(basis=frozenset({"code"}), candidates=1, two_keys=True,
                   hits=100, samples=100), "low"),
])
def test_confidence_rules(stats, expected):
    assert confidence_from(stats, "failure-triage", POLICY) == expected


def test_deterministic_kinds_listed_explicitly():
    assert DETERMINISTIC_KINDS == frozenset({"guardrail-block", "cap-reached", "config-change"})
    assert DETERMINISTIC_KINDS <= set(records.KINDS)


@pytest.mark.parametrize("kind", sorted(records.KINDS))
def test_code_only_basis_high_only_for_deterministic_kinds(kind):
    one = EvidenceStats(basis=frozenset({"code"}), candidates=1)
    expected = "high" if kind in DETERMINISTIC_KINDS else "low"
    assert confidence_from(one, kind, POLICY) == expected
    three = EvidenceStats(basis=frozenset({"code"}), candidates=3)
    assert confidence_from(three, kind, POLICY) == "low"


def test_code_basis_on_triage_record_is_not_high(bare_remote, tmp_path):
    rec = _record(kind="failure-triage",
                  evidence_stats=EvidenceStats(basis=frozenset({"code"}), candidates=1))
    path = RecordWriter(_store(bare_remote, tmp_path), "r1").write(rec, _body())
    fm, _ = _split(_remote_files(bare_remote, tmp_path)[path].decode())
    assert fm["confidence"] == "low"


def test_confidence_respects_configured_floor():
    stats = dataclasses.replace(STRONG_OK, hits=80, samples=100)
    assert confidence_from(stats, "failure-triage", ConfidencePolicy(0.70, 30)) == "high"
    stats = dataclasses.replace(STRONG_OK, hits=40, samples=40)
    assert confidence_from(stats, "failure-triage", ConfidencePolicy(0.90, 50)) == "medium"


def test_writer_uses_its_bound_policy(bare_remote, tmp_path):
    stats = dataclasses.replace(STRONG_OK, hits=80, samples=100)
    lax = records.RecordWriter(_store(bare_remote, tmp_path), "r1",
                               policy=ConfidencePolicy(0.70, 30))
    path = lax.write(_record(evidence_stats=stats), _body())
    fm, _ = _split(_remote_files(bare_remote, tmp_path)[path].decode())
    assert fm["confidence"] == "high"
    path = RecordWriter(_store(bare_remote, tmp_path, "b"), "r2").write(
        _record(evidence_stats=stats), _body())
    fm, _ = _split(_remote_files(bare_remote, tmp_path)[path].decode())
    assert fm["confidence"] == "medium"


def test_writer_requires_a_policy(bare_remote, tmp_path):
    with pytest.raises(TypeError):
        records.RecordWriter(_store(bare_remote, tmp_path), "r1")
    with pytest.raises(TypeError):
        records.RecordWriter(_store(bare_remote, tmp_path), "r1",
                             policy={"high_floor": 0.9, "min_samples": 30})


@pytest.mark.parametrize("kw", [dict(basis=frozenset({"vibes"})), dict(candidates=-1),
                                dict(hits=5, samples=4), dict(basis=["contract"]),
                                dict(candidates=True), dict(hits=True, samples=1),
                                dict(two_keys=1), dict(two_keys="yes"),
                                # human basis needs its role, and a role needs the basis
                                dict(basis=frozenset({"human"})),
                                dict(human_role="author"),
                                dict(basis=frozenset({"human"}), human_role="boss")])
def test_evidence_stats_validated(kw):
    with pytest.raises((ValueError, TypeError)):
        dataclasses.replace(STRONG_OK, **kw)


def test_subclasses_cannot_override_confidence():
    for cls in (DecisionRecord, EvidenceStats, ConfidencePolicy):
        with pytest.raises(TypeError):
            type("Sub", (cls,), {"confidence_under": lambda self, p: "high"})


def test_writer_and_confidence_reject_lookalikes(bare_remote, tmp_path):
    fake_stats = type("S", (), {"basis": frozenset({"code"}), "candidates": 1})()
    with pytest.raises(TypeError):
        confidence_from(fake_stats, "failure-triage", POLICY)
    with pytest.raises(ValueError):
        confidence_from(STRONG_OK, "not-a-kind", POLICY)
    with pytest.raises(TypeError):
        RecordWriter(_store(bare_remote, tmp_path), "r1").write(
            type("R", (), {"kind": "failure-triage"})(), _body())


def test_wilson_lower():
    assert wilson_lower(0, 0) == 0.0
    assert wilson_lower(30, 30) == pytest.approx(0.8865, abs=1e-4)
    assert wilson_lower(40, 40) == pytest.approx(0.9124, abs=1e-4)


# ------------------------------------------------------------------- index
def test_index_has_sort_fields_for_every_record(bare_remote, tmp_path):
    w = RecordWriter(_store(bare_remote, tmp_path), "r1")
    w.write(_record(kind="action-select", result="generate", cost={"usd": 1.5}), _body())
    w.write(_record(service=None, iterations=None, cost={}), _body())
    files = _remote_files(bare_remote, tmp_path)
    index = json.loads(files[INDEX_PATH])
    assert index["count"] == 2
    paths = sorted(p for p in files if p.endswith(".md"))
    assert [e["path"] for e in index["records"]] == paths
    first, second = index["records"]
    for key in ("date", "kind", "result", "confidence", "cost_usd", "cost_credits",
                "iterations", "service", "approval", "created_at", "decision_id", "run_id"):
        assert key in first and key in second
    assert first["date"] == "2026-12-17" and first["kind"] == "action-select"
    assert first["result"] == "generate" and first["cost_usd"] == 1.5
    assert first["cost_credits"] is None and first["service"] == "order-service"
    assert second["service"] is None and second["iterations"] is None
    assert second["approval"] == "auto" and second["confidence"] == "medium"


def test_record_and_index_in_one_commit(bare_remote, tmp_path):
    store = _store(bare_remote, tmp_path)
    RecordWriter(store, "r1").write(_record(), _body())
    log = subprocess.run(["git", "-C", bare_remote, "log", "--format=%H", f"refs/heads/{REF}"],
                         capture_output=True, text=True, check=True).stdout.split()
    assert len(log) == 1
    names = subprocess.run(["git", "-C", bare_remote, "show", "--name-only", "--format=",
                            log[0]], capture_output=True, text=True, check=True).stdout.split()
    assert sorted(names) == sorted([INDEX_PATH, "decisions/2026-12-17/r1-001-failure-triage.md"])


def test_concurrent_runs_all_in_index(bare_remote, tmp_path):
    errors: list[BaseException] = []
    written: list[str] = []
    lock = threading.Lock()

    def run(name: str) -> None:
        try:
            w = RecordWriter(_store(bare_remote, tmp_path, name), name, retries=40)
            for _ in range(4):
                p = w.write(_record(), _body())
                with lock:
                    written.append(p)
        except BaseException as exc:  # pragma: no cover - surfaced below
            errors.append(exc)

    threads = [threading.Thread(target=run, args=(f"run{i}",)) for i in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    files = _remote_files(bare_remote, tmp_path)
    index = json.loads(files[INDEX_PATH])
    assert sorted(e["path"] for e in index["records"]) == sorted(written)
    assert len(set(written)) == 12
    assert sorted(p for p in files if p.endswith(".md")) == sorted(written)


def test_concurrent_writers_same_run_get_distinct_seq(bare_remote, tmp_path):
    written: list[str] = []
    lock = threading.Lock()

    def run(name: str) -> None:
        w = RecordWriter(_store(bare_remote, tmp_path, name), "shared", retries=40)
        for _ in range(3):
            p = w.write(_record(), _body())
            with lock:
                written.append(p)

    threads = [threading.Thread(target=run, args=(f"w{i}",)) for i in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    seqs = sorted(p.rsplit("/", 1)[1] for p in written)
    assert seqs == [f"shared-{n:03d}-failure-triage.md" for n in range(1, 7)]


def test_index_self_heals_when_out_of_sync(bare_remote, tmp_path):
    store = _store(bare_remote, tmp_path)
    w = RecordWriter(store, "r1")
    first = w.write(_record(), _body())
    store.update(lambda s: {INDEX_PATH: b'{"version": 1, "count": 0, "records": []}'})
    second = w.write(_record(), _body())
    index = json.loads(_remote_files(bare_remote, tmp_path)[INDEX_PATH])
    assert [e["path"] for e in index["records"]] == [first, second]


def test_rebuild_index_repairs(bare_remote, tmp_path):
    store = _store(bare_remote, tmp_path)
    w = RecordWriter(store, "r1")
    paths = [w.write(_record(created_at=T0 + timedelta(minutes=i)), _body()) for i in range(3)]
    store.update(lambda s: {INDEX_PATH: b"garbage"})
    index = rebuild_index(store)
    assert [e["path"] for e in index["records"]] == paths
    assert json.loads(_remote_files(bare_remote, tmp_path)[INDEX_PATH]) == index
    # Deleted index is rebuilt too.
    store.update(lambda s: {INDEX_PATH: None})
    assert rebuild_index(store) == index


def test_rebuild_index_reports_unreadable_records(bare_remote, tmp_path):
    store = _store(bare_remote, tmp_path)
    good = RecordWriter(store, "r1").write(_record(), _body())
    bad = "decisions/2026-12-17/r9-001-generate.md"
    store.update(lambda s: {bad: b"no front matter"})
    index = rebuild_index(store)
    assert [e["path"] for e in index["records"]] == [good]
    assert [e["path"] for e in index["invalid"]] == [bad]


def test_rebuild_index_on_empty_ref(bare_remote, tmp_path):
    assert rebuild_index(_store(bare_remote, tmp_path)) == {
        "version": 1, "count": 0, "records": [], "invalid": []}


def test_index_sorted_by_time_across_offsets(bare_remote, tmp_path):
    w = RecordWriter(_store(bare_remote, tmp_path), "r1")
    later_utc = w.write(_record(created_at=datetime(2026, 12, 17, 13, 0, tzinfo=timezone.utc)),
                        _body())
    # 21:40+09:00 is 12:40Z, earlier than 13:00Z though its date string is the same.
    earlier = w.write(_record(created_at=T0), _body())
    index = json.loads(_remote_files(bare_remote, tmp_path)[INDEX_PATH])
    assert [e["path"] for e in index["records"]] == [earlier, later_utc]


# ------------------------------------------------------------- fail-closed
def test_write_fails_closed_when_remote_unreachable(tmp_path):
    store = RefStore(str(tmp_path / "missing.git"), REF, tmp_path / "w")
    with pytest.raises(RecordWriteError):
        RecordWriter(store, "r1").write(_record(), _body())


@pytest.mark.parametrize("exc,maybe", [(RefConflictError("lost"), False),
                                       (GitStoreError("boom"), False),
                                       (records.GitStoreOutcomeUnknown("?"), True)])
def test_write_fails_closed_on_store_errors(bare_remote, tmp_path, monkeypatch, exc, maybe):
    store = _store(bare_remote, tmp_path)

    def fail(*a, **k):
        raise exc

    monkeypatch.setattr(store, "update", fail)
    with pytest.raises(RecordWriteError) as info:
        RecordWriter(store, "r1").write(_record(), _body())
    assert info.value.maybe_written is maybe


def test_rebuild_index_fails_closed(tmp_path):
    store = RefStore(str(tmp_path / "missing.git"), REF, tmp_path / "w")
    with pytest.raises(RecordWriteError):
        rebuild_index(store)


# confirmed_by.role and evidence_stats.human_role must agree (spec 634):
# otherwise an author-only confirmation could be recorded as a confirmer's.
def _human_stats(role):
    return EvidenceStats(basis=frozenset({"human"}), candidates=1, two_keys=False,
                         human_role=role)


def test_human_role_must_match_confirmed_by_role():
    with pytest.raises(ValueError):
        _record(evidence_stats=_human_stats("confirmer"),
                confirmed_by={"account": "someone", "role": "author", "at": "2026-12-18T00:00:00Z"})


def test_human_role_requires_confirmed_by():
    with pytest.raises(ValueError):
        _record(evidence_stats=_human_stats("confirmer"), confirmed_by={})


def test_confirmed_by_without_human_basis_rejected():
    with pytest.raises(ValueError):
        _record(confirmed_by={"account": "someone", "role": "confirmer", "at": "2026-12-18T00:00:00Z"})


def test_matching_human_role_accepted():
    rec = _record(evidence_stats=_human_stats("author"),
                  confirmed_by={"account": "someone", "role": "author", "at": "2026-12-18T00:00:00Z"})
    assert rec.confirmed_by["role"] == "author"
