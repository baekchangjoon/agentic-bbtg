"""Running two configurations on each target, pairing what was measured, and checking nothing is missing (REQ-118)."""
import json
from pathlib import Path

import pytest
import yaml

from tests.judgement import budget, compare_arms, compare_report
from tests.judgement.targets import Target

NAMES = [f"target-{index}" for index in range(10)]


def target(name="one", caches=("/root/.m2",)):
    return Target(name=name, source={"repo": name, "commit": "abc1234", "folder": None}, source_root="src/main/java",
                  left_out={}, class_files="target/classes", coverage_includes="com.one.*", dependency_caches=caches)


def test_req118_the_order_of_the_two_configurations_is_fixed_by_the_seed():
    first = compare_arms.order(NAMES, 20261226)
    assert first == compare_arms.order(NAMES, 20261226)
    assert [name for name, _ in first] == NAMES
    assert {arms for _, arms in first} == {("base", "goal"), ("goal", "base")}   # both orders come up among ten
    assert compare_arms.order(NAMES, 1) != first


def test_req118_the_targets_start_with_one_maven_and_one_gradle():
    every = [target(f"m{index}") for index in range(4)] + [target(f"g{index}", ("/root/.gradle",)) for index in range(3)]
    ordered = compare_arms.target_order(every, 20261226)
    assert ordered == compare_arms.target_order(list(reversed(every)), 20261226) and sorted(ordered) == sorted(t.name for t in every)
    assert ordered[0].startswith("m") and ordered[1].startswith("g")
    assert compare_arms.target_order([target("m0")], 5) == ["m0"]


def site(arm, index, caught=True, exit_code=1, **more):
    return {"arm": arm, "run": "01", "job": f"site-{index:02d}", "defect": f"place {index}", "exit": exit_code, "caught": caught, **more}


def sound(arm):
    return [{"arm": arm, "run": "01", "job": job, "defect": None, "exit": 0, "caught": False} for job in compare_report.UNCHANGED]


def measured(base_caught, goal_caught, places=30):
    rows = sound("base") + sound("goal")
    rows += [site("base", index, index <= base_caught, 1 if index <= base_caught else 0) for index in range(1, places + 1)]
    rows += [site("goal", index, index <= goal_caught, 1 if index <= goal_caught else 0) for index in range(1, places + 1)]
    return rows


RAN = {"committed": True, "cost_usd": 1.4, "stop_reason": "completed", "image": "sha256:abc"}


def test_req118_a_target_without_both_results_is_left_out_and_named():
    runs = {
        "paired": {"base": RAN, "goal": RAN},
        "no-commit": {"base": RAN, "goal": {**RAN, "committed": False, "stop_reason": "completed"}},
        "at-the-cap": {"base": {**RAN, "committed": False, "stop_reason": "limit:max_cost"}, "goal": RAN},
        "fails-unchanged": {"base": RAN, "goal": RAN},
        "never-ran": {"base": RAN},
    }
    failing = measured(10, 12)
    failing[4] = {**failing[4], "exit": 1}   # goal's plain-1 fails with nothing changed
    results = {"paired": measured(15, 18), "no-commit": measured(15, 0), "at-the-cap": [], "fails-unchanged": failing}
    paired = compare_report.pairs(list(runs), results, runs)
    assert paired["paired"]["base"] == 0.5 and paired["paired"]["goal"] == 0.6 and paired["paired"]["shared"] == 30
    assert paired["paired"]["diff"] == pytest.approx(0.1)
    for name, word in (("no-commit", "nothing was committed"), ("at-the-cap", "limit:max_cost"),
                       ("fails-unchanged", "nothing changed"), ("never-ran", "no run")):
        assert set(paired[name]) == {"left_out"} and word in paired[name]["left_out"], name


def test_req118_places_that_failed_in_either_configuration_leave_both_counts():
    rows = measured(15, 15)
    rows = [row for row in rows if not (row["arm"] == "goal" and row["job"] in ("site-01", "site-02"))]
    rows += [{"arm": "goal", "run": "01", "job": "site-01", "defect": "place 1", "error": "the line to change is not in A.java exactly once"},
             {"arm": "goal", "run": "01", "job": "site-02", "defect": "place 2", "exit": None, "caught": False}]
    found = compare_report.ratios(rows)
    assert found["shared"] == 28 and found["base"] == pytest.approx(13 / 28) and found["goal"] == pytest.approx(13 / 28)
    few = [row for row in measured(5, 5) if not (row["job"].startswith("site-") and int(row["job"][5:]) > 19)]
    assert "19 places" in compare_report.ratios(few)
    # a place whose command ended non-zero without a failing test stays in the count and is not caught
    broke = measured(0, 0)
    broke[-1] = {**broke[-1], "exit": 1, "caught": False}
    assert compare_report.ratios(broke)["goal"] == 0 and compare_report.ratios(broke)["goal_broke"] == 1


def test_req118_the_exact_test_is_not_run_under_six_differences():
    assert compare_report.sign_flip_p([0.1] * 5) is None
    assert compare_report.sign_flip_p([0.1] * 5 + [0.0] * 4) is None       # a difference of zero is no pair
    assert compare_report.sign_flip_p([0.1] * 6) == 2 / 2 ** 6
    assert compare_report.sign_flip_p([0.1, 0.2, 0.05, 0.3, 0.1, 0.2, 0.0]) == 2 / 2 ** 6
    assert compare_report.sign_flip_p([0.1, -0.1, 0.1, -0.1, 0.1, -0.1]) == 1.0
    assert 0.03 < compare_report.sign_flip_p([0.3, 0.2, 0.2, 0.1, 0.1, 0.1, -0.05]) < 0.1


def test_req118_completeness_names_what_is_missing():
    names = [f"place {index}" for index in range(1, 31)]
    fixed = {"targets": ["whole", "other-places", "no-run", "no-cost", "other-image", "uncommitted"],
             "site_names": {name: names for name in ("whole", "other-places", "no-run", "no-cost", "other-image", "uncommitted")},
             "image": "sha256:abc"}
    moved = [({**row, "defect": "another place"} if row["arm"] == "goal" and row["job"] == "site-03" else row) for row in measured(3, 3)]
    results = {name: measured(3, 3) for name in fixed["targets"]}
    results["other-places"] = moved
    results["uncommitted"] = []
    runs = {name: {"base": RAN, "goal": RAN} for name in fixed["targets"]}
    runs["no-run"] = {"base": RAN}
    runs["no-cost"] = {"base": RAN, "goal": {**RAN, "cost_usd": None}}
    runs["other-image"] = {"base": {**RAN, "image": "sha256:def"}, "goal": RAN}
    runs["uncommitted"] = {"base": {**RAN, "committed": False}, "goal": {**RAN, "committed": False}}
    problems = compare_report.completeness(fixed, results, runs)
    assert len(problems) == 4, problems
    for start, word in (("other-places/goal", "site-03"), ("no-run/goal", "no run"), ("no-cost/goal", "no cost"),
                        ("other-image/base", "another image")):
        assert any(problem.startswith(start) and word in problem for problem in problems), (start, problems)
    whole = {"targets": ["whole"], "site_names": {"whole": names}, "image": "sha256:abc"}
    assert compare_report.completeness(whole, results, runs) == []
    lacking = [row for row in measured(3, 3) if row["job"] != "plain-2"]
    assert any("plain-2" in problem for problem in compare_report.completeness(whole, {"whole": lacking}, runs))


def test_the_run_is_found_by_the_folder_it_left():
    assert compare_arms.new_run_id({"a"}, {"a", "b"}) == "b"
    assert compare_arms.new_run_id({"a"}, {"a"}) is None
    assert compare_arms.new_run_id({"a"}, {"a", "b", "c"}) is None


@pytest.fixture
def checkout(tmp_path):
    root = tmp_path / "checkout"
    (root / "policy").mkdir(parents=True)
    (root / "policy/policy.yaml").write_text(yaml.safe_dump({
        "notify": {"channel": "github_comment", "options": {}}, "limits": {"max_cost": None, "max_wall_minutes": None},
        "execution": {"image": "bbtg-sandbox:local"}}), encoding="utf-8")
    return root


def fake(calls, run_id="20261225-000000-abc123", code=0, cost=1.4):
    def run(argv, cwd, log, timeout):
        calls.append({"argv": argv, "cwd": cwd, "timeout": timeout})
        state = Path(cwd) / ".run-state" / run_id
        (state / "runs").mkdir(parents=True)
        (state / "decisions").mkdir()
        (state / "runs" / f"{run_id}.json").write_text(json.dumps(
            {"stop_reason": "completed", "usage": {"cost_usd": cost}, "final_text": "끝냈다"}), encoding="utf-8")
        return code
    return run


def arm(name, checkout, tmp_path, monkeypatch, **more):
    monkeypatch.setenv("BBTG_BUDGET", "100")
    monkeypatch.setattr(compare_arms, "prepare", lambda target, dest: (dest.mkdir(parents=True), "head-before")[1])
    removed = []
    defaults = dict(out=tmp_path / "out", remove=lambda run_id: (removed.append(run_id), 0)[1],
                    head=lambda repo: "head-after", image=lambda image: "sha256:abc", ledger=tmp_path / "ledger")
    return compare_arms.run_arm(name, checkout, target(), **{**defaults, **more}), removed


def test_the_command_line_of_both_configurations_differs_only_in_the_checkout(checkout, tmp_path, monkeypatch):
    other = tmp_path / "other"
    (other / "policy").mkdir(parents=True)
    (other / "policy/policy.yaml").write_text((checkout / "policy/policy.yaml").read_text(encoding="utf-8"), encoding="utf-8")
    calls = []
    row, removed = arm("base", checkout, tmp_path, monkeypatch, run=fake(calls))
    arm("goal", other, tmp_path, monkeypatch, run=fake(calls, run_id="20261225-000001-def456"))
    first, second = calls[0]["argv"], calls[1]["argv"]
    assert len(first) == len(second) and calls[0]["timeout"] == calls[1]["timeout"] == 75 * 60

    def plain(argv, root, arm_name):   # the same but for the checkout and the folder of the configuration
        return [part.replace(str(root), "<checkout>").replace(f"/{arm_name}/", "/<arm>/") for part in argv]
    assert plain(first, checkout, "base") == plain(second, other, "goal")
    assert "claude-sonnet-5-5" in first and "이 저장소의 변경을 봐 달라." in first
    folder = tmp_path / "out/base/one/01"
    assert (folder / "state/runs/20261225-000000-abc123.json").is_file() and not (checkout / ".run-state/20261225-000000-abc123").exists()
    policy = yaml.safe_load((folder / "policy.yaml").read_text(encoding="utf-8"))
    assert policy["limits"] == {"max_cost": 5.0, "max_wall_minutes": 60.0} and policy["notify"]["channel"] == "jsonl_file"
    assert row["cost_usd"] == 1.4 and row["committed"] and row["image"] == "sha256:abc" and row["run_id"] == removed[0]
    assert json.loads((folder / "run.json").read_text(encoding="utf-8"))["stop_reason"] == "completed"
    assert budget.spent(tmp_path / "ledger") == pytest.approx(2.8)


def test_a_run_that_is_there_is_not_made_again(checkout, tmp_path, monkeypatch):
    calls = []
    arm("base", checkout, tmp_path, monkeypatch, run=fake(calls))
    arm("base", checkout, tmp_path, monkeypatch, run=fake(calls))
    assert len(calls) == 1 and budget.spent(tmp_path / "ledger") == pytest.approx(1.4)


def test_a_run_that_does_not_end_is_cut_and_its_containers_removed(checkout, tmp_path, monkeypatch):
    calls = []
    row, removed = arm("goal", checkout, tmp_path, monkeypatch, run=fake(calls, code=None, cost=0.4))
    assert row["stop_reason"] == "cut" and row["exit"] is None
    assert removed == ["20261225-000000-abc123"]             # found by the folder the run left, removed by its own mark
    assert budget.spent(tmp_path / "ledger") == 5.0          # a run that was cut counts as its cap


def test_a_run_refused_for_the_budget_touches_nothing(checkout, tmp_path, monkeypatch):
    monkeypatch.delenv("BBTG_BUDGET", raising=False)
    monkeypatch.setattr(compare_arms, "prepare", lambda target, dest: pytest.fail("a copy was made"))
    with pytest.raises(budget.BudgetError):
        compare_arms.run_arm("base", checkout, target(), out=tmp_path / "out", ledger=tmp_path / "ledger")
    assert not (tmp_path / "out").exists()
