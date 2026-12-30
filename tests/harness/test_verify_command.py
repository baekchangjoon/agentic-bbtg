"""The verify command of a commit leaves the coverage folder to whoever runs it (REQ-146).

The evaluation tool gives every repetition a folder of its own in BBTG_EVAL_COVERAGE_DIR. A command that sets the
variable itself passes the check before the commit and leaves every later evaluation without coverage (measured
2026-12-30, B3 run 3)."""
import pytest

from evaluator.runs import COVERAGE_VARIABLE
from harness.verify_command import changes_coverage_folder
from tests.harness.conftest import git, write_test
from tests.harness.test_context_declarations import MAIN_DECLARATIONS, read

MEASURED = "BBTG_EVAL_COVERAGE_DIR=/tmp/bbtg-cov bash batch-settlement/src/bbtg/run.sh"


@pytest.mark.parametrize("command", [
    MEASURED,
    "export BBTG_EVAL_COVERAGE_DIR=/tmp/cov; ./run.sh",
    "cd svc && env A=1 BBTG_EVAL_COVERAGE_DIR=/tmp/cov ./run.sh",
    "BBTG_EVAL_COVERAGE_DIR= ./run.sh",
    "BBTG_EVAL_COVERAGE_DIR+=/x ./run.sh",
    'BBTG_EVAL_COVERAGE_DIR="$BBTG_EVAL_COVERAGE_DIR/mine" ./run.sh',
    "bash -c 'BBTG_EVAL_COVERAGE_DIR=/tmp/cov ./run.sh'",
    "unset BBTG_EVAL_COVERAGE_DIR; ./run.sh",
    "unset -v OTHER BBTG_EVAL_COVERAGE_DIR && ./run.sh",
    "env -u BBTG_EVAL_COVERAGE_DIR ./run.sh",
    "env --unset=BBTG_EVAL_COVERAGE_DIR ./run.sh",
    "BBTG_EVAL_COVERAGE_DIR=${BBTG_EVAL_COVERAGE_DIR}/mine ./run.sh",
    '[ -n "$BBTG_EVAL_COVERAGE_DIR" ] && env -u BBTG_EVAL_COVERAGE_DIR ./run.sh',
    # a folder or a text put after the given one, outside the quotes or with +=
    'BBTG_EVAL_COVERAGE_DIR="$BBTG_EVAL_COVERAGE_DIR"/mine ./run.sh',
    'BBTG_EVAL_COVERAGE_DIR="${BBTG_EVAL_COVERAGE_DIR}"/mine ./run.sh',
    "BBTG_EVAL_COVERAGE_DIR+=$BBTG_EVAL_COVERAGE_DIR ./run.sh",
    'BBTG_EVAL_COVERAGE_DIR+="${BBTG_EVAL_COVERAGE_DIR:-/tmp}" ./run.sh',
])
def test_req146_a_command_that_sets_or_removes_the_coverage_folder_is_told(command):
    assert changes_coverage_folder(command)


@pytest.mark.parametrize("command", [
    "bash batch-settlement/src/bbtg/run.sh",
    'mvn test -Ddestdir="$BBTG_EVAL_COVERAGE_DIR"',
    'mvn test -Ddestdir="${BBTG_EVAL_COVERAGE_DIR:-/tmp/cov}"',
    'mkdir -p "${BBTG_EVAL_COVERAGE_DIR:=/tmp/cov}" && ./run.sh',
    'export BBTG_EVAL_COVERAGE_DIR="${BBTG_EVAL_COVERAGE_DIR:-/tmp/cov}"; ./run.sh',
    "BBTG_EVAL_COVERAGE_DIR=${BBTG_EVAL_COVERAGE_DIR-/tmp/cov} ./run.sh",
    "MY_BBTG_EVAL_COVERAGE_DIR=/tmp/cov ./run.sh",
    "BBTG_EVAL_COVERAGE_DIR_OLD=/tmp/cov ./run.sh",
    "unset OTHER; ls $BBTG_EVAL_COVERAGE_DIR",
    # a default for when it is not given, written in other ways
    '[ -n "$BBTG_EVAL_COVERAGE_DIR" ] || export BBTG_EVAL_COVERAGE_DIR=/tmp/c; ./run.sh',
    'if [ -z "${BBTG_EVAL_COVERAGE_DIR:-}" ]; then export BBTG_EVAL_COVERAGE_DIR=/tmp/c; fi; ./run.sh',
    'export BBTG_EVAL_COVERAGE_DIR="${BBTG_EVAL_COVERAGE_DIR:=/tmp/c}"; ./run.sh',
    'bash -c "export BBTG_EVAL_COVERAGE_DIR=\\${BBTG_EVAL_COVERAGE_DIR:-/tmp/c}; ./run.sh"',
    'mkdir -p "${BBTG_EVAL_COVERAGE_DIR=/tmp/c}" && ./run.sh',
    'export BBTG_EVAL_COVERAGE_DIR="${BBTG_EVAL_COVERAGE_DIR=/tmp/c}"; ./run.sh',
    # handed on as it is
    "bash -c 'BBTG_EVAL_COVERAGE_DIR=$BBTG_EVAL_COVERAGE_DIR'",
    'bash -c "BBTG_EVAL_COVERAGE_DIR=\\"$BBTG_EVAL_COVERAGE_DIR\\" ./run.sh"',
    'BBTG_EVAL_COVERAGE_DIR="$BBTG_EVAL_COVERAGE_DIR" ./run.sh',
    "export BBTG_EVAL_COVERAGE_DIR=${BBTG_EVAL_COVERAGE_DIR}; ./run.sh",
    'BBTG_EVAL_COVERAGE_DIR="${BBTG_EVAL_COVERAGE_DIR:?missing}" ./run.sh',
    'docker run -e BBTG_EVAL_COVERAGE_DIR="$BBTG_EVAL_COVERAGE_DIR" image',
    # not a change at all
    "./run.sh # BBTG_EVAL_COVERAGE_DIR=/tmp was used before",
    "python3 -u BBTG_EVAL_COVERAGE_DIR",
])
def test_req146_reading_the_folder_or_giving_a_default_is_not_changing_it(command):
    assert not changes_coverage_folder(command)


def test_req146_the_name_is_the_evaluation_tools():
    assert changes_coverage_folder(f"{COVERAGE_VARIABLE}=/tmp/cov ./run.sh")


@pytest.mark.parametrize("final_check", [True, False])
def test_req146_the_commit_is_refused_before_the_command_runs(executor_with_policy, monkeypatch, final_check):
    executor = executor_with_policy(final_check_enabled=final_check)
    ran = []
    monkeypatch.setattr(executor, "_run", lambda *args, **kwargs: ran.append(args))
    monkeypatch.setattr(executor, "_git", lambda *args, **kwargs: ran.append(args))
    out = executor.call("request_commit", {"verify_command": MEASURED, "message": "m"})
    assert out["ok"] is True and out["committed"] is False
    assert "BBTG_EVAL_COVERAGE_DIR" in out["error"] and "Nothing was committed" in out["error"]
    assert ran == []


@pytest.mark.docker
def test_req146_the_same_change_is_committed_without_the_assignment(executor):
    workdir = executor.ctx.workdir
    write_test(workdir, "a.txt", "x")
    before = git(workdir, "rev-parse", "HEAD")
    refused = executor.call("request_commit", {"verify_command": "BBTG_EVAL_COVERAGE_DIR=/tmp/c true", "message": "m"})
    assert refused["committed"] is False and git(workdir, "rev-parse", "HEAD") == before
    assert executor.call("request_commit", {"verify_command": "true", "message": "m"})["committed"] is True


@pytest.mark.parametrize("path", MAIN_DECLARATIONS)
def test_req146_the_declarations_say_so(path):
    [line] = [line for line in read(path).splitlines() if "BBTG_EVAL_COVERAGE_DIR" in line]
    assert "확인용 명령" in line and "거절" in line
