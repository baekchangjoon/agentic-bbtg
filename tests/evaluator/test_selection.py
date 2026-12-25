"""Choosing the Java files to evaluate."""
from __future__ import annotations

import json
import os

import pytest

from evaluator.java_source import SourceError, parse_java
from tests.evaluator.conftest import commit_all, git, init_repo, java, rules_dir, run_eval

KOREAN_PATH = "src/test/java/주문 배치/OrderIT.java"
ORDER_TEST = """
    class OrderIT {
        @org.junit.jupiter.api.Test
        void places() {}
    }
"""


def test_pattern_that_matches_nothing_is_not_evaluated(tmp_path, structure_off):
    java(tmp_path, "src/test/java/OrderIT.java", ORDER_TEST)
    pattern = "src/test/java/**/*Missing.java"
    result = run_eval(tmp_path, "format", "--files", "src/test/java/OrderIT.java", pattern,
                      "--rules", str(structure_off))
    assert result.code == 2
    assert pattern in result.stdout
    assert result.data["verdict"] == "not_evaluated"


def test_paths_with_spaces_and_korean_are_evaluated(tmp_path, structure_off):
    repo = init_repo(tmp_path / "repo")
    java(repo, KOREAN_PATH, ORDER_TEST)
    by_pattern = run_eval(repo, "format", "--files", "src/test/java/**/*.java",
                          "--rules", str(structure_off))
    assert by_pattern.code == 0, by_pattern.stdout
    assert by_pattern.data["files"]["tests"] == [KOREAN_PATH]


@pytest.mark.docker
def test_paths_with_spaces_and_korean_are_chosen_by_base(tmp_path, structure_off):
    repo = init_repo(tmp_path / "repo")
    java(repo, KOREAN_PATH, ORDER_TEST)
    base = commit_all(repo, "base")
    java(repo, KOREAN_PATH, ORDER_TEST.replace("places", "placesAgain"))
    by_base = run_eval(repo, "format", "--base", base, "--rules", str(structure_off))
    assert by_base.code == 0, by_base.stdout
    assert by_base.data["files"]["tests"] == [KOREAN_PATH]


def test_files_outside_the_working_folder_are_not_evaluated(tmp_path, structure_off):
    work = tmp_path / "work"
    java(tmp_path, "outside/OrderIT.java", ORDER_TEST)
    work.mkdir()
    result = run_eval(work, "format", "--files", "../outside/OrderIT.java",
                      "--rules", str(structure_off))
    assert result.code == 2


def modified_repo(tmp_path):
    """A repo with one committed test file that is then modified in the working folder."""
    repo = init_repo(tmp_path / "repo")
    java(repo, "src/test/java/OrderIT.java", ORDER_TEST)
    commit_all(repo, "base")
    java(repo, "src/test/java/OrderIT.java", ORDER_TEST.replace("places", "placesAgain"))
    return repo


def files_outside(tmp_path, repo) -> set:
    return {path for path in tmp_path.rglob("*") if not path.is_relative_to(repo)}


def assert_git_was_confined(tmp_path, repo, structure_off, in_repo_marker: str):
    before = files_outside(tmp_path, repo)
    result = run_eval(repo, "format", "--base", "HEAD", "--rules", str(structure_off))
    assert result.code in (0, 2), result.stdout
    if result.code == 0:
        assert result.data["files"]["tests"] == ["src/test/java/OrderIT.java"]
    assert "Traceback" not in result.stdout + result.stderr
    assert not (repo / in_repo_marker).exists()
    assert files_outside(tmp_path, repo) == before


@pytest.mark.docker
def test_repo_config_filter_does_not_run_on_the_host(tmp_path, structure_off):
    repo = modified_repo(tmp_path)
    outside_marker = tmp_path / "filter-ran-outside"
    git(repo, "config", "filter.x.clean", f"touch filter-ran; touch '{outside_marker}'; cat")
    (repo / ".gitattributes").write_text("*.java filter=x\n")
    assert_git_was_confined(tmp_path, repo, structure_off, "filter-ran")


@pytest.mark.docker
def test_repo_config_fsmonitor_does_not_run_on_the_host(tmp_path, structure_off):
    repo = modified_repo(tmp_path)
    outside_marker = tmp_path / "fsmonitor-ran-outside"
    hook = repo / "fsmonitor.sh"
    hook.write_text(f"#!/bin/sh\ntouch fsmonitor-ran\ntouch '{outside_marker}'\n")
    hook.chmod(0o755)
    git(repo, "config", "core.fsmonitor", "./fsmonitor.sh")
    assert_git_was_confined(tmp_path, repo, structure_off, "fsmonitor-ran")


@pytest.mark.docker
def test_base_without_the_sandbox_image_is_not_evaluated(tmp_path, structure_off, monkeypatch):
    repo = modified_repo(tmp_path)
    monkeypatch.setenv("BBTG_SANDBOX_IMAGE", "bbtg-missing:none")
    result = run_eval(repo, "format", "--base", "HEAD", "--rules", str(structure_off))
    assert result.code == 2
    assert "--files" in result.stdout
    assert "Traceback" not in result.stdout + result.stderr


@pytest.mark.docker
def test_base_with_an_unreachable_docker_daemon_is_not_evaluated(tmp_path, structure_off, monkeypatch):
    repo = modified_repo(tmp_path)
    monkeypatch.setenv("DOCKER_HOST", "tcp://127.0.0.1:1")
    result = run_eval(repo, "format", "--base", "HEAD", "--rules", str(structure_off))
    assert result.code == 2
    assert "Docker" in result.stdout
    assert "--files" in result.stdout
    assert "없는 커밋" not in result.stdout


@pytest.mark.docker
def test_working_folder_with_a_colon_is_mounted_read_only(tmp_path, structure_off):
    try:
        (tmp_path / "repo:rw").mkdir()
    except OSError:
        pytest.skip("this filesystem does not allow ':' in names")
    repo = init_repo(tmp_path / "repo:rw")
    java(repo, "src/test/java/OrderIT.java", ORDER_TEST)
    commit_all(repo, "base")
    java(repo, "src/test/java/OrderIT.java", ORDER_TEST.replace("places", "placesAgain"))
    git(repo, "config", "filter.x.clean", "touch filter-ran; cat")
    (repo / ".gitattributes").write_text("*.java filter=x\n")
    result = run_eval(repo, "format", "--base", "HEAD", "--rules", str(structure_off))
    assert result.code == 0, result.stdout
    assert result.data["files"]["tests"] == ["src/test/java/OrderIT.java"]
    assert not (repo / "filter-ran").exists()


@pytest.mark.docker
def test_working_folder_with_a_comma_is_not_evaluated(tmp_path, structure_off):
    repo = init_repo(tmp_path / "repo,x")
    java(repo, "src/test/java/OrderIT.java", ORDER_TEST)
    commit_all(repo, "base")
    result = run_eval(repo, "format", "--base", "HEAD", "--rules", str(structure_off))
    assert result.code == 2
    assert "repo,x" in result.stdout
    assert "--files" in result.stdout


def test_base_in_the_sandbox_runs_git_without_docker(tmp_path, structure_off, monkeypatch):
    repo = modified_repo(tmp_path)
    monkeypatch.setenv("BBTG_SANDBOX", "1")
    monkeypatch.setenv("BBTG_SANDBOX_IMAGE", "bbtg-missing:none")
    result = run_eval(repo, "format", "--base", "HEAD", "--rules", str(structure_off))
    assert result.code == 0, result.stdout
    assert result.data["files"]["tests"] == ["src/test/java/OrderIT.java"]


def test_base_leaves_out_only_files_under_a_src_main_folder(tmp_path, structure_off, monkeypatch):
    """REQ-096: product code is a path with the two components `src` and `main` in a row, not one that merely holds
    the text `src/main/` (`mysrc/main/...`)."""
    repo = init_repo(tmp_path / "repo")
    paths = {"mysrc/main/java/ATest.java": True, "x/notsrc/main/java/BTest.java": True,
             "module/src/main/java/A.java": False, "src/main/java/A.java": False}
    for path in paths:
        java(repo, path, ORDER_TEST)
    base = commit_all(repo, "base")
    for path in paths:
        java(repo, path, ORDER_TEST.replace("places", "placesAgain"))
    monkeypatch.setenv("BBTG_SANDBOX", "1")   # git runs directly: no Docker
    result = run_eval(repo, "format", "--base", base, "--rules", str(structure_off))
    assert result.code == 0, result.stdout
    assert result.data["files"]["tests"] == sorted(path for path, selected in paths.items() if selected)


@pytest.mark.docker
def test_filter_that_hides_a_change_does_not_hide_it_from_base(tmp_path, structure_off):
    repo = modified_repo(tmp_path)
    git(repo, "config", "filter.hide.clean", "sed s/placesAgain/places/")
    (repo / ".gitattributes").write_text("*.java filter=hide\n")
    assert git(repo, "-c", "core.fsmonitor=false", "diff", "--name-only", "HEAD", "--", "*.java") == ""
    result = run_eval(repo, "format", "--base", "HEAD", "--rules", str(structure_off))
    assert result.code == 0, result.stdout
    assert result.data["files"]["tests"] == ["src/test/java/OrderIT.java"]


@pytest.mark.docker
def test_base_follows_gitignore_only_for_untracked_files(tmp_path, structure_off):
    repo = init_repo(tmp_path / "repo")
    (repo / ".gitignore").write_text("Hidden*.java\n")
    java(repo, "src/test/java/OrderIT.java", ORDER_TEST)
    java(repo, "src/test/java/HiddenTrackedIT.java", ORDER_TEST.replace("OrderIT", "HiddenTrackedIT"))
    git(repo, "add", "-f", "src/test/java/HiddenTrackedIT.java")
    commit_all(repo, "base")
    java(repo, "src/test/java/HiddenTrackedIT.java",
         ORDER_TEST.replace("OrderIT", "HiddenTrackedIT").replace("places", "placesAgain"))
    java(repo, "src/test/java/HiddenNewIT.java", ORDER_TEST.replace("OrderIT", "HiddenNewIT"))
    result = run_eval(repo, "format", "--base", "HEAD", "--rules", str(structure_off))
    assert result.code == 0, result.stdout
    assert result.data["files"]["tests"] == ["src/test/java/HiddenTrackedIT.java"]


SECRET = "PRIVATE-KEY-MATERIAL-12345"


def secret_file(tmp_path):
    path = tmp_path / "private" / "secret.txt"
    path.parent.mkdir()
    path.write_text(f"class Leak {{ @org.junit.jupiter.api.Test void {SECRET}() {{}} }}\n")
    return path


@pytest.mark.docker
def test_symlink_out_of_the_working_folder_is_refused_by_base(tmp_path, structure_off):
    repo = modified_repo(tmp_path)
    (repo / "src/test/java/Leak.java").symlink_to(secret_file(tmp_path))
    result = run_eval(repo, "format", "--base", "HEAD", "--rules", str(structure_off))
    assert result.code == 2
    assert "src/test/java/Leak.java" in result.stdout
    assert SECRET not in result.stdout
    assert SECRET not in json.dumps(result.data, ensure_ascii=False)


def test_symlink_out_of_the_working_folder_is_refused_by_files(tmp_path, structure_off):
    repo = modified_repo(tmp_path)
    (repo / "src/test/java/Leak.java").symlink_to(secret_file(tmp_path))
    result = run_eval(repo, "format", "--files", "src/test/java/*.java", "--rules", str(structure_off))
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


def loop_repo(tmp_path):
    repo = modified_repo(tmp_path)
    loop = repo / "src/test/java/Loop.java"
    loop.symlink_to(loop)
    return repo


def assert_loop_not_evaluated(result):
    assert result.code == 2
    assert "src/test/java/Loop.java" in result.stdout
    assert "Traceback" not in result.stdout + result.stderr


def test_symlink_loop_is_not_evaluated_by_files(tmp_path, structure_off):
    repo = loop_repo(tmp_path)
    assert_loop_not_evaluated(run_eval(repo, "format", "--files", "src/test/java/*.java",
                                       "--rules", str(structure_off)))


@pytest.mark.docker
def test_symlink_loop_is_not_evaluated_by_base(tmp_path, structure_off):
    repo = loop_repo(tmp_path)
    assert_loop_not_evaluated(run_eval(repo, "format", "--base", "HEAD", "--rules", str(structure_off)))


def test_config_file_that_is_a_folder_is_not_evaluated(tmp_path):
    java(tmp_path, "src/test/java/OrderIT.java", ORDER_TEST)
    broken = rules_dir(tmp_path)
    (broken / "config.yaml").unlink()
    (broken / "config.yaml").mkdir()
    for args in (["rules"], ["format", "--files", "src/test/java/OrderIT.java"]):
        result = run_eval(tmp_path, *args, "--rules", str(broken))
        assert result.code == 2, args
        assert "Traceback" not in result.stdout + result.stderr


def test_unwritable_json_result_is_not_evaluated(tmp_path, structure_off):
    java(tmp_path, "src/test/java/OrderIT.java", ORDER_TEST)
    missing_folder = tmp_path / "no-such-folder" / "result.json"
    result = run_eval(tmp_path, "format", "--files", "src/test/java/OrderIT.java",
                      "--rules", str(structure_off), "--json", str(missing_folder))
    assert result.code == 2
    assert "no-such-folder" in result.stdout
    assert "(met)" not in result.stdout
    assert "Traceback" not in result.stdout + result.stderr


AIT = "src/test/java/AIT.java"
AIT_SOURCE = ORDER_TEST.replace("OrderIT", "AIT")


def replaced_base_repo(tmp_path):
    """The base commit is replaced by a fake whose tree already holds the modified file."""
    repo = init_repo(tmp_path / "repo")
    java(repo, AIT, AIT_SOURCE)
    base = commit_all(repo, "base")
    java(repo, AIT, AIT_SOURCE.replace("places", "placesAgain"))
    fake = commit_all(repo, "fake")
    git(repo, "reset", "-q", "--soft", base)
    git(repo, "replace", base, fake)
    assert git(repo, "ls-tree", "-r", base, "--", AIT) == git(repo, "ls-tree", "-r", fake, "--", AIT)
    return repo, base


def in_the_sandbox(monkeypatch):
    monkeypatch.setenv("BBTG_SANDBOX", "1")
    monkeypatch.setenv("BBTG_SANDBOX_IMAGE", "bbtg-missing:none")


def on_the_host(monkeypatch):
    monkeypatch.delenv("BBTG_SANDBOX", raising=False)


def test_replace_ref_does_not_rewrite_the_base_tree(tmp_path, structure_off, monkeypatch):
    in_the_sandbox(monkeypatch)
    repo, base = replaced_base_repo(tmp_path)
    result = run_eval(repo, "format", "--base", base, "--rules", str(structure_off))
    assert result.code == 0, result.stdout
    assert result.data["files"]["tests"] == [AIT]


@pytest.mark.docker
def test_replace_ref_does_not_rewrite_the_base_tree_in_the_container(tmp_path, structure_off, monkeypatch):
    on_the_host(monkeypatch)
    repo, base = replaced_base_repo(tmp_path)
    result = run_eval(repo, "format", "--base", base, "--rules", str(structure_off))
    assert result.code == 0, result.stdout
    assert result.data["files"]["tests"] == [AIT]


def test_base_file_removed_from_the_index_and_ignored_is_still_compared(tmp_path, structure_off, monkeypatch):
    in_the_sandbox(monkeypatch)
    repo = init_repo(tmp_path / "repo")
    java(repo, AIT, AIT_SOURCE)
    base = commit_all(repo, "base")
    java(repo, AIT, AIT_SOURCE.replace("places", "placesAgain"))
    git(repo, "rm", "-q", "--cached", AIT)
    (repo / ".gitignore").write_text("AIT.java\n")
    result = run_eval(repo, "format", "--base", base, "--rules", str(structure_off))
    assert result.code == 0, result.stdout
    assert result.data["files"]["tests"] == [AIT]


def test_new_java_in_a_nested_repository_is_not_evaluated(tmp_path, structure_off, monkeypatch):
    in_the_sandbox(monkeypatch)
    repo = modified_repo(tmp_path)
    init_repo(repo / "src/test/java/n")
    java(repo, "src/test/java/n/NIT.java", ORDER_TEST.replace("OrderIT", "NIT"))
    result = run_eval(repo, "format", "--base", "HEAD", "--rules", str(structure_off))
    assert result.code == 2, result.stdout
    assert "src/test/java/n" in result.stdout
    assert "--files" in result.stdout
    assert "Traceback" not in result.stdout + result.stderr


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads every folder")
def test_an_unreadable_folder_in_a_nested_repository_is_not_evaluated_not_skipped(tmp_path, structure_off, monkeypatch):
    in_the_sandbox(monkeypatch)
    repo = modified_repo(tmp_path)
    init_repo(repo / "src/test/java/n")
    hidden = repo / "src/test/java/n/hidden"
    hidden.mkdir()
    hidden.chmod(0)
    try:
        result = run_eval(repo, "format", "--base", "HEAD", "--rules", str(structure_off))
    finally:
        hidden.chmod(0o755)
    assert result.code == 2, result.stdout
    assert "src/test/java/n" in result.stdout
    assert "Traceback" not in result.stdout + result.stderr


def test_nested_repository_without_java_is_not_refused(tmp_path, structure_off, monkeypatch):
    in_the_sandbox(monkeypatch)
    repo = modified_repo(tmp_path)
    init_repo(repo / "src/test/java/n")
    (repo / "src/test/java/n/README.txt").write_text("not java\n")
    result = run_eval(repo, "format", "--base", "HEAD", "--rules", str(structure_off))
    assert result.code == 0, result.stdout
    assert result.data["files"]["tests"] == ["src/test/java/OrderIT.java"]


def test_new_java_in_an_untracked_directory_is_selected(tmp_path, structure_off, monkeypatch):
    in_the_sandbox(monkeypatch)
    repo = modified_repo(tmp_path)
    java(repo, "src/test/java/plain/PlainIT.java", ORDER_TEST.replace("OrderIT", "PlainIT"))
    result = run_eval(repo, "format", "--base", "HEAD", "--rules", str(structure_off))
    assert result.code == 0, result.stdout
    assert result.data["files"]["tests"] == ["src/test/java/OrderIT.java",
                                             "src/test/java/plain/PlainIT.java"]


def test_linked_worktree_is_not_evaluated_by_base_on_the_host(tmp_path, structure_off, monkeypatch):
    on_the_host(monkeypatch)
    repo = modified_repo(tmp_path)
    linked = tmp_path / "linked"
    git(repo, "worktree", "add", "-q", str(linked))
    result = run_eval(linked, "format", "--base", "HEAD", "--rules", str(structure_off))
    assert result.code == 2
    assert "worktree" in result.stdout
    assert "--files" in result.stdout
    assert "없는 커밋" not in result.stdout


@pytest.mark.docker
def test_folder_that_is_not_a_repository_is_not_evaluated_by_base(tmp_path, structure_off, monkeypatch):
    on_the_host(monkeypatch)
    java(tmp_path / "plain", "src/test/java/OrderIT.java", ORDER_TEST)
    result = run_eval(tmp_path / "plain", "format", "--base", "HEAD", "--rules", str(structure_off))
    assert result.code == 2
    assert "--files" in result.stdout
    assert "없는 커밋" not in result.stdout


@pytest.mark.parametrize("folder_name", ['repo"x', "repo\nx"])
def test_working_folder_with_a_quote_or_newline_is_not_evaluated(tmp_path, structure_off, monkeypatch,
                                                                  folder_name):
    on_the_host(monkeypatch)
    repo = init_repo(tmp_path / folder_name)
    java(repo, "src/test/java/OrderIT.java", ORDER_TEST)
    commit_all(repo, "base")
    result = run_eval(repo, "format", "--base", "HEAD", "--rules", str(structure_off))
    assert result.code == 2
    assert folder_name in result.stdout
    assert "--files" in result.stdout


@pytest.mark.parametrize("output", ["", "abc", "abc\x00100644 blob x\tA.java", "abc\x00garbage\x00\x00A.java"])
def test_malformed_git_output_is_a_selection_error(output):
    from evaluator.selection import SelectionError, parse_base_facts
    with pytest.raises(SelectionError):
        parse_base_facts(output)
