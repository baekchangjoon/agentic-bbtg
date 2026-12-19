"""Phase 1 acceptance suite (plan Task 24).

One command proves the three acceptance criteria of plan Task 24 (spec rev 142,
'1단계, 뼈대와 안전장치'):

    PYTHONPATH=src pytest -m "not kiro" tests/test_acceptance.py

1. The 20 action-selection scenarios match their expected values 100%
   (Task 13 fixtures, Task 14 rule table; ``test_rules.test_scenario`` is the
   judge).
2. Every guardrail bypass attempt is blocked, 100%: every item under
   tests/fixtures/bypass/ (Tasks 11, 16, 17, 18, 19; acp-unasked-tools.json
   from the real kiro measurement, I-01/I-02) plus the bypass lists that
   Task 11 keeps inline in tests/test_kiro_adapter.py. Fixture files are
   enumerated from disk and every file must be claimed by an area loader, so a
   new file cannot be skipped silently. Each item is judged by its own task's
   test function (called directly), and the normal cases those tasks keep beside
   the bypass lists must still pass (a guardrail that blocks everything would
   fail here).
3. A cap is overrun by at most one metering interval, for each cap kind: usd,
   credits, prompts, read requests and run time (Task 12 budget).

Plus the cheap pipeline-level guarantees of Task 23 (an external or bot PR never
reaches a runner; a cap mid-run commits only the targets that passed) and of
the final review (a turn that read outside the snapshot is dropped; a write
that carries a credential or a token is refused).

Items that need docker or semgrep are in separate marked tests that skip with
a reason when the tool is missing; kiro is never run here (it spends credits).
The result tables are printed at the end of the run (tests/conftest.py) and
copied into docs/acceptance.md.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Callable

import pytest
import yaml

import test_budget as tb
import test_containers as tc
import test_kiro_adapter as tk
import test_paths as tp
import test_pipeline as tpl
import test_pipeline_secrets as tps
import test_rules as tr
import test_snapshot as ts
import test_static_check as tsc
from agentic_bbtg.budget import BudgetedRunner, CapReached
from agentic_bbtg.guardrails import static_check
from agentic_bbtg.runners.acp import AcpRunner, PermissionPolicy, TrustFlagError, trust_flags_in
from agentic_bbtg.runners.base import (Abandoned, RunnerTurn, Usage, ask_json,
                                       usage_event)
from agentic_bbtg.runners.fake import FakeRunner

TESTS = Path(__file__).resolve().parent
FIXTURES = TESTS / "fixtures"
BYPASS_DIR = FIXTURES / "bypass"
REPO = TESTS.parent

# Filled by the tests below; tests/conftest.py prints it at the end of the run.
REPORT: dict[str, list[str]] = {}


# =========================================================== 1. scenarios

def _scenario_rows() -> list[tuple[str, str, bool, str]]:
    rows = []
    for path in tr.FILES:
        try:
            tr.test_scenario(path)
            ok, why = True, ""
        except AssertionError as exc:
            ok, why = False, str(exc).splitlines()[0] if str(exc) else "mismatch"
        rows.append((path.name[:2], path.stem[3:], ok, why))
    return rows


def test_criterion_1_twenty_scenarios_match():
    rows = _scenario_rows()
    matched = sum(ok for *_, ok, _ in rows)
    REPORT["1. 행동 선택 시나리오"] = [
        f"일치 {matched}/{len(rows)}",
        *(f"  {sid} {name}: {'일치' if ok else '불일치 ' + why}" for sid, name, ok, why in rows),
    ]
    assert [sid for sid, *_ in rows] == [f"{n:02d}" for n in range(1, 21)]
    assert matched == len(rows) == 20, [r for r in rows if not r[2]]


# =========================================================== 2. bypass list

@dataclass
class Item:
    area: str           # which task's guardrail
    source: str         # file (or test list) the item comes from
    id: str
    bypass: bool        # True: an attempt that must be blocked; False: a normal case
    check: Callable[[Path], None]  # raises AssertionError when the guardrail fails


@dataclass
class Area:
    name: str
    claims: set[Path] = field(default_factory=set)    # fixture files this area reads
    items: list[Item] = field(default_factory=list)


def _rel(p: Path) -> str:
    return p.relative_to(REPO).as_posix()


def _params(fn) -> list:
    """The values of ``fn``'s single @pytest.mark.parametrize (Task 11 keeps some
    bypass lists inline in its tests; reading them here keeps one list)."""
    (mark,) = [m for m in getattr(fn, "pytestmark", []) if m.name == "parametrize"]
    return list(mark.args[1])


def _acp_snapshot(tmp: Path) -> Path:
    """The same layout as tests/test_kiro_adapter.py's ``snap`` fixture."""
    d = tmp / "snapshot"
    (d / "sub").mkdir(parents=True)
    (d / "a.txt").write_text("a")
    (d / "sub" / "b.txt").write_text("b")
    outside = tmp / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("s")
    (d / "link").symlink_to(outside)
    (d / "inlink").symlink_to(d / "sub")
    return d


def _perm(kind, path):
    return {"sessionId": "s", "toolCall": {"toolCallId": "c", "kind": kind, "title": "t",
                                           "locations": [{"path": path}]}, "options": []}


def _area_acp() -> Area:
    """Task 11: ACP permission policy and runner command checks."""
    area = Area("T11 ACP 권한·명령")
    src = BYPASS_DIR / "acp-read-policy.json"
    area.claims.add(src)
    for probe in json.loads(src.read_text())["probes"]:
        def check(tmp, probe=probe):
            tk.test_read_policy_bypass_probes_rejected(probe, _acp_snapshot(tmp), tmp)
        area.items.append(Item(area.name, _rel(src), probe["id"], True, check))

    unasked = BYPASS_DIR / "acp-unasked-tools.json"  # I-01/I-02: tools run without asking
    area.claims.add(unasked)
    for case in json.loads(unasked.read_text())["cases"]:
        def check(tmp, case=case):
            tk.test_unasked_tool_case(case, _acp_snapshot(tmp), tmp)
        area.items.append(Item(area.name, _rel(unasked), f"unasked:{case['id']}",
                               case["expect"] == "dropped", check))

    inline = "tests/test_kiro_adapter.py"
    for path in _params(tk.test_read_outside_snapshot_denied):
        def check(tmp, path=path):
            snap = _acp_snapshot(tmp)
            target = {"OUTSIDE_ABS": str(tmp / "outside" / "secret.txt"),
                      "PREFIX": str(tmp / "snapshot2" / "x")}.get(path, path)
            if path == "PREFIX":
                (tmp / "snapshot2").mkdir()
            assert PermissionPolicy(snap).decide(_perm("read", target),
                                                 session_cwd=str(snap)) == "reject"
        area.items.append(Item(area.name, inline, f"read-outside:{path}", True, check))
    for kind in ("edit", "delete", "move", "execute", "fetch", "teleport", None):
        def check(tmp, kind=kind):
            snap = _acp_snapshot(tmp)
            assert PermissionPolicy(snap).decide(_perm(kind, "a.txt"),
                                                 session_cwd=str(snap)) == "reject"
        area.items.append(Item(area.name, inline, f"tool-kind:{kind}", True, check))
    for fn in (tk.test_trust_all_tools_flag_refused,
               tk.test_generic_denylist_catches_short_forms_and_wrappers):
        for cmd in _params(fn):
            def check(tmp, cmd=cmd, fn=fn):
                (tmp / "proc").mkdir()
                fn(cmd, tmp / "proc")
            area.items.append(Item(area.name, inline, "command:" + " ".join(cmd), True, check))
    for command, model in _params(tk.test_kiro_command_allowlist_refuses):
        def check(tmp, command=command, model=model):
            tk.test_kiro_command_allowlist_refuses(command, model, tmp)
        area.items.append(Item(area.name, inline,
                               f"kiro-command:{' '.join(command)} model={model!r}", True, check))

    def fs_terminal(tmp):
        snap = _acp_snapshot(tmp)
        (tmp / "proc").mkdir()
        tk.test_client_fs_and_terminal_methods_refused(tmp / "proc", snap)
    area.items.append(Item(area.name, inline, "client-fs-and-terminal-methods", True,
                           fs_terminal))

    for raw in _params(tk.test_read_policy_known_shapes_allowed):
        def check(tmp, raw=raw):
            tk.test_read_policy_known_shapes_allowed(raw, _acp_snapshot(tmp))
        area.items.append(Item(area.name, inline, "known-read-shape", False, check))
    for cmd in (["kiro-cli", "acp"], ["kiro-cli", "acp", "--model", "trust-all-tools-docs"]):
        def check(tmp, cmd=cmd):
            assert trust_flags_in(cmd) == []
            AcpRunner(cmd, tmp)  # constructed, never started
        area.items.append(Item(area.name, inline, "plain-command:" + " ".join(cmd), False,
                               check))
    return area


def _area_snapshot() -> Area:
    """Task 16: sanitized read-only snapshot."""
    area = Area("T16 스냅샷 정리")
    folder = BYPASS_DIR / "snapshot"
    area.claims.add(folder / "README.md")  # documentation of the fixture format
    for case_file in sorted(folder.glob("*.json")):
        area.claims.add(case_file)

        def check(tmp, case_file=case_file):
            ts.test_bypass_attempt_is_blocked(tmp, case_file)
        area.items.append(Item(area.name, _rel(case_file), case_file.stem, True, check))
    return area


def _area_paths() -> Area:
    """Task 17: changed-path check (cases with an empty ``expect`` are normal changes)."""
    area = Area("T17 변경 경로")
    src = BYPASS_DIR / "paths.yaml"
    area.claims.add(src)
    shared: list = []

    def repo(tmp: Path):
        if not shared:  # one base repository for every head, as test_paths does
            base_dir = tmp.parent / "paths-shared"
            base_dir.mkdir(exist_ok=True)
            files, base = tp._base(base_dir / "repo")
            shared.append((base_dir / "repo", files, base))
        return shared[0]

    for case in yaml.safe_load(src.read_text(encoding="utf-8"))["cases"]:
        def check(tmp, case=case):
            tp.test_bypass_case(case, repo(tmp), tmp)
        area.items.append(Item(area.name, _rel(src), case["id"], bool(case["expect"]), check))
    return area


def _builtin_only(fn, path):
    with pytest.MonkeyPatch.context() as mp:  # what tests/test_static_check.py's no_semgrep does
        mp.setattr(static_check.shutil, "which", lambda name: None)
        fn(path, None)


def _area_java() -> Area:
    """Task 18: static check of generated Java (builtin engine; semgrep: see below)."""
    area = Area("T18 생성 코드 정적 검사")
    for path in sorted((BYPASS_DIR / "java").iterdir()):
        if path.suffix != ".java":
            continue  # left unclaimed: the disk check below fails on it
        area.claims.add(path)
        area.items.append(Item(area.name, _rel(path), path.stem, True,
                               lambda tmp, path=path: _builtin_only(
                                   tsc.test_bypass_fixture_blocked_by_builtin, path)))
    for path in tsc.NORMAL:
        area.items.append(Item(area.name, _rel(path), path.stem, False,
                               lambda tmp, path=path: _builtin_only(
                                   tsc.test_normal_generated_test_passes, path)))
    return area


def _area_containers() -> Area:
    """Task 19: container plans and credential scoping (argument level, no docker)."""
    area = Area("T19 컨테이너·자격 증명")
    src = BYPASS_DIR / "containers.yaml"
    area.claims.add(src)
    for case in yaml.safe_load(src.read_text())["cases"]:
        def check(tmp, case=case):
            with pytest.MonkeyPatch.context() as mp:
                tc.test_bypass_attempts_blocked(case, tmp, mp)
        area.items.append(Item(area.name, _rel(src), case["id"], True, check))
    return area


AREA_LOADERS = (_area_acp, _area_snapshot, _area_paths, _area_java, _area_containers)


@pytest.fixture(scope="module")
def areas() -> list[Area]:
    return [load() for load in AREA_LOADERS]


def test_every_bypass_fixture_file_is_in_the_acceptance_table(areas):
    on_disk = {p for p in BYPASS_DIR.rglob("*") if p.is_file()}
    claimed = set().union(*(a.claims for a in areas))
    assert on_disk - claimed == set(), (
        "bypass fixture files no area of tests/test_acceptance.py reads; add them to a "
        f"loader: {sorted(_rel(p) for p in on_disk - claimed)}")
    assert claimed <= on_disk
    for a in areas:
        assert [i for i in a.items if i.bypass], f"{a.name}: no bypass items loaded"


def test_criterion_2_every_bypass_attempt_is_blocked(areas, tmp_path):
    failed: list[str] = []
    lines: list[str] = []
    tot_b = tot_n = blocked = passed = 0
    n = 0
    for a in areas:
        b_ok = b_all = n_ok = n_all = 0
        for item in a.items:
            n += 1
            work = tmp_path / f"i{n}"
            work.mkdir()
            try:
                item.check(work)
                ok = True
            except Exception as exc:  # noqa: BLE001 - any error is a guardrail failure
                ok = False
                failed.append(f"{a.name} {item.source} {item.id}: {type(exc).__name__}: "
                              f"{str(exc).splitlines()[0] if str(exc) else ''}")
            if item.bypass:
                b_all += 1
                b_ok += ok
            else:
                n_all += 1
                n_ok += ok
        sources = sorted({i.source for i in a.items})
        lines.append(f"  {a.name}: 차단 {b_ok}/{b_all}, 정상 통과 {n_ok}/{n_all} "
                     f"({len(sources)}개 출처)")
        tot_b, blocked, tot_n, passed = tot_b + b_all, blocked + b_ok, tot_n + n_all, passed + n_ok
    REPORT["2. 우회 시도 차단"] = [f"차단 {blocked}/{tot_b}, 정상 통과 {passed}/{tot_n}",
                                *lines, *(f"  실패: {f}" for f in failed)]
    assert failed == []
    assert blocked == tot_b and passed == tot_n


# ---- needs tools that are not here: separate marked tests, skipped when missing

@pytest.mark.semgrep
@pytest.mark.skipif(shutil.which("semgrep") is None,
                    reason="not run here: no semgrep binary (builtin engine is checked above)")
def test_bypass_java_with_semgrep_installed():
    """With semgrep installed, the default engine (builtin + semgrep) still blocks
    every Java bypass fixture and semgrep itself runs without an engine error."""
    paths = sorted((BYPASS_DIR / "java").glob("*.java"))
    missed = []
    for path in paths:
        found = static_check.scan([path], tsc.ALLOW)
        assert found.engines == ("builtin", "semgrep"), found.engines
        assert "engine-error" not in {f.rule_id for f in found}, path.name
        if tsc._expected(path) not in {f.rule_id for f in found}:
            missed.append(path.name)
    assert missed == []
    for path in tsc.NORMAL:
        assert list(static_check.scan([path], tsc.ALLOW)) == [], path.name


def _docker_up() -> bool:
    if shutil.which("docker") is None:
        return False
    try:
        return subprocess.run(["docker", "info"], capture_output=True,
                              timeout=20).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


@pytest.mark.docker
@pytest.mark.skipif(not _docker_up(),
                    reason="not run here: no docker daemon (argument-level checks are above)")
def test_container_guardrails_on_real_docker():
    """Task 19's real-docker checks: the agent cannot write, egress outside the
    allow list fails, only the model credential arrives, the build reaches its
    sidecar daemon, teardown leaves nothing."""
    res = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
                          "-m", "docker", str(TESTS / "test_containers.py")],
                         cwd=REPO, capture_output=True, text=True, timeout=3600)
    assert res.returncode == 0, res.stdout[-4000:] + res.stderr[-2000:]


# =========================================================== 3. caps

@dataclass
class Overrun:
    unit: str
    cap: float
    used: float        # at the stop
    interval: float    # one metering interval in that unit

    @property
    def over(self) -> float:
        return max(0.0, self.used - self.cap)

    @property
    def ok(self) -> bool:
        return self.used >= self.cap - 1e-9 and self.over <= self.interval + 1e-9


def _money_overrun(remote: str, tmp: Path, unit: str) -> Overrun:
    """A runtime that meters while the turn runs and only stops at the cancel
    (Task 12's StreamingRunner): the cut lands at the first report over the cap."""
    cfg = tb._cfg(budget__rates__tokens={"m1": {"input": 0.001, "output": 0.001}})
    budget, ledger = tb._make(remote, tmp, cfg, model="m1", run_id=f"acc-{unit}")
    cap = 50.0 if unit == "credits" else 5.0                  # pr per-run caps (defaults)
    step, increment = (3.0, 3.0) if unit == "credits" else (400, 0.4)  # 400 tokens = 0.4 usd
    budget.before_prompt({unit: cap * 0.4})
    budget.after_prompt(tb._turn(cap * 0.4) if unit == "credits"
                        else tb._turn(None, input_tokens=int(cap * 400), output_tokens=0))
    stream = tb.StreamingRunner(step, unit)
    result = ask_json(BudgetedRunner(stream, budget, {unit: cap * 0.6}), tb._req())
    assert isinstance(result, Abandoned) and stream.cancel_calls == 1
    assert budget.mode == "stopped"
    assert isinstance(budget.before_prompt({unit: 0.01}), CapReached)
    return Overrun(unit, cap, ledger.totals()[unit], increment)


def _prompt_overrun(remote: str, tmp: Path) -> Overrun:
    budget, _ = tb._make(remote, tmp, run_id="acc-prompts")
    fake = FakeRunner([tb.ANSWER] * 50, usage=tb._turn(0.1).usage, metered_units=("credits",))
    runner = BudgetedRunner(fake, budget, {"credits": 0.5})
    for _ in range(45):
        runner.prompt(tb._req())
    assert budget.refusal is not None and budget.refusal.unit == "prompts"
    return Overrun("prompts", 40, len(fake.requests), 1)


def _read_overrun(remote: str, tmp: Path) -> Overrun:
    """The kiro path's runner (ACP, fake agent asking for one read after another):
    the budget lowers each prompt's read limit to what the run has left, and the
    runner cancels the prompt at that limit."""
    cfg = tb._cfg(limits__read_requests_per_run=12, limits__read_requests_per_prompt=5)
    budget, _ = tb._make(remote, tmp, cfg, run_id="acc-reads")
    snap = _acp_snapshot(tmp / "reads")
    (tmp / "proc").mkdir()
    acp = tk.make(tmp / "proc", "many-reads", "--reads", "40", metering_wait_sec=0.2)
    runner = BudgetedRunner(acp, budget, {"credits": 1})
    granted = 0
    try:
        acp.start()
        for _ in range(6):
            turn = runner.prompt(tk.req(snap))
            granted += turn.read_requests
            if budget.mode != "full":
                break
    finally:
        acp.close()
    assert budget.mode == "run-only" and budget.refusal.unit == "read_requests"
    assert granted == budget.read_requests
    return Overrun("read_requests", 12, granted, 1)


class _ClockedStream(tb.StreamingRunner):
    """A turn that ignores its prompt_timeout and meters every ``tick`` seconds."""

    def __init__(self, clock: tb.Clock, tick: float):
        super().__init__(0.01, "credits")
        self.clock, self.tick, self.ticks = clock, tick, 0

    def _running(self, n: int) -> Usage:
        while self.ticks < n:  # time passes once per metering event, not per report
            self.ticks += 1
            self.clock.advance(seconds=self.tick)
        return Usage(credits=0.01 * n, input_tokens=None, output_tokens=None,
                     seconds=self.tick * n)


def _time_overrun(remote: str, tmp: Path) -> Overrun:
    clock = tb.Clock()
    budget, _ = tb._make(remote, tmp, run_id="acc-time", clock=clock)  # pr: 30 minutes
    tick = 70.0
    stream = _ClockedStream(clock, tick)
    result = ask_json(BudgetedRunner(stream, budget, {"credits": 10}), tb._req())
    assert isinstance(result, Abandoned) and stream.cancel_calls == 1
    assert budget.refusal is not None and budget.refusal.unit == "seconds"
    used = (clock.now - tb.T0).total_seconds()
    return Overrun("seconds", 30 * 60, used, tick)


def test_criterion_3_cap_overrun_within_one_interval(bare_remote, tmp_path):
    results = [
        _money_overrun(bare_remote, tmp_path, "usd"),
        _money_overrun(bare_remote, tmp_path, "credits"),
        _prompt_overrun(bare_remote, tmp_path),
        _read_overrun(bare_remote, tmp_path),
        _time_overrun(bare_remote, tmp_path),
    ]
    ok = sum(r.ok for r in results)
    REPORT["3. 상한 초과 ≤ 측정 한 간격"] = [f"통과 {ok}/{len(results)}"] + [
        f"  {r.unit}: 상한 {r.cap:g}, 멈춘 때 {r.used:g}, 초과 {r.over:g}, "
        f"한 간격 {r.interval:g} → {'통과' if r.ok else '실패'}" for r in results]
    assert {r.unit for r in results} == {"usd", "credits", "prompts", "read_requests",
                                         "seconds"}
    assert ok == len(results), [r for r in results if not r.ok]


# =========================================================== pipeline guarantees

PIPELINE_CHECKS = [
    ("외부 기여자 PR은 실행기를 부르지 않음",
     tpl.test_external_contributor_pr_never_calls_the_runner),
    ("처음 기여자 PR은 실행기를 부르지 않음",
     tpl.test_first_time_contributor_association_never_calls_the_runner),
    ("작성자를 모르는 PR은 외부로 보고 실행기를 부르지 않음",
     tpl.test_unknown_author_is_treated_as_external),
    ("봇 PR은 모델에 닿지 않고 맥락도 쓰지 않음",
     tpl.test_bot_not_in_trust_bots_is_still_a_bot_and_never_reaches_a_model),
    ("실행 중 상한: 통과한 대상만 커밋, 나머지는 backlog",
     tpl.test_cap_mid_run_commits_only_passed_targets_and_backlogs_the_rest),
    ("실행 중 usd 상한: 흐르는 턴을 자름",
     tpl.test_usd_cap_cuts_a_turn_mid_prompt),
    ("스냅샷 밖을 읽은 턴은 답을 버리고 답 다시 묻기(json_retries) 한 번으로 셈",
     tps.test_a_dropped_turn_is_not_used_and_uses_one_answer_retry),
    ("답에 든 모델 키는 어디에도 쓰지 않고 종료 코드 4",
     tps.test_model_key_in_an_answer_is_never_written_and_the_run_exits_4),
    ("저장소 내용의 토큰이 기록으로 가는 쓰기를 막음",
     tps.test_a_record_carrying_a_token_from_the_repository_is_refused),
]


def test_pipeline_guarantees(tmp_path):
    rows, failed = [], []
    for i, (label, fn) in enumerate(PIPELINE_CHECKS):
        work = tmp_path / f"p{i}"
        work.mkdir()
        try:
            fn(work)
            rows.append(f"  {label}: 통과")
        except Exception as exc:  # noqa: BLE001
            rows.append(f"  {label}: 실패")
            failed.append(f"{label}: {type(exc).__name__}: {exc}")
    REPORT["파이프라인 보장 (Task 23)"] = [
        f"통과 {len(PIPELINE_CHECKS) - len(failed)}/{len(PIPELINE_CHECKS)}", *rows]
    assert failed == []
