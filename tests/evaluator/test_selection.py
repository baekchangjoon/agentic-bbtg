"""Choosing the Java files to evaluate."""
from __future__ import annotations

from tests.evaluator.conftest import commit_all, init_repo, java, run_eval

KOREAN_PATH = "src/test/java/주문 배치/OrderIT.java"
ORDER_TEST = """
    class OrderIT {
        @org.junit.jupiter.api.Test
        void places() {}
    }
"""


def test_pattern_that_matches_nothing_is_not_evaluated(tmp_path, coverage_off):
    java(tmp_path, "src/test/java/OrderIT.java", ORDER_TEST)
    pattern = "src/test/java/**/*Missing.java"
    result = run_eval(tmp_path, "format", "--files", "src/test/java/OrderIT.java", pattern,
                      "--rules", str(coverage_off))
    assert result.code == 2
    assert pattern in result.stdout
    assert result.data["verdict"] == "not_evaluated"


def test_paths_with_spaces_and_korean_are_evaluated(tmp_path, coverage_off):
    repo = init_repo(tmp_path / "repo")
    java(repo, KOREAN_PATH, ORDER_TEST)

    by_pattern = run_eval(repo, "format", "--files", "src/test/java/**/*.java",
                          "--rules", str(coverage_off))
    assert by_pattern.code == 0, by_pattern.stdout
    assert by_pattern.data["files"]["tests"] == [KOREAN_PATH]

    (repo / "README.md").write_text("# repo\n")
    base = commit_all(repo, "base")
    java(repo, KOREAN_PATH, ORDER_TEST.replace("places", "placesAgain"))
    by_base = run_eval(repo, "format", "--base", base, "--rules", str(coverage_off))
    assert by_base.code == 0, by_base.stdout
    assert by_base.data["files"]["tests"] == [KOREAN_PATH]


def test_files_outside_the_working_folder_are_not_evaluated(tmp_path, coverage_off):
    work = tmp_path / "work"
    java(tmp_path, "outside/OrderIT.java", ORDER_TEST)
    work.mkdir()
    result = run_eval(work, "format", "--files", "../outside/OrderIT.java",
                      "--rules", str(coverage_off))
    assert result.code == 2
