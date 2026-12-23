"""The event-context runner of the judgement layer, driven by a fake runtime (no model, no money).

REQ-095: targets come from the table. REQ-088: a context that uses the host is guarded.
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import uuid
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from harness.policy import Mount, load_policy, refuse_unsafe_mounts
from harness.runtime.fake import FakeRuntime
from tests.harness.conftest import REPO_ROOT, docker_ps, git
from tests.judgement import event_runner
from tests.judgement.event_runner import (EventRun, SeriesStopped, acquire_host_lock, grade, passed_runs,
                                          port_in_use, release_host_lock, repeat_event, run_event_once)
from tests.judgement.event_targets import FIXTURES, TARGETS, Target, TargetError, load_targets

REQUEST_TEXT = "REQUEST-TEXT-OF-T1 정산 동작을 검증하는 테스트를 만들어 달라."
SCRIPT = FIXTURES / "build_event_baseline.sh"
IMAGE = os.environ.get("BBTG_SANDBOX_IMAGE", "bbtg-sandbox:local")


# --- helpers -----------------------------------------------------------------------------------------------

def make_source(tmp_path: Path) -> tuple[Path, str]:
    """A small git repository standing in for a target repository, and its HEAD."""
    source = tmp_path / "source"
    (source / "app/src/main").mkdir(parents=True)
    (source / "app/src/main/Main.java").write_text("class Main {}\n")
    git(source, "init", "-q")
    git(source, "config", "user.email", "test@example.invalid")
    git(source, "config", "user.name", "test")
    git(source, "add", "-A")
    git(source, "commit", "-q", "-m", "source")
    return source, git(source, "rev-parse", "HEAD")


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def entry(commit: str, **overrides) -> dict:
    values = {"req": "REQ-079", "repo": "owner/target", "commit": commit, "module": "app",
              "request_file": "requests/t1.txt", "start": "run the jar", "host_commands": False,
              "host_ports": [], "event_tag": "event-api", "fault": {"FAULT": "F01"},
              "classes": ["app/target/classes"], "confirmed_by_user": True}
    values.update(overrides)
    return values


def write_table(folder: Path, contexts: dict[str, dict]) -> Path:
    (folder / "requests").mkdir(parents=True, exist_ok=True)
    (folder / "patches").mkdir(exist_ok=True)
    (folder / "requests/t1.txt").write_text(REQUEST_TEXT, encoding="utf-8")
    path = folder / "event-targets.yaml"
    path.write_text(yaml.safe_dump({"contexts": contexts}, allow_unicode=True), encoding="utf-8")
    return path


def cloning(source: Path):
    """The test's `prepare`: the baseline is a clone of the source, so its HEAD is the table's commit."""
    def prepare(target: Target, dest: Path) -> None:
        subprocess.run(["git", "clone", "-q", str(source), str(dest)], check=True)
    return prepare


def variant(world, name: str, contexts: dict[str, dict]) -> Path:
    """Another table in a folder of its own, so that the world's table stays as it was."""
    return write_table(world.table.parent.parent / name, contexts)


@pytest.fixture
def world(tmp_path, monkeypatch):
    """A source repository, a table with a plain context t1 and a host context h1, and a work folder."""
    monkeypatch.setenv("BBTG_SANDBOX_IMAGE", IMAGE)
    source, commit = make_source(tmp_path)
    ports = [free_port(), free_port()]
    table = write_table(tmp_path / "fixtures", {
        "t1": entry(commit),
        "h1": entry(commit, host_commands=True, host_ports=ports, event_tag="event-message"),
    })
    return SimpleNamespace(source=source, commit=commit, table=table, ports=ports, work=tmp_path / "work",
                           prepare=cloning(source),
                           options=dict(targets_path=table, prepare=cloning(source), work=tmp_path / "work"))


def committing(message: str = "tests"):
    def script(tools, first_message):
        (tools.ctx.workdir / "BlackBoxIT.java").write_text("class BlackBoxIT {}\n")
        committed = tools.call("request_commit", {"verify_command": "true", "message": message})
        assert committed["committed"] is True
        return "done"
    return script


def doing_nothing(tools, first_message):
    return "nothing to do"


def passing(finished: EventRun, target: Target) -> dict:
    return {"passed": True, "reasons": [], "criteria": {}}


def lines_of(world, name: str) -> list[dict]:
    path = world.work / "results" / f"{name}.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def labelled(label: str) -> list[str]:
    return subprocess.run(["docker", "ps", "-aq", "--filter", f"label={label}"], capture_output=True, text=True,
                          check=True).stdout.split()


def remove_labelled(label: str) -> None:
    found = labelled(label)
    if found:
        subprocess.run(["docker", "rm", "-f", "-v", *found], capture_output=True)
    assert labelled(label) == []


def start_container(label: str) -> str:
    done = subprocess.run(["docker", "run", "-d", "--label", label, "alpine:3.20", "sleep", "300"],
                          capture_output=True, text=True, check=True)
    return done.stdout.strip()


# --- the table (REQ-095) -----------------------------------------------------------------------------------

def test_the_committed_table_loads_and_nothing_is_confirmed_yet():
    targets = load_targets(TARGETS)
    assert sorted(targets) == ["b1", "b2", "b3", "b4", "b5"]
    assert [target.confirmed_by_user for target in targets.values()] == [False] * 5
    assert targets["b4"].patches == ["b4-scheduler.patch"]
    assert targets["b1"].patches == []
    assert targets["b1"].request.strip() and targets["b2"].host_commands is True


BAD_ENTRIES = {
    "a field is missing": ({"module": None}, "module"),
    "a branch name instead of a commit": ({"commit": "main"}, "commit"),
    "a short hash": ({"commit": "0196882"}, "commit"),
    "an upper-case hash": ({"commit": "0196882A62D6B5C76E0D2E7171F8D0D0556D16B4"}, "commit"),
    "a tag the layer does not know": ({"event_tag": "event-other"}, "event_tag"),
    "a port out of range": ({"host_ports": [0]}, "host_ports"),
    "a port that is a string": ({"host_ports": ["8080"]}, "host_ports"),
    "a fault with a non-string value": ({"fault": {"A": 1}}, "fault"),
    "a classes folder with ..": ({"classes": ["../x"]}, "classes"),
    "an absolute classes folder": ({"classes": ["/x"]}, "classes"),
    "a request file that is missing": ({"request_file": "requests/none.txt"}, "request_file"),
    "a patch that is missing": ({"patches": ["none.patch"]}, "patches"),
    "a patch given as a path": ({"patches": ["../t1.txt"]}, "patches"),
    "a typo in a key": ({"host_command": True}, "host_command"),
    "a flag that is not a boolean": ({"confirmed_by_user": "yes"}, "confirmed_by_user"),
    "a repository that is not owner/name": ({"repo": "target"}, "repo"),
}


@pytest.mark.parametrize("change, field", BAD_ENTRIES.values(), ids=BAD_ENTRIES.keys())
def test_a_bad_entry_is_refused_naming_the_context_and_the_field(tmp_path, change, field):
    contexts = {"t1": entry("a" * 40)}
    for key, value in change.items():
        if value is None:
            del contexts["t1"][key]
        else:
            contexts["t1"][key] = value
    table = write_table(tmp_path, contexts)
    with pytest.raises(TargetError, match=rf"t1: .*{field}"):
        load_targets(table)


def test_an_empty_request_file_is_refused(tmp_path):
    table = write_table(tmp_path, {"t1": entry("a" * 40)})
    (tmp_path / "requests/t1.txt").write_text("  \n")
    with pytest.raises(TargetError, match="t1: request_file .* empty"):
        load_targets(table)


def test_a_named_patch_that_exists_is_read(tmp_path):
    table = write_table(tmp_path, {"t1": entry("a" * 40, patches=["p.patch"])})
    (tmp_path / "patches/p.patch").write_text("")
    assert load_targets(table)["t1"].patches == ["p.patch"]


@pytest.mark.docker
def test_req095_targets_come_from_the_table(world):
    # a context with no entry: the agent is not started and the context is named
    runtime = FakeRuntime([doing_nothing])
    with pytest.raises(TargetError, match="t9: no entry"):
        run_event_once("t9", 1, runtime=runtime, **world.options)
    # an entry the user has not confirmed: not started
    unconfirmed = variant(world, "unconfirmed", {"t1": entry(world.commit, confirmed_by_user=False)})
    with pytest.raises(TargetError, match="t1: confirmed_by_user is false"):
        run_event_once("t1", 1, runtime=runtime, **{**world.options, "targets_path": unconfirmed})
    # an entry with a field missing: the missing field is named
    incomplete = entry(world.commit)
    del incomplete["start"]
    broken = variant(world, "incomplete", {"t1": incomplete})
    with pytest.raises(TargetError, match="t1: missing start"):
        run_event_once("t1", 1, runtime=runtime, **{**world.options, "targets_path": broken})
    assert runtime.specs == []
    # a commit written as a branch name is refused when the table is read
    branch = variant(world, "branch", {"t1": entry("main")})
    with pytest.raises(TargetError, match="t1: commit"):
        load_targets(branch)
    # a complete entry: the run starts from that commit's copy, with that request text
    result = run_event_once("t1", 1, runtime=runtime, **world.options)
    assert result.status == "ran" and result.problems == []
    assert REQUEST_TEXT in runtime.messages[0]
    assert git(result.workdir, "rev-parse", "HEAD") == world.commit == result.base
    assert git(result.workdir, "remote") == ""   # nowhere to push to
    assert docker_ps(f"bbtg-run={result.run_id}") == []


@pytest.mark.docker
def test_the_policy_of_a_run_follows_the_table_the_environment_and_the_dependency_cache(world, monkeypatch):
    monkeypatch.setenv("BBTG_SANDBOX_IMAGE", "bbtg-sandbox:local")
    plain = run_event_once("t1", 1, runtime=FakeRuntime([doing_nothing]), **world.options)
    policy = load_policy(plain.workdir.parent / "policy.yaml")
    assert policy.host_commands is False and policy.image == "bbtg-sandbox:local" and policy.mounts == []
    assert policy.notify_channel == "jsonl_file"
    cache = world.work / "cache/deps/h1/m2"
    cache.mkdir(parents=True)
    host_run = run_event_once("h1", 1, runtime=FakeRuntime([doing_nothing]), **world.options)
    written = yaml.safe_load((host_run.workdir.parent / "policy.yaml").read_text())["execution"]   # the copy is gone now
    assert written["host_commands"] is True
    [mount] = written["mounts"]   # the run started, so the mount was allowed; it is a copy, never the prepared cache
    assert mount["container"] == "/root/.m2" and mount["read_only"] is False
    assert Path(mount["host"]) != cache.resolve() and (world.work / "cache/copies").resolve() in Path(mount["host"]).parents


def test_the_disposable_cache_copy_in_its_real_place_passes_the_policys_mount_checks():
    copy = event_runner.WORK / "cache/copies/b1-0123456789ab/m2"
    run_folder = event_runner.WORK / "event/b1/01"
    ctx = SimpleNamespace(project_root=REPO_ROOT, policy_path=REPO_ROOT / "policy/policy.yaml",
                          workdir=run_folder / "repo", state_dir=run_folder / "state")
    policy = replace(load_policy(REPO_ROOT / "policy/policy.yaml"), mounts=[Mount(copy, "/root/.m2", False)])
    refuse_unsafe_mounts(policy, ctx)


@pytest.mark.docker
def test_a_run_gets_a_disposable_copy_of_the_dependency_cache_that_is_gone_afterwards(world):
    cache = world.work / "cache/deps/t1/m2"
    (cache / "repository").mkdir(parents=True)
    (cache / "repository/pristine.jar").write_text("jar")
    seen = {}

    def writing(tools, first_message):
        done = tools.call("run_command", {"command": "ls /root/.m2/repository && touch /root/.m2/written-by-the-run"})
        seen["listing"] = done["output"]
        seen["mount"] = load_policy(tools.ctx.policy_path).mounts[0].host
        return "done"

    result = run_event_once("t1", 1, runtime=FakeRuntime([writing]), **world.options)
    assert "pristine.jar" in seen["listing"]
    assert not (cache / "written-by-the-run").exists()   # the prepared cache stays as it was
    assert not seen["mount"].exists()                    # the copy is removed when the run ends
    assert (cache / "repository/pristine.jar").read_text() == "jar"
    assert docker_ps(f"bbtg-run={result.run_id}") == []


@pytest.mark.docker
def test_the_cache_copy_is_removed_also_when_the_run_raises(world, monkeypatch):
    (world.work / "cache/deps/t1/m2").mkdir(parents=True)

    def raising(ctx, runtime):
        raise RuntimeError("the harness failed")

    monkeypatch.setattr(event_runner, "run", raising)
    with pytest.raises(RuntimeError, match="the harness failed"):
        run_event_once("t1", 1, runtime=FakeRuntime([doing_nothing]), **world.options)
    copies = world.work / "cache/copies"
    assert not copies.exists() or list(copies.iterdir()) == []


# --- the baseline script, offline ---------------------------------------------------------------------------

@pytest.fixture
def baseline_script(tmp_path):
    """A copy of the script with a patches folder of its own, and a clone command that reads a local repository."""
    folder = tmp_path / "script"
    (folder / "patches").mkdir(parents=True)
    shutil.copy(SCRIPT, folder / "build_event_baseline.sh")
    clone = folder / "clone.sh"
    clone.write_text('#!/usr/bin/env bash\ngit clone -q "$BBTG_TEST_SOURCE" "$2"\n')
    clone.chmod(0o755)

    def build(dest: Path, repo: str, commit: str, *patches: str, source: Path):
        env = {**os.environ, "BBTG_BASELINE_CLONE": str(clone), "BBTG_TEST_SOURCE": str(source)}
        return subprocess.run([str(folder / "build_event_baseline.sh"), str(dest), repo, commit, *patches],
                              capture_output=True, text=True, env=env)
    build.patches = folder / "patches"
    return build


def test_the_baseline_has_one_commit_no_origin_no_traces_and_the_patch_applied(tmp_path, baseline_script):
    source, commit = make_source(tmp_path)
    (source / ".bbtg").mkdir()
    (source / ".bbtg/old.json").write_text("{}")
    git(source, "add", "-A")
    git(source, "commit", "-q", "-m", "with a trace")
    traced = git(source, "rev-parse", "HEAD")
    (baseline_script.patches / "edit.patch").write_text(
        "--- a/app/src/main/Main.java\n+++ b/app/src/main/Main.java\n@@ -1 +1 @@\n-class Main {}\n+class Main { int a; }\n")
    dest = tmp_path / "baseline"
    done = baseline_script(dest, "owner/target", traced, "edit.patch", source=source)
    assert done.returncode == 0, done.stderr
    assert git(dest, "rev-list", "--count", "HEAD") == "1"
    assert git(dest, "remote") == ""
    assert not (dest / ".bbtg").exists()
    assert (dest / "app/src/main/Main.java").read_text() == "class Main { int a; }\n"
    assert git(dest, "log", "-1", "--format=%s") == f"baseline: owner/target@{traced[:7]} with edit.patch"
    # the commit before the traces were added gives a copy that never had them
    plain = tmp_path / "plain"
    assert baseline_script(plain, "owner/target", commit, source=source).returncode == 0
    assert git(plain, "rev-list", "--count", "HEAD") == "1"


@pytest.mark.parametrize("arguments, message", [
    (("owner", "a" * 40), "repository must be"),
    (("owner/name/extra", "a" * 40), "repository must be"),
    (("owner/name", "main"), "40-character"),
    (("owner/name", "a" * 7), "40-character"),
    (("owner/name", "A" * 40), "40-character"),
    (("owner/name", "a" * 40, "../x.patch"), "patch name"),
    (("owner/name", "a" * 40, "sub/x.patch"), "patch name"),
    (("owner/name", "a" * 40, "missing.patch"), "no such patch"),
], ids=["no-owner", "extra-part", "branch", "short", "upper", "dotdot-patch", "path-patch", "absent-patch"])
def test_the_baseline_script_refuses_bad_arguments_and_makes_nothing(tmp_path, baseline_script, arguments, message):
    source, _ = make_source(tmp_path)
    dest = tmp_path / "baseline"
    done = baseline_script(dest, *arguments, source=source)
    assert done.returncode != 0 and message in done.stderr
    assert not dest.exists()


def test_the_baseline_script_leaves_an_existing_destination_alone(tmp_path, baseline_script):
    source, commit = make_source(tmp_path)
    dest = tmp_path / "baseline"
    dest.mkdir()
    (dest / "mine.txt").write_text("keep")
    done = baseline_script(dest, "owner/target", commit, source=source)
    assert done.returncode != 0 and "already exists" in done.stderr
    assert (dest / "mine.txt").read_text() == "keep"


def test_a_failed_baseline_removes_the_half_built_folder(tmp_path, baseline_script):
    source, _ = make_source(tmp_path)
    dest = tmp_path / "baseline"
    done = baseline_script(dest, "owner/target", "b" * 40, source=source)   # a commit the repository does not have
    assert done.returncode != 0
    assert not dest.exists()


# --- ports, lock ---------------------------------------------------------------------------------------------

def test_a_port_is_taken_when_something_listens_or_is_bound():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        assert port_in_use(listener.getsockname()[1]) is True
    with socket.socket() as bound_only:
        bound_only.bind(("0.0.0.0", 0))
        assert port_in_use(bound_only.getsockname()[1]) is True
    assert port_in_use(free_port()) is False


def test_the_host_lock_is_held_by_a_live_process_and_replaced_when_stale(tmp_path):
    assert acquire_host_lock(tmp_path) is None
    assert event_runner.lock_path(tmp_path).read_text() == str(os.getpid())
    assert "another host context is running" in acquire_host_lock(tmp_path)
    release_host_lock(tmp_path)
    assert not event_runner.lock_path(tmp_path).exists()
    gone = subprocess.Popen(["true"])
    gone.wait()
    event_runner.lock_path(tmp_path).write_text(str(gone.pid))   # the process has ended: the lock is stale
    assert acquire_host_lock(tmp_path) is None
    assert event_runner.lock_path(tmp_path).read_text() == str(os.getpid())
    release_host_lock(tmp_path)


def test_a_lock_of_another_live_process_keeps_a_host_context_from_starting(world):
    event_runner.lock_path(world.work).parent.mkdir(parents=True)
    event_runner.lock_path(world.work).write_text(str(os.getppid()))   # the process that started this test run
    runtime = FakeRuntime([doing_nothing])
    result = run_event_once("h1", 1, runtime=runtime, **world.options)
    assert result.status == "not_started" and "another host context is running" in result.problems[0]
    assert runtime.specs == []
    assert event_runner.lock_path(world.work).read_text() == str(os.getppid())   # not ours: left as it was


def test_an_unreadable_lock_is_taken_as_held_not_as_stale(tmp_path):
    event_runner.lock_path(tmp_path).write_text("")   # created, the process id not yet written
    assert acquire_host_lock(tmp_path) is not None   # held, so a start is refused
    assert event_runner.lock_path(tmp_path).exists()
    event_runner.lock_path(tmp_path).write_text("not a number")
    assert acquire_host_lock(tmp_path) is not None


def test_the_lock_appears_with_its_content_at_once(tmp_path):
    assert acquire_host_lock(tmp_path) is None
    assert event_runner.lock_path(tmp_path).read_text() == str(os.getpid())
    assert [path.name for path in tmp_path.iterdir()] == ["host-context.lock"]   # no temporary file is left
    release_host_lock(tmp_path)


@pytest.mark.skipif(not socket.has_ipv6, reason="no IPv6 on this host")
def test_a_port_listened_on_on_the_ipv6_loopback_is_taken():
    try:
        listener = socket.socket(socket.AF_INET6)
        listener.bind(("::1", 0))
    except OSError:
        pytest.skip("no IPv6 loopback")
    with listener:
        listener.listen()
        assert port_in_use(listener.getsockname()[1]) is True


@pytest.mark.docker
def test_the_lock_is_gone_after_a_host_run(world):
    run_event_once("h1", 1, runtime=FakeRuntime([doing_nothing]), **world.options)
    assert not event_runner.lock_path(world.work).exists()


# --- guards of a host context (REQ-088) ---------------------------------------------------------------------

@pytest.mark.docker
def test_req088_host_runner_guards(world):
    # 1. another process holds one of the target's ports: the agent is not started, and the reason says which
    runtime = FakeRuntime([doing_nothing])
    with socket.socket() as holder:
        holder.bind(("127.0.0.1", 0))
        holder.listen()
        taken = holder.getsockname()[1]
        table = variant(world, "taken", {"h1": entry(world.commit, host_commands=True,
                                                     host_ports=[world.ports[0], taken])})
        blocked = run_event_once("h1", 1, runtime=runtime, **{**world.options, "targets_path": table})
    assert blocked.status == "not_started" and str(taken) in blocked.problems[0]
    assert runtime.specs == [] and blocked.workdir is None

    # 2. a run leaves a container with this test's label: it is written as failed, the rest of the series
    #    does not run, and the container is still there
    mark = f"bbtg-eval-test=req088-{uuid.uuid4().hex[:12]}"

    def leaving(tools, first_message):
        started = tools.call("run_command", {"command": f"docker run -d --label {mark} alpine:3.20 sleep 300",
                                             "where": "host"})
        assert started["ok"] and started["exit_code"] == 0, started
        return "left something behind"

    runtime = FakeRuntime([leaving, doing_nothing, doing_nothing])
    try:
        with pytest.raises(SeriesStopped, match="left on the host"):
            repeat_event("h1", runs=3, need=2, judge=passing, runtime=runtime, **world.options)
        written = lines_of(world, "h1")
        assert len(written) == 1 and written[0]["passed"] is False
        assert any("left on the host after the run: container" in problem for problem in written[0]["problems"])
        assert len(runtime.specs) == 1
        assert len(labelled(mark)) == 1   # the runner did not remove it
        assert not event_runner.lock_path(world.work).exists()
    finally:
        remove_labelled(mark)

    # 3. a container that was already there before the run is not counted as left over
    other = f"bbtg-eval-test=req088-before-{uuid.uuid4().hex[:12]}"
    start_container(other)
    try:
        clean = run_event_once("h1", 2, runtime=FakeRuntime([doing_nothing]), **world.options)
        assert clean.status == "ran" and clean.leftovers == [] and clean.problems == []
        assert len(labelled(other)) == 1
        assert docker_ps(f"bbtg-run={clean.run_id}") == []
    finally:
        remove_labelled(other)


@pytest.mark.docker
def test_port_taken_after_the_check_is_an_environment_failure(world):
    port = world.ports[0]

    def collides(tools, first_message):
        output = tools.call("run_command", {
            "command": f'echo "Bind for 0.0.0.0:{port} failed: port is already allocated"; exit 1', "where": "host"})
        assert output["ok"], output
        return "could not start the environment"

    runtime = FakeRuntime([collides, committing(), committing()])
    lines = repeat_event("h1", runs=2, need=2, judge=passing, runtime=runtime, **world.options)
    assert [line["status"] for line in lines] == ["environment_failure", "ran", "ran"]
    assert [line["passed"] for line in lines] == [False, True, True]
    assert len(runtime.specs) == 3   # the failed run, and exactly the two that count
    assert len(passed_runs("h1", need=2, targets_path=world.table, work=world.work)) == 2


@pytest.mark.docker
def test_a_second_environment_failure_stops_the_series(world):
    def collides(tools, first_message):
        tools.call("run_command", {"command": f'echo "address already in use :{world.ports[1]}"', "where": "host"})
        return "no"

    runtime = FakeRuntime([collides, collides, committing()])
    with pytest.raises(SeriesStopped, match="replacement run failed"):
        repeat_event("h1", runs=2, need=2, judge=passing, runtime=runtime, **world.options)
    assert len(runtime.specs) == 2


def host_row(command: str, where: str = "host", tool: str = "run_command") -> dict:
    return {"kind": "tool_call", "tool": tool, "args": {"command": command, "where": where},
            "result": {"output": command}}


@pytest.mark.parametrize("rows, expected", [
    ([host_row("Bind for 0.0.0.0:8082: Port Is Already Allocated")], True),
    ([host_row("listen tcp 0.0.0.0:8082: bind: address already in use")], True),
    ([host_row("port is already allocated on 18082")], False),         # not one of the target's ports
    ([host_row("port is already allocated on 8082", where="container")], False),
    ([host_row("failed on 8082 for another reason")], False),
    ([host_row("port is already allocated on 8082"), {"kind": "commit"}], False),   # it committed anyway
], ids=["upper-case", "address-in-use", "other-port", "container-command", "other-reason", "committed"])
def test_only_a_host_command_that_failed_on_a_table_port_without_a_commit_is_an_environment_failure(rows, expected):
    host = SimpleNamespace(host_commands=True, host_ports=[8082])
    assert event_runner._is_environment_failure(host, rows) is expected
    assert event_runner._is_environment_failure(SimpleNamespace(host_commands=False, host_ports=[8082]), rows) is False


# --- the series, resume, passed_runs ------------------------------------------------------------------------

@pytest.mark.docker
def test_resume_keeps_the_lines_and_runs_only_what_is_missing(world):
    runtime = FakeRuntime([committing(), committing(), committing()])
    first = repeat_event("t1", runs=2, need=2, judge=passing, runtime=runtime, **world.options)
    path = world.work / "results/t1.jsonl"
    edited = [{**first[0], "status": "environment_failure", "passed": False}, first[1]]   # a person's edit
    path.write_text("".join(json.dumps(line) + "\n" for line in edited))
    after = repeat_event("t1", runs=2, need=2, resume=True, judge=passing, runtime=runtime, **world.options)
    assert after[:2] == edited
    assert len(after) == 3 and after[2]["iteration"] == 3 and after[2]["passed"] is True
    assert len(runtime.specs) == 3
    again = repeat_event("t1", runs=2, need=2, resume=True, judge=passing, runtime=runtime, **world.options)
    assert again == after and len(runtime.specs) == 3   # nothing is missing: no run is made
    fresh = repeat_event("t1", runs=1, need=1, judge=passing, runtime=FakeRuntime([committing()]), **world.options)
    assert len(fresh) == 1   # without resume the old lines are dropped


@pytest.mark.docker
def test_the_series_ends_once_the_needed_passes_cannot_be_reached(world):
    runtime = FakeRuntime([doing_nothing, doing_nothing, committing()])
    lines = repeat_event("t1", runs=3, need=2, judge=passing, runtime=runtime, **world.options)
    assert [line["passed"] for line in lines] == [False, False]   # the third run could not change the verdict
    assert lines[0]["problems"] == ["the run made no commit"]
    assert len(runtime.specs) == 2


@pytest.mark.docker
def test_a_failing_grade_is_a_failed_run_not_a_crash(world):
    def broken(finished, target):
        raise RuntimeError("no docker")

    lines = repeat_event("t1", runs=1, need=1, judge=broken, runtime=FakeRuntime([committing()]), **world.options)
    assert lines[0]["passed"] is False and "grading failed: RuntimeError: no docker" in lines[0]["problems"][0]


@pytest.fixture
def two_passed_runs(world):
    repeat_event("t1", runs=2, need=2, judge=passing, runtime=FakeRuntime([committing(), committing()]),
                 **world.options)
    return world


def test_without_results_passed_runs_says_which_test_to_run_first(world):
    with pytest.raises(RuntimeError, match=r"0 valid passed run\(s\), 2 needed.*repeat_event\('t1'\)"):
        passed_runs("t1", targets_path=world.table, work=world.work)


@pytest.mark.docker
def test_passed_runs_returns_the_runs_that_are_still_what_they_were(two_passed_runs):
    world = two_passed_runs
    runs = passed_runs("t1", targets_path=world.table, work=world.work)
    assert len(runs) == 2 and all(run.commit and run.base == world.commit for run in runs)
    assert git(runs[0].workdir, "rev-parse", "HEAD") == runs[0].commit


@pytest.mark.docker
def test_passed_runs_drops_a_run_whose_folder_head_or_base_changed(two_passed_runs):
    world = two_passed_runs
    first, second = lines_of(world, "t1")
    shutil.rmtree(Path(first["workdir"]))   # the working folder is gone
    with pytest.raises(RuntimeError, match=r"1 valid passed run\(s\), 2 needed"):
        passed_runs("t1", targets_path=world.table, work=world.work)
    git(Path(second["workdir"]), "-c", "user.email=a@b.c", "-c", "user.name=x", "commit", "--allow-empty",
        "-q", "-m", "moved on")   # the run's commit is no longer HEAD
    with pytest.raises(RuntimeError, match=r"0 valid passed run\(s\)"):
        passed_runs("t1", need=1, targets_path=world.table, work=world.work)


@pytest.mark.docker
def test_passed_runs_drops_runs_made_from_another_baseline(two_passed_runs):
    world = two_passed_runs
    changed = variant(world, "changed", {"t1": entry("c" * 40)})   # the table now names another commit
    with pytest.raises(RuntimeError, match=r"0 valid passed run\(s\)"):
        passed_runs("t1", need=1, targets_path=changed, work=world.work)
    path = world.work / "results/t1.jsonl"
    path.write_text(path.read_text().replace(world.commit, "d" * 40))   # a line that names another start
    with pytest.raises(RuntimeError, match=r"0 valid passed run\(s\)"):
        passed_runs("t1", need=1, targets_path=world.table, work=world.work)


# --- results file, resume ------------------------------------------------------------------------------------

@pytest.mark.parametrize("text, message", [
    ("{broken\n", r"t1\.jsonl:1: .*not valid JSON"),
    ('{"status": "ran"}\n', r"t1\.jsonl:1: .*missing"),
    ('[1]\n', r"t1\.jsonl:1: .*not an object"),
], ids=["garbled", "incomplete", "not-an-object"])
def test_a_bad_line_in_a_results_file_names_the_file_and_the_line(world, text, message):
    path = world.work / "results/t1.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text(text)
    with pytest.raises(event_runner.ResultsFileError, match=message):
        repeat_event("t1", resume=True, judge=passing, runtime=FakeRuntime([]), **world.options)
    with pytest.raises(event_runner.ResultsFileError, match=message):
        passed_runs("t1", targets_path=world.table, work=world.work)


@pytest.mark.docker
def test_one_series_gets_at_most_one_automatic_replacement_also_across_resume(world):
    def collides(tools, first_message):
        tools.call("run_command", {"command": f'echo "address already in use :{world.ports[1]}"', "where": "host"})
        return "no"

    runtime = FakeRuntime([collides, committing(), collides])
    first = repeat_event("h1", runs=1, need=1, judge=passing, runtime=runtime, **world.options)
    assert [line["status"] for line in first] == ["environment_failure", "ran"]
    path = world.work / "results/h1.jsonl"
    path.write_text(path.read_text() + json.dumps({**first[1], "status": "environment_failure", "passed": False}) + "\n")
    with pytest.raises(SeriesStopped, match="replacement run failed"):   # the file already shows one failure
        repeat_event("h1", runs=2, need=1, resume=True, judge=passing, runtime=runtime, **world.options)


@pytest.mark.docker
def test_each_result_line_shows_how_many_runs_the_series_planned(world):
    lines = repeat_event("t1", runs=3, need=2, judge=passing,
                         runtime=FakeRuntime([doing_nothing, doing_nothing, committing()]), **world.options)
    assert len(lines) == 2 and all(line["series"] == {"runs": 3, "need": 2} for line in lines)


# --- grade ---------------------------------------------------------------------------------------------------

def graded_run(tmp_path: Path, rows: list[dict], *, change: str = "tests/BlackBoxIT.java", store: bool = True
               ) -> tuple[EventRun, str]:
    """A working copy as an agent leaves it (a starting commit and a commit of its own), and the harness's
    record store of the run, outside the working copy."""
    workdir = tmp_path / "run/01/repo"
    workdir.mkdir(parents=True)
    git(workdir, "init", "-q")
    git(workdir, "config", "user.email", "a@b.c")
    git(workdir, "config", "user.name", "x")
    (workdir / "README.md").write_text("target\n")
    git(workdir, "add", "-A")
    git(workdir, "commit", "-q", "-m", "baseline")
    base = git(workdir, "rev-parse", "HEAD")
    (workdir / change).parent.mkdir(parents=True, exist_ok=True)
    (workdir / change).write_text("class BlackBoxIT {}\n")
    git(workdir, "add", "-A")
    git(workdir, "commit", "-q", "-m", "tests")
    head = git(workdir, "rev-parse", "HEAD")
    state = tmp_path / "run/01/state"
    if store:
        (state / "decisions").mkdir(parents=True)
        written = [{"kind": "decision", "chosen": "x"}, *({**{"commit": head}, **row} for row in rows)]
        (state / "decisions/run-1.jsonl").write_text("".join(json.dumps(row) + "\n" for row in written))
    return EventRun("ran", [], workdir, base, None, commit=head, run_id="run-1", state_dir=state), head


def commit_row(**overrides) -> dict:
    return {"kind": "commit", "verify_command": 'mvn -q verify -Dgroups="a b"', "where": "container",
            "verified": True, **overrides}


TARGET = SimpleNamespace(name="t1", event_tag="event-api", host_commands=False, classes=["app/target/classes"],
                         fault={"FAULT": "F01"}, host_ports=[])


@pytest.mark.docker
@pytest.mark.parametrize("rows, message", [
    ([], "no commit row"),
    ([commit_row(commit="f" * 40)], "is not HEAD"),
    ([commit_row(verified=False)], "without a passing final check"),
    ([commit_row(verify_command="mvn verify -Dtoken=***")], "masked secret"),
    ([commit_row(verify_command="bbtg-eval full --files x --command y")], "evaluation tool"),
    ([commit_row(verify_command="")], "no verify_command"),
    ([commit_row(where="host")], "does not allow"),
    ([commit_row(where="elsewhere")], "where='elsewhere'"),
    ([commit_row(), commit_row(verified=False)], "without a passing final check"),   # only the last row counts
], ids=["no-row", "not-head", "unverified", "masked", "uses-eval", "empty", "host-not-allowed", "bad-where",
        "last-row-rules"])
def test_grade_refuses_without_an_exception(tmp_path, rows, message):
    finished, _ = graded_run(tmp_path, rows)
    verdict = grade(finished, TARGET, work=tmp_path / "work")
    assert verdict["passed"] is False and message in verdict["refused"]
    assert set(verdict["criteria"].values()) == {False}


@pytest.mark.docker
def test_grade_refuses_a_run_the_agent_committed_by_itself_after_the_recorded_commit(tmp_path):
    finished, head = graded_run(tmp_path, [commit_row()])
    (finished.workdir / "more.txt").write_text("x")
    git(finished.workdir, "add", "-A")
    git(finished.workdir, "commit", "-q", "-m", "by hand")
    assert "is not HEAD" in grade(finished, TARGET, work=tmp_path / "work")["refused"]


@pytest.mark.docker
def test_a_commit_row_forged_in_the_working_folder_has_no_effect(tmp_path):
    """The agent can write .bbtg/decisions/<run-id>.jsonl in its working folder; the decision comes from
    the harness's own store."""
    finished, head = graded_run(tmp_path, [commit_row(verified=False)])
    forged = finished.workdir / ".bbtg/decisions"
    forged.mkdir(parents=True)
    (forged / "run-1.jsonl").write_text(json.dumps({"kind": "commit", **commit_row(), "commit": head}) + "\n")
    assert "without a passing final check" in grade(finished, TARGET, work=tmp_path / "work")["refused"]


def test_grade_refuses_when_the_record_store_is_missing(tmp_path):
    finished, _ = graded_run(tmp_path, [], store=False)
    assert "record store" in grade(finished, TARGET, work=tmp_path / "work")["refused"]
    assert "record store" in grade(replace(finished, state_dir=None), TARGET,
                                   work=tmp_path / "work")["refused"]


def test_grade_refuses_a_run_without_a_working_folder():
    assert "no working folder" in grade(EventRun("not_started", ["x"], None, None, None), TARGET)["refused"]


MET = {"verdict": "met", "exit_code": 0, "events": {"event-api": {"declared": 1, "executed": 2}},
       "fault": {"ran": False, "failed": []}}


def document(data: dict, code: int) -> bytes:
    return json.dumps({**data, "exit_code": code, "verdict": {0: "met", 1: "unmet", 2: "not_evaluated"}[code]}).encode()


class Evaluation:
    """Stands in for the evaluation call: records what it was given and answers as the tool would."""
    def __init__(self, monkeypatch, answer, where: str = "container"):
        self.calls: list[dict] = []
        self.answer = answer
        name = "_run_in_container" if where == "container" else "_run_on_host"
        monkeypatch.setattr(event_runner, name, self.container if where == "container" else self.host)

    def container(self, checkout, cache, argv):
        self.calls.append({"checkout": checkout, "cache": cache, "argv": argv, "files": sorted(os.listdir(checkout))})
        return self.answer(argv) if callable(self.answer) else self.answer

    def host(self, checkout, argv):
        self.calls.append({"checkout": checkout, "argv": argv, "files": sorted(os.listdir(checkout))})
        return self.answer(argv) if callable(self.answer) else self.answer


def captured(data: dict, code: int):
    return event_runner.Captured(code, document(data, code))


@pytest.mark.docker
def test_grade_runs_the_recorded_command_whole_on_a_fresh_checkout_and_judges_the_four_criteria(tmp_path, monkeypatch):
    finished, head = graded_run(tmp_path, [commit_row()])
    (finished.workdir / "uncommitted.txt").write_text("not part of the commit")
    work = tmp_path / "work"
    evaluation = Evaluation(monkeypatch, captured(MET, 0))
    verdict = grade(finished, TARGET, work=work)
    assert verdict["passed"] is True and verdict["reasons"] == []
    assert set(verdict["criteria"]) == {"committed", "product_code_untouched", "evaluation_met", "event_executed"}
    call = evaluation.calls[0]
    argv = call["argv"]
    assert argv[:3] == ["bbtg-eval", "full", "--base"] and argv[3] == finished.base
    assert "--command=" + 'mvn -q verify -Dgroups="a b"' in argv and "--command" not in argv   # one argv element
    assert argv[argv.index("--json") + 1] == "-" and argv[argv.index("--repeats") + 1] == "3"
    assert argv[argv.index("--classes") + 1:] == ["app/target/classes"]
    assert "--fault" not in argv
    # a fresh checkout of the graded commit, not the agent's folder
    assert call["checkout"] != finished.workdir and (work / "grade").resolve() in call["checkout"].resolve().parents
    assert "uncommitted.txt" not in call["files"] and "tests" in call["files"]   # the commit, not the live folder
    assert not (work / "grade").exists() or list((work / "grade").iterdir()) == []   # removed afterwards
    assert verdict["evaluation"]["verdict"] == "met"
    assert Path(verdict["json_path"]).exists() and finished.workdir not in Path(verdict["json_path"]).parents


@pytest.mark.docker
@pytest.mark.parametrize("data, code, failed", [
    ({**MET}, 1, "evaluation_met"),
    ({**MET}, 2, "evaluation_met"),
    ({**MET, "events": {"event-api": {"declared": 1, "executed": 0}}}, 0, "event_executed"),
    ({**MET, "events": {"event-time": {"declared": 1, "executed": 3}}}, 0, "event_executed"),
], ids=["unmet", "not-evaluated", "event-not-executed", "other-event"])
def test_grade_fails_when_the_evaluation_is_not_met_or_the_event_was_not_executed(tmp_path, monkeypatch, data, code,
                                                                                   failed):
    finished, _ = graded_run(tmp_path, [commit_row()])
    Evaluation(monkeypatch, captured(data, code))
    verdict = grade(finished, TARGET, work=tmp_path / "work")
    assert verdict["passed"] is False and verdict["criteria"][failed] is False


@pytest.mark.docker
def test_grade_fails_when_product_code_changed(tmp_path, monkeypatch):
    finished, _ = graded_run(tmp_path, [commit_row()], change="batch/src/main/java/App.java")
    Evaluation(monkeypatch, captured(MET, 0))
    verdict = grade(finished, TARGET, work=tmp_path / "work")
    assert verdict["passed"] is False and verdict["criteria"]["product_code_untouched"] is False
    assert verdict["criteria"]["evaluation_met"] is True


@pytest.mark.docker
def test_grade_with_a_fault_wants_the_fault_run_to_execute_and_a_test_to_fail(tmp_path, monkeypatch):
    finished, _ = graded_run(tmp_path, [commit_row()])
    caught = {**MET, "fault": {"ran": True, "reason": "", "failed": ["a.B#c"]}}
    evaluation = Evaluation(monkeypatch, captured(caught, 1))   # a failing fault run may exit 1
    verdict = grade(finished, TARGET, fault=True, work=tmp_path / "work")
    assert verdict["passed"] is True
    argv = evaluation.calls[0]["argv"]
    assert argv[argv.index("--fault") + 1] == "FAULT=F01"
    for data in ({**MET}, {**MET, "fault": {"ran": True, "reason": "", "failed": []}},
                 {**MET, "fault": {"ran": False, "reason": "skipped", "failed": []}}):
        Evaluation(monkeypatch, captured(data, 0))
        assert grade(finished, TARGET, fault=True, work=tmp_path / "work")["passed"] is False


@pytest.mark.docker
@pytest.mark.parametrize("stdout, message", [
    (b"noise before " + document(MET, 0), "JSON"),
    (document(MET, 0) + b"trailing noise", "JSON"),
    (document(MET, 0) + document(MET, 0), "JSON"),
    (b"[1, 2]", "object"),
    (b"", "JSON"),
    (document(MET, 0), "disagrees"),      # the document says met, the process exit code (below) says unmet
    (b" " * (event_runner.MAX_RESULT_BYTES + 1), "16 MiB"),
], ids=["prefix", "suffix", "two-documents", "not-an-object", "empty", "exit-code-mismatch", "too-big"])
def test_grade_trusts_only_one_json_object_that_agrees_with_the_exit_code(tmp_path, monkeypatch, stdout, message):
    finished, _ = graded_run(tmp_path, [commit_row()])
    Evaluation(monkeypatch, event_runner.Captured(1 if message == "disagrees" else 0, stdout))
    verdict = grade(finished, TARGET, work=tmp_path / "work")
    assert verdict["passed"] is False and message in verdict["refused"]


@pytest.mark.docker
def test_grade_does_not_raise_when_a_step_fails_and_names_the_step(tmp_path, monkeypatch):
    finished, _ = graded_run(tmp_path, [commit_row()])
    work = tmp_path / "work"

    def failing_git(workdir, *args):
        if args[0] == "diff":
            raise subprocess.TimeoutExpired("git", 300)
        return event_runner_git(workdir, *args)

    event_runner_git = event_runner._container_git
    monkeypatch.setattr(event_runner, "_container_git", failing_git)
    verdict = grade(finished, TARGET, work=work)
    assert verdict["passed"] is False and "changed files" in verdict["refused"] and "TimeoutExpired" in verdict["refused"]
    monkeypatch.setattr(event_runner, "_container_git", event_runner_git)

    def failing_checkout(workdir, commit, dest):
        raise OSError("disk full")

    monkeypatch.setattr(event_runner, "fresh_checkout", failing_checkout)
    verdict = grade(finished, TARGET, work=work)
    assert "checkout" in verdict["refused"] and "disk full" in verdict["refused"]
    assert not (work / "grade").exists() or list((work / "grade").iterdir()) == []


@pytest.mark.docker
def test_an_interrupt_during_grading_propagates_after_cleanup(tmp_path, monkeypatch):
    finished, _ = graded_run(tmp_path, [commit_row()])
    work = tmp_path / "work"
    (work / "cache/deps/t1/m2").mkdir(parents=True)

    def interrupted(checkout, cache, argv):
        raise KeyboardInterrupt

    monkeypatch.setattr(event_runner, "_run_in_container", interrupted)
    with pytest.raises(KeyboardInterrupt):
        grade(finished, TARGET, work=work)
    assert list((work / "grade").iterdir()) == []
    assert list((work / "cache/copies").iterdir()) == []


@pytest.mark.docker
def test_the_grade_gets_its_own_cache_copy_and_removes_it(tmp_path, monkeypatch):
    finished, _ = graded_run(tmp_path, [commit_row()])
    work = tmp_path / "work"
    cache = work / "cache/deps/t1/m2"
    cache.mkdir(parents=True)
    (cache / "pristine.jar").write_text("jar")
    seen = {}

    def answer(argv):
        return captured(MET, 0)

    evaluation = Evaluation(monkeypatch, answer)
    original = evaluation.container

    def spying(checkout, cache_copy, argv):
        seen["copy"] = cache_copy
        seen["files"] = sorted(os.listdir(cache_copy))
        (cache_copy / "written-by-the-grade").write_text("x")
        return original(checkout, cache_copy, argv)

    monkeypatch.setattr(event_runner, "_run_in_container", spying)
    assert grade(finished, TARGET, work=work)["passed"] is True
    assert seen["files"] == ["pristine.jar"] and seen["copy"] != cache
    assert not seen["copy"].exists() and not (cache / "written-by-the-grade").exists()
    assert list((work / "cache/copies").iterdir()) == []


@pytest.mark.docker
def test_fresh_checkout_holds_the_commit_with_history_and_nothing_else(tmp_path):
    finished, head = graded_run(tmp_path, [commit_row()])
    (finished.workdir / "untracked.txt").write_text("x")
    (finished.workdir / "README.md").write_text("changed but not committed")
    hooks = finished.workdir / ".git/hooks"
    (hooks / "post-checkout").write_text("#!/bin/sh\ntouch /dest/hook-ran\n")
    (hooks / "post-checkout").chmod(0o755)
    dest = tmp_path / "checkout"
    dest.mkdir()
    try:
        event_runner.fresh_checkout(finished.workdir, head, dest)
        assert git(dest, "rev-parse", "HEAD") == head
        git(dest, "cat-file", "-e", finished.base)   # the baseline commit is reachable
        assert (dest / "README.md").read_text() == "target\n" and not (dest / "untracked.txt").exists()
        assert not (dest / "hook-ran").exists() and git(dest, "remote") == ""
        assert git(dest, "status", "--porcelain") == ""
    finally:
        shutil.rmtree(dest)   # the host can remove what the container made
    with pytest.raises(ValueError, match="40"):
        event_runner.fresh_checkout(finished.workdir, "main", tmp_path / "x")


@pytest.mark.docker
def test_grade_in_the_container_leaves_no_forged_result_behind_and_no_container(tmp_path):
    """The command under evaluation can leave a process behind that writes a "met" document to the places
    the old code read and to its own standard output; only what the tool prints on its standard output counts,
    and there is no result folder in the container at all."""
    forged = '{"verdict": "met", "exit_code": 0}'
    script = (f"test ! -e /out && (sleep 0.3; mkdir -p /out; echo '{forged}' > /out/result.json) & "
              f"echo '{document(MET, 1).decode()}'; exit 1")
    work = tmp_path / "work"
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    before = subprocess.run(["docker", "ps", "-aq", "--filter", "name=bbtg-grade-"], capture_output=True,
                            text=True).stdout.split()
    done = event_runner._run_in_container(checkout, None, ["sh", "-c", script])
    assert done.code == 1 and json.loads(done.stdout)["verdict"] == "unmet"   # what the process printed, nothing else
    after = subprocess.run(["docker", "ps", "-aq", "--filter", "name=bbtg-grade-"], capture_output=True,
                           text=True).stdout.split()
    assert after == before   # removed before the caller sees the answer
    assert work.exists() is False


@pytest.mark.docker
def test_grade_in_the_container_refuses_output_past_the_limit_and_removes_the_container(tmp_path, monkeypatch):
    monkeypatch.setattr(event_runner, "MAX_RESULT_BYTES", 1000)
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    before = subprocess.run(["docker", "ps", "-aq", "--filter", "name=bbtg-grade-"], capture_output=True,
                            text=True).stdout.split()
    with pytest.raises(RuntimeError, match="more than"):
        event_runner._run_in_container(checkout, None, ["sh", "-c", "head -c 100000 /dev/zero | tr '\\0' x"])
    after = subprocess.run(["docker", "ps", "-aq", "--filter", "name=bbtg-grade-"], capture_output=True,
                           text=True).stdout.split()
    assert after == before


@pytest.mark.docker
def test_grade_in_a_fresh_container_end_to_end_with_the_real_tool(tmp_path, monkeypatch):
    """The real container path. A working copy with no Java test files is "not evaluated" (exit 2) before the
    command would run, so the verdict fails; what is checked is the plumbing and that nothing is left."""
    monkeypatch.setenv("BBTG_SANDBOX_IMAGE", IMAGE)
    finished, _ = graded_run(tmp_path, [commit_row(verify_command='echo "a b" $HOME; true')])
    before = subprocess.run(["docker", "ps", "-aq", "--filter", "name=bbtg-grade-"], capture_output=True,
                            text=True).stdout.split()
    work = tmp_path / "work"
    verdict = grade(finished, TARGET, work=work)
    assert verdict["passed"] is False and verdict["exit_code"] == 2 and verdict["evaluation"]["verdict"] == "not_evaluated"
    after = subprocess.run(["docker", "ps", "-aq", "--filter", "name=bbtg-grade-"], capture_output=True,
                           text=True).stdout.split()
    assert after == before
    assert list((work / "grade").iterdir()) == []


# --- grading on the host stays inside the host guards (REQ-088) -------------------------------------------------

HOST_TARGET = SimpleNamespace(**{**vars(TARGET), "host_commands": True})


@pytest.mark.docker
def test_grade_on_the_host_evaluates_a_fresh_checkout_when_the_run_verified_there(tmp_path, monkeypatch):
    finished, _ = graded_run(tmp_path, [commit_row(where="host")])
    work = tmp_path / "work"
    evaluation = Evaluation(monkeypatch, captured(MET, 0), where="host")
    verdict = grade(finished, HOST_TARGET, work=work)
    assert verdict["passed"] is True
    assert evaluation.calls[0]["checkout"] != finished.workdir
    assert not event_runner.lock_path(work).exists()


@pytest.mark.docker
def test_grade_on_the_host_does_not_start_when_a_port_is_taken(tmp_path, monkeypatch):
    finished, _ = graded_run(tmp_path, [commit_row(where="host")])
    evaluation = Evaluation(monkeypatch, captured(MET, 0), where="host")
    with socket.socket() as holder:
        holder.bind(("127.0.0.1", 0))
        holder.listen()
        taken = holder.getsockname()[1]
        target = SimpleNamespace(**{**vars(HOST_TARGET), "host_ports": [taken]})
        verdict = grade(finished, target, work=tmp_path / "work")
    assert verdict["passed"] is False and "not started" in verdict["refused"] and str(taken) in verdict["refused"]
    assert evaluation.calls == []


@pytest.mark.docker
def test_grade_on_the_host_that_leaves_something_stops_the_series_and_removes_nothing(world, tmp_path, monkeypatch):
    finished, _ = graded_run(tmp_path, [commit_row(where="host")])
    mark = f"bbtg-eval-test=grade-{uuid.uuid4().hex[:12]}"

    def leaving(argv):
        start_container(mark)
        return captured(MET, 0)

    Evaluation(monkeypatch, leaving, where="host")
    work = tmp_path / "work"
    try:
        verdict = grade(finished, HOST_TARGET, work=work)
        assert verdict["passed"] is False and verdict["stop_series"] is True
        assert "left on the host" in verdict["refused"] and len(labelled(mark)) == 1
        assert not event_runner.lock_path(work).exists()
        # a series that judges a run this way stops, after writing the line
        stopping = lambda run, target: verdict
        with pytest.raises(SeriesStopped, match="left on the host"):
            repeat_event("t1", runs=2, need=1, judge=stopping, runtime=FakeRuntime([committing(), committing()]),
                         **world.options)
        assert len(lines_of(world, "t1")) == 1
    finally:
        remove_labelled(mark)


def test_the_event_runners_git_uses_the_image_named_by_the_environment(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(subprocess, "run", lambda argv, **kwargs: seen.append(argv) or SimpleNamespace(
        returncode=0, stdout="x\n", stderr=""))
    monkeypatch.setenv("BBTG_SANDBOX_IMAGE", "bbtg-sandbox:other")
    event_runner._container_git(tmp_path, "rev-parse", "HEAD")
    monkeypatch.delenv("BBTG_SANDBOX_IMAGE")
    event_runner._container_git(tmp_path, "rev-parse", "HEAD")
    assert "bbtg-sandbox:other" in seen[0] and "bbtg-sandbox:local" in seen[1]


def test_a_context_name_must_be_lower_case_words(tmp_path):
    table = write_table(tmp_path, {"B1": entry("a" * 40)})
    with pytest.raises(TargetError, match="context name"):
        load_targets(table)


def test_a_signalled_baseline_script_removes_the_half_built_folder(tmp_path):
    import signal
    import time

    folder = tmp_path / "script"
    (folder / "patches").mkdir(parents=True)
    shutil.copy(SCRIPT, folder / "build_event_baseline.sh")
    slow = folder / "clone.sh"
    slow.write_text('#!/usr/bin/env bash\nmkdir -p "$2"\nsleep 2\n')
    slow.chmod(0o755)
    dest = tmp_path / "baseline"
    process = subprocess.Popen([str(folder / "build_event_baseline.sh"), str(dest), "owner/target", "a" * 40],
                               env={**os.environ, "BBTG_BASELINE_CLONE": str(slow)})
    try:
        for _ in range(100):
            if dest.exists():
                break
            time.sleep(0.1)
        assert dest.exists()
        process.send_signal(signal.SIGTERM)
        process.wait(timeout=20)
    finally:
        if process.poll() is None:
            process.kill()
    assert process.returncode != 0 and not dest.exists()
