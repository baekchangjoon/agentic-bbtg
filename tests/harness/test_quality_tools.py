"""The static checkers for generated test code: declared to the agent, and present in the sandbox image."""
import json
import subprocess
from pathlib import Path

import pytest

from harness.modules import describe, get_module
from harness.policy import load_policy
from tests.harness.conftest import REPO_ROOT, git

UNSLOP = ("python3 /opt/quality-skills/restassured-unslop/scripts/unslop_gate.py "
          "--rules /opt/quality-skills/restassured-unslop/scripts/rules.tsv --format json")
SEMGREP = "python3 /opt/quality-skills/restassured-semgrep/scripts/semgrep_gate.py --format json"

SLOPPY = """package sample;

import static io.restassured.RestAssured.given;

import org.junit.jupiter.api.Test;

class SloppyIT {
    @Test
    void callsAndChecksNothing() {
        given().when().get("/orders/1").then();
    }
}
"""

CAREFUL = """package sample;

import static io.restassured.RestAssured.given;
import static org.hamcrest.Matchers.equalTo;

import org.junit.jupiter.api.Test;

class CarefulIT {
    @Test
    void returnsTheOrder() {
        given().when().get("/orders/1").then().statusCode(200).body("id", equalTo(1));
    }

    @Test
    void unknownOrderIsNotFound() {
        given().when().get("/orders/0").then().statusCode(404).body("title", equalTo("Order not found"));
    }
}
"""


def test_req040_check_declaration_reaches_the_agent():
    module = get_module(REPO_ROOT, "check-tests")
    assert module is not None
    assert module.use_when and "커밋" in describe(module)
    for tool in ("restassured-unslop/scripts/unslop_gate.py", "restassured-semgrep/scripts/semgrep_gate.py",
                 "restassured-unslop/scripts/rules-any-java.tsv"):
        assert f"/opt/quality-skills/{tool}" in module.body
    main = (REPO_ROOT / "agent/main.md").read_text(encoding="utf-8")
    constraints = main.split("## 제약", 1)[1].split("\n## ", 1)[0]
    assert "정적 검사" in constraints and "커밋을 요청하기 전에" in constraints
    assert "/opt/quality-skills" in main.split("## 실행 환경", 1)[1].split("\n## ", 1)[0]


def _in_sandbox(workdir: Path, command: str) -> subprocess.CompletedProcess:
    image = load_policy(REPO_ROOT / "policy/policy.yaml").image
    return subprocess.run(
        ["docker", "run", "--rm", "--network", "none", "--label", "bbtg-test=quality-tools",
         "-v", f"{workdir}:/work", "-w", "/work", image, "bash", "-lc",
         f"git config --global --add safe.directory /work; {command}"],
        capture_output=True, text=True, timeout=300)


@pytest.mark.docker
def test_req041_sandbox_runs_both_checkers_offline(workdir):
    tests = workdir / "src/test/java/sample"
    tests.mkdir(parents=True)
    (tests / "SloppyIT.java").write_text(SLOPPY)
    (tests / "CarefulIT.java").write_text(CAREFUL)
    sloppy, careful = "src/test/java/sample/SloppyIT.java", "src/test/java/sample/CarefulIT.java"

    for tool, files in ((UNSLOP, "--files"), (SEMGREP, "")):
        blocked = _in_sandbox(workdir, f"{tool} {files} {sloppy}")
        assert blocked.returncode == 1, blocked.stdout + blocked.stderr
        assert any(item["level"] == "block" for item in json.loads(blocked.stdout)["findings"])
        clean = _in_sandbox(workdir, f"{tool} {files} {careful}")
        assert clean.returncode == 0, clean.stdout + clean.stderr
        assert not any(item["level"] == "block" for item in json.loads(clean.stdout)["findings"])

    # A test that reaches REST Assured only through a helper is skipped unless it is named as a target.
    indirect = "src/test/java/sample/IndirectIT.java"
    (workdir / indirect).write_text(SLOPPY.replace("import static io.restassured.RestAssured.given;",
                                                   "import static sample.Support.given;").replace("SloppyIT", "IndirectIT"))
    skipped = _in_sandbox(workdir, f"{UNSLOP} --files {indirect}")
    assert skipped.returncode == 0 and json.loads(skipped.stdout)["files_checked"] == 0
    any_java = UNSLOP.replace("rules.tsv", "rules-any-java.tsv")
    named = _in_sandbox(workdir, f"{any_java} --files {indirect}")
    assert named.returncode == 1 and json.loads(named.stdout)["files_checked"] == 1, named.stdout + named.stderr
    assert json.loads(_in_sandbox(workdir, f"{SEMGREP} {indirect}").stdout)["files"] == []
    listed = _in_sandbox(workdir, f"echo {indirect} > /tmp/targets.txt; {SEMGREP} --targets /tmp/targets.txt {indirect}")
    assert listed.returncode == 1 and json.loads(listed.stdout)["files"] == [indirect], listed.stdout + listed.stderr
    (workdir / indirect).unlink()

    # Committed changes are seen through the diff against the commit before them.
    base = git(workdir, "rev-parse", "HEAD")
    git(workdir, "add", "-A")
    git(workdir, "commit", "-q", "-m", "tests")
    for tool in (UNSLOP, SEMGREP):
        diffed = _in_sandbox(workdir, f"{tool} --base {base}")
        assert diffed.returncode == 1, diffed.stdout + diffed.stderr
        found = json.loads(diffed.stdout)["findings"]
        assert {item["file"] for item in found if item["level"] == "block"} == {sloppy}
