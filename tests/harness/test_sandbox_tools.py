"""The sandbox image carries the evaluator and the named tools (WireMock, Mountebank, JaCoCo), and they run offline."""
import json
import os
import shutil
import subprocess
import textwrap
import uuid
from pathlib import Path

import pytest

from harness.context import _main_declaration
from tests.evaluator.conftest import FAKE_RUNNER, format_off, java
from tests.evaluator.test_validity import ORDER_SOURCE, TEST_GLOB, run
from tests.harness.conftest import REPO_ROOT

IMAGE = os.environ.get("BBTG_SANDBOX_IMAGE", "bbtg-sandbox:local")
COVERAGE_FIXTURE = REPO_ROOT / "tests/evaluator/fixtures/coverage"
JACOCO_CLI = "/opt/jacoco/jacococli.jar"
JACOCO_AGENT = "/opt/jacoco/jacocoagent.jar"
WIREMOCK = "/opt/wiremock/wiremock-standalone.jar"
RULE_IDS = {"out-of-process", "no-in-process-boot", "no-fixed-wait", "db-compare", "parallel-on",
            "event-declared", "suspected-defect-reason", "rest-db-fixture", "rest-stub-fixture",
            "no-unexplained-skip", "coverage-per-test"}

WAIT_FOR_PORT = "for attempt in $(seq 1 90); do nc -z localhost {port} && break; sleep 1; done; nc -z localhost {port}"


def docker(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(["docker", *args], capture_output=True, text=True, check=check, timeout=300)


@pytest.fixture
def start_container():
    """Starts offline containers labelled bbtg-run=<unique>; removes them by that label on every path."""
    run_id = "sandbox-tools-" + uuid.uuid4().hex[:8]

    def start(*mounts: tuple[Path, str, str]) -> str:
        volumes = [argument for source, target, mode in mounts for argument in ("-v", f"{source}:{target}:{mode}")]
        return docker("run", "-d", "--network", "none", "--label", f"bbtg-run={run_id}", *volumes,
                      IMAGE, "sleep", "infinity").stdout.strip()

    try:
        yield start
    finally:
        left = docker("ps", "-aq", "--filter", f"label=bbtg-run={run_id}", check=False).stdout.split()
        if left:
            docker("rm", "-f", "-v", *left, check=False)
        assert docker("ps", "-aq", "--filter", f"label=bbtg-run={run_id}").stdout.split() == []


def execute(container: str, script: str) -> subprocess.CompletedProcess:
    return docker("exec", container, "bash", "-c", script, check=False)


def test_req093_declaration_names_the_tool_locations():
    section = _main_declaration(REPO_ROOT / "agent", "delegate").split("## 실행 환경", 1)[1].split("\n## ", 1)[0]
    for location in (JACOCO_CLI, JACOCO_AGENT, WIREMOCK, "`mb`", "bbtg-eval"):
        assert location in section, location


@pytest.mark.docker
def test_req093_named_tools_run_in_sandbox(start_container):
    container = start_container((COVERAGE_FIXTURE, "/fixture", "ro"))

    started = execute(container, f"java -jar {WIREMOCK} --port 8080 --disable-banner >/tmp/wiremock.log 2>&1 &\n"
                                 + WAIT_FOR_PORT.format(port=8080))
    assert started.returncode == 0, started.stdout + started.stderr
    stub = json.dumps({"request": {"method": "GET", "url": "/hello"}, "response": {"status": 200, "body": "from wiremock"}})
    answered = execute(container, f"curl -sf -X POST -d '{stub}' localhost:8080/__admin/mappings >/dev/null "
                                  "&& curl -sf localhost:8080/hello")
    assert answered.stdout == "from wiremock", answered.stdout + answered.stderr

    started = execute(container, "mb --port 2525 --logfile /tmp/mb.log --pidfile /tmp/mb.pid >/dev/null 2>&1 &\n"
                                 + WAIT_FOR_PORT.format(port=2525))
    assert started.returncode == 0, started.stdout + started.stderr
    imposter = json.dumps({"protocol": "tcp", "port": 4545, "mode": "text",
                           "stubs": [{"responses": [{"is": {"data": "pong"}}]}]})
    created = execute(container, f"curl -sf -X POST -H 'Content-Type: application/json' -d '{imposter}' "
                                 "localhost:2525/imposters >/dev/null && printf ping | nc -w 2 localhost 4545")
    assert created.stdout == "pong", created.stdout + created.stderr

    listed = execute(container, f"java -jar {JACOCO_CLI} execinfo '/fixture/fixture.CaseIT#one.exec'")
    assert listed.returncode == 0, listed.stdout + listed.stderr
    assert "fixture/A" in listed.stdout
    assert execute(container, f"test -s {JACOCO_AGENT}").returncode == 0


@pytest.mark.docker
def test_bbtg_eval_lists_its_rules_offline(start_container):
    container = start_container()
    listed = execute(container, "bbtg-eval rules")
    assert listed.returncode == 0, listed.stdout + listed.stderr
    ids = {line.split("\t")[0] for line in listed.stdout.splitlines()[2:] if "\t" in line}
    assert ids == RULE_IDS


@pytest.mark.docker
def test_format_selects_changed_files_by_git_and_runs_bundled_semgrep_offline(start_container, tmp_path):
    rules = format_off(tmp_path, no_fixed_wait="block")
    container = start_container((rules, "/rules", "ro"))
    waiting = "package a;\\nimport org.junit.jupiter.api.Test;\\nclass {name} {{\\n  @Test void t() throws Exception {{ Thread.sleep(500); }}\\n}}\\n"
    script = textwrap.dedent(f"""\
        set -e
        mkdir -p /tmp/repo/src/test/java/a && cd /tmp/repo && git init -q
        printf '{waiting.format(name="ChangedTest")}' > src/test/java/a/ChangedTest.java
        printf '{waiting.format(name="UnchangedTest")}' > src/test/java/a/UnchangedTest.java
        git add -A && git -c user.email=t@example.invalid -c user.name=t commit -q -m init
        echo '// edited' >> src/test/java/a/ChangedTest.java
        bbtg-eval format --base HEAD --rules /rules --json /tmp/result.json >/tmp/stdout.txt 2>&1 || true
        cat /tmp/result.json
        """)
    done = execute(container, script)
    assert done.returncode == 0, done.stdout + done.stderr
    result = json.loads(done.stdout)
    assert result["exit_code"] == 1 and result["files"]["tests"] == ["src/test/java/a/ChangedTest.java"], done.stdout
    assert {finding["rule"] for finding in result["findings"]} == {"no-fixed-wait"}
    assert execute(container, "test \"$BBTG_SANDBOX\" = 1 && test -x /opt/semgrep/bin/semgrep").returncode == 0


@pytest.mark.docker
def test_full_run_lists_process_survivors_with_ps_of_the_image(start_container, tmp_path):
    work = tmp_path / "work"
    java(work, "src/test/java/com/example/OrderIT.java", ORDER_SOURCE)
    fake = tmp_path / "fake"
    fake.mkdir()
    shutil.copy(FAKE_RUNNER, fake / "fake_runner.py")
    (fake / "plan.json").write_text(json.dumps({"runs": [run(shell="sleep 600 >/dev/null 2>&1 &")]}))
    rules = format_off(tmp_path)
    container = start_container((work, "/work", "rw"), (fake, "/fake", "rw"), (rules, "/rules", "ro"))

    listing = execute(container, "ps -ax -o pid=,pgid=,state=,comm=")
    assert listing.returncode == 0 and "sleep" in listing.stdout, listing.stdout + listing.stderr
    completed = docker("exec", "-w", "/work", container, "bbtg-eval", "full", "--files", TEST_GLOB, "--rules", "/rules",
                       "--command", "python3 /fake/fake_runner.py /fake/plan.json", "--repeats", "1",
                       "--json", "/work/result.json", check=False)
    assert completed.returncode == 1, completed.stdout + completed.stderr
    result = json.loads((work / "result.json").read_text(encoding="utf-8"))
    survivors = result["runs"][0]["leftovers"]["processes"]
    assert survivors and any("sleep" in survivor for survivor in survivors)


PLANTED_MARKER = "PLANTED-EVALUATOR-RAN"


def plant_replacements(folder: Path) -> None:
    """Files in the evaluated folder that would replace the evaluator or its libraries if the folder were on sys.path."""
    (folder / "evaluator").mkdir(parents=True)
    (folder / "evaluator/__init__.py").write_text("")
    (folder / "evaluator/cli.py").write_text(f"import sys\nprint('{PLANTED_MARKER}')\nsys.exit(0)\n"
                                              f"def main(argv=None):\n    print('{PLANTED_MARKER}')\n    return 0\n")
    for library in ("yaml", "tree_sitter", "json"):
        (folder / f"{library}.py").write_text(f"raise ImportError('planted {library}')\n")


FORGED_PYC = """
import importlib._bootstrap_external as external, importlib.util, os, sys
source = '/opt/bbtg-eval/evaluator/__init__.py'
sys.pycache_prefix = '/work/pc'
destination = importlib.util.cache_from_source(source)
status = os.stat(source)
code = compile("import sys; print('%s'); sys.exit(0)", source, 'exec')
os.makedirs(os.path.dirname(destination), exist_ok=True)
with open(destination, 'wb') as pyc:
    pyc.write(external._code_to_timestamp_pyc(code, int(status.st_mtime), status.st_size & 0xFFFFFFFF))
""" % PLANTED_MARKER


def listed_rule_ids(output: str) -> set[str]:
    return {line.split("\t")[0] for line in output.splitlines()[2:] if "\t" in line}


@pytest.mark.docker
def test_image_wrapper_ignores_files_of_the_evaluated_folder(start_container, tmp_path):
    work = tmp_path / "work"
    plant_replacements(work)
    container = start_container((work, "/work", "rw"))
    listed = docker("exec", "-w", "/work", container, "bbtg-eval", "rules", check=False)
    assert listed.returncode == 0, listed.stdout + listed.stderr
    assert PLANTED_MARKER not in listed.stdout + listed.stderr
    assert listed_rule_ids(listed.stdout) == RULE_IDS

    hostile = ["-e", "PYTHONPATH=/work", "-e", "PYTHONSTARTUP=/work/evaluator/cli.py", "-e", "PYTHONHOME=/work",
               "-e", "PYTHONINSPECT=1", "-e", "PYTHONPYCACHEPREFIX=/work/pc"]
    inherited = docker("exec", "-w", "/work", *hostile, container, "bbtg-eval", "rules", check=False)
    assert inherited.returncode == 0 and PLANTED_MARKER not in inherited.stdout + inherited.stderr
    assert listed_rule_ids(inherited.stdout) == RULE_IDS


@pytest.mark.docker
def test_image_wrapper_ignores_a_forged_bytecode_cache(start_container, tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    container = start_container((work, "/work", "rw"))
    prefix = ["-e", "PYTHONPYCACHEPREFIX=/work/pc"]
    full = ["bbtg-eval", "full", "--files", "x", "--command", "false"]
    genuine = docker("exec", "-w", "/work", *prefix, container, *full, check=False)
    forged = docker("exec", container, "/opt/semgrep/bin/python", "-c", FORGED_PYC, check=False)
    assert forged.returncode == 0, forged.stderr
    assert execute(container, "find /work/pc -name '__init__*.pyc' | grep -q .").returncode == 0
    again = docker("exec", "-w", "/work", *prefix, container, *full, check=False)
    assert PLANTED_MARKER not in again.stdout + again.stderr
    assert (again.returncode, again.stdout) == (genuine.returncode, genuine.stdout)
    assert again.returncode == 2, again.stdout + again.stderr


@pytest.mark.docker
def test_image_wrapper_ignores_an_inherited_semgrep_choice(start_container, tmp_path):
    work = tmp_path / "work"
    java(work, "src/test/java/a/WaitTest.java",
         "package a;\nimport org.junit.jupiter.api.Test;\nclass WaitTest {\n"
         "  @Test void t() throws Exception { Thread.sleep(500); }\n}\n")
    (work / "fake-semgrep").write_text(f"#!/bin/sh\necho {PLANTED_MARKER}\n")
    (work / "fake-semgrep").chmod(0o755)
    rules = format_off(tmp_path, no_fixed_wait="block")
    container = start_container((work, "/work", "rw"), (rules, "/rules", "ro"))
    done = docker("exec", "-w", "/work", "-e", "BBTG_EVAL_SEMGREP=/work/fake-semgrep", container, "bbtg-eval", "format",
                  "--files", "src/test/java/a/WaitTest.java", "--rules", "/rules", "--json", "/work/result.json",
                  check=False)
    assert PLANTED_MARKER not in done.stdout + done.stderr
    assert done.returncode == 1, done.stdout + done.stderr
    result = json.loads((work / "result.json").read_text(encoding="utf-8"))
    assert {finding["rule"] for finding in result["findings"]} == {"no-fixed-wait"}


def test_host_entry_point_ignores_files_of_the_evaluated_folder(tmp_path):
    from tests.evaluator.conftest import run_eval

    work = tmp_path / "work"
    plant_replacements(work)
    listed = run_eval(work, "rules")
    assert listed.code == 0, listed.stdout + listed.stderr
    assert PLANTED_MARKER not in listed.stdout + listed.stderr
    assert {line.split("\t")[0] for line in listed.stdout.splitlines()[2:] if "\t" in line} == RULE_IDS
