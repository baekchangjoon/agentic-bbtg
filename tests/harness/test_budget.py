"""The ledger of paid runs and the lock that keeps them one at a time."""
import os

import pytest

from tests.judgement import budget


def test_the_budget_stops_the_next_run(tmp_path):
    with pytest.raises(budget.BudgetError):   # no budget given: no paid run starts
        budget.start(tmp_path, "one", None)
    for _ in range(9):
        budget.finish(tmp_path, budget.start(tmp_path, "one", 100.0), 10.0, "completed")
    assert budget.spent(tmp_path) == 90.0
    budget.finish(tmp_path, budget.start(tmp_path, "one", 100.0), 1.0, "completed")   # 90 + 10 set aside is still inside
    assert budget.spent(tmp_path) == 91.0
    with pytest.raises(budget.BudgetError) as refused:
        budget.start(tmp_path, "one", 100.0)
    assert "91.00" in str(refused.value)
    assert budget.spent(tmp_path) == 91.0
    assert held_by_another(tmp_path) is False      # a refusal leaves the lock free


def test_a_run_without_a_cost_counts_as_its_cap(tmp_path):
    assert budget.counted(1.4, "completed") == 1.4
    assert budget.counted(None, "completed") == 5.0
    assert budget.counted(6.2, "limit:max_cost") == 6.2 and budget.counted(3.0, "limit:max_cost") == 5.0
    # ended some other way: a session that was cut or died recorded no cost, so the record is only part of it
    for reason in ("limit:max_wall_minutes", "cut", "error", "interrupted", "no record", None):
        assert budget.counted(0.8, reason) == 10.0, reason
    assert budget.counted(12.5, "error") == 12.5
    assert budget.counted(0.8, "error", cap=20.0) == 40.0
    budget.start(tmp_path, "died", 100.0)       # never finished: its reserve stays in the sum
    budget.release(tmp_path)
    budget.finish(tmp_path, budget.start(tmp_path, "ran", 100.0), 1.4, "completed")
    assert budget.spent(tmp_path) == pytest.approx(budget.RESERVE + 1.4)


def held_by_another(work) -> bool:
    """Whether a lock on the ledger is held, as another process would see it: asked through a file opened anew."""
    import fcntl
    descriptor = os.open(work / budget.LOCK, os.O_CREAT | os.O_RDWR)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    finally:
        os.close(descriptor)
    return False


def test_paid_runs_go_one_at_a_time(tmp_path):
    import fcntl
    other = os.open(tmp_path / budget.LOCK, os.O_CREAT | os.O_RDWR)   # another run holds it
    fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
    with pytest.raises(budget.BudgetError) as refused:
        budget.start(tmp_path, "two", 100.0)
    assert "one at a time" in str(refused.value) and budget.spent(tmp_path) == 0
    os.close(other)                                                   # it ended, or died: the lock is free again
    entry = budget.start(tmp_path, "three", 100.0)
    assert held_by_another(tmp_path)                                  # held for as long as the run goes
    budget.finish(tmp_path, entry, 2.0, "completed")
    assert not held_by_another(tmp_path)


def test_the_reserve_follows_the_cap_of_one_run(tmp_path):
    budget.finish(tmp_path, budget.start(tmp_path, "one", 60.0, per_run_cap=20.0), 20.0, "limit:max_cost")
    with pytest.raises(budget.BudgetError) as refused:   # 20 spent: 40 more would have to be set aside
        budget.start(tmp_path, "two", 30.0 + 20.0, per_run_cap=20.0)
    assert "40.00" in str(refused.value)
    entry = budget.start(tmp_path, "three", 60.0, per_run_cap=20.0)
    budget.release(tmp_path)
    assert budget.spent(tmp_path) == 60.0                # the run that did not end keeps the 40 set aside for it
    assert budget.finish(tmp_path, entry, 0.0, "limit:max_wall_minutes") == 40.0


def test_the_budget_comes_from_the_environment(monkeypatch):
    monkeypatch.delenv("BBTG_BUDGET", raising=False)
    assert budget.from_env() is None
    monkeypatch.setenv("BBTG_BUDGET", "100")
    assert budget.from_env() == 100.0


def test_repeat_stops_for_the_budget_without_judging(tmp_path, monkeypatch):
    from tests.judgement import runner

    monkeypatch.setattr(runner, "WORK", tmp_path)
    monkeypatch.setattr(runner, "RESULTS", tmp_path / "results")
    monkeypatch.setenv("BBTG_BUDGET", "25")
    monkeypatch.setenv("BBTG_REPEAT", "5")
    started = []

    def ran(folder, name, iteration, base, request, patch, overrides, entry, **more):
        started.append(iteration)
        budget.finish(tmp_path, entry, 8.0, "completed")
        return runner.Observation(committed=True, cost_usd=8.0), folder / "repo"

    monkeypatch.setattr(runner, "_run_once", ran)
    with pytest.raises(budget.BudgetError):   # not an assertion about the pass rate: the runs were not all made
        runner.repeat("context", lambda obs: (True, []), base="baseline", request="x")
    assert started == [1, 2]                  # 16 spent: a third run would need 10 more set aside
    kept = (tmp_path / "results/context.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(kept) == 2 and not held_by_another(tmp_path)


def test_no_judgement_run_starts_without_a_budget(tmp_path, monkeypatch):
    from tests.judgement import runner

    monkeypatch.setattr(runner, "WORK", tmp_path)
    monkeypatch.delenv("BBTG_BUDGET", raising=False)
    monkeypatch.setattr(runner, "_run_once", lambda *args, **more: pytest.fail("a run started"))
    with pytest.raises(budget.BudgetError):
        runner.run_once("context", 1, "baseline", "x")
