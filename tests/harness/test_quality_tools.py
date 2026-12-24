"""The static checkers for generated test code: declared to the agent, and present in the sandbox image."""
import json
import subprocess
import uuid
from pathlib import Path

import pytest

from harness.skills import describe, get_skill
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
    skill = get_skill(REPO_ROOT, "check-tests")
    assert skill is not None
    assert skill.use_when and "커밋" in describe(skill)
    for tool in ("restassured-unslop/scripts/unslop_gate.py", "restassured-semgrep/scripts/semgrep_gate.py",
                 "restassured-unslop/scripts/rules-any-java.tsv"):
        assert f"/opt/quality-skills/{tool}" in skill.body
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


@pytest.mark.docker
def test_req106_judging_runs_to_the_end_in_the_container_of_a_read_only_session(tmp_path):
    """What the judge-tests skill asks for can be done with what a read-only session has.

    Such a session has no tool that writes files. It writes the result with a command, under /tmp,
    in the container the harness gives it: no network, a read-only root, the working folder
    attached read-only.
    """
    import json
    import uuid

    from harness.sandbox import LABEL, Sandbox

    repo = tmp_path / "repo"
    (repo / "src/test/java/api").mkdir(parents=True)
    (repo / "src/main/java/app").mkdir(parents=True)
    (repo / "src/test/java/api/FooIT.java").write_text(
        "class FooIT {\n    @Test\n    void renames() {\n        given().put(\"/a\").then().statusCode(204);\n    }\n"
        "    @Test\n    void reads() {\n        given().get(\"/a\").then().statusCode(200);\n    }\n}\n")
    (repo / "src/main/java/app/Service.java").write_text("class Service {\n    void save() { repository.save(a); }\n}\n")
    result = {"skill": "judge-tests", "mode": "judge", "profile": "restassured-blackbox",
              "scope": {"files": ["src/test/java/api/FooIT.java"]},
              "tests": [{"test": "FooIT.renames", "file": "src/test/java/api/FooIT.java", "line": 3,
                         "verdict": "does-not-guard", "kind": "write-not-read-back", "claim": "이름을 바꾸면 바뀐다",
                         "evidence": {"line": 4, "text": ".statusCode(204);"},
                         "product": {"file": "src/main/java/app/Service.java", "line": 2, "text": "repository.save(a);"},
                         "surviving_defect": "저장을 뺀다", "why": "다시 읽지 않는다", "fix": "GET으로 확인한다",
                         "confidence": "high"},
                        # quotes a product line that is not in the file: the script must not pass it on
                        {"test": "FooIT.reads", "file": "src/test/java/api/FooIT.java", "line": 7,
                         "verdict": "does-not-guard", "kind": "other", "claim": "읽힌다",
                         "evidence": {"line": 8, "text": ".statusCode(200);"},
                         "product": {"file": "src/main/java/app/Service.java", "line": 2, "text": "return cache.get(id);"},
                         "surviving_defect": "캐시를 뺀다", "why": "상태만 본다", "fix": "값을 본다",
                         "confidence": "high"}], "unread": []}
    run_id = f"test-{uuid.uuid4().hex[:8]}"
    sandbox = Sandbox(run_id, repo, "bbtg-sandbox:local", kind="read", owner="judge")
    script = "python3 /opt/quality-skills/judge-tests/scripts/judge_report.py"
    try:
        found = sandbox.exec("test -f /opt/quality-skills/judge-tests/SKILL.md "
                             "&& test -f /opt/quality-skills/judge-tests/references/profile-restassured.md")
        written = sandbox.exec("cat > /tmp/judge-run.json <<'JSON'\n" + json.dumps(result, ensure_ascii=False) + "\nJSON")
        report = sandbox.exec(f"{script} /tmp/judge-run.json --root /work --out-json /tmp/judge.json "
                              "--out-md /tmp/judge.md >/dev/null && cat /tmp/judge.json")
        nothing = sandbox.exec(f"echo '{{}}' > /tmp/empty.json; {script} /tmp/empty.json --root /work "
                               "--out-json /tmp/e.json --out-md /tmp/e.md")
        in_the_folder = sandbox.exec("touch /work/judge.json")
    finally:
        sandbox.remove()
    left = subprocess.run(["docker", "ps", "-aq", "--filter", f"label={LABEL}={run_id}"],
                          capture_output=True, text=True).stdout.split()
    assert left == []
    assert found.exit_code == 0 and written.exit_code == 0, (found, written)
    assert report.exit_code == 0, report
    verdicts = {entry["test"]: entry["verdict"] for entry in json.loads(report.output)["tests"]}
    assert verdicts["FooIT.renames"] == "does-not-guard"
    assert verdicts.get("FooIT.reads") != "does-not-guard"   # the made-up quote was caught
    assert nothing.exit_code == 2                             # no verdicts is not a pass
    assert in_the_folder.exit_code != 0                       # and the working folder cannot be written


KAFKA_ROUND_TRIP = """
kafka-server-start.sh -daemon /opt/kafka/config/kraft/server.properties
for i in $(seq 1 40); do nc -z localhost 9092 2>/dev/null && break; sleep 1; done
nc -z localhost 9092 2>/dev/null || { echo NOT_LISTENING; exit 1; }
kafka-topics.sh --bootstrap-server localhost:9092 --create --topic checks >/dev/null 2>&1 || { echo NO_TOPIC; exit 1; }
echo one-message | kafka-console-producer.sh --bootstrap-server localhost:9092 --topic checks 2>/dev/null
timeout 30 kafka-console-consumer.sh --bootstrap-server localhost:9092 --topic checks --from-beginning \
  --max-messages 1 2>/dev/null
"""


@pytest.mark.docker
def test_req129_a_kafka_broker_starts_inside_the_container():
    image = load_policy(REPO_ROOT / "policy/policy.yaml").image
    label = f"bbtg-test-kafka={uuid.uuid4().hex[:8]}"
    try:
        # bash -lc: as the harness runs an agent's commands, so the commands must be found that way too
        done = subprocess.run(["docker", "run", "--rm", "--network", "none", "--label", label, image,
                               "bash", "-lc", KAFKA_ROUND_TRIP], capture_output=True, text=True, timeout=180)
    finally:
        left = subprocess.run(["docker", "ps", "-aq", "--filter", f"label={label}"],
                              capture_output=True, text=True).stdout.split()
        if left:
            subprocess.run(["docker", "rm", "-f", *left], capture_output=True)
    assert done.returncode == 0, done.stdout + done.stderr
    assert "one-message" in done.stdout
    assert not left, "the container of this test was still there"
