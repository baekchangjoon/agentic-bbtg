"""The outer loop: the evaluator installed in the sandbox image judges a real Maven project."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import uuid
from pathlib import Path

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


def docker(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(["docker", *args], capture_output=True, text=True, check=check)


@pytest.fixture
def sandbox(tmp_path):
    """Starts containers marked with a label unique to this test and removes them on every path."""
    label = f"bbtg-eval-test={uuid.uuid4().hex}"
    image = os.environ.get("BBTG_SANDBOX_IMAGE", "bbtg-sandbox:local")

    def evaluate(name: str, args: list[str], variant: tuple[str, str, str] | None = None,
                 network: str | None = None) -> tuple[int, dict | None]:
        work = tmp_path / name
        shutil.copytree(MAVEN_EXAMPLE, work)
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
    code, data = sandbox("compliant", FULL_ARGS, network="none")
    assert code == 0, data
    assert data["verdict"] == "met"

    code, data = sandbox("offline", FORMAT_ARGS, network="none")
    assert code == 0, data
    assert data["verdict"] == "met"

    code, data = sandbox("rule-violation", FULL_ARGS, variant=RULE_VIOLATION, network="none")
    assert code == 1, data
    assert VIOLATED_RULE in {finding["rule"] for finding in data["findings"]}

    code, data = sandbox("wrong-assertion", FULL_ARGS, variant=WRONG_ASSERTION, network="none")
    assert code == 1, data
    failed = [name for run in data["runs"] for name in run["failed"]]
    assert failed
    assert {name.split("#")[0] for name in failed} == {TEST_CLASS}
