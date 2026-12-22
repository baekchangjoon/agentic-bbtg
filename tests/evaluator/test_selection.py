"""Choosing the Java files to evaluate."""
from __future__ import annotations

import json

import pytest

from evaluator.java_source import SourceError, parse_java
from tests.evaluator.conftest import commit_all, git, init_repo, java, run_eval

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


def modified_repo(tmp_path):
    """A repo with one committed test file that is then modified in the working folder."""
    repo = init_repo(tmp_path / "repo")
    java(repo, "src/test/java/OrderIT.java", ORDER_TEST)
    commit_all(repo, "base")
    java(repo, "src/test/java/OrderIT.java", ORDER_TEST.replace("places", "placesAgain"))
    return repo


def test_repo_config_that_runs_a_filter_is_refused(tmp_path, coverage_off):
    repo = modified_repo(tmp_path)
    marker = tmp_path / "filter-ran"
    git(repo, "config", "filter.x.clean", f"touch '{marker}'; cat")
    (repo / ".gitattributes").write_text("*.java filter=x\n")
    result = run_eval(repo, "format", "--base", "HEAD", "--rules", str(coverage_off))
    assert result.code == 2
    assert "filter.x.clean" in result.stdout
    assert "--files" in result.stdout
    assert not marker.exists()


def test_repo_config_that_runs_an_fsmonitor_is_refused(tmp_path, coverage_off):
    repo = modified_repo(tmp_path)
    marker = tmp_path / "fsmonitor-ran"
    hook = tmp_path / "fsmonitor.sh"
    hook.write_text(f"#!/bin/sh\ntouch '{marker}'\n")
    hook.chmod(0o755)
    git(repo, "config", "core.fsmonitor", str(hook))
    result = run_eval(repo, "format", "--base", "HEAD", "--rules", str(coverage_off))
    assert result.code == 2
    assert "core.fsmonitor" in result.stdout
    assert not marker.exists()


def test_disabled_fsmonitor_in_repo_config_is_accepted(tmp_path, coverage_off):
    repo = modified_repo(tmp_path)
    git(repo, "config", "core.fsmonitor", "false")
    result = run_eval(repo, "format", "--base", "HEAD", "--rules", str(coverage_off))
    assert result.code == 0, result.stdout
    assert result.data["files"]["tests"] == ["src/test/java/OrderIT.java"]


SECRET = "PRIVATE-KEY-MATERIAL-12345"


def secret_file(tmp_path):
    path = tmp_path / "private" / "secret.txt"
    path.parent.mkdir()
    path.write_text(f"class Leak {{ @org.junit.jupiter.api.Test void {SECRET}() {{}} }}\n")
    return path


def test_symlink_out_of_the_working_folder_is_refused_by_base(tmp_path, coverage_off):
    repo = modified_repo(tmp_path)
    (repo / "src/test/java/Leak.java").symlink_to(secret_file(tmp_path))
    result = run_eval(repo, "format", "--base", "HEAD", "--rules", str(coverage_off))
    assert result.code == 2
    assert "src/test/java/Leak.java" in result.stdout
    assert SECRET not in result.stdout
    assert SECRET not in json.dumps(result.data, ensure_ascii=False)


def test_symlink_out_of_the_working_folder_is_refused_by_files(tmp_path, coverage_off):
    repo = modified_repo(tmp_path)
    (repo / "src/test/java/Leak.java").symlink_to(secret_file(tmp_path))
    result = run_eval(repo, "format", "--files", "src/test/java/*.java", "--rules", str(coverage_off))
    assert result.code == 2
    assert "src/test/java/Leak.java" in result.stdout
    assert SECRET not in result.stdout
    assert SECRET not in json.dumps(result.data, ensure_ascii=False)


def test_parse_java_refuses_a_path_outside_its_root(tmp_path):
    outside = java(tmp_path, "outside/A.java", "class A {}")
    root = tmp_path / "root"
    root.mkdir()
    (root / "A.java").symlink_to(outside)
    with pytest.raises(SourceError):
        parse_java(root / "A.java", root)
