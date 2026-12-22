"""Docker resources a run leaves behind (REQ-064) and a run that exceeds its time limit (REQ-066)."""
from __future__ import annotations

import json
import os
import shlex
import shutil
import signal
import stat
import subprocess
import time
from pathlib import Path

import pytest

from evaluator import leftovers
from evaluator.leftovers import DockerUnavailable
from tests.evaluator.conftest import BBTG_EVAL, SANDBOX_IMAGE, TEST_LABEL, docker_ids, format_off, java, run_eval
from tests.evaluator.test_validity import ORDER_SOURCE, TEST_GLOB, full, run

RUN_LABEL = "bbtg-eval-run"
COMPOSE_LABEL = "com.docker.compose.project"


@pytest.fixture
def repo(tmp_path) -> Path:
    folder = tmp_path / "repo"
    java(folder, "src/test/java/com/example/OrderIT.java", ORDER_SOURCE)
    return folder


def start_container(test_label: str, *labels: str, running: bool = False) -> str:
    """A shell line creating (and with `running` starting) a container with the given extra labels."""
    options = " ".join(f'--label "{label}"' for label in (f"{TEST_LABEL}={test_label}", *labels))
    if running:
        return f"docker run -d --pull never {options} --entrypoint sleep {SANDBOX_IMAGE} 600 >/dev/null"
    return f"docker create --pull never {options} {SANDBOX_IMAGE} true >/dev/null"


def container_names(label: str) -> list[str]:
    """Names of the containers carrying `label`."""
    return subprocess.run(["docker", "ps", "-a", "--filter", f"label={label}", "--format", "{{.Names}}"],
                          capture_output=True, text=True, check=True).stdout.split()


def run_with(shell: str, **extra) -> dict:
    return run(shell=shell, **extra)


def leftovers_of(data: dict, index: int = 0) -> dict:
    return data["runs"][index]["leftovers"]


@pytest.mark.docker
def test_req064_marked_docker_leftovers(repo, tmp_path, test_label):
    mark = f"{RUN_LABEL}=$BBTG_EVAL_RUN_ID"

    # 1. A marked container (running, and a stopped one) is left: unmet, and reported.
    shell = "; ".join([start_container(test_label, mark, running=True), start_container(test_label, mark)])
    result = full(repo, tmp_path, {"runs": [run_with(shell)]}, "--repeats", "1")
    assert result.code == 1, result.stdout
    leaked = leftovers_of(result.data)
    assert len(leaked["containers"]) == 2
    assert leaked["networks"] == leaked["volumes"] == []
    assert any("컨테이너" in problem and "표식" in problem for problem in result.data["problems"])
    assert result.data["environment"]["docker"] is True
    assert "docker-leftovers" not in result.data["environment"]["skipped_checks"]

    # 2. A marked network or volume is left.
    for kind, create in (("networks", f"docker network create {test_label}-net"),
                         ("volumes", f"docker volume create --name {test_label}-vol")):
        shell = f"{create} --label {TEST_LABEL}={test_label} --label {mark} >/dev/null"
        result = full(repo, tmp_path, {"runs": [run_with(shell)]}, "--repeats", "1")
        assert result.code == 1, (kind, result.stdout)
        assert len(leftovers_of(result.data)[kind]) == 1
        assert leftovers_of(result.data)["containers"] == []

    # 3. compose gets only COMPOSE_PROJECT_NAME: its own project label is what marks the resources.
    compose = repo / "compose.yaml"
    compose.write_text(
        f"services:\n  web:\n    image: {SANDBOX_IMAGE}\n    pull_policy: never\n"
        f"    command: ['sleep', '600']\n    labels:\n      {TEST_LABEL}: {test_label}\n"
        f"networks:\n  default:\n    labels:\n      {TEST_LABEL}: {test_label}\n", encoding="utf-8")
    result = full(repo, tmp_path, {"runs": [run_with("docker compose -f compose.yaml up -d 2>/dev/null")]},
                  "--repeats", "1")
    assert result.code == 1, result.stdout
    run_id = result.data["runs"][0]["run_id"]
    assert len(leftovers_of(result.data)["containers"]) == 1
    assert len(leftovers_of(result.data)["networks"]) == 1
    assert len(docker_ids("container", f"{COMPOSE_LABEL}={run_id}")) == 1
    assert docker_ids("container", f"{RUN_LABEL}={run_id}") == []  # found by the compose label alone

    # 4. Clean repeats, and only the fault run leaves a marked container: unmet, from the fault run.
    leak = {"when_env": {"LEAK": run_with(start_container(test_label, mark), reports={
        "target/surefire-reports/TEST-com.example.OrderIT.xml": [
            ["com.example.OrderIT", "places", "failed"], ["com.example.OrderIT", "cancels", "passed"]]})},
            "runs": [run()]}
    result = full(repo, tmp_path, leak, "--repeats", "1", "--fault", "LEAK=1")
    assert result.code == 1, result.stdout
    assert result.data["fault"]["ran"] is True
    assert leftovers_of(result.data, 0)["containers"] == []
    assert len(leftovers_of(result.data, 1)["containers"]) == 1
    assert any("결함을 켠 실행" in problem and "컨테이너" in problem for problem in result.data["problems"])

    # 5. A marked container started and removed again: the check passes.
    shell = f"id=$({start_container(test_label, mark).replace(' >/dev/null', '')}); docker rm -v \"$id\" >/dev/null"
    result = full(repo, tmp_path, {"runs": [run_with(shell)]}, "--repeats", "1")
    assert result.code == 0, result.stdout
    assert leftovers_of(result.data) == {"containers": [], "networks": [], "volumes": [], "processes": [],
                                         "unmarked": [], "omitted": {}}

    # 6. A container without the marker that stays: reported as "unmarked", never unmet.
    result = full(repo, tmp_path, {"runs": [run_with(start_container(test_label))]}, "--repeats", "1")
    assert result.code == 0, result.stdout
    leaked = leftovers_of(result.data)
    assert leaked["containers"] == []
    own = container_names(f"{TEST_LABEL}={test_label}")
    assert any(entry == f"container:{name}" for entry in leaked["unmarked"] for name in own)  # others may be there too
    assert not any("Docker 자원" in problem for problem in result.data["problems"])

    # 7. Docker cannot be used: the check is skipped, which alone does not make the evaluation unmet.
    without_docker = tmp_path / "without-docker"
    without_docker.mkdir()
    for tool in ("bash", "python3"):
        (without_docker / tool).symlink_to(shutil.which(tool))
    env = {"PATH": str(without_docker)}
    result = full(repo, tmp_path, {"runs": [run()]}, "--repeats", "1", env=env)
    assert result.code == 0, result.stdout
    assert result.data["environment"]["skipped_checks"] == ["docker-leftovers"]
    assert result.data["environment"]["docker"] is False
    assert leftovers_of(result.data)["containers"] == []
    unreachable = full(repo, tmp_path, {"runs": [run()]}, "--repeats", "2", env={"DOCKER_HOST": "unix:///nonexistent"})
    assert unreachable.code == 0, unreachable.stdout
    assert unreachable.data["environment"]["skipped_checks"] == ["docker-leftovers"]


def fake_docker(tmp_path: Path, body: str) -> Path:
    """A `docker` script for unit tests of the listing code; it logs each argument list to args.log."""
    folder = tmp_path / "fake-bin"
    folder.mkdir(exist_ok=True)
    script = folder / "docker"
    script.write_text(f"#!/bin/bash\nprintf '%s\\n' \"$*\" >> {shlex.quote(str(tmp_path / 'args.log'))}\n{body}\n",
                      encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return folder


def test_docker_is_called_with_argument_lists_and_the_run_id_as_one_filter(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(fake_docker(tmp_path, "exit 0")))
    assert leftovers.marked("bbtg-eval-0123456789ab") == {"containers": [], "networks": [], "volumes": []}
    calls = (tmp_path / "args.log").read_text().splitlines()
    assert len(calls) == 6
    assert sum(call.endswith("--filter label=bbtg-eval-run=bbtg-eval-0123456789ab") for call in calls) == 3
    assert sum(call.endswith("--filter label=com.docker.compose.project=bbtg-eval-0123456789ab") for call in calls) == 3
    assert any(call.startswith("ps -a ") for call in calls)


def test_names_from_docker_are_only_data_and_capped(tmp_path, monkeypatch):
    body = """
    case "$1" in
      ps) for ((number = 1; number <= 250; number++)); do printf 'id%s\\tname-%s\\n' "$number" "$number"; done ;;
      network) printf 'n1\\t$(touch pwned)\\n' ;;
      *) exit 0 ;;
    esac
    """
    monkeypatch.setenv("PATH", str(fake_docker(tmp_path, body)))
    monkeypatch.chdir(tmp_path)
    after = leftovers.after_run("bbtg-eval-0123456789ab", set())
    assert len(after.marked["containers"]) == leftovers.MAX_NAMES
    assert after.omitted == {"containers": 50}
    assert after.marked["networks"] == ["$(touch pwned)"]
    assert not (tmp_path / "pwned").exists()


@pytest.mark.parametrize("failing", ["ps", "network", "volume"])
def test_a_failing_listing_is_unavailable_not_a_leftover(tmp_path, monkeypatch, failing):
    monkeypatch.setenv("PATH", str(fake_docker(tmp_path, f'[ "$1" = {failing} ] && {{ echo broken >&2; exit 1; }}; exit 0')))
    with pytest.raises(DockerUnavailable):
        leftovers.marked("bbtg-eval-0123456789ab")
    with pytest.raises(DockerUnavailable):
        leftovers.docker_ids()


def test_a_hanging_docker_is_unavailable(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(fake_docker(tmp_path, "/bin/sleep 30")))
    monkeypatch.setattr(leftovers, "DOCKER_TIMEOUT_S", 0.5)
    started = time.monotonic()
    with pytest.raises(DockerUnavailable):
        leftovers.docker_ids()
    assert time.monotonic() - started < 5


def test_one_listing_has_an_overall_time_budget(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(fake_docker(tmp_path, "/bin/sleep 0.4")))
    monkeypatch.setattr(leftovers, "DOCKER_BUDGET_S", 1)
    started = time.monotonic()
    with pytest.raises(DockerUnavailable):
        leftovers.after_run("bbtg-eval-0123456789ab", set())
    assert time.monotonic() - started < 5
    assert len((tmp_path / "args.log").read_text().splitlines()) < 6


def docker_breaking_after_the_command(tmp_path: Path) -> tuple[dict, str]:
    """PATH with a `docker` that lists nothing until the file `broken` exists, then fails."""
    flag = tmp_path / "broken"
    folder = fake_docker(tmp_path, f"[ -e {shlex.quote(str(flag))} ] && {{ echo daemon gone >&2; exit 1; }}; exit 0")
    return {"PATH": f"{folder}:{os.environ['PATH']}"}, f"touch {shlex.quote(str(flag))}"


def test_req064_docker_that_breaks_during_the_evaluation_is_not_a_skipped_check(repo, tmp_path):
    env, command = docker_breaking_after_the_command(tmp_path)
    result = full(repo, tmp_path, {"runs": [run_with(command)]}, "--repeats", "2", env=env)
    assert result.code == 2, result.stdout
    assert result.data["environment"]["skipped_checks"] == []
    problems = result.data["problems"]
    assert any("실행 1" in problem and "실행 뒤에는 읽지 못했다" in problem for problem in problems), problems
    assert any("실행 2" in problem and "실행 전에는 목록을 읽지 못했다" in problem for problem in problems), problems


def test_docker_that_never_worked_is_a_skipped_check_not_a_failure(repo, tmp_path):
    folder = fake_docker(tmp_path, "exit 1")
    env = {"PATH": f"{folder}:{os.environ['PATH']}"}
    result = full(repo, tmp_path, {"runs": [run()]}, "--repeats", "2", env=env)
    assert result.code == 0, result.stdout
    assert result.data["environment"]["skipped_checks"] == ["docker-leftovers"]


def test_new_unmarked_resources_are_found_by_comparing_ids(tmp_path, monkeypatch):
    body = """
    case "$*" in *--filter*) exit 0 ;; esac
    if [ "$1" = ps ]; then printf 'old\\told-name\\nnew\\tnew-name\\n'; fi
    exit 0
    """
    monkeypatch.setenv("PATH", str(fake_docker(tmp_path, body)))
    after = leftovers.after_run("bbtg-eval-0123456789ab", {("containers", "old")})
    assert after.unmarked == ["container:new-name"]
    assert after.marked == {"containers": [], "networks": [], "volumes": []}


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def kill_if_still_sleeping(pid_file: Path) -> None:
    """Teardown for a failing test: kills the recorded child when it is still the `sleep 600` it was."""
    if not pid_file.exists() or not pid_file.read_text().strip():
        return
    pid = int(pid_file.read_text())
    command = subprocess.run(["ps", "-p", str(pid), "-o", "command="], capture_output=True, text=True).stdout
    if "sleep 600" in command:
        os.kill(pid, signal.SIGKILL)


def test_req066_survivors_of_the_command_group_are_ended_and_make_the_run_unmet(repo, tmp_path):
    pid_file = repo / "child.pid"
    try:
        result = full(repo, tmp_path, {"runs": [run_with("sleep 600 >/dev/null 2>&1 & echo $! > child.pid")]},
                      "--repeats", "1")
        assert result.code == 1, result.stdout
        survivors = leftovers_of(result.data)["processes"]
        assert len(survivors) == 1 and "sleep" in survivors[0]
        assert any("프로세스가 남아" in problem for problem in result.data["problems"])
        deadline = time.monotonic() + 5
        child = int(pid_file.read_text())
        while alive(child) and time.monotonic() < deadline:
            time.sleep(0.1)
        assert not alive(child)
    finally:
        kill_if_still_sleeping(pid_file)


def test_req066_background_process_ended_before_the_command_returns_is_fine(repo, tmp_path):
    shell = "sleep 600 & child=$!; kill $child; wait $child; true"
    result = full(repo, tmp_path, {"runs": [run_with(shell)]}, "--repeats", "1")
    assert result.code == 0, result.stdout
    assert leftovers_of(result.data)["processes"] == []


@pytest.mark.docker
def test_req066_survivor_creating_a_marked_container_after_the_command_returned_is_stopped(repo, tmp_path, test_label):
    late = (f"( sleep 3; {start_container(test_label, f'{RUN_LABEL}=$BBTG_EVAL_RUN_ID')} ) >/dev/null 2>&1 &")
    result = full(repo, tmp_path, {"runs": [run_with(late)]}, "--repeats", "1")
    assert result.code == 1, result.stdout
    assert any("프로세스가 남아" in problem for problem in result.data["problems"])
    time.sleep(6)
    assert docker_ids("container", f"{TEST_LABEL}={test_label}") == []


CHILD_COMMAND = "sleep 600 & echo $! > child.pid; wait"


def test_req066_timeout_kills_the_group(repo, tmp_path):
    pid_file = repo / "child.pid"
    started = time.monotonic()
    try:
        result = run_eval(repo, "full", "--files", TEST_GLOB, "--rules", str(format_off(tmp_path)),
                          "--command", CHILD_COMMAND, "--timeout", "2", "--repeats", "1")
        assert time.monotonic() - started < 20
        # Zero executed target tests (no report could be written): not evaluated, per the contract's order.
        assert result.code == 2, result.stdout
        entry = result.data["runs"][0]
        assert entry["timed_out"] is True
        assert entry["exit_code"] is None
        assert any("시간 상한" in problem for problem in result.data["problems"])
        child = int(pid_file.read_text())
        assert not alive(child)
    finally:
        kill_if_still_sleeping(pid_file)


def test_sigterm_ends_the_command_group(repo, tmp_path):
    pid_file = repo / "child.pid"
    json_path = tmp_path / "result.json"
    process = subprocess.Popen(
        [str(BBTG_EVAL), "full", "--files", TEST_GLOB, "--rules", str(format_off(tmp_path)),
         "--command", CHILD_COMMAND, "--timeout", "600", "--repeats", "1", "--json", str(json_path)],
        cwd=repo, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    try:
        deadline = time.monotonic() + 30
        while not (pid_file.exists() and pid_file.read_text().strip()):
            assert time.monotonic() < deadline, "the command never started"
            time.sleep(0.1)
        child = int(pid_file.read_text())
        assert alive(child)
        os.kill(process.pid, signal.SIGTERM)
        assert process.wait(timeout=15) == 2
        assert not alive(child)
        assert json.loads(json_path.read_text(encoding="utf-8"))["verdict"] == "not_evaluated"
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
        kill_if_still_sleeping(pid_file)
