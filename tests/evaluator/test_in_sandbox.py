"""The outer loop: the evaluator installed in the sandbox image judges a real Maven project."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import uuid
from pathlib import Path
from typing import Callable

import pytest

from tests.support.dep_cache import mount_args

FIXTURES = Path(__file__).resolve().parent / "fixtures"
MAVEN_EXAMPLE = FIXTURES / "maven-example"
TEST_SOURCES = "blackbox-tests/src/test/java"
TEST_CLASS = "com.example.blackbox.AppRunTest"
TEST_FILE = f"{TEST_SOURCES}/com/example/blackbox/AppRunTest.java"
# A variant is one text replacement in one file of the copy.
RULE_VIOLATION = (TEST_FILE, "boolean finished = process.waitFor(", "Thread.sleep(10);\n        boolean finished = process.waitFor(")
VIOLATED_RULE = "no-fixed-wait"
WRONG_ASSERTION = (TEST_FILE, 'assertEquals("order-A", readOrders', 'assertEquals("order-Z", readOrders')
EVAL_ARGS = ["--files", f"{TEST_SOURCES}/**/*.java"]
FULL_ARGS = ["full", *EVAL_ARGS, "--command", "mvn -q -B -f pom.xml verify",
             "--classes", "app/target/classes", "--json", "/work/result.json"]
FORMAT_ARGS = ["format", *EVAL_ARGS, "--json", "/work/result.json"]


RESOLUTION_FAILURES = ("Could not resolve", "Could not transfer artifact", "PluginResolutionException",
                       "Unknown host", "Temporary failure in name resolution")
CACHE_HINT = ("the Maven build could not fetch its dependencies: the container needs network access to Maven Central, "
              "and `uv run python -m tests.support.dep_cache prepare evaluator` prepares a cache that makes it fetch "
              "only what is missing (README, section 테스트)")


def build_failure_message(code: int, data: dict | None) -> str:
    """The assertion message of a build case: one line naming the cause when the build could not resolve its
    dependencies (the evaluator exits 2 and the command's output tail says so), else the raw result."""
    if code == 2 and data is not None:
        tails = " ".join(run.get("output_tail", "") for run in data.get("runs", []))
        if any(marker in tails for marker in RESOLUTION_FAILURES):
            return CACHE_HINT
    return str(data)


def test_a_dependency_resolution_failure_is_explained_in_one_line():
    failed = {"runs": [{"output_tail": "[ERROR] Plugin x could not be resolved: Unknown host repo.maven.apache.org"}]}
    assert build_failure_message(2, failed) == CACHE_HINT
    assert build_failure_message(2, {"runs": [{"output_tail": "something else"}]}) != CACHE_HINT
    assert build_failure_message(1, failed) != CACHE_HINT


def docker(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(["docker", *args], capture_output=True, text=True, check=check)


@pytest.fixture
def sandbox(tmp_path):
    """Starts containers marked with a label unique to this test and removes them on every path."""
    label = f"bbtg-eval-test={uuid.uuid4().hex}"
    image = os.environ.get("BBTG_SANDBOX_IMAGE", "bbtg-sandbox:local")

    def evaluate(name: str, args: list[str], variant: tuple[str, str, str] | None = None,
                 network: str | None = None, edit: Callable[[Path], None] | None = None) -> tuple[int, dict | None]:
        work = tmp_path / name
        shutil.copytree(MAVEN_EXAMPLE, work)
        if edit is not None:
            edit(work)
        if variant is not None:
            relative, old, new = variant
            edited = work / relative
            text = edited.read_text(encoding="utf-8")
            assert old in text
            edited.write_text(text.replace(old, new, 1), encoding="utf-8")
        network_args = ["--network", network] if network else []
        container = docker("run", "-d", "--label", label, *network_args, "-v", f"{work}:/work",
                           *mount_args("evaluator"), "-w", "/work", image, "sleep", "infinity").stdout.strip()
        completed = docker("exec", container, "bbtg-eval", *args, check=False)
        result_path = work / "result.json"
        data = json.loads(result_path.read_text(encoding="utf-8")) if result_path.exists() else None
        return completed.returncode, data

    try:
        yield evaluate
    finally:
        leftover = docker("ps", "-aq", "--filter", f"label={label}").stdout.split()
        if leftover:
            docker("rm", "-f", *leftover, check=False)
        assert docker("ps", "-aq", "--filter", f"label={label}").stdout.split() == []


@pytest.mark.docker
def test_req069_maven_project_in_sandbox(sandbox):
    code, data = sandbox("compliant", FULL_ARGS)
    assert code == 0, build_failure_message(code, data)
    assert data["verdict"] == "met"

    code, data = sandbox("offline", FORMAT_ARGS, network="none")
    assert code == 0, data
    assert data["verdict"] == "met"

    code, data = sandbox("rule-violation", FULL_ARGS, variant=RULE_VIOLATION)
    assert code == 1, build_failure_message(code, data)
    assert VIOLATED_RULE in {finding["rule"] for finding in data["findings"]}

    code, data = sandbox("wrong-assertion", FULL_ARGS, variant=WRONG_ASSERTION)
    assert code == 1, build_failure_message(code, data)
    failed = [name for run in data["runs"] for name in run["failed"]]
    assert failed
    assert set(failed) == {f"{TEST_CLASS}#theAppStoresTheOrderOfCustomerA"}


MARKED_TEST = "com.example.blackbox.SuspectedDefectTest#theAppStoresTheOrderNameWithoutSurroundingSpaces"


@pytest.mark.docker
def test_req131_real_maven_project_with_a_marked_test(sandbox):
    # The project's command runs the marked test (always failing by assertion) in an execution of its own that
    # ignores its failures, and the unmarked tests in the default execution: met, the marked test reported apart.
    code, data = sandbox("marked", FULL_ARGS)
    assert code == 0, build_failure_message(code, data)
    assert [item["test"] for item in data["suspected_defects"]] == [MARKED_TEST]
    [marked] = data["suspected_defects"]
    assert marked["reason"].startswith("the contract stores the order name")
    assert [entry["failed"] for entry in marked["runs"]] == [True] * len(data["runs"])
    assert all(run["exit_code"] == 0 and run["failed"] == [] for run in data["runs"])

    # The same project with an unmarked test made to fail: the command's exit code is not 0, the evaluation unmet.
    code, data = sandbox("unmarked-fails", FULL_ARGS, variant=WRONG_ASSERTION)
    assert code == 1, build_failure_message(code, data)
    assert data["runs"][0]["exit_code"] not in (0, None)


def move_marked_class_into_the_first_test_file(work: Path) -> None:
    """The marked class, with its reason comment and tags, becomes the second top-level class of AppRunTest.java
    (imports merged at the top); its own file is removed."""
    first = work / TEST_FILE
    marked = first.with_name("SuspectedDefectTest.java")

    def parts(path: Path) -> tuple[str, set[str], str]:
        lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
        numbers = [number for number, line in enumerate(lines) if line.startswith("import ")]
        return ("".join(lines[:numbers[0]]), {lines[number] for number in numbers},
                "".join(lines[numbers[-1] + 1:]))

    header, imports, body = parts(first)
    _, marked_imports, marked_body = parts(marked)
    # Static imports first, as both files have them.
    merged = sorted(imports | marked_imports, key=lambda line: (not line.startswith("import static "), line))
    first.write_text(header + "".join(merged) + body + marked_body, encoding="utf-8")
    marked.unlink()


@pytest.mark.docker
def test_req307_marked_second_class_in_the_same_file(sandbox):
    code, data = sandbox("one-file", FULL_ARGS, edit=move_marked_class_into_the_first_test_file)
    assert code == 0, build_failure_message(code, data)
    assert data["verdict"] == "met"
    assert [item["test"] for item in data["suspected_defects"]] == [MARKED_TEST]
    [marked] = data["suspected_defects"]
    assert marked["reason"].startswith("the contract stores the order name")
    assert [entry["failed"] for entry in marked["runs"]] == [True] * len(data["runs"])
    assert all(run["exit_code"] == 0 and run["failed"] == [] for run in data["runs"])
    # The two tests of the first class and the marked one of the second, none skipped or absent.
    assert all((run["tests"], run["skipped"], run["missing_tests"], run["missing_classes"]) == (3, 0, [], [])
               for run in data["runs"])

    # The first class of the same file still counts: a wrong assertion in it makes the evaluation unmet.
    code, data = sandbox("one-file-unmarked-fails", FULL_ARGS, edit=move_marked_class_into_the_first_test_file,
                         variant=WRONG_ASSERTION)
    assert code == 1, build_failure_message(code, data)
    assert data["runs"][0]["exit_code"] not in (0, None)
    assert {name for run in data["runs"] for name in run["failed"]} == {f"{TEST_CLASS}#theAppStoresTheOrderOfCustomerA"}
