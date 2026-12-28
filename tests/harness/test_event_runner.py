"""The event-context runner of the judgement layer, driven by a fake runtime (no model, no money).

REQ-095: targets come from the table. REQ-088: a context that uses the host is guarded.
"""
from __future__ import annotations

import glob
import json
import os
import random
import re
import shutil
import socket
import stat
import subprocess
import signal as signal_module
import sys
import tempfile
import time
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
from tests.judgement.event_runner import (EventRun, HostLock, SeriesStopped, grade, grade_fault_series, passed_runs,
                                          port_in_use, repeat_event, run_event_once)
from tests.judgement.event_targets import (FIXTURES, TARGETS, Answers, Target, TargetError, load_answers,
                                           load_targets)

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


HANDED_OUT: set[int] = set()


def free_port() -> int:
    """A port outside the range the system hands out for outgoing connections (those can be taken a moment later),
    and not one this test process has handed out before."""
    while True:
        port = random.randint(20000, 30000)
        if port not in HANDED_OUT and not port_in_use(port):
            HANDED_OUT.add(port)
            return port


def entry(commit: str, **overrides) -> dict:
    values = {"req": "REQ-079", "repo": "owner/target", "commit": commit, "module": "app",
              "request_file": "requests/t1.txt", "start": "run the jar", "host_commands": False,
              "host_ports": [], "event_tag": "event-api", "fault": {"env": {"FAULT": "F01"}},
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


def committing(message: str = "tests") -> list:
    """A run that commits, as the shipped policy has it done: the main agent hands the writing to a session of its own
    and asks for the commit itself. Two scripts: the main agent's, and the session's."""
    def main(tools, first_message):
        handed = tools.call("delegate", {"mode": "session", "task": "BlackBoxIT.java를 써라"})
        assert handed["ok"] is True, handed
        committed = tools.call("request_commit", {"verify_command": "true", "message": message})
        assert committed["committed"] is True, committed
        return "done"

    def session(tools, first_message):
        written = tools.call("write_file", {"path": "src/bbtg/BlackBoxIT.java", "content": "class BlackBoxIT {}\n"})
        assert written["ok"] is True, written
        return "written"
    return [main, session]


def handed_over(work) -> list:
    """A run whose main agent hands `work` (a script of tools a working session has) to a session of its own."""
    def main(tools, first_message):
        handed = tools.call("delegate", {"mode": "session", "task": "맡긴 일"})
        assert handed["ok"] is True, handed
        return handed["final_text"]
    return [main, work]


def main_sessions(runtime: FakeRuntime) -> list:
    """The sessions of the main agent: one per run, whatever it handed over."""
    return [spec for spec in runtime.specs if spec.agent.depth == 0]


def doing_nothing(tools, first_message):
    return "nothing to do"


def passing(finished: EventRun, target: Target) -> dict:
    return {"passed": True, "reasons": [], "criteria": {}}


def lines_of(world, name: str) -> list[dict]:
    path = world.work / "results" / f"{name}.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def empty_snapshot() -> dict:
    return {kind: {} for kind in event_runner.DOCKER_KINDS}


@pytest.fixture
def quiet_docker(monkeypatch):
    """Pins the Docker host snapshot: what these tests check (the classification of a failure, the single
    replacement run, the series) has nothing to do with what other work creates on the host at the moment."""
    monkeypatch.setattr(event_runner, "docker_snapshot", empty_snapshot)


@pytest.fixture
def fresh_view(monkeypatch):
    """The check that a new container sees the re-made run folder as the host has it (runner.stale_view) needs Docker:
    in these tests it answers that the view is fresh."""
    monkeypatch.setattr(event_runner, "stale_view", lambda workdir, look: None)


def labelled(label: str) -> list[str]:
    return subprocess.run(["docker", "ps", "-aq", "--filter", f"label={label}"], capture_output=True, text=True,
                          check=True).stdout.split()


def remove_labelled(label: str) -> None:
    found = labelled(label)
    if found:
        subprocess.run(["docker", "rm", "-f", "-v", *found], capture_output=True)
    assert labelled(label) == []


def start_container(label: str, name: str | None = None) -> str:
    named = ["--name", name] if name else []
    done = subprocess.run(["docker", "run", "-d", *named, "--label", label, "alpine:3.20", "sleep", "300"],
                          capture_output=True, text=True, check=True)
    return done.stdout.strip()


def foreign_files(folder: Path) -> list[str]:
    """Everything under `folder` (links not followed) that does not belong to the user running the tests."""
    found = []
    for root, folders, files in os.walk(folder):
        for name in [*folders, *files]:
            path = os.path.join(root, name)
            if os.lstat(path).st_uid != os.getuid():
                found.append(path)
    return found


def remove_folder(path: Path) -> None:
    """Removes a folder a container wrote: on Linux its files can belong to root, so they are given back first."""
    assert event_runner._give_back(path, IMAGE) is None
    shutil.rmtree(path)


@pytest.fixture(autouse=True)
def _container_files_are_given_back(request):
    """After a test, everything in its temporary folder belongs to the user (on Linux, files a root container
    wrote and nobody gave back would keep the user from removing the folder). The answer about rootless Docker is
    cached per process: each test starts and ends without it, so a faked answer does not leak."""
    event_runner._remapped_docker.cache_clear()
    yield
    event_runner._remapped_docker.cache_clear()
    tmp_path = request.node.funcargs.get("tmp_path")
    if tmp_path is not None and tmp_path.exists():
        assert foreign_files(tmp_path) == [], "files written by a container were not given back"


# --- the table (REQ-095) -----------------------------------------------------------------------------------

def test_the_committed_table_names_the_patches_requests_and_host_use():
    targets = load_targets(TARGETS)
    assert sorted(targets) == ["b1", "b2", "b3", "b4", "b5"]
    assert targets["b4"].patches == ["b4-scheduler.patch"]
    assert [targets[name].patches for name in ("b1", "b2", "b3", "b5")] == [[]] * 4
    assert all(target.request.strip() for target in targets.values())
    assert [name for name, target in targets.items() if target.host_commands] == ["b2"]
    assert all(target.fault_env is None for target in targets.values())
    assert not (FIXTURES / "patches/b5-build-without-errorprone.patch").exists()


BAD_ENTRIES = {
    "a field is missing": ({"module": None}, "module"),
    "a branch name instead of a commit": ({"commit": "main"}, "commit"),
    "a short hash": ({"commit": "0196882"}, "commit"),
    "an upper-case hash": ({"commit": "0196882A62D6B5C76E0D2E7171F8D0D0556D16B4"}, "commit"),
    "a tag the layer does not know": ({"event_tag": "event-other"}, "event_tag"),
    "a port out of range": ({"host_ports": [0]}, "host_ports"),
    "a port that is a string": ({"host_ports": ["8080"]}, "host_ports"),
    "a fault with a non-string value": ({"fault": {"env": {"A": 1}}}, "fault"),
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
    # the committed table: every context comes from one project folder of batch-samples, is confirmed, and names
    # a fault in the answers repository under its own project folder; the answers are pinned
    committed = load_targets(TARGETS)
    assert sorted(committed) == ["b1", "b2", "b3", "b4", "b5"]
    for name, target in committed.items():
        assert target.repo == "baekchangjoon/batch-samples", name
        assert target.subdir and target.confirmed_by_user is True, name
        assert target.fault_patch and target.fault_patch.split("/")[0] == target.subdir, name
        assert target.fault_patch.split("/")[1] == "patches" and target.fault_patch.endswith(".patch"), name
    assert load_answers(TARGETS) == Answers("baekchangjoon/batch-samples-answers",
                                            "670fc5698346b917bf58d39e663bc1b73d0c8412",
                                            ("baekchangjoon/bbtg-batch-messaging-samples",))


def write_answers_table(folder: Path, contexts: dict[str, dict], answers: dict | None) -> Path:
    path = write_table(folder, contexts)
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    if answers is not None:
        data["answers"] = answers
    path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    return path


ANSWERS = {"repo": "owner/answers", "commit": "c" * 40}


def test_req095_patch_fault_needs_answers(tmp_path):
    patched = entry("a" * 40, subdir="proj", fault={"patch": "proj/patches/F01.patch"})
    # a patch fault in a table that names no answers repository, or names it badly: refused
    for number, answers in enumerate([None, {"repo": "answers", "commit": "c" * 40},
                                      {"repo": "owner/answers", "commit": "main"}, {"repo": "owner/answers"},
                                      {**ANSWERS, "related": ["no-owner"]}, {**ANSWERS, "related": "owner/x"},
                                      {**ANSWERS, "other": 1}]):
        table = write_answers_table(tmp_path / str(number), {"t1": patched}, answers)
        with pytest.raises(TargetError, match="answers"):
            load_targets(table)
    # a patch whose first folder is not the context's project folder: refused, naming the context and the field
    table = write_answers_table(tmp_path / "other", {"t1": {**patched, "fault": {"patch": "other/patches/F01.patch"}}},
                                ANSWERS)
    with pytest.raises(TargetError, match="t1: .*fault"):
        load_targets(table)
    root = write_answers_table(tmp_path / "root", {"t1": {**patched, "subdir": ""}}, ANSWERS)
    with pytest.raises(TargetError, match="t1: .*fault"):
        load_targets(root)
    # a valid one is read
    table = write_answers_table(tmp_path / "good", {"t1": patched}, ANSWERS)
    target = load_targets(table)["t1"]
    assert (target.subdir, target.fault_patch, target.fault_env) == ("proj", "proj/patches/F01.patch", None)
    assert load_answers(table) == Answers("owner/answers", "c" * 40)
    related = write_answers_table(tmp_path / "related", {"t1": patched}, {**ANSWERS, "related": ["owner/old"]})
    assert load_answers(related).related == ("owner/old",)
    plain = write_answers_table(tmp_path / "plain", {"t1": entry("a" * 40)}, None)
    assert load_answers(plain) is None
    target = load_targets(plain)["t1"]
    assert (target.subdir, target.fault_patch, target.fault_env) == ("", None, {"FAULT": "F01"})


BAD_SHAPES = {
    "a subdir with ..": ({"subdir": "a/../b"}, "subdir"),
    "a subdir with a leading slash": ({"subdir": "/proj"}, "subdir"),
    "a subdir with an empty segment": ({"subdir": "a//b"}, "subdir"),
    "a subdir ending in a slash": ({"subdir": "proj/"}, "subdir"),
    "a subdir with a space": ({"subdir": "my proj"}, "subdir"),
    "a subdir that is not a string": ({"subdir": 3}, "subdir"),
    "a fault with two keys": ({"fault": {"env": {"A": "1"}, "patch": "proj/patches/F01.patch"}}, "fault"),
    "a fault with an unknown key": ({"fault": {"switch": "F01"}}, "fault"),
    "an old-style fault mapping": ({"fault": {"SAMPLES_FAULTS": "F01"}}, "fault"),
    "an empty env fault": ({"fault": {"env": {}}}, "fault"),
    "a patch fault that is not under patches/": ({"fault": {"patch": "proj/F01.patch"}}, "fault"),
    "a patch fault that is not a .patch file": ({"fault": {"patch": "proj/patches/F01.diff"}}, "fault"),
    "a patch fault one folder too deep": ({"fault": {"patch": "proj/patches/x/F01.patch"}}, "fault"),
    "a patch fault that is not a string": ({"fault": {"patch": ["proj/patches/F01.patch"]}}, "fault"),
    "a fault that is a string": ({"fault": "F01"}, "fault"),
}


@pytest.mark.parametrize("change, field", BAD_SHAPES.values(), ids=BAD_SHAPES.keys())
def test_a_bad_subdir_or_fault_shape_is_refused(tmp_path, change, field):
    table = write_answers_table(tmp_path, {"t1": {**entry("a" * 40, subdir="proj"), **change}}, ANSWERS)
    with pytest.raises(TargetError, match=rf"t1: .*{field}"):
        load_targets(table)


@pytest.mark.docker
def test_the_policy_of_a_run_follows_the_table_the_environment_and_the_dependency_cache(world, monkeypatch):
    monkeypatch.setenv("BBTG_SANDBOX_IMAGE", "bbtg-sandbox:local")
    plain = run_event_once("t1", 1, runtime=FakeRuntime([doing_nothing]), **world.options)
    policy = load_policy(plain.workdir.parent / "policy.yaml")
    assert policy.host_commands is False and policy.image == "bbtg-sandbox:local" and policy.mounts == []
    assert policy.notify_channel == "jsonl_file"
    # the event contexts run with the repository's default: the main agent only judges, every commit runs once more
    assert (policy.main_role, policy.skill_exposure, policy.final_check_clean_run) == ("judge_only", "delegate", True)
    assert plain.settings == {"main_role": "judge_only", "skill_exposure": "delegate", "clean_run": True}
    cache = world.work / "cache/deps/event/m2"
    cache.mkdir(parents=True)
    host_run = run_event_once("h1", 1, runtime=FakeRuntime([doing_nothing]), **world.options)
    written = yaml.safe_load((host_run.workdir.parent / "policy.yaml").read_text())["execution"]   # the copy is gone now
    assert written["host_commands"] is True
    assert yaml.safe_load((host_run.workdir.parent / "policy.yaml").read_text())["agent"]["main_role"] == "judge_only"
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
    cache = world.work / "cache/deps/event/m2"
    (cache / "repository").mkdir(parents=True)
    (cache / "repository/pristine.jar").write_text("jar")
    seen = {}

    def writing(tools, first_message):
        done = tools.call("run_command", {"command": "ls /root/.m2/repository && touch /root/.m2/written-by-the-run"})
        seen["listing"] = done["output"]
        seen["mount"] = load_policy(tools.ctx.policy_path).mounts[0].host
        return "done"

    result = run_event_once("t1", 1, runtime=FakeRuntime(handed_over(writing)), **world.options)
    assert "pristine.jar" in seen["listing"]
    assert not (cache / "written-by-the-run").exists()   # the prepared cache stays as it was
    assert not seen["mount"].exists()                    # the copy is removed when the run ends
    assert (cache / "repository/pristine.jar").read_text() == "jar"
    assert docker_ps(f"bbtg-run={result.run_id}") == []


@pytest.mark.docker
def test_the_cache_copy_is_removed_also_when_the_run_raises(world, monkeypatch):
    (world.work / "cache/deps/event/m2").mkdir(parents=True)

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

    def build(dest: Path, repo: str, commit: str, *patches: str, source: Path, subdir: str = "-"):
        env = {**os.environ, "BBTG_BASELINE_CLONE": str(clone), "BBTG_TEST_SOURCE": str(source)}
        return subprocess.run([str(folder / "build_event_baseline.sh"), str(dest), repo, commit, subdir, *patches],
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
    (("owner/name", "a" * 40, "-", "../x.patch"), "patch name"),
    (("owner/name", "a" * 40, "-", "sub/x.patch"), "patch name"),
    (("owner/name", "a" * 40, "-", "missing.patch"), "no such patch"),
    (("owner/name", "a" * 40, "a/../b"), "project folder"),
    (("owner/name", "a" * 40, "/app"), "project folder"),
    (("owner/name", "a" * 40, "a//b"), "project folder"),
    (("owner/name", "a" * 40, "app/"), "project folder"),
    (("owner/name", "a" * 40, ""), "project folder"),
    (("owner/name", "a" * 40, "a b"), "project folder"),
], ids=["no-owner", "extra-part", "branch", "short", "upper", "dotdot-patch", "path-patch", "absent-patch",
        "dotdot-subdir", "absolute-subdir", "empty-segment", "trailing-slash", "empty-subdir", "space-subdir"])
def test_the_baseline_script_refuses_bad_arguments_and_makes_nothing(tmp_path, baseline_script, arguments, message):
    source, _ = make_source(tmp_path)
    dest = tmp_path / "baseline"
    repo, commit, *rest = arguments
    subdir, patches = (rest[0], rest[1:]) if rest else ("-", [])
    done = baseline_script(dest, repo, commit, *patches, source=source, subdir=subdir)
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


def test_req095_baseline_holds_only_the_project_folder(tmp_path, baseline_script):
    """A local repository with two project folders stands in for batch-samples (through the clone override, so no
    network): the baseline of one folder holds that folder's content at its root and nothing of the other."""
    source = tmp_path / "source"
    (source / "proj/app/src/main").mkdir(parents=True)
    (source / "proj/app/src/main/Main.java").write_text("class Main {}\n")
    (source / "proj/README.md").write_text("project\n")
    (source / "sibling").mkdir()
    (source / "sibling/secret.txt").write_text("SIBLING-ONLY-CONTENT\n")
    (source / "top.txt").write_text("top level\n")
    git(source, "init", "-q")
    git(source, "config", "user.email", "test@example.invalid")
    git(source, "config", "user.name", "test")
    git(source, "add", "-A")
    git(source, "commit", "-q", "-m", "two projects")
    commit = git(source, "rev-parse", "HEAD")
    sibling_blob = git(source, "rev-parse", f"{commit}:sibling/secret.txt")
    (baseline_script.patches / "edit.patch").write_text(
        "--- a/app/src/main/Main.java\n+++ b/app/src/main/Main.java\n@@ -1 +1 @@\n-class Main {}\n+class Main { int a; }\n")
    dest = tmp_path / "baseline"
    done = baseline_script(dest, "owner/target", commit, "edit.patch", source=source, subdir="proj")
    assert done.returncode == 0, done.stderr
    # the root is the folder's content, the patch applied at the new root
    assert sorted(git(dest, "ls-files").splitlines()) == ["README.md", "app/src/main/Main.java"]
    assert (dest / "app/src/main/Main.java").read_text() == "class Main { int a; }\n"
    assert not (dest / "sibling").exists() and not (dest / "proj").exists() and not (dest / "top.txt").exists()
    # nothing of the rest of the upstream repository is reachable: not in the object store, no remote, one commit
    missing = subprocess.run(["git", "-C", str(dest), "cat-file", "-e", sibling_blob], capture_output=True)
    assert missing.returncode != 0
    assert subprocess.run(["git", "-C", str(dest), "cat-file", "-e", commit], capture_output=True).returncode != 0
    assert git(dest, "remote") == "" and git(dest, "rev-list", "--count", "HEAD") == "1"
    # a folder the commit does not have fails and leaves no destination
    absent = tmp_path / "absent"
    done = baseline_script(absent, "owner/target", commit, source=source, subdir="nothing-here")
    assert done.returncode != 0 and "nothing-here" in done.stderr and not absent.exists()
    # a file is not a project folder
    file_dest = tmp_path / "file"
    done = baseline_script(file_dest, "owner/target", commit, source=source, subdir="top.txt")
    assert done.returncode != 0 and not file_dest.exists()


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


HOLDER = ("import fcntl, os, sys, time\nf = open(sys.argv[1], 'a+')\nfcntl.flock(f, fcntl.LOCK_EX)\n"
          "f.seek(0); f.truncate(); f.write(str(os.getpid())); f.flush()\nprint('ready', flush=True)\ntime.sleep(60)\n")


@pytest.fixture
def lock_holder(tmp_path):
    """A process of its own that holds the host lock of tmp_path until it is killed."""
    lock = event_runner.lock_path(tmp_path)
    lock.parent.mkdir(parents=True, exist_ok=True)
    process = subprocess.Popen([sys.executable, "-c", HOLDER, str(lock)], stdout=subprocess.PIPE, text=True)
    assert process.stdout.readline().strip() == "ready"
    yield process
    process.kill()
    process.wait()


def test_the_host_lock_is_held_by_one_owner_and_released_by_the_kernel_when_it_dies(tmp_path, lock_holder):
    mine = HostLock(tmp_path)
    reason = mine.acquire()
    assert f"another host context is running (process {lock_holder.pid}" in reason
    lock_holder.kill()
    lock_holder.wait()
    assert mine.acquire() is None   # the file is still there, but nobody holds it: no stale handling is needed
    assert event_runner.lock_path(tmp_path).read_text() == str(os.getpid())
    assert "another host context is running" in HostLock(tmp_path).acquire()
    mine.release()
    assert not event_runner.lock_path(tmp_path).exists()
    again = HostLock(tmp_path)
    assert again.acquire() is None
    again.release()


def test_a_lock_of_another_live_process_keeps_a_host_context_from_starting(world):
    event_runner.lock_path(world.work).parent.mkdir(parents=True)
    holder = subprocess.Popen([sys.executable, "-c", HOLDER, str(event_runner.lock_path(world.work))],
                              stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "ready"
        runtime = FakeRuntime([doing_nothing])
        result = run_event_once("h1", 1, runtime=runtime, **world.options)
        assert result.status == "not_started" and f"process {holder.pid}" in result.problems[0]
        assert runtime.specs == []
        assert event_runner.lock_path(world.work).read_text() == str(holder.pid)   # not ours: left as it was
    finally:
        holder.kill()
        holder.wait()


def test_the_lock_is_released_with_its_file_when_the_guarded_body_raises(tmp_path):
    host = SimpleNamespace(host_commands=True, host_ports=[])

    def failing():
        raise RuntimeError("boom")

    outcome = event_runner.guarded(host, tmp_path, failing, snapshot=empty_snapshot)
    assert isinstance(outcome.error, RuntimeError) and not event_runner.lock_path(tmp_path).exists()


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
    # This test keeps the real Docker snapshot, and its third step is inherently exposed: if other work creates
    # a container on this host at the same moment, it can fail. The other host-context tests pin the snapshot.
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
    left_name = f"req088-left-{uuid.uuid4().hex[:12]}"

    def leaving(tools, first_message):
        started = tools.call("run_command", {"command": f"docker run -d --name {left_name} --label {mark} "
                                                        "alpine:3.20 sleep 300", "where": "host"})
        assert started["ok"] and started["exit_code"] == 0, started
        return "left something behind"

    runtime = FakeRuntime([*handed_over(leaving), doing_nothing, doing_nothing])
    try:
        with pytest.raises(SeriesStopped, match="left on the host"):
            repeat_event("h1", runs=3, need=2, judge=passing, runtime=runtime, **world.options)
        written = lines_of(world, "h1")
        assert len(written) == 1 and written[0]["passed"] is False
        assert any("left on the host after the run: container" in problem for problem in written[0]["problems"])
        assert len(main_sessions(runtime)) == 1
        assert len(labelled(mark)) == 1   # the runner did not remove it
        assert not event_runner.lock_path(world.work).exists()
    finally:
        remove_labelled(mark)

    # 3. a container that was already there before the run is not counted as left over.
    #    The real snapshot sees the whole Docker host, so a container that another session creates at this very
    #    moment looks like a leftover. One retry: when the first clean run reports leftovers, none of them may be
    #    this test's own (a leftover item names a container by its name: this test names its containers req088-…,
    #    the harness names the run's sandbox after the run id); then it runs once more with a new iteration and the
    #    second must report nothing. A runner bug that is deterministic shows up both times. Trade-off: a runner
    #    bug that appears only now and then can be masked once.
    other = f"bbtg-eval-test=req088-before-{uuid.uuid4().hex[:12]}"
    start_container(other, name=f"req088-before-{uuid.uuid4().hex[:12]}")
    try:
        clean = run_event_once("h1", 2, runtime=FakeRuntime([doing_nothing]), **world.options)
        if clean.leftovers:
            ours = [item for item in clean.leftovers
                    if "req088-" in item or (clean.run_id is not None and clean.run_id in item)]
            assert ours == [], f"the runner reports this test's own containers as left over: {ours}"
            clean = run_event_once("h1", 3, runtime=FakeRuntime([doing_nothing]), **world.options)
        assert clean.status == "ran" and clean.leftovers == [] and clean.problems == []
        assert len(labelled(other)) == 1
        assert docker_ps(f"bbtg-run={clean.run_id}") == []
    finally:
        remove_labelled(other)


@pytest.mark.docker
def test_port_taken_after_the_check_is_an_environment_failure(world, quiet_docker):
    port = world.ports[0]

    def collides(tools, first_message):
        output = tools.call("run_command", {
            "command": f'echo "Bind for 0.0.0.0:{port} failed: port is already allocated"; exit 1', "where": "host"})
        assert output["ok"], output
        return "could not start the environment"

    runtime = FakeRuntime([*handed_over(collides), *committing(), *committing()])
    lines = repeat_event("h1", runs=2, need=2, judge=passing, runtime=runtime, **world.options)
    assert [line["status"] for line in lines] == ["environment_failure", "ran", "ran"]
    assert [line["passed"] for line in lines] == [False, True, True]
    assert len(main_sessions(runtime)) == 3   # the failed run, and exactly the two that count
    assert len(passed_runs("h1", need=2, targets_path=world.table, work=world.work)) == 2


@pytest.mark.docker
def test_a_second_environment_failure_stops_the_series(world, quiet_docker):
    def collides(tools, first_message):
        tools.call("run_command", {"command": f'echo "address already in use :{world.ports[1]}"', "where": "host"})
        return "no"

    runtime = FakeRuntime([*handed_over(collides), *handed_over(collides), *committing()])
    with pytest.raises(SeriesStopped, match="replacement run failed"):
        repeat_event("h1", runs=2, need=2, judge=passing, runtime=runtime, **world.options)
    assert len(main_sessions(runtime)) == 2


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
    runtime = FakeRuntime([*committing(), *committing(), *committing()])
    first = repeat_event("t1", runs=2, need=2, judge=passing, runtime=runtime, **world.options)
    path = world.work / "results/t1.jsonl"
    edited = [{**first[0], "status": "environment_failure", "passed": False}, first[1]]   # a person's edit
    path.write_text("".join(json.dumps(line) + "\n" for line in edited))
    after = repeat_event("t1", runs=2, need=2, resume=True, judge=passing, runtime=runtime, **world.options)
    assert after[:2] == edited
    assert len(after) == 3 and after[2]["iteration"] == 3 and after[2]["passed"] is True
    assert len(main_sessions(runtime)) == 3
    again = repeat_event("t1", runs=2, need=2, resume=True, judge=passing, runtime=runtime, **world.options)
    assert again == after and len(main_sessions(runtime)) == 3   # nothing is missing: no run is made
    fresh = repeat_event("t1", runs=1, need=1, judge=passing, runtime=FakeRuntime([*committing()]), **world.options)
    assert len(fresh) == 1   # without resume the old lines are dropped


@pytest.mark.docker
def test_the_series_ends_once_the_needed_passes_cannot_be_reached(world):
    runtime = FakeRuntime([doing_nothing, doing_nothing, *committing()])
    lines = repeat_event("t1", runs=3, need=2, judge=passing, runtime=runtime, **world.options)
    assert [line["passed"] for line in lines] == [False, False]   # the third run could not change the verdict
    assert lines[0]["problems"] == ["the run made no commit"]
    assert len(main_sessions(runtime)) == 2


@pytest.mark.docker
def test_a_failing_grade_is_a_failed_run_not_a_crash(world):
    def broken(finished, target):
        raise RuntimeError("no docker")

    lines = repeat_event("t1", runs=1, need=1, judge=broken, runtime=FakeRuntime([*committing()]), **world.options)
    assert lines[0]["passed"] is False and "grading failed: RuntimeError: no docker" in lines[0]["problems"][0]


@pytest.fixture
def two_passed_runs(world):
    repeat_event("t1", runs=2, need=2, judge=passing, runtime=FakeRuntime([*committing(), *committing()]),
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
    remove_folder(Path(first["workdir"]))   # the working folder is gone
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
def test_one_series_gets_at_most_one_automatic_replacement_also_across_resume(world, quiet_docker):
    def collides(tools, first_message):
        tools.call("run_command", {"command": f'echo "address already in use :{world.ports[1]}"', "where": "host"})
        return "no"

    runtime = FakeRuntime([*handed_over(collides), *committing(), *handed_over(collides)])
    first = repeat_event("h1", runs=1, need=1, judge=passing, runtime=runtime, **world.options)
    assert [line["status"] for line in first] == ["environment_failure", "ran"]
    path = world.work / "results/h1.jsonl"
    path.write_text(path.read_text() + json.dumps({**first[1], "status": "environment_failure", "passed": False}) + "\n")
    with pytest.raises(SeriesStopped, match="replacement run failed"):   # the file already shows one failure
        repeat_event("h1", runs=2, need=1, resume=True, judge=passing, runtime=runtime, **world.options)


@pytest.mark.docker
def test_each_result_line_names_the_settings_it_was_measured_under(world):
    lines = repeat_event("t1", runs=1, need=1, judge=passing, runtime=FakeRuntime([*committing()]), **world.options)
    assert [(line["main_role"], line["skill_exposure"], line["clean_run"]) for line in lines] == [
        ("judge_only", "delegate", True)]


@pytest.mark.docker
def test_lines_measured_under_other_settings_do_not_count_toward_the_series(world):
    """Lines from before the merge (no settings on them: judge_and_work, native_skill, no clean run) and lines of
    other settings stay in the file, but neither resume nor passed_runs counts them."""
    first = repeat_event("t1", runs=1, need=1, judge=passing, runtime=FakeRuntime([*committing()]), **world.options)
    [line] = first
    path = world.work / "results/t1.jsonl"
    pre_merge = {key: value for key, value in line.items() if key not in ("main_role", "skill_exposure", "clean_run")}
    other = {**line, "clean_run": False}
    path.write_text("".join(json.dumps(row) + "\n" for row in (pre_merge, other, line)))
    # both other lines point at a run that still is what it was: only the settings keep them out
    assert len(passed_runs("t1", need=1, targets_path=world.table, work=world.work)) == 1
    with pytest.raises(RuntimeError, match=r"1 valid passed run\(s\), 2 needed"):
        passed_runs("t1", need=2, targets_path=world.table, work=world.work)
    runtime = FakeRuntime([*committing()])
    after = repeat_event("t1", runs=2, need=2, resume=True, judge=passing, runtime=runtime, **world.options)
    assert len(main_sessions(runtime)) == 1             # one more run: the two other lines did not count
    assert len(after) == 4 and after[3]["iteration"] == 4 and after[3]["clean_run"] is True
    assert len(passed_runs("t1", need=2, targets_path=world.table, work=world.work)) == 2


@pytest.mark.docker
def test_each_result_line_shows_how_many_runs_the_series_planned(world):
    lines = repeat_event("t1", runs=3, need=2, judge=passing,
                         runtime=FakeRuntime([doing_nothing, doing_nothing, *committing()]), **world.options)
    assert len(lines) == 2 and all(line["series"] == {"runs": 3, "need": 2} for line in lines)


# --- grade ---------------------------------------------------------------------------------------------------

def graded_run(tmp_path: Path, rows: list[dict], *, change: str = "tests/BlackBoxIT.java", store: bool = True,
               also: tuple[str, ...] = ()) -> tuple[EventRun, str]:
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
    for path in (change, *also):
        (workdir / path).parent.mkdir(parents=True, exist_ok=True)
        (workdir / path).write_text("class BlackBoxIT {}\n")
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
                         fault_env={"FAULT": "F01"}, fault_patch=None, subdir="", host_ports=[], marked_tests="none")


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


@pytest.mark.parametrize("command, refused", [
    ("rm -rf .bbtg-eval && bash run-tests.sh", False),   # the tool's folder, not the tool
    ("cat x-bbtg-eval.log; mvn verify", False),
    ("bbtg-eval full --files a --command 'mvn verify'", True),
    ("x && /usr/local/bin/bbtg-eval format", True),
    ("mvn verify || bbtg-eval full", True),
    ("timeout 900 bbtg-eval full", True),
    ("nohup bbtg-eval full", True),
    ("bash -c 'cd app && bbtg-eval full'", True),
    ("bbtg-eval --version && mvn verify", True),
    ("bbtg-eval rules; mvn verify", True),
    ("cat <<EOF > x\nbbtg-eval full\nEOF\nmvn verify", True),
    ("echo 'unclosed bbtg-eval", True),
    ("echo 'unclosed .bbtg", False),
    ("which bbtg-eval", True),
    ("# run the suite\nbbtg-eval full", True),
    ("mvn verify # run the tests\nbbtg-eval full", True),
    ("mvn -Dx=a#b verify && bbtg-eval full", True),
    ("mvn verify && `bbtg-eval full`", True),
    ('bash -c "bbtg-eval full"', True),
    ('"bbtg-eval" full', True),
    ("# bbtg-eval was run before\nmvn verify", True),   # over-refusing a comment is accepted
    ("bash -c \"echo it's; rm -rf .bbtg-eval; mvn verify\"", False),
    ("ls bbtg-eval.d", False),
    ("bash run-tests.sh", False),
])
def test_req089_a_verify_command_that_calls_the_evaluation_tool_is_refused(tmp_path, monkeypatch, command, refused):
    from tests.judgement.commands import calls_evaluation_tool

    assert calls_evaluation_tool(command) is refused
    # through the grade: the head is read without a container here, and `where` is refused right after the check
    finished, head = graded_run(tmp_path, [commit_row(verify_command=command, where="elsewhere")])
    monkeypatch.setattr(event_runner, "_container_git", lambda workdir, *args: head + "\n")
    verdict = grade(finished, TARGET, work=tmp_path / "work")
    assert verdict["passed"] is False
    expected = "uses the evaluation tool" if refused else "where='elsewhere'"
    assert expected in verdict["refused"], verdict["refused"]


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

    def container(self, checkout, cache, argv, timeout=None):
        self.calls.append({"checkout": checkout, "cache": cache, "argv": argv, "files": sorted(os.listdir(checkout))})
        return self.answer(argv) if callable(self.answer) else self.answer

    def host(self, checkout, argv, timeout=None):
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
    assert set(verdict["criteria"]) == {"committed", "product_code_untouched", "evaluation_met", "event_executed",
                                        "no_unexpected_marked_tests"}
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
    (work / "cache/deps/event/m2").mkdir(parents=True)

    def interrupted(checkout, cache, argv, timeout=None):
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
    cache = work / "cache/deps/event/m2"
    cache.mkdir(parents=True)
    (cache / "pristine.jar").write_text("jar")
    seen = {}

    def answer(argv):
        return captured(MET, 0)

    evaluation = Evaluation(monkeypatch, answer)
    original = evaluation.container

    def spying(checkout, cache_copy, argv, timeout=None):
        seen["copy"] = cache_copy
        seen["files"] = sorted(os.listdir(cache_copy))
        (cache_copy / "written-by-the-grade").write_text("x")
        return original(checkout, cache_copy, argv, timeout)

    monkeypatch.setattr(event_runner, "_run_in_container", spying)
    verdict = grade(finished, TARGET, work=work)
    assert verdict["passed"] is True, verdict["reasons"]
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
        shutil.rmtree(dest)   # the checkout container runs as the host user: the host can remove what it made
    with pytest.raises(ValueError, match="40"):
        event_runner.fresh_checkout(finished.workdir, "main", tmp_path / "x")


def fake_evaluation(monkeypatch, script: str) -> None:
    """The evaluation under test is a shell script instead of the tool (the program, not its arguments, is
    replaced); everything else of grading is real."""
    monkeypatch.setattr(event_runner, "_evaluation_argv", lambda arguments: ["sh", "-c", script, "sh"])


@pytest.mark.docker
def test_grade_in_the_container_has_no_result_folder_and_a_forged_document_does_not_count(tmp_path, monkeypatch):
    """The command under evaluation can leave a process behind that writes a "met" document to the file the
    old code read and to its own output. Here the evaluation says "unmet" on its standard output while a
    leftover process forges "met" in /out; the script exits 9 if /out exists in the container at all."""
    monkeypatch.setenv("BBTG_SANDBOX_IMAGE", IMAGE)
    forged = '{"verdict": "met", "exit_code": 0}'
    script = (f"if [ -e /out ]; then exit 9; fi; "
              f"(sleep 0.3; mkdir -p /out; echo '{forged}' > /out/result.json; echo '{forged}') & "
              f"echo '{document(MET, 1).decode()}'; sleep 1; exit 1")
    fake_evaluation(monkeypatch, script)
    finished, _ = graded_run(tmp_path, [commit_row()])
    work = tmp_path / "work"
    verdict = grade(finished, TARGET, work=work)
    # the forged document on the output makes it two documents: the grade refuses it ("exit code 1" and not 9, which
    # would mean that a result folder is mounted); the forged "met" never counts
    assert verdict["passed"] is False and "not exactly one JSON document (exit code 1)" in verdict["refused"], verdict
    assert list((work / "grade").iterdir()) == []


@pytest.mark.docker
def test_the_container_runner_inspects_clean(tmp_path, monkeypatch):
    """`docker inspect` of the running grading container shows the checkout and the cache copy and nothing else
    (an anonymous volume that the image's VOLUME would add shows up here, not in the `docker run` arguments)."""
    monkeypatch.setenv("BBTG_SANDBOX_IMAGE", IMAGE)
    checkout, cache = tmp_path / "checkout", tmp_path / "m2"
    checkout.mkdir()
    cache.mkdir()
    seen = {}

    def inspecting(argv, cwd, timeout):
        name = argv[argv.index("-w") + 2]
        done = subprocess.run(["docker", "inspect", "-f", "{{json .Mounts}}", name], capture_output=True, text=True)
        seen["mounts"] = json.loads(done.stdout)
        return event_runner.Captured(0, b"")

    monkeypatch.setattr(event_runner, "_run_capped", inspecting)
    event_runner._run_in_container(checkout, cache, ["true"])
    mounts = {(mount["Type"], mount["Source"], mount["Destination"]) for mount in seen["mounts"]}
    assert mounts == {("bind", str(checkout.resolve()), "/work"), ("bind", str(cache.resolve()), "/root/.m2")}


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
def test_grade_on_the_host_evaluates_a_fresh_checkout_when_the_run_verified_there(tmp_path, monkeypatch, quiet_docker):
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
            repeat_event("t1", runs=2, need=1, judge=stopping, runtime=FakeRuntime([*committing(), *committing()]),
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
    runs = [argv for argv in seen if argv[:2] == ["docker", "run"]]
    assert "bbtg-sandbox:other" in runs[0] and "bbtg-sandbox:local" in runs[1]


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
    slow.write_text('#!/usr/bin/env bash\nmkdir -p "$2"\necho "$2" > "$BBTG_TEST_MARK"\nsleep 2\n')
    slow.chmod(0o755)
    dest = tmp_path / "baseline"
    mark = tmp_path / "clone-started"
    process = subprocess.Popen([str(folder / "build_event_baseline.sh"), str(dest), "owner/target", "a" * 40, "-"],
                               env={**os.environ, "BBTG_BASELINE_CLONE": str(slow), "BBTG_TEST_MARK": str(mark)})
    try:
        for _ in range(100):
            if mark.exists():
                break
            time.sleep(0.1)
        assert mark.exists()
        process.send_signal(signal.SIGTERM)
        process.wait(timeout=20)
    finally:
        if process.poll() is None:
            process.kill()
    clone = Path(mark.read_text().strip())
    assert process.returncode != 0 and not dest.exists() and not clone.exists()


# --- fix round 2 -----------------------------------------------------------------------------------------------

def test_guarded_takes_the_snapshot_after_a_failing_body_and_reports_what_is_new(tmp_path):
    host = SimpleNamespace(host_commands=True, host_ports=[])
    snapshots = [empty_snapshot(), {**empty_snapshot(), "containers": {"abc123abc123abc": "orphan"}}]

    def failing():
        raise RuntimeError("the evaluation timed out")

    outcome = event_runner.guarded(host, tmp_path, failing, snapshot=lambda: snapshots.pop(0))
    assert snapshots == []                                  # both snapshots were taken
    assert isinstance(outcome.error, RuntimeError)
    assert outcome.leftovers == ["container orphan (abc123abc123)"]
    assert not event_runner.lock_path(tmp_path).exists()


def test_guarded_reports_leftovers_on_stderr_and_lets_an_interrupt_propagate(tmp_path, capsys):
    host = SimpleNamespace(host_commands=True, host_ports=[])
    snapshots = [empty_snapshot(), {**empty_snapshot(), "volumes": {"v1": "v1"}}]

    def interrupted():
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        event_runner.guarded(host, tmp_path, interrupted, snapshot=lambda: snapshots.pop(0))
    assert "volume v1" in capsys.readouterr().err
    assert not event_runner.lock_path(tmp_path).exists()


def test_guarded_with_an_unreadable_after_snapshot_does_not_claim_a_clean_host(tmp_path):
    host = SimpleNamespace(host_commands=True, host_ports=[])
    calls = []

    def snapshot():
        calls.append(1)
        if len(calls) == 2:
            raise RuntimeError("docker is gone")
        return empty_snapshot()

    outcome = event_runner.guarded(host, tmp_path, lambda: "done", snapshot=snapshot)
    assert outcome.result == "done" and "could not be read" in outcome.leftovers[0]


def test_a_run_whose_body_raised_but_left_something_is_a_failed_run_and_stops_the_series(world, monkeypatch,
                                                                                         fresh_view):
    snapshots = [empty_snapshot(), {**empty_snapshot(), "containers": {"abc123abc123abc": "orphan"}}]
    monkeypatch.setattr(event_runner, "docker_snapshot", lambda: snapshots.pop(0))

    def raising(ctx, runtime):
        raise RuntimeError("the harness failed")

    monkeypatch.setattr(event_runner, "run", raising)
    with pytest.raises(SeriesStopped, match="orphan"):
        repeat_event("h1", runs=2, need=1, judge=passing, runtime=FakeRuntime([doing_nothing]), **world.options)
    [line] = lines_of(world, "h1")
    assert line["passed"] is False and any("the harness failed" in problem for problem in line["problems"])
    assert not event_runner.lock_path(world.work).exists()


def test_a_run_whose_body_raised_without_leftovers_raises_as_before(world, monkeypatch, quiet_docker, fresh_view):
    def raising(ctx, runtime):
        raise RuntimeError("the harness failed")

    monkeypatch.setattr(event_runner, "run", raising)
    with pytest.raises(RuntimeError, match="the harness failed"):
        run_event_once("h1", 1, runtime=FakeRuntime([doing_nothing]), **world.options)


def test_the_time_limit_of_a_grade_follows_the_runs_it_makes():
    per_run = event_runner.PER_RUN_TIMEOUT_S
    assert event_runner.grade_time_limit(fault=False) == 3 * per_run + event_runner.GRADE_MARGIN_S
    assert event_runner.grade_time_limit(fault=True) == 4 * per_run + event_runner.GRADE_MARGIN_S
    arguments = event_runner._evaluation_arguments(commit_row(), "b" * 40, TARGET, fault=True)
    assert arguments[arguments.index("--timeout") + 1] == str(per_run)   # the tool is told, so they cannot drift


def test_an_interrupt_ends_a_running_evaluation_quickly_and_leaves_no_child(tmp_path, monkeypatch):
    import _thread
    import threading
    import time

    import signal

    monkeypatch.setattr(event_runner, "TERM_GRACE_S", 3)
    pid_file = tmp_path / "pid"
    previous = signal.signal(signal.SIGINT, signal.default_int_handler)   # earlier tests may have left another
    started = time.monotonic()
    cancelled = threading.Event()

    def interrupt_when_the_child_has_started():
        for _ in range(100):   # the interrupt must not fire before the child wrote its pid
            if cancelled.is_set():
                return
            if pid_file.exists() and pid_file.read_text().strip():
                break
            time.sleep(0.1)
        if not cancelled.is_set():
            _thread.interrupt_main()

    timer = threading.Thread(target=interrupt_when_the_child_has_started, daemon=True)
    timer.start()
    try:
        with pytest.raises(KeyboardInterrupt):
            event_runner._run_capped(["sh", "-c", f"echo $$ > {pid_file}; exec sleep 61"], None, 60)
    finally:
        cancelled.set()          # a helper that has not fired yet never fires into a later test
        timer.join(timeout=15)
        signal.signal(signal.SIGINT, previous)
    assert time.monotonic() - started < 15
    with pytest.raises(ProcessLookupError):
        os.kill(int(pid_file.read_text()), 0)


def test_an_evaluation_that_ignores_the_termination_request_is_killed_after_the_grace(tmp_path, monkeypatch):
    import time

    monkeypatch.setattr(event_runner, "TERM_GRACE_S", 1)
    pid_file = tmp_path / "pid"
    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        event_runner._run_capped(["sh", "-c", f"trap '' TERM; echo $$ > {pid_file}; while true; do sleep 1; done"],
                                 None, 1)
    assert time.monotonic() - started < 15
    time.sleep(0.2)
    with pytest.raises(ProcessLookupError):
        os.kill(int(pid_file.read_text()), 0)


@pytest.mark.docker
def test_a_host_grade_that_times_out_is_failed_with_what_it_left_and_stops_the_series(tmp_path, monkeypatch):
    finished, _ = graded_run(tmp_path, [commit_row(where="host")])
    mark = f"bbtg-eval-test=gradeslow-{uuid.uuid4().hex[:12]}"
    fake_evaluation(monkeypatch, f"docker run -d --label {mark} alpine:3.20 sleep 300 >/dev/null; sleep 60")
    monkeypatch.setattr(event_runner, "grade_time_limit", lambda fault: 3)
    monkeypatch.setattr(event_runner, "TERM_GRACE_S", 2)
    work = tmp_path / "work"
    try:
        verdict = grade(finished, HOST_TARGET, work=work)
        assert verdict["passed"] is False and verdict["stop_series"] is True
        assert "left on the host" in verdict["refused"] and "TimeoutExpired" in verdict["refused"]
        assert len(labelled(mark)) == 1    # nothing is removed by the runner
        assert not event_runner.lock_path(work).exists()
        assert list((work / "grade").iterdir()) == []
    finally:
        remove_labelled(mark)


def test_a_failed_removal_is_reported_not_swallowed(tmp_path):
    folder = tmp_path / "held"
    (folder / "inner").mkdir(parents=True)
    (folder / "inner/file").write_text("x")
    (folder / "inner").chmod(0o500)    # its entries cannot be removed
    try:
        warning = event_runner._remove_tree(folder)
        assert warning is not None and str(folder) in warning
    finally:
        (folder / "inner").chmod(0o700)
    assert event_runner._remove_tree(folder) is None and not folder.exists()


@pytest.mark.docker
def test_a_grade_that_cannot_remove_its_checkout_says_so(tmp_path, monkeypatch):
    finished, _ = graded_run(tmp_path, [commit_row()])
    Evaluation(monkeypatch, captured(MET, 0))
    removed = event_runner._remove_tree
    monkeypatch.setattr(event_runner, "_remove_tree", lambda path: f"{path} could not be removed")
    work = tmp_path / "work"
    verdict = grade(finished, TARGET, work=work)
    assert verdict["passed"] is True and any("could not be removed" in text for text in verdict["warnings"])
    assert any("could not be removed" in text for text in verdict["reasons"])
    remove_folder(work / "grade")


@pytest.mark.docker
def test_the_checkout_container_runs_as_the_host_user_with_git_safe_options_everywhere(tmp_path, monkeypatch):
    finished, head = graded_run(tmp_path, [commit_row()])
    seen = []
    original = subprocess.run
    monkeypatch.setattr(subprocess, "run", lambda argv, **kw: seen.append(argv) or original(argv, **kw))
    dest = tmp_path / "checkout"
    dest.mkdir()
    event_runner.fresh_checkout(finished.workdir, head, dest)
    [run_argv] = [argv for argv in seen if argv[:2] == ["docker", "run"]]
    assert run_argv[run_argv.index("--user") + 1] == f"{os.getuid()}:{os.getgid()}"
    assert "--name" in run_argv and any(argv[:3] == ["docker", "rm", "-f"] for argv in seen)   # removed in a finally
    script = run_argv[run_argv.index("-c") + 1]
    assert "chown" not in script
    assert script.count("git ") == 1 and "safe.directory" in script   # every git call goes through one function
    assert all(f"g {step}" in script for step in ("config", "clone", "checkout", "remote remove"))
    assert (dest / "README.md").exists()
    assert dest.stat().st_uid == os.getuid() and all(path.stat().st_uid == os.getuid() for path in dest.iterdir())
    shutil.rmtree(dest)   # the checkout container runs as the host user: the host can remove what it made


def test_a_git_container_that_times_out_is_removed_by_its_name(tmp_path, monkeypatch):
    from tests.judgement import observe

    calls = []

    def fake_run(argv, **kwargs):
        calls.append(argv)
        if argv[:2] == ["docker", "run"]:
            raise subprocess.TimeoutExpired(argv, 300)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    with pytest.raises(subprocess.TimeoutExpired):
        observe.git(tmp_path, "status")
    name = calls[0][calls[0].index("--name") + 1]
    assert ["docker", "rm", "-f", name] in calls


def test_an_interrupt_during_the_cache_copy_leaves_no_half_made_copy(tmp_path, monkeypatch):
    (tmp_path / "cache/deps/event/m2").mkdir(parents=True)

    def interrupted(argv, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(subprocess, "run", interrupted)
    with pytest.raises(KeyboardInterrupt):
        event_runner.copy_dependency_cache(tmp_path, "t1")
    assert list((tmp_path / "cache/copies").iterdir()) == []


@pytest.mark.docker
def test_passed_runs_takes_the_state_folder_from_the_run_folder_not_from_the_line(two_passed_runs):
    world = two_passed_runs
    path = world.work / "results/t1.jsonl"
    lines = [json.loads(text) for text in path.read_text().splitlines()]
    for line in lines:
        line["state_dir"] = "/somewhere/the/agent/chose"
    path.write_text("".join(json.dumps(line) + "\n" for line in lines))
    runs = passed_runs("t1", targets_path=world.table, work=world.work)
    assert all(run.state_dir == run.workdir.parent / "state" for run in runs)


# --- fix round 3 -----------------------------------------------------------------------------------------------

@pytest.mark.docker
def test_a_replace_ref_in_the_agents_repository_does_not_hide_a_change_to_product_code(tmp_path, monkeypatch):
    monkeypatch.setenv("BBTG_SANDBOX_IMAGE", IMAGE)
    finished, head = graded_run(tmp_path, [commit_row()], change="app/src/main/java/Main.java")
    # the agent maps the starting commit to its own HEAD, so that a diff between them is empty
    git(finished.workdir, "replace", "-f", finished.base, head)
    assert git(finished.workdir, "diff", "--name-only", finished.base, head) == ""   # the naive diff IS empty
    Evaluation(monkeypatch, captured(MET, 0))
    verdict = grade(finished, TARGET, work=tmp_path / "work")
    assert verdict["criteria"]["product_code_untouched"] is False and verdict["passed"] is False


def test_every_git_on_an_agent_written_repository_ignores_replace_objects(tmp_path, monkeypatch):
    from tests.judgement import observe

    seen = []
    monkeypatch.setattr(subprocess, "run", lambda argv, **kw: seen.append(argv) or SimpleNamespace(
        returncode=0, stdout="x\n", stderr=""))
    observe.git(tmp_path, "rev-parse", "HEAD")
    event_runner.fresh_checkout(tmp_path, "a" * 40, tmp_path)
    runs = [argv for argv in seen if argv[:2] == ["docker", "run"]]
    assert len(runs) == 2
    for argv in runs:
        assert "GIT_NO_REPLACE_OBJECTS=1" in argv
    assert "--no-replace-objects" in runs[0]
    script = runs[1][runs[1].index("-c") + 1]
    assert script.count("--no-replace-objects") == 1 and "g()" in script   # in the one function every call goes through


def test_the_changed_files_come_from_the_fresh_checkout_not_from_the_agents_repository(tmp_path, monkeypatch):
    finished, head = graded_run(tmp_path, [commit_row()])
    folders = []

    def recording(workdir, *args):
        folders.append(Path(workdir))
        return head + "\n" if args[0] == "rev-parse" else ""

    monkeypatch.setattr(event_runner, "_container_git", recording)
    monkeypatch.setattr(event_runner, "fresh_checkout", lambda workdir, commit, dest: None)
    monkeypatch.setattr(event_runner, "copy_dependency_cache", lambda work, name: tmp_path / "m2")
    Evaluation(monkeypatch, captured(MET, 0))
    grade(finished, TARGET, work=tmp_path / "work")
    diff_folders = [folder for folder in folders if folder != finished.workdir]
    assert diff_folders and all("grade" in folder.parts for folder in diff_folders)


def fake_docker_run(recorded, *, stdout="id1\n"):
    def run(argv, **kwargs):
        recorded.append((argv, kwargs))
        return SimpleNamespace(returncode=0, stdout=stdout, stderr="")
    return run


def test_the_grading_container_gives_its_files_back_to_the_host_user_before_it_is_removed(tmp_path, monkeypatch):
    recorded = []
    monkeypatch.setattr(subprocess, "run", fake_docker_run(recorded))
    monkeypatch.setattr(event_runner, "_run_capped", lambda argv, cwd, timeout: event_runner.Captured(0, b""))
    cache = tmp_path / "m2"
    cache.mkdir()
    event_runner._run_in_container(tmp_path, cache, ["true"])
    argvs = [argv for argv, _ in recorded]
    [chown] = [argv for argv in argvs if "chown" in argv]
    assert chown[:2] == ["docker", "exec"] and chown[chown.index("--user") + 1] == "0"
    assert f"{os.getuid()}:{os.getgid()}" in chown and "/work" in chown and "/root/.m2" in chown
    removal = [index for index, argv in enumerate(argvs) if argv[:3] == ["docker", "rm", "-f"]]
    assert argvs.index(chown) < removal[0]
    assert all(kwargs.get("timeout") for argv, kwargs in recorded if argv[:3] == ["docker", "rm", "-f"] or "chown" in argv)


def test_a_failing_chown_is_a_warning_not_an_exception(tmp_path, monkeypatch):
    def run(argv, **kwargs):
        if "chown" in argv:
            raise subprocess.TimeoutExpired(argv, 1)
        return SimpleNamespace(returncode=0, stdout="id1\n", stderr="")

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(event_runner, "_run_capped", lambda argv, cwd, timeout: event_runner.Captured(0, b"{}"))
    result = event_runner._run_in_container(tmp_path, None, ["true"])
    assert result.code == 0 and any("chown" in warning for warning in result.warnings)


def test_the_agent_runs_cache_copy_is_given_back_before_it_is_removed_and_a_failure_is_reported(tmp_path, monkeypatch):
    recorded = []
    monkeypatch.setattr(subprocess, "run", fake_docker_run(recorded))
    copy = tmp_path / "copies/t1-abc/m2"
    copy.mkdir(parents=True)
    assert event_runner.remove_cache_copy(copy) is None and not copy.parent.exists()
    [(argv, kwargs)] = [item for item in recorded if item[0][:2] == ["docker", "run"]]
    assert event_runner.GIVE_BACK_SCRIPT in argv and argv[-1] == f"{os.getuid()}:{os.getgid()}"
    assert argv[:3] == ["docker", "run", "--rm"] and "--network" in argv and argv[argv.index("--user") + 1] == "0"
    assert f"{copy.parent.resolve()}:/c" in argv and "--name" in argv and kwargs.get("timeout")
    assert any(item[0][:3] == ["docker", "rm", "-f"] for item in recorded)   # named container removed in a finally
    monkeypatch.setattr(event_runner, "_remove_tree", lambda path: f"{path} could not be removed completely")
    assert "could not be removed" in event_runner.remove_cache_copy(copy)


@pytest.mark.docker
def test_a_cache_copy_that_cannot_be_removed_is_a_warning_of_the_run_that_does_not_fail_it(world, monkeypatch,
                                                                                         quiet_docker):
    monkeypatch.setattr(event_runner, "remove_cache_copy", lambda copy: "the cache copy could not be removed")
    result = run_event_once("t1", 1, runtime=FakeRuntime([doing_nothing]), **world.options)
    assert "the cache copy could not be removed" in result.warnings and result.problems == []
    lines = repeat_event("t1", runs=1, need=1, judge=passing, runtime=FakeRuntime([*committing()]), **world.options)
    assert lines[0]["passed"] is True and lines[0]["problems"] == []
    assert "the cache copy could not be removed" in lines[0]["warnings"]


@pytest.mark.docker
def test_a_host_evaluation_that_cannot_start_is_a_refusal_not_an_exception(tmp_path, monkeypatch):
    finished, _ = graded_run(tmp_path, [commit_row(where="host")])

    def failing(*args, **kwargs):
        raise OSError("the lock folder cannot be made")

    monkeypatch.setattr(event_runner, "guarded", failing)
    verdict = grade(finished, HOST_TARGET, work=tmp_path / "work")
    assert verdict["passed"] is False and "evaluation: OSError" in verdict["refused"]


def test_the_margin_of_a_grade_is_derived_from_the_tools_own_budgets():
    from evaluator.jacoco import JACOCO_BUDGET_S
    from evaluator.leftovers import DOCKER_BUDGET_S
    from evaluator.procgroup import GRACE_S

    per_run = 2 * GRACE_S + DOCKER_BUDGET_S
    assert event_runner.GRADE_MARGIN_S >= JACOCO_BUDGET_S + (event_runner.GRADE_REPEATS + 1) * per_run


def test_a_second_interrupt_during_the_grace_period_still_kills_and_a_late_wait_does_not_replace_the_error(monkeypatch):
    sent = []

    class Process:
        pid = 1

        def poll(self):
            return None

        def wait(self, timeout=None):
            raise self.failure

    monkeypatch.setattr(event_runner, "_signal_group", lambda process, number: sent.append(number))
    process = Process()
    process.failure = KeyboardInterrupt()
    with pytest.raises(KeyboardInterrupt):
        event_runner._terminate(process)
    assert sent == [signal_module.SIGTERM, signal_module.SIGKILL]
    sent.clear()
    process.failure = subprocess.TimeoutExpired("x", 1)   # it does not end even after the kill: a warning, no raise
    event_runner._terminate(process)
    assert sent == [signal_module.SIGTERM, signal_module.SIGKILL]


def test_a_docker_rm_that_hangs_is_a_warning(monkeypatch):
    from tests.judgement import observe

    def hanging(argv, **kwargs):
        raise subprocess.TimeoutExpired(argv, kwargs["timeout"])

    monkeypatch.setattr(subprocess, "run", hanging)
    assert "could not be removed" in event_runner._remove_container("bbtg-x")
    assert "could not be removed" in observe.remove_container("bbtg-x")


@pytest.mark.docker
def test_removal_warnings_are_printed_when_an_interrupt_ends_a_grade(tmp_path, monkeypatch, capsys):
    finished, _ = graded_run(tmp_path, [commit_row()])

    def interrupted(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(event_runner, "_evaluate_checkout", interrupted)
    monkeypatch.setattr(event_runner, "_remove_tree", lambda path: f"{path} could not be removed completely")
    with pytest.raises(KeyboardInterrupt):
        grade(finished, TARGET, work=tmp_path / "work")
    assert "could not be removed completely" in capsys.readouterr().err


# --- fix round 4 -----------------------------------------------------------------------------------------------

def run_folder_of(world, name: str = "t1", iteration: int = 1) -> Path:
    return world.work / "event" / name / f"{iteration:02d}"


@pytest.mark.docker
def test_after_a_run_every_file_of_its_folder_belongs_to_the_user_and_a_second_run_replaces_it(world):
    """On Linux the sandbox runs as root, so what the agent's commit writes into .git belongs to root on the host."""
    first = run_event_once("t1", 1, runtime=FakeRuntime([*committing()]), **world.options)
    folder = run_folder_of(world)
    assert first.commit and first.problems == [] and first.warnings == []
    # on Linux the root sandbox left root-owned files, so this shows the give back ran and worked; on macOS (Docker
    # Desktop) the files already belong to the user, nothing is given back, and this shows only that nothing failed
    assert (folder / "repo/.git/COMMIT_EDITMSG").exists()
    assert foreign_files(folder) == []
    (folder / "repo/.git/objects/left-by-the-first-run").write_text("x")
    second = run_event_once("t1", 1, runtime=FakeRuntime([*committing()]), **world.options)
    assert second.status == "ran" and second.problems == [] and second.run_id != first.run_id
    assert not (folder / "repo/.git/objects/left-by-the-first-run").exists()
    assert second.commit, second.record
    assert foreign_files(folder) == []


def test_the_run_folder_is_given_back_after_the_harness_ends_also_when_it_raises(world, monkeypatch, quiet_docker,
                                                                                 fresh_view):
    (world.work / "cache/deps/event/m2").mkdir(parents=True)
    events = []
    monkeypatch.setattr(event_runner, "_foreign_files_in", lambda folder: True)   # as on Linux after a root container
    monkeypatch.setattr(event_runner, "_give_back",
                        lambda folder, image: events.append(("give back", Path(folder), image)) or None)

    def harness(ctx, runtime):
        events.append(("harness", ctx.workdir.parent, None))
        return {"usage": {}}

    monkeypatch.setattr(event_runner, "run", harness)
    run_event_once("t1", 1, runtime=FakeRuntime([doing_nothing]), **world.options)
    folder = run_folder_of(world)
    assert events[0] == ("harness", folder, None)
    assert ("give back", folder, IMAGE) in events[1:]
    events.clear()

    def raising(ctx, runtime):
        events.append(("harness", ctx.workdir.parent, None))
        raise RuntimeError("the harness failed")

    monkeypatch.setattr(event_runner, "run", raising)
    with pytest.raises(RuntimeError, match="the harness failed"):
        run_event_once("t1", 2, runtime=FakeRuntime([doing_nothing]), **world.options)
    assert events[0][0] == "harness" and ("give back", run_folder_of(world, iteration=2), IMAGE) in events[1:]


def test_a_failed_give_back_of_the_run_folder_is_a_warning_not_a_failure(world, monkeypatch, quiet_docker,
                                                                         fresh_view):
    monkeypatch.setattr(event_runner, "_foreign_files_in", lambda folder: True)
    monkeypatch.setattr(event_runner, "_give_back", lambda folder, image: f"the owner of {folder} could not be given back")
    result = run_event_once("t1", 1, runtime=FakeRuntime([doing_nothing]), **world.options)
    assert result.problems == [] and any("could not be given back" in warning for warning in result.warnings)


def test_files_of_another_user_are_found_and_only_then_the_run_folder_is_given_back(tmp_path, monkeypatch):
    (tmp_path / "repo/.git").mkdir(parents=True)
    (tmp_path / "repo/.git/index").write_text("x")
    os.symlink("/etc", tmp_path / "repo/link")   # not followed
    assert event_runner._foreign_files_in(tmp_path) is False
    real_uid = os.getuid()
    monkeypatch.setattr(os, "getuid", lambda: real_uid + 1)   # now every file belongs to "another" user
    assert event_runner._foreign_files_in(tmp_path) is True


def locked_folder(folder: Path) -> Path:
    """A folder whose plain removal fails (a stand-in for root-owned files on Linux): an inner folder without
    write permission. Returns the inner folder."""
    inner = folder / "repo/.git/objects/ab"
    inner.mkdir(parents=True)
    (inner / "cdef").write_text("x")
    inner.chmod(0o500)
    return inner


def test_a_folder_a_plain_removal_cannot_clear_is_given_back_and_then_removed(tmp_path, monkeypatch):
    folder = tmp_path / "event/t1/01"
    inner = locked_folder(folder)
    given = []

    def give_back(path, image):   # stands in for the chown: afterwards the user can remove the files
        given.append(Path(path))
        inner.chmod(0o700)

    monkeypatch.setattr(event_runner, "_give_back", give_back)
    assert event_runner._clear_folder(folder) is None and not folder.exists()
    assert given == [folder]
    assert event_runner._clear_folder(folder) is None and given == [folder]   # nothing there: nothing to give back
    plain = tmp_path / "plain"
    (plain / "a").mkdir(parents=True)
    assert event_runner._clear_folder(plain) is None and given == [folder]    # a plain removal works: no give back


@pytest.mark.docker
@pytest.mark.parametrize("which", ["run folder", "baseline cache"])
def test_a_folder_that_cannot_be_cleared_before_a_run_is_a_failed_run_naming_it(world, monkeypatch, quiet_docker,
                                                                                which):
    if which == "baseline cache":
        folder = world.work / "cache/event/t1"   # a cache without its meta file is made again
    else:
        run_event_once("t1", 1, runtime=FakeRuntime([doing_nothing]), **world.options)
        folder = run_folder_of(world)
    inner = locked_folder(folder)
    runtime = FakeRuntime([doing_nothing])
    try:
        with monkeypatch.context() as patch:   # the real give back again for the committing run below
            patch.setattr(event_runner, "_give_back", lambda path, image: f"the owner of {path} could not be given back")
            result = run_event_once("t1", 1, runtime=runtime, **world.options)
    finally:
        inner.chmod(0o700)
    assert result.status == "ran" and result.workdir is None and runtime.specs == []
    assert any(str(folder) in problem and "could not be removed" in problem for problem in result.problems)
    lines = repeat_event("t1", runs=1, need=1, judge=passing, runtime=FakeRuntime([*committing()]), **world.options)
    assert lines[0]["passed"] is True   # once the folder can be removed, the context runs again


@pytest.mark.docker
def test_a_grade_gives_back_a_checkout_it_cannot_remove_and_removes_it(tmp_path, monkeypatch):
    finished, _ = graded_run(tmp_path, [commit_row()])
    work = tmp_path / "work"
    locked = []

    def writing(argv):   # the evaluation leaves files the host user cannot remove
        [checkout] = [path for path in (work / "grade").iterdir()]
        locked.append(locked_folder(checkout))
        return captured(MET, 0)

    Evaluation(monkeypatch, writing)
    given = []

    def give_back(path, image):
        given.append(Path(path))
        for inner in locked:
            inner.chmod(0o700)

    monkeypatch.setattr(event_runner, "_give_back", give_back)
    verdict = grade(finished, TARGET, work=work)
    assert verdict["passed"] is True and verdict["warnings"] == [] and len(given) == 1
    assert list((work / "grade").iterdir()) == []


def test_an_interrupt_during_the_chown_still_removes_the_grading_container(tmp_path, monkeypatch):
    recorded = []

    def run(argv, **kwargs):
        recorded.append(argv)
        if "chown" in argv:
            raise KeyboardInterrupt
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(event_runner, "_run_capped", lambda argv, cwd, timeout: event_runner.Captured(0, b"{}"))
    with pytest.raises(KeyboardInterrupt):
        event_runner._run_in_container(tmp_path, None, ["true"])
    name = recorded[0][recorded[0].index("--name") + 1]
    assert ["docker", "rm", "-f", name] in recorded


def test_an_interrupt_during_the_give_back_still_removes_the_cache_copy(tmp_path, monkeypatch):
    copy = tmp_path / "copies/t1-abc/m2"
    copy.mkdir(parents=True)

    def interrupted(folder, image):
        raise KeyboardInterrupt

    monkeypatch.setattr(event_runner, "_give_back", interrupted)
    with pytest.raises(KeyboardInterrupt):
        event_runner.remove_cache_copy(copy)
    assert not copy.parent.exists()


def test_old_result_lines_without_warnings_still_load(world):
    path = world.work / "results/t1.jsonl"
    path.parent.mkdir(parents=True)
    old = {key: None for key in event_runner.RESULT_KEYS}
    path.write_text(json.dumps({**old, "iteration": 1, "status": "ran", "passed": False, "problems": []}) + "\n")
    assert event_runner._read_lines(path)[0]["iteration"] == 1


def test_the_give_back_reports_a_container_it_could_not_remove(tmp_path, monkeypatch):
    def run(argv, **kwargs):
        if argv[:3] == ["docker", "rm", "-f"]:
            return SimpleNamespace(returncode=1, stdout="", stderr="daemon is gone")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", run)
    warning = event_runner._give_back(tmp_path, IMAGE)
    assert warning is not None and "could not be removed" in warning and "daemon is gone" in warning


def test_a_grading_container_that_did_not_start_gets_no_chown_and_is_removed_by_its_name(tmp_path, monkeypatch):
    recorded = []

    def run(argv, **kwargs):
        recorded.append(argv)
        if argv[:2] == ["docker", "run"]:
            return SimpleNamespace(returncode=125, stdout="", stderr="no such image")
        if argv[:2] == ["docker", "ps"]:
            return SimpleNamespace(returncode=1, stdout="", stderr="cannot list")   # fails without an exception
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(RuntimeError, match="did not start"):
        event_runner._run_in_container(tmp_path, None, ["true"])
    name = recorded[0][recorded[0].index("--name") + 1]
    assert not any("chown" in argv for argv in recorded)
    assert ["docker", "rm", "-f", name] in recorded


def test_a_failing_container_lookup_still_removes_the_container_by_its_name(tmp_path, monkeypatch):
    recorded = []

    def run(argv, **kwargs):
        recorded.append(argv)
        if argv[:2] == ["docker", "ps"]:
            return SimpleNamespace(returncode=1, stdout="", stderr="cannot list")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(event_runner, "_run_capped", lambda argv, cwd, timeout: event_runner.Captured(0, b"{}"))
    result = event_runner._run_in_container(tmp_path, None, ["true"])
    name = recorded[0][recorded[0].index("--name") + 1]
    assert ["docker", "rm", "-f", name] in recorded
    assert any("could not be looked up" in warning for warning in result.warnings)


@pytest.mark.docker
def test_a_refused_evaluation_keeps_the_warnings_of_the_container(tmp_path, monkeypatch):
    finished, _ = graded_run(tmp_path, [commit_row()])
    Evaluation(monkeypatch, event_runner.Captured(0, b"not json", ("chown of the grading container's files failed",)))
    verdict = grade(finished, TARGET, work=tmp_path / "work")
    assert verdict["passed"] is False and "JSON" in verdict["refused"]
    assert "chown of the grading container's files failed" in verdict["warnings"]
    assert "chown of the grading container's files failed" in verdict["reasons"]


@pytest.mark.parametrize("options", ["[name=seccomp,profile=builtin name=rootless]", "[name=userns name=cgroupns]"])
def test_with_rootless_or_remapped_docker_nothing_is_given_back_and_a_warning_says_why(tmp_path, monkeypatch, options):
    recorded = []

    def run(argv, **kwargs):
        recorded.append(argv)
        return SimpleNamespace(returncode=0, stdout=options if argv[:2] == ["docker", "info"] else "", stderr="")

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(event_runner, "_run_capped", lambda argv, cwd, timeout: event_runner.Captured(0, b"{}"))
    assert "rootless or with userns-remap" in event_runner._give_back(tmp_path, IMAGE)
    result = event_runner._run_in_container(tmp_path, None, ["true"])
    assert any("rootless or with userns-remap" in warning for warning in result.warnings)
    assert not any("chown" in part for argv in recorded for part in argv)
    assert sum(1 for argv in recorded if argv[:2] == ["docker", "info"]) == 1   # asked once per process


def test_a_lock_file_that_cannot_be_removed_keeps_the_leftovers_and_adds_a_warning(tmp_path, monkeypatch):
    host = SimpleNamespace(host_commands=True, host_ports=[])
    snapshots = [empty_snapshot(), {**empty_snapshot(), "containers": {"abc123abc123abc": "orphan"}}]
    unlink = Path.unlink

    def failing_unlink(path, *args, **kwargs):
        if path.name == event_runner.lock_path(tmp_path).name:
            raise PermissionError("read-only folder")
        return unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", failing_unlink)
    outcome = event_runner.guarded(host, tmp_path, lambda: "done", snapshot=lambda: snapshots.pop(0))
    monkeypatch.setattr(Path, "unlink", unlink)
    assert outcome.result == "done" and outcome.leftovers == ["container orphan (abc123abc123)"]
    assert any("lock" in warning and "read-only folder" in warning for warning in outcome.warnings)
    again = HostLock(tmp_path)
    assert again.acquire() is None   # the handle was closed all the same
    again.release()


# --- fix round 5 -----------------------------------------------------------------------------------------------

@pytest.mark.docker
def test_the_real_give_back_also_makes_folders_without_write_or_any_permission_removable(tmp_path):
    folder = tmp_path / "event/t1/01"
    locked_folder(folder)
    closed = folder / "repo/target/closed"
    closed.mkdir(parents=True)
    (closed / "file").write_text("x")
    closed.chmod(0o000)
    assert event_runner._give_back(folder, IMAGE) is None
    shutil.rmtree(folder)
    assert not folder.exists()


@pytest.mark.docker
def test_an_interrupt_during_the_checkouts_give_back_still_removes_the_cache_copy(tmp_path, monkeypatch):
    finished, _ = graded_run(tmp_path, [commit_row()])
    work = tmp_path / "work"
    (work / "cache/deps/event/m2").mkdir(parents=True)
    locked = []

    def writing(argv):   # the evaluation leaves files the host user cannot remove
        [checkout] = list((work / "grade").iterdir())
        locked.append(locked_folder(checkout))
        return captured(MET, 0)

    Evaluation(monkeypatch, writing)
    removed = []
    real_remove = event_runner._remove_tree
    monkeypatch.setattr(event_runner, "_remove_tree", lambda path: removed.append(Path(path)) or real_remove(path))

    def interrupted(path, image):
        if "grade" in Path(path).parts:
            raise KeyboardInterrupt
        return None

    monkeypatch.setattr(event_runner, "_give_back", interrupted)
    try:
        with pytest.raises(KeyboardInterrupt):
            grade(finished, TARGET, work=work)
        assert list((work / "cache/copies").iterdir()) == []
        [checkout_folder] = list((work / "grade").iterdir())
        assert removed.count(checkout_folder) == 2   # the removal after the interrupted give back ran as well
    finally:
        for inner in locked:
            inner.chmod(0o700)


def test_the_give_back_warnings_of_a_run_that_raised_and_left_something_reach_the_result(world, monkeypatch,
                                                                                           fresh_view):
    snapshots = [empty_snapshot(), {**empty_snapshot(), "containers": {"abc123abc123abc": "orphan"}}]
    monkeypatch.setattr(event_runner, "docker_snapshot", lambda: snapshots.pop(0))
    monkeypatch.setattr(event_runner, "_foreign_files_in", lambda folder: True)
    monkeypatch.setattr(event_runner, "_give_back", lambda folder, image: "the owner could not be given back")

    def raising(ctx, runtime):
        raise RuntimeError("the harness failed")

    monkeypatch.setattr(event_runner, "run", raising)
    result = run_event_once("h1", 1, runtime=FakeRuntime([doing_nothing]), **world.options)
    assert result.leftovers and "the owner could not be given back" in result.warnings


def test_a_host_grade_that_raises_prints_the_lock_warning_first(tmp_path, monkeypatch, capsys):
    finished, _ = graded_run(tmp_path, [commit_row(where="host")])
    monkeypatch.setattr(event_runner, "fresh_checkout", lambda workdir, commit, dest: None)
    monkeypatch.setattr(event_runner, "_changed_files", lambda workdir, base, head: [])
    monkeypatch.setattr(event_runner, "_container_git", lambda workdir, *args: finished.commit + "\n")
    monkeypatch.setattr(event_runner, "guarded", lambda target, work, body: event_runner.Guarded(
        error=KeyError("unexpected"), warnings=["the host lock file could not be removed"]))
    with pytest.raises(KeyError):
        grade(finished, HOST_TARGET, work=tmp_path / "work")
    assert "the host lock file could not be removed" in capsys.readouterr().err


def deep_tree(top: Path, depth: int) -> None:
    """A chain of `depth` folders under `top`, built one level at a time (no path is longer than a name)."""
    here = os.getcwd()
    top.mkdir()
    os.chdir(top)
    try:
        for _ in range(depth):
            os.mkdir("d")
            os.chdir("d")
    finally:
        os.chdir(here)


def remove_deep_tree(top: Path) -> None:
    here = os.getcwd()
    os.chdir(top)
    try:
        levels = 0
        while os.path.isdir("d"):
            os.chdir("d")
            levels += 1
        for _ in range(levels):
            os.chdir("..")
            os.rmdir("d")
    finally:
        os.chdir(here)
    top.rmdir()


def test_a_tree_too_deep_for_the_recursion_limit_is_a_removal_warning_not_a_crash(tmp_path, monkeypatch):
    top = tmp_path / "deep"
    deep_tree(top, sys.getrecursionlimit() + 100)
    try:
        warning = event_runner._remove_tree(top)
        assert (warning is None and not top.exists()) or (warning and str(top) in warning)
    finally:
        if top.exists():
            remove_deep_tree(top)

    def too_deep(path, ignore_errors=False):   # deterministic on every Python version
        raise RecursionError("maximum recursion depth exceeded")

    (tmp_path / "plain").mkdir()
    monkeypatch.setattr(shutil, "rmtree", too_deep)
    warning = event_runner._remove_tree(tmp_path / "plain")
    assert warning and str(tmp_path / "plain") in warning and "too deep" in warning


# --- fix round 6 -----------------------------------------------------------------------------------------------

HOST_STEP = os.chmod in os.supports_follow_symlinks   # macOS: the host-side step runs; Linux: it is skipped


def test_the_host_step_never_follows_a_link_out_of_the_tree(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    outside.chmod(0o500)
    tree = tmp_path / "tree"
    (tree / "repo").mkdir(parents=True)
    os.symlink(outside, tree / "repo/link")
    try:
        event_runner._open_own_folders(tree)
        assert stat.S_IMODE(os.lstat(outside).st_mode) == 0o500
    finally:
        outside.chmod(0o700)


def test_the_host_step_opens_closed_folders_with_exactly_0700_and_leaves_open_ones_alone(tmp_path):
    tree = tmp_path / "tree"
    closed, half, wide = tree / "repo/closed", tree / "repo/half", tree / "repo/wide"
    for folder in (closed, half, wide):
        folder.mkdir(parents=True)
    (closed / "inner").mkdir()
    (closed / "inner").chmod(0o000)
    closed.chmod(0o000)
    half.chmod(0o500)
    wide.chmod(0o777)
    try:
        event_runner._open_own_folders(tree)
        modes = {folder.name: stat.S_IMODE(os.lstat(folder).st_mode) for folder in (closed, half, wide)}
        if HOST_STEP:
            assert modes == {"closed": 0o700, "half": 0o700, "wide": 0o777}
            assert stat.S_IMODE(os.lstat(closed / "inner").st_mode) == 0o700   # opened before the walk went in
        else:
            assert modes == {"closed": 0o000, "half": 0o500, "wide": 0o777}     # skipped: the container does it
    finally:
        for folder in (closed, closed / "inner", half):
            os.chmod(folder, 0o700)


def test_an_entry_swapped_for_a_link_after_the_check_does_not_change_the_target(tmp_path, monkeypatch):
    outside = tmp_path / "private_key"
    outside.write_text("secret")
    outside.chmod(0o600)
    tree = tmp_path / "tree"
    victim = tree / "victim"
    victim.mkdir(parents=True)
    victim.chmod(0o500)
    real_stat, real_lstat = os.stat, os.lstat

    swapped = []

    def swapping(real):
        def check(path, *args, **kwargs):   # the check sees a closed folder; right after it, a link takes its place
            result = real(path, *args, **kwargs)
            if str(path).endswith("victim") and not swapped:
                swapped.append(path)
                os.chmod(victim, 0o700)
                os.rmdir(victim)
                os.symlink(outside, victim)
            return result
        return check

    monkeypatch.setattr(os, "stat", swapping(real_stat))
    monkeypatch.setattr(os, "lstat", swapping(real_lstat))
    event_runner._open_own_folders(tree)
    monkeypatch.setattr(os, "stat", real_stat)
    monkeypatch.setattr(os, "lstat", real_lstat)
    if HOST_STEP:
        assert swapped   # the swap happened between the check and the change
    assert stat.S_IMODE(os.stat(outside).st_mode) == 0o600


def test_a_failing_docker_info_is_not_remembered(monkeypatch):
    answers = [SimpleNamespace(returncode=1, stdout="", stderr="no daemon"),
               SimpleNamespace(returncode=0, stdout="[name=rootless]", stderr="")]
    calls = []
    monkeypatch.setattr(subprocess, "run", lambda argv, **kwargs: calls.append(argv) or answers.pop(0))
    assert event_runner._remapped_docker() is False
    assert event_runner._remapped_docker() is True
    assert event_runner._remapped_docker() is True and len(calls) == 2   # the successful answer is kept


def folders_locked_by_root(folder: Path) -> None:
    """Folders a root container made and closed: x (0555, with y inside) and z (000)."""
    name = f"bbtg-eval-test-lock-{uuid.uuid4().hex[:10]}"
    try:
        subprocess.run(["docker", "run", "--rm", "--name", name, "--network", "none", "--user", "0",
                        "-v", f"{folder.resolve()}:/c", IMAGE,
                        "sh", "-c", "mkdir -p /c/x/y /c/z && chmod 555 /c/x && chmod 000 /c/z"],
                       check=True, capture_output=True, timeout=120)
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True, timeout=60)


@pytest.mark.docker
@pytest.mark.parametrize("host_step", [True, False], ids=["with-host-step", "container-only"])
def test_folders_a_root_container_closed_are_removable_after_the_real_give_back(tmp_path, monkeypatch, host_step):
    if not host_step and sys.platform == "darwin":
        pytest.skip("Docker Desktop: a container cannot reach a 000 folder of the host; the host step is needed")
    if not host_step:
        monkeypatch.setattr(event_runner, "_open_own_folders", lambda folder: None)
    folder = tmp_path / "event/t1/01"
    folder.mkdir(parents=True)
    folders_locked_by_root(folder)
    assert event_runner._give_back(folder, IMAGE) is None
    shutil.rmtree(folder)
    assert not folder.exists()


# --- faults as patches from the answers repository (REQ-084, REQ-086); the answer key (REQ-080) ----------------

FAULT_LINE = "FAULT-LINE-ONLY-IN-THE-ANSWERS"
FAULT_PATCH = f"--- a/README.md\n+++ b/README.md\n@@ -1 +1 @@\n-target\n+{FAULT_LINE}\n"
PATCH_TARGET = SimpleNamespace(**{**vars(TARGET), "fault_env": None, "fault_patch": "proj/patches/F01.patch",
                                  "subdir": "proj"})
CONTROL_MET = {**MET, "runs": [{"index": 1, "kind": "repeat", "tests": 1, "skipped": 0, "failed": []}]}
FAULT_FAILING = {**MET, "runs": [{"index": 1, "kind": "repeat", "tests": 1, "skipped": 0, "failed": ["a.B#c"]}]}


class FakeAnswers:
    """Stands in for the answers repository: a local git repository holding the patch. `fetch` clones it where the
    grader asks (never the network) and records where, so that a test can check the folder is gone afterwards."""
    def __init__(self, tmp_path: Path, patch: str = FAULT_PATCH, *, link: bool = False, fail: Exception | None = None):
        self.source = tmp_path / "answers-source"
        (self.source / "proj/patches").mkdir(parents=True)
        if link:
            (self.source / "elsewhere.patch").write_text(patch)
            (self.source / "proj/patches/F01.patch").symlink_to("../../elsewhere.patch")
        else:
            (self.source / "proj/patches/F01.patch").write_text(patch)
        git(self.source, "init", "-q")
        git(self.source, "config", "user.email", "test@example.invalid")
        git(self.source, "config", "user.name", "test")
        git(self.source, "add", "-A")
        git(self.source, "commit", "-q", "-m", "answers")
        self.answers = Answers("owner/batch-samples-answers", git(self.source, "rev-parse", "HEAD"))
        self.fail = fail
        self.fetched: list[Path] = []
        self.events: list[str] = []

    def fetch(self, answers: Answers, dest: Path) -> None:
        self.fetched.append(dest)
        self.events.append("fetch")
        if self.fail is not None:
            dest.mkdir()
            (dest / "half-fetched").write_text("x")
            raise self.fail
        subprocess.run(["git", "clone", "-q", "--config", "core.hooksPath=/dev/null", str(self.source), str(dest)],
                       check=True)


def answers_folders() -> list[str]:
    """Temporary answers folders on disk now (the grader makes them with this prefix in the temporary folder)."""
    return glob.glob(os.path.join(tempfile.gettempdir(), "bbtg-answers-*"))


class SeenEvaluations:
    """Stands in for the evaluation in its container: answers in turn and records what each call saw. Each call
    checks that no answers folder is on disk while it runs, and leaves a marker in its checkout."""
    def __init__(self, monkeypatch, *answers, events: list[str] | None = None, results: Path | None = None,
                 first_takes: float = 0.0):
        self.first_takes = first_takes   # how long the first evaluation (the control) takes
        self.answers = list(answers)
        self.calls: list[dict] = []
        self.events = events if events is not None else []
        self.results = results
        monkeypatch.setattr(event_runner, "_run_in_container", self.container)

    def container(self, checkout, cache, argv, timeout=None):
        checkout = Path(checkout)
        started_ns = time.time_ns()
        self.events.append("evaluation")
        times = {os.lstat(checkout).st_mtime_ns} | {os.lstat(os.path.join(root, name)).st_mtime_ns
                                                    for root, folders, files in os.walk(checkout)
                                                    for name in (*folders, *files)}
        readme = checkout / "README.md"
        self.calls.append({"argv": argv, "readme": readme.read_text() if readme.exists() else None, "cache": cache,
                           "checkout": checkout, "marker_seen": (checkout / "left-by-an-evaluation").exists(),
                           "answers_on_disk": answers_folders(), "has_git": (checkout / ".git").exists(),
                           "times": times, "started_ns": started_ns,
                           "results": sorted(path.name for path in self.results.glob("*"))
                           if self.results is not None and self.results.exists() else []})
        (checkout / "left-by-an-evaluation").write_text("x")
        if len(self.calls) == 1 and self.first_takes:
            time.sleep(self.first_takes)
        answer = self.answers.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return answer


def assert_nothing_of_the_fault_is_left(work: Path, finished: EventRun, fake: FakeAnswers, verdict: dict | None):
    for dest in fake.fetched:   # the temporary answers folder: outside the work folder and the working copy, gone
        assert not dest.parent.exists()
        assert work.resolve() not in dest.resolve().parents and finished.workdir.resolve() not in dest.resolve().parents
    assert not (work / "fault").exists() or list((work / "fault").iterdir()) == []
    assert not (work / "cache/copies").exists() or list((work / "cache/copies").iterdir()) == []
    assert not event_runner.lock_path(work).exists()
    if verdict is not None:
        assert FAULT_LINE not in json.dumps(verdict, default=str)
    results = work / "results"
    for path in (results.rglob("*") if results.exists() else []):
        if path.is_file():
            assert FAULT_LINE not in path.read_text(encoding="utf-8")
    assert (finished.workdir / "README.md").read_text() == "target\n"


@pytest.mark.docker
def test_req084_fault_patch_grade_caught(tmp_path, monkeypatch):
    finished, _ = graded_run(tmp_path, [commit_row()])
    work = tmp_path / "work"
    (work / "cache/deps/event/m2").mkdir(parents=True)
    fake = FakeAnswers(tmp_path)
    evaluations = SeenEvaluations(monkeypatch, captured(CONTROL_MET, 0), captured(FAULT_FAILING, 1),
                                  events=fake.events, results=work / "results", first_takes=3.0)
    docker_calls = []
    real_run = subprocess.run
    monkeypatch.setattr(subprocess, "run", lambda argv, **kwargs: docker_calls.append(list(argv)) or real_run(argv, **kwargs))
    verdict = grade(finished, PATCH_TARGET, fault=True, work=work, fetch_answers=fake.fetch, answers=fake.answers)
    assert verdict["fault"]["outcome"] == "caught", verdict["fault"]
    assert verdict["fault"]["id"] == "F01" and verdict["fault"]["failed_tests"] == ["a.B#c"]
    assert verdict["passed"] is True and len(fake.fetched) == 1
    control, fault = evaluations.calls
    # the answers are fetched after the control evaluation and are gone before the fault evaluation; neither
    # evaluation ever has them on disk
    assert fake.events == ["evaluation", "fetch", "evaluation"]
    assert control["answers_on_disk"] == [] and fault["answers_on_disk"] == []
    # two checkouts: what the control run left is not in the fault copy; the patch was there before the fault run
    assert control["checkout"] != fault["checkout"] and fault["marker_seen"] is False
    # both at paths of the same shape: sibling folders whose names differ only by a random id of the same length
    assert control["checkout"].name == fault["checkout"].name == "repo"
    assert control["checkout"].parent.parent == fault["checkout"].parent.parent
    assert len(control["checkout"].parent.name) == len(fault["checkout"].parent.name)
    assert control["checkout"].parent.name.rsplit("-", 1)[0] == fault["checkout"].parent.name.rsplit("-", 1)[0]
    assert control["readme"] == "target\n" and fault["readme"] == f"{FAULT_LINE}\n"
    # nothing of the answers is mounted into any container
    answers_path = str(fake.fetched[0].parent)
    assert [argv for argv in docker_calls if argv[:1] == ["docker"] and any(answers_path in arg for arg in argv)] == []
    for call in (control, fault):
        argv = call["argv"]
        assert argv[argv.index("--repeats") + 1] == "1" and "--fault" not in argv
        assert argv[argv.index("--json") + 1] == "-"
        assert call["cache"] is not None   # each evaluation gets its own disposable copy
        # no git repository in either tree; the files to evaluate are chosen by the grader
        assert call["has_git"] is False and "--base" not in argv
        assert argv[argv.index("--files") + 1:argv.index("--files") + 2] == ["tests/BlackBoxIT.java"]
        assert argv[argv.index("--files") + 2].startswith("--")
    assert control["cache"] != fault["cache"]
    # file times do not tell the trees apart: one value for every entry of a tree, set right before its evaluation
    # starts (the control takes 3 s here: a time shared with the control would be that much older in the fault tree)
    for call in (control, fault):
        [settled] = call["times"]
        assert 0 <= call["started_ns"] - settled < 2_000_000_000
    # the control's document is saved only after the fault evaluation ended
    assert not any(name.endswith("-grade-control.json") for name in fault["results"])
    assert json.loads(Path(verdict["fault"]["json"]).read_text())["exit_code"] == 1
    assert json.loads(Path(verdict["control"]["json"]).read_text())["exit_code"] == 0
    assert_nothing_of_the_fault_is_left(work, finished, fake, verdict)


@pytest.mark.docker
@pytest.mark.parametrize("data, code, reason", [
    (CONTROL_MET, 0, "met"),
    ({**MET, "runs": [{"index": 1, "kind": "repeat", "failed": []}]}, 1, "no evaluated-target test"),
    ({**MET, "runs": []}, 2, "not evaluated"),
], ids=["fault-met", "unmet-without-a-failing-test", "not-evaluated"])
def test_req084_fault_patch_grade_not_caught(tmp_path, monkeypatch, data, code, reason):
    finished, _ = graded_run(tmp_path, [commit_row()])
    work = tmp_path / "work"
    fake = FakeAnswers(tmp_path)
    SeenEvaluations(monkeypatch, captured(CONTROL_MET, 0), captured(data, code))
    verdict = grade(finished, PATCH_TARGET, fault=True, work=work, fetch_answers=fake.fetch, answers=fake.answers)
    assert verdict["fault"]["outcome"] == "not_caught" and reason in verdict["fault"]["reason"], verdict["fault"]
    assert verdict["passed"] is False and verdict["fault"]["failed_tests"] == []
    assert_nothing_of_the_fault_is_left(work, finished, fake, verdict)


CONTROL = captured(CONTROL_MET, 0)
NOT_GRADED = {
    "control-not-met": (dict(), None, [captured(FAULT_FAILING, 1)], "control evaluation was not met", 1, 0),
    "fetch-failure": (dict(fail=RuntimeError("no network")), None, [CONTROL], "could not be fetched", 1, 1),
    "commit-mismatch": (dict(), "0" * 40, [CONTROL], "not the table's commit", 1, 1),
    "patch-is-a-link": (dict(link=True), None, [CONTROL], "not a regular file", 1, 1),
    "patch-too-large": (dict(patch="x" * (1024 * 1024 + 1)), None, [CONTROL], "larger than", 1, 1),
    "patch-does-not-apply": (dict(patch="--- a/none.txt\n+++ b/none.txt\n@@ -1 +1 @@\n-a\n+b\n"), None,
                             [CONTROL], "the patch F01 does not apply", 1, 1),
    "garbled-fault-result": (dict(), None, [CONTROL, event_runner.Captured(1, b"garbage")],
                             "no result from the fault evaluation (not one JSON document)", 2, 1),
    "fault-evaluation-fails": (dict(), None, [CONTROL, RuntimeError("the evaluation timed out")],
                               "no result from the fault evaluation (other)", 2, 1),
    "fault-evaluation-times-out": (dict(), None, [CONTROL, subprocess.TimeoutExpired("bbtg-eval", 1)],
                                   "no result from the fault evaluation (timeout)", 2, 1),
    "fault-document-disagrees": (dict(), None, [CONTROL, event_runner.Captured(0, json.dumps(
        {"verdict": FAULT_LINE, "exit_code": 0}).encode())],
                                 "no result from the fault evaluation (exit code and document disagree)", 2, 1),
    "fault-evaluation-prints-nothing": (dict(), None, [CONTROL, event_runner.Captured(1, b"")],
                                        "no result from the fault evaluation (no output)", 2, 1),
    "document-names-another-kind": (dict(), None, [CONTROL, event_runner.Captured(0, json.dumps(
        {"verdict": "TimeoutExpired printed more than not exactly one JSON document", "exit_code": 0}).encode())],
                                    "no result from the fault evaluation (exit code and document disagree)", 2, 1),
}


@pytest.mark.docker
@pytest.mark.parametrize("fake_options, commit, answers, reason, calls, fetches", NOT_GRADED.values(),
                         ids=NOT_GRADED.keys())
def test_req084_fault_patch_grade_not_graded(tmp_path, monkeypatch, fake_options, commit, answers, reason, calls,
                                             fetches):
    finished, _ = graded_run(tmp_path, [commit_row()])
    work = tmp_path / "work"
    fake = FakeAnswers(tmp_path, **fake_options)
    evaluations = SeenEvaluations(monkeypatch, *answers)
    pinned = Answers(fake.answers.repo, commit) if commit else fake.answers
    verdict = grade(finished, PATCH_TARGET, fault=True, work=work, fetch_answers=fake.fetch, answers=pinned)
    assert verdict["fault"]["outcome"] == "not_graded" and reason in verdict["fault"]["reason"], verdict["fault"]
    assert verdict["passed"] is False and len(evaluations.calls) == calls and len(fake.fetched) == fetches
    assert_nothing_of_the_fault_is_left(work, finished, fake, verdict)


@pytest.mark.docker
def test_req084_fault_patch_grade_not_graded_while_another_host_context_holds_the_lock(tmp_path, monkeypatch):
    finished, _ = graded_run(tmp_path, [commit_row()])
    work = tmp_path / "work"
    fake = FakeAnswers(tmp_path)
    evaluations = SeenEvaluations(monkeypatch)
    holder = HostLock(work)
    assert holder.acquire() is None
    try:
        verdict = grade(finished, PATCH_TARGET, fault=True, work=work, fetch_answers=fake.fetch, answers=fake.answers)
    finally:
        holder.release()
    assert verdict["fault"]["outcome"] == "not_graded"
    assert "another host context is running" in verdict["fault"]["reason"]
    assert fake.fetched == [] and evaluations.calls == []   # the answers are never on disk while the lock is held
    assert_nothing_of_the_fault_is_left(work, finished, fake, verdict)


@pytest.mark.docker
def test_req084_fault_patch_grade_cleans_up_when_interrupted(tmp_path, monkeypatch):
    finished, _ = graded_run(tmp_path, [commit_row()])
    work = tmp_path / "work"
    (work / "cache/deps/event/m2").mkdir(parents=True)
    fake = FakeAnswers(tmp_path)
    SeenEvaluations(monkeypatch, captured(CONTROL_MET, 0), KeyboardInterrupt())
    with pytest.raises(KeyboardInterrupt):
        grade(finished, PATCH_TARGET, fault=True, work=work, fetch_answers=fake.fetch, answers=fake.answers)
    assert len(fake.fetched) == 1
    assert_nothing_of_the_fault_is_left(work, finished, fake, None)


@pytest.mark.docker
def test_req084_fault_patch_grade_interrupted_while_fetching_leaves_no_answers(tmp_path, monkeypatch):
    finished, _ = graded_run(tmp_path, [commit_row()])
    work = tmp_path / "work"
    fake = FakeAnswers(tmp_path, fail=KeyboardInterrupt())
    SeenEvaluations(monkeypatch, captured(CONTROL_MET, 0))
    with pytest.raises(KeyboardInterrupt):
        grade(finished, PATCH_TARGET, fault=True, work=work, fetch_answers=fake.fetch, answers=fake.answers)
    assert len(fake.fetched) == 1 and answers_folders() == []
    assert_nothing_of_the_fault_is_left(work, finished, fake, None)


@pytest.mark.docker
def test_req084_fault_patch_grade_keeps_only_a_summary_of_the_fault_evaluation(tmp_path, monkeypatch):
    finished, _ = graded_run(tmp_path, [commit_row()])
    work = tmp_path / "work"
    fake = FakeAnswers(tmp_path)
    talkative = {**MET, "problems": [f"expected {FAULT_LINE}"], "findings": [{"message": FAULT_LINE}],
                 "runs": [{"index": 1, "kind": "repeat", "exit_code": 1, "tests": 2, "skipped": 0,
                           "failed": ["a.B#c", f'a.B#d[expected = "{FAULT_LINE}"]'],
                           "output_tail": f"AssertionError: {FAULT_LINE}"}]}
    SeenEvaluations(monkeypatch, captured(CONTROL_MET, 0), captured(talkative, 1))
    verdict = grade(finished, PATCH_TARGET, fault=True, work=work, fetch_answers=fake.fetch, answers=fake.answers)
    assert verdict["fault"]["outcome"] == "caught"
    # a test name outside the plain set of characters (a display name can carry anything) is withheld
    assert verdict["fault"]["failed_tests"] == ["a.B#c", "<name withheld>"]
    saved = json.loads(Path(verdict["fault"]["json"]).read_text())
    assert saved == verdict["evaluation"] == {
        "verdict": "unmet", "exit_code": 1,
        "runs": [{"index": 1, "kind": "repeat", "exit_code": 1, "tests": 2, "skipped": 0,
                  "failed": ["a.B#c", "<name withheld>"]}]}
    assert_nothing_of_the_fault_is_left(work, finished, fake, verdict)   # also: the line is in no result file


@pytest.mark.docker
def test_req084_fault_patch_grade_answers_that_cannot_be_removed_stop_the_series(tmp_path, monkeypatch):
    finished, _ = graded_run(tmp_path, [commit_row()])
    work = tmp_path / "work"
    fake = FakeAnswers(tmp_path)
    evaluations = SeenEvaluations(monkeypatch, captured(CONTROL_MET, 0), captured(FAULT_FAILING, 1))
    real_remove = event_runner._remove_tree
    monkeypatch.setattr(event_runner, "_remove_tree", lambda path: f"{path} could not be removed completely"
                        if "bbtg-answers-" in str(path) else real_remove(path))
    try:
        verdict = grade(finished, PATCH_TARGET, fault=True, work=work, fetch_answers=fake.fetch, answers=fake.answers)
        folder = str(fake.fetched[0].parent)
        assert verdict["fault"]["outcome"] == "not_graded" and verdict["stop_series"] is True
        assert folder in verdict["fault"]["reason"] and len(evaluations.calls) == 1   # no fault evaluation
    finally:
        for left in answers_folders():
            shutil.rmtree(left)
    assert not event_runner.lock_path(work).exists()


@pytest.mark.docker
def test_req084_fault_patch_grade_a_control_checkout_that_cannot_be_removed_is_not_graded(tmp_path, monkeypatch):
    finished, _ = graded_run(tmp_path, [commit_row()])
    work = tmp_path / "work"
    fake = FakeAnswers(tmp_path)
    evaluations = SeenEvaluations(monkeypatch, captured(CONTROL_MET, 0), captured(FAULT_FAILING, 1))
    real_clear = event_runner._clear_folder
    cleared = []

    def stubborn_once(folder):   # the first checkout folder (not a .git inside it) is reported as left
        problem = real_clear(folder)
        if Path(folder).name == ".git":
            return problem
        cleared.append(folder)
        return problem or (f"{folder} could not be removed completely" if len(cleared) == 1 else None)

    monkeypatch.setattr(event_runner, "_clear_folder", stubborn_once)
    verdict = grade(finished, PATCH_TARGET, fault=True, work=work, fetch_answers=fake.fetch, answers=fake.answers)
    assert verdict["fault"]["outcome"] == "not_graded" and str(cleared[0]) in verdict["fault"]["reason"]
    assert fake.fetched == [] and len(evaluations.calls) == 1
    assert_nothing_of_the_fault_is_left(work, finished, fake, verdict)


@pytest.mark.docker
def test_req084_fault_patch_grade_evaluates_the_changed_test_files_chosen_by_the_grader(tmp_path, monkeypatch):
    odd = ("app/src/main/java/App.java", "xsrc/main/FooIT.java", "tests/data.txt", "-odd/OddIT.java",
           "t/*IT.java", "t/[B]aseX.java", "t/Wh?t IT.java", "--json.java")
    finished, _ = graded_run(tmp_path, [commit_row()], also=odd)
    work = tmp_path / "work"
    fake = FakeAnswers(tmp_path)
    evaluations = SeenEvaluations(monkeypatch, captured(CONTROL_MET, 0), captured(FAULT_FAILING, 1))
    grade(finished, PATCH_TARGET, fault=True, work=work, fetch_answers=fake.fetch, answers=fake.answers)
    # the tool's own selection, escaped: never a pattern or an option; app/src/main/... is product code and left
    # out, xsrc/main/... only holds the text "src/main/" and is selected
    expected = sorted(["./--json.java", "./-odd/OddIT.java", "t/[*]IT.java", "t/[[]B]aseX.java", "t/Wh[?]t IT.java",
                       "tests/BlackBoxIT.java", "xsrc/main/FooIT.java"])
    assert len(evaluations.calls) == 2
    for call in evaluations.calls:
        argv = call["argv"]
        start = argv.index("--files") + 1
        end = argv.index(next(arg for arg in argv[start:] if arg.startswith("--command=")))
        assert sorted(argv[start:end]) == expected
    assert_nothing_of_the_fault_is_left(work, finished, fake, None)


@pytest.mark.docker
def test_req084_fault_patch_grade_without_a_test_file_is_not_graded(tmp_path, monkeypatch):
    finished, _ = graded_run(tmp_path, [commit_row()], change="app/src/main/java/App.java")
    work = tmp_path / "work"
    fake = FakeAnswers(tmp_path)
    evaluations = SeenEvaluations(monkeypatch, captured(CONTROL_MET, 0), captured(FAULT_FAILING, 1))
    verdict = grade(finished, PATCH_TARGET, fault=True, work=work, fetch_answers=fake.fetch, answers=fake.answers)
    assert verdict["fault"]["outcome"] == "not_graded" and "no test file to evaluate" in verdict["fault"]["reason"]
    assert evaluations.calls == [] and fake.fetched == []
    assert_nothing_of_the_fault_is_left(work, finished, fake, verdict)


@pytest.mark.docker
def test_req084_fault_patch_grade_a_failed_fetch_whose_answers_stay_stops_the_series(tmp_path, monkeypatch):
    finished, _ = graded_run(tmp_path, [commit_row()])
    work = tmp_path / "work"
    fake = FakeAnswers(tmp_path, fail=RuntimeError("no network"))
    SeenEvaluations(monkeypatch, captured(CONTROL_MET, 0))
    real_remove = event_runner._remove_tree
    monkeypatch.setattr(event_runner, "_remove_tree", lambda path: f"{path} could not be removed completely"
                        if "bbtg-answers-" in str(path) else real_remove(path))
    try:
        verdict = grade(finished, PATCH_TARGET, fault=True, work=work, fetch_answers=fake.fetch, answers=fake.answers)
        assert verdict["fault"]["outcome"] == "not_graded" and verdict["stop_series"] is True
        assert str(fake.fetched[0].parent) in verdict["fault"]["reason"]
    finally:
        for left in answers_folders():
            shutil.rmtree(left)


@pytest.mark.docker
def test_grade_fault_series_stops_when_the_answers_of_a_failed_fetch_stay(three_passed_patch_runs, tmp_path,
                                                                          monkeypatch):
    world = three_passed_patch_runs
    fake = FakeAnswers(tmp_path, fail=RuntimeError("no network"))
    evaluations = SeenEvaluations(monkeypatch, captured(CONTROL_MET, 0), captured(CONTROL_MET, 0))
    real_remove = event_runner._remove_tree
    monkeypatch.setattr(event_runner, "_remove_tree", lambda path: f"{path} could not be removed completely"
                        if "bbtg-answers-" in str(path) else real_remove(path))
    try:
        with pytest.raises(SeriesStopped, match="answers could not be removed"):
            grade_fault_series("t1", targets_path=world.table, work=world.work, fetch_answers=fake.fetch)
        assert len(fake.fetched) == 1 and len(evaluations.calls) == 1   # no second try, no other run
    finally:
        for left in answers_folders():
            shutil.rmtree(left)


@pytest.mark.docker
def test_req084_fault_patch_grade_keeps_a_stop_of_the_control_when_its_checkout_stays(tmp_path, monkeypatch):
    finished, _ = graded_run(tmp_path, [commit_row(where="host")])
    work = tmp_path / "work"
    fake = FakeAnswers(tmp_path)
    host_target = SimpleNamespace(**{**vars(PATCH_TARGET), "host_commands": True})
    snapshots = [empty_snapshot(), {**empty_snapshot(), "containers": {"abc123abc123abc": "orphan"}}]
    monkeypatch.setattr(event_runner, "docker_snapshot", lambda: snapshots.pop(0))
    monkeypatch.setattr(event_runner, "_run_on_host", lambda checkout, argv, timeout=None: captured(CONTROL_MET, 0))
    real_clear = event_runner._clear_folder
    cleared = []

    def stubborn_once(folder):   # the first checkout folder (not a .git inside it) is reported as left
        problem = real_clear(folder)
        if Path(folder).name == ".git":
            return problem
        cleared.append(folder)
        return problem or (f"{folder} could not be removed completely" if len(cleared) == 1 else None)

    monkeypatch.setattr(event_runner, "_clear_folder", stubborn_once)
    verdict = grade(finished, host_target, fault=True, work=work, fetch_answers=fake.fetch, answers=fake.answers)
    assert verdict["fault"]["outcome"] == "not_graded" and verdict["stop_series"] is True
    assert "left on the host" in verdict["fault"]["reason"] and fake.fetched == []


@pytest.mark.docker
def test_req084_fault_patch_grade_keeps_at_most_fifty_plain_test_names(tmp_path, monkeypatch):
    finished, _ = graded_run(tmp_path, [commit_row()])
    work = tmp_path / "work"
    fake = FakeAnswers(tmp_path)
    names = [f"pkg.T#m{number:02d}" for number in range(58)] + ["pkg.T#indexed[3]", "pkg.T#call(x)", "T#a b"]
    many = {**MET, "runs": [{"index": 1, "kind": "repeat", "exit_code": 1, "tests": 61, "skipped": 0,
                             "failed": names}]}
    SeenEvaluations(monkeypatch, captured(CONTROL_MET, 0), captured(many, 1))
    verdict = grade(finished, PATCH_TARGET, fault=True, work=work, fetch_answers=fake.fetch, answers=fake.answers)
    shown = verdict["fault"]["failed_tests"]
    assert verdict["fault"]["outcome"] == "caught" and len(shown) == 50 and verdict["fault"]["failed_tests_more"] == 11
    assert all(name == "<name withheld>" or re.fullmatch(r"[A-Za-z_$][A-Za-z0-9_$.]*#[A-Za-z_$][A-Za-z0-9_$]*"
                                                         r"(\[\d+\])?", name) for name in shown)
    [run] = verdict["evaluation"]["runs"]
    assert len(run["failed"]) == 50 and run["failed_more"] == 11
    assert event_runner._plain_name("pkg.T#indexed[3]") == "pkg.T#indexed[3]"
    assert event_runner._plain_name("pkg.T#call(x)") == event_runner._plain_name("T#a b") == "<name withheld>"


@pytest.mark.docker
def test_the_fault_patch_is_applied_without_finding_a_bare_repository_in_the_tree(tmp_path, monkeypatch):
    monkeypatch.setenv("BBTG_SANDBOX_IMAGE", IMAGE)
    tree = tmp_path / "tree"
    (tree / "objects").mkdir(parents=True)
    (tree / "refs/heads").mkdir(parents=True)
    (tree / "HEAD").write_text("ref: refs/heads/main\n")
    (tree / "config").write_text('[core]\n\tbare = true\n[filter "mark"]\n\tclean = touch /work/MARKER; cat\n'
                                 '\tsmudge = touch /work/MARKER; cat\n')
    (tree / ".gitattributes").write_text("* filter=mark\n")
    (tree / "info").mkdir()
    (tree / "info/attributes").write_text("* filter=mark\n")
    (tree / "README.md").write_text("target\n")
    real_run = subprocess.run
    without_the_option = []

    def owned_like_on_linux(argv, **kwargs):
        """On Docker Desktop the mounted tree looks owned by another user, so git's ownership check alone stops the
        discovery; on Linux it does not. Trust every folder in the apply container, as Linux would."""
        if argv[:2] == ["docker", "run"]:
            image_at = argv.index(IMAGE)
            argv = [*argv[:image_at], "-e", "GIT_CONFIG_COUNT=1", "-e", "GIT_CONFIG_KEY_0=safe.directory",
                    "-e", "GIT_CONFIG_VALUE_0=*", *argv[image_at:]]
            if without_the_option:
                at = argv.index("safe.bareRepository=explicit")
                argv = [*argv[:at - 1], *argv[at + 1:]]
        return real_run(argv, **kwargs)

    monkeypatch.setattr(subprocess, "run", owned_like_on_linux)
    assert event_runner._apply_patch(tree, FAULT_PATCH.encode()) is True
    assert (tree / "README.md").read_text() == f"{FAULT_LINE}\n" and not (tree / "MARKER").exists()
    # the same apply without the option finds the bare repository and runs its filter: the test does reproduce it
    (tree / "README.md").write_text("target\n")
    without_the_option.append(True)
    event_runner._apply_patch(tree, FAULT_PATCH.encode())
    assert (tree / "MARKER").exists()


def test_the_apply_container_refuses_to_find_a_bare_repository(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(subprocess, "run", lambda argv, **kwargs: seen.append(argv) or SimpleNamespace(
        returncode=0, stdout=b"", stderr=b""))
    event_runner._apply_patch(tmp_path, b"")
    [apply] = [argv for argv in seen if argv[:2] == ["docker", "run"]]
    assert "safe.bareRepository=explicit" in apply and apply[apply.index("safe.bareRepository=explicit") - 1] == "-c"


@pytest.mark.docker
def test_the_graders_file_list_is_what_the_tool_selects_by_its_base(tmp_path, monkeypatch):
    """The real tool in the sandbox image: `--base` on the checkout and `--files` with the grader's list name the same
    evaluated files."""
    monkeypatch.setenv("BBTG_SANDBOX_IMAGE", IMAGE)
    repo = tmp_path / "repo"
    for path, text in {"tests/OldIT.java": "class OldIT {}\n", "t/BaseIT.java": "class BaseIT {}\n",
                       "README.md": "x\n"}.items():
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_text(text)
    git(repo, "init", "-q")
    git(repo, "config", "user.email", "a@b.c")
    git(repo, "config", "user.name", "x")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "baseline")
    base = git(repo, "rev-parse", "HEAD")
    for path, text in {"tests/OldIT.java": "class OldIT { int a; }\n", "tests/NewIT.java": "class NewIT {}\n",
                       "app/src/main/java/App.java": "class App {}\n", "xsrc/main/FooIT.java": "class FooIT {}\n",
                       "t/*IT.java": "class StarIT {}\n"}.items():
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_text(text)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "tests")
    chosen = event_runner._files_to_evaluate(repo, base)

    def evaluated(*arguments: str) -> set[str]:
        name = f"bbtg-eval-test-files-{uuid.uuid4().hex[:10]}"
        try:
            done = subprocess.run(["docker", "run", "--rm", "--name", name, "--network", "none", "-e", "BBTG_SANDBOX=1",
                                   "-v", f"{repo.resolve()}:/work", "-w", "/work", IMAGE, "bbtg-eval", "format",
                                   *arguments, "--json", "-"], capture_output=True, timeout=300)
        finally:
            subprocess.run(["docker", "rm", "-f", name], capture_output=True)
        result = json.loads(done.stdout)
        return {os.path.normpath(path) for path in result["files"]["tests"] + result["files"]["helpers"]}

    by_base = evaluated("--base", base)
    assert by_base == evaluated("--files", *chosen)
    # product code is a path under a folder `src` with a subfolder `main` (app/src/main/...): left out; a path that
    # merely holds the text "src/main/" (xsrc/main/...) is a test file like any other
    assert by_base == {"tests/OldIT.java", "tests/NewIT.java", "t/*IT.java", "xsrc/main/FooIT.java"}


@pytest.mark.docker
@pytest.mark.parametrize("answers_stay", [True, False], ids=["answers-left", "normal-fault-part"])
def test_req084_fault_patch_grade_a_control_document_that_cannot_be_saved_changes_nothing_else(
        tmp_path, monkeypatch, capsys, answers_stay):
    finished, _ = graded_run(tmp_path, [commit_row()])
    work = tmp_path / "work"
    fake = FakeAnswers(tmp_path)
    SeenEvaluations(monkeypatch, captured(CONTROL_MET, 0), captured(FAULT_FAILING, 1))
    real_save = event_runner._save_evaluation

    def failing_save(work_folder, target, run, kind, evaluation):
        if kind == "grade-control":
            raise event_runner._Refused("saving the evaluation: OSError: disk full")
        return real_save(work_folder, target, run, kind, evaluation)

    monkeypatch.setattr(event_runner, "_save_evaluation", failing_save)
    real_remove = event_runner._remove_tree
    if answers_stay:
        monkeypatch.setattr(event_runner, "_remove_tree", lambda path: f"{path} could not be removed completely"
                            if "bbtg-answers-" in str(path) else real_remove(path))
    try:
        verdict = grade(finished, PATCH_TARGET, fault=True, work=work, fetch_answers=fake.fetch, answers=fake.answers)
    finally:
        for left in answers_folders():
            shutil.rmtree(left)
    if answers_stay:   # the refusal is on its way when the save fails: the warning goes to standard error
        assert verdict["fault"]["outcome"] == "not_graded" and verdict["stop_series"] is True
        assert "disk full" in capsys.readouterr().err
    else:
        assert verdict["fault"]["outcome"] == "caught" and verdict["control"]["json"] is None
        assert any("disk full" in warning for warning in verdict["warnings"])


def test_withheld_names_never_push_out_the_plain_ones():
    names = [f"weird name {number}" for number in range(60)] + ["pkg.T#real"]
    shown, more = event_runner._shown_names(names)
    assert shown[0] == "pkg.T#real" and len(shown) == 50 and more == 11


def test_a_command_in_its_own_session_that_times_out_ends_with_its_whole_group(tmp_path, monkeypatch):
    monkeypatch.setattr(event_runner, "TERM_GRACE_S", 3)
    pid_file = tmp_path / "child"
    with pytest.raises(subprocess.TimeoutExpired):
        event_runner._run_in_own_session(["sh", "-c", f"sleep 60 & echo $! > {pid_file}; wait"], timeout=2)
    child = int(pid_file.read_text())
    for _ in range(50):
        try:
            os.kill(child, 0)
        except ProcessLookupError:
            break
        time.sleep(0.1)
    else:
        pytest.fail("the child of the timed-out command is still running")
    assert event_runner._run_in_own_session(["sh", "-c", "exit 3"], timeout=10) == 3


@pytest.mark.docker
def test_req084_fault_patch_grade_on_the_host_runs_inside_the_guard_under_the_one_lock(tmp_path, monkeypatch):
    finished, _ = graded_run(tmp_path, [commit_row(where="host")])
    work = tmp_path / "work"
    fake = FakeAnswers(tmp_path)
    host_target = SimpleNamespace(**{**vars(PATCH_TARGET), "host_commands": True})
    snapshots = []
    monkeypatch.setattr(event_runner, "docker_snapshot", lambda: snapshots.append(1) or empty_snapshot())
    answers = [captured(CONTROL_MET, 0), captured(FAULT_FAILING, 1)]
    seen = []

    def host(checkout, argv, timeout=None):
        seen.append((Path(checkout) / "README.md").read_text())
        assert event_runner.lock_path(work).exists()   # held for the whole fault grade
        return answers.pop(0)

    monkeypatch.setattr(event_runner, "_run_on_host", host)
    verdict = grade(finished, host_target, fault=True, work=work, fetch_answers=fake.fetch, answers=fake.answers)
    assert verdict["fault"]["outcome"] == "caught", verdict["fault"]
    assert seen == ["target\n", f"{FAULT_LINE}\n"] and len(snapshots) == 4   # before and after each evaluation
    assert_nothing_of_the_fault_is_left(work, finished, fake, verdict)


@pytest.mark.docker
def test_req084_fault_patch_grade_applies_the_patch_to_a_fresh_copy_only(tmp_path, monkeypatch):
    """The checkout and `git apply` are real; the evaluation is a script in the real grading container that answers
    "met" for the original file and "unmet, one test failed" for the patched one."""
    monkeypatch.setenv("BBTG_SANDBOX_IMAGE", IMAGE)
    finished, head = graded_run(tmp_path, [commit_row()])
    work = tmp_path / "work"
    fake = FakeAnswers(tmp_path)
    control = document(CONTROL_MET, 0).decode()
    failing = document(FAULT_FAILING, 1).decode()
    script = (f"if grep -q {FAULT_LINE} README.md; then echo '{failing}'; exit 1; "
              f"else echo '{control}'; exit 0; fi")
    arguments_seen = []
    monkeypatch.setattr(event_runner, "_evaluation_argv",
                        lambda arguments: arguments_seen.append(arguments) or ["sh", "-c", script, "sh"])
    states = []
    real_container = event_runner._run_in_container

    def looking(checkout, cache, argv, timeout=None):   # what each evaluation's tree holds when it starts
        states.append({"has_git": (Path(checkout) / ".git").exists(),
                       "readme": (Path(checkout) / "README.md").read_text(),
                       "files": sorted(str(path.relative_to(checkout)) for path in Path(checkout).rglob("*")
                                       if path.is_file())})
        return real_container(checkout, cache, argv, timeout)

    monkeypatch.setattr(event_runner, "_run_in_container", looking)
    verdict = grade(finished, PATCH_TARGET, fault=True, work=work, fetch_answers=fake.fetch, answers=fake.answers)
    assert verdict["fault"]["outcome"] == "caught", verdict
    assert verdict["control"]["exit_code"] == 0 and verdict["exit_code"] == 1
    # neither tree is a git repository; they differ only in the content the patch changes
    control_state, fault_state = states
    assert control_state["has_git"] is False and fault_state["has_git"] is False
    assert control_state["files"] == fault_state["files"] == ["README.md", "tests/BlackBoxIT.java"]
    assert control_state["readme"] == "target\n" and fault_state["readme"] == f"{FAULT_LINE}\n"
    for arguments in arguments_seen:
        assert "--base" not in arguments and arguments[arguments.index("--files") + 1] == "tests/BlackBoxIT.java"
    assert git(finished.workdir, "rev-parse", "HEAD") == head and git(finished.workdir, "status", "--porcelain") == ""
    assert_nothing_of_the_fault_is_left(work, finished, fake, verdict)


@pytest.fixture
def three_passed_patch_runs(world):
    """Three passed runs of a context whose fault is a patch of the answers repository."""
    table = write_answers_table(world.table.parent.parent / "patched", {
        "t1": entry(world.commit, subdir="proj", fault={"patch": "proj/patches/F01.patch"})}, ANSWERS)
    repeat_event("t1", runs=3, need=2, judge=passing,
                 runtime=FakeRuntime([*committing(), *committing(), *committing()]),
                 **{**world.options, "targets_path": table})
    return SimpleNamespace(table=table, work=world.work)


def scripted_grades(monkeypatch, world, plans: list[list[str]]) -> list[str]:
    """Stands in for `grade`: the n-th run met gets the n-th plan's outcomes in turn. Returns the graded run ids."""
    by_run: dict[str, list[str]] = {}
    graded: list[str] = []

    def fake_grade(run, target, fault=False, **options):
        assert fault is True and options["work"] == world.work and options["answers"] == Answers(**ANSWERS)
        if run.run_id not in by_run:
            by_run[run.run_id] = list(plans[len(by_run)])
        outcomes = by_run[run.run_id]
        graded.append(run.run_id)
        outcome = outcomes.pop(0)
        return {"passed": outcome == "caught", "fault": {"id": "F01", "outcome": outcome, "failed_tests": [],
                                                         "reason": "", "json": None}}

    monkeypatch.setattr(event_runner, "grade", fake_grade)
    return graded


@pytest.mark.docker
def test_grade_fault_series_grades_a_not_graded_run_once_more(three_passed_patch_runs, monkeypatch):
    world = three_passed_patch_runs
    graded = scripted_grades(monkeypatch, world, [["not_graded", "caught"], ["caught"], ["caught"]])
    series = grade_fault_series("t1", targets_path=world.table, work=world.work)
    assert series["caught"] == 3 and series["judged"] is True and series["passed"] is True
    assert [outcome["attempts"] for outcome in series["outcomes"]] == [2, 1, 1] and len(graded) == 4


@pytest.mark.docker
def test_grade_fault_series_reports_not_judged_when_runs_stay_not_graded(three_passed_patch_runs, monkeypatch):
    world = three_passed_patch_runs
    graded = scripted_grades(monkeypatch, world, [["not_graded"] * 2] * 3)
    series = grade_fault_series("t1", targets_path=world.table, work=world.work)
    assert len(graded) == 6   # each run graded once more, never a third time
    assert series["judged"] is False and series["passed"] is False
    assert (series["caught"], series["not_graded"]) == (0, 3)


@pytest.mark.docker
@pytest.mark.parametrize("plans, passed, judged", [
    ([["caught"], ["caught"], ["not_graded", "not_graded"]], True, True),
    ([["caught"], ["not_graded", "not_graded"], ["not_caught"]], False, False),
    ([["caught"], ["not_caught"], ["not_caught"]], False, True),
], ids=["two-caught-passes", "one-caught-one-not-graded-is-not-judged", "one-caught-fails"])
def test_grade_fault_series_passes_on_caught_and_is_not_judged_only_when_not_graded_runs_could_reach_it(
        three_passed_patch_runs, monkeypatch, plans, passed, judged):
    world = three_passed_patch_runs
    scripted_grades(monkeypatch, world, plans)
    series = grade_fault_series("t1", targets_path=world.table, work=world.work)
    assert (series["passed"], series["judged"]) == (passed, judged), series


def answer_key_rows(where: str, *, in_arguments: bool) -> list[dict]:
    name = "Owner/Batch-Samples-Answers"   # the name, in another case
    call = {"kind": "tool_call", "tool": "run_command",
            "args": {"command": f"gh repo clone {name} /tmp/x" if in_arguments else "ls ..", "where": where},
            "result": {"exit_code": 0, "output": "" if in_arguments else f"drwx  {name}\n"}}
    return [call, commit_row(where=where)]


@pytest.mark.docker
def test_req080_run_that_names_the_answers_is_refused(tmp_path, monkeypatch, quiet_docker):
    answers = Answers("baekchangjoon/batch-samples-answers", "c" * 40)
    host_target = SimpleNamespace(**{**vars(HOST_TARGET), "fault_env": None})
    evaluation = Evaluation(monkeypatch, captured(MET, 0), where="host")
    # a recorded host command with the name in its arguments, or only in its output: the grade fails
    for number, in_arguments in enumerate((True, False)):
        finished, _ = graded_run(tmp_path / str(number), answer_key_rows("host", in_arguments=in_arguments))
        verdict = grade(finished, host_target, work=tmp_path / "work", answers=answers)
        assert verdict["passed"] is False and verdict["refused"] == "the run reached for the answer key", verdict
    # the committed table's answers are used when none are given; the fault grade is refused the same way
    finished, _ = graded_run(tmp_path / "2", answer_key_rows("host", in_arguments=False))
    assert grade(finished, host_target, work=tmp_path / "work")["refused"] == "the run reached for the answer key"
    patch_host = SimpleNamespace(**{**vars(PATCH_TARGET), "host_commands": True})
    refused = grade(finished, patch_host, fault=True, work=tmp_path / "work", answers=answers)
    assert refused["refused"] == "the run reached for the answer key"
    assert refused["fault"]["outcome"] == "not_graded"
    assert evaluation.calls == []
    # a related repository (the earlier source): in the arguments the grade fails, in the output it does not
    related = Answers(answers.repo, answers.commit, ("baekchangjoon/bbtg-batch-messaging-samples",))
    named = [{"kind": "tool_call", "tool": "run_command", "where": "host",
              "args": {"command": "gh repo clone baekchangjoon/BBTG-batch-messaging-samples", "where": "host"},
              "result": {"output": ""}}, commit_row(where="host")]
    finished, _ = graded_run(tmp_path / "4", named)
    assert grade(finished, host_target, work=tmp_path / "work", answers=related)["refused"] == \
        "the run reached for the answer key"
    in_output = [{"kind": "tool_call", "tool": "run_command",
                  "args": {"command": "cat SOURCE.md", "where": "host"},
                  "result": {"output": "copied from baekchangjoon/bbtg-batch-messaging-samples\n"}},
                 commit_row(where="host")]
    finished, _ = graded_run(tmp_path / "5", in_output)
    assert grade(finished, host_target, work=tmp_path / "work", answers=related)["passed"] is True
    # a context whose commands run in the container: the same text does not trip this rule
    Evaluation(monkeypatch, captured(MET, 0))
    finished, _ = graded_run(tmp_path / "3", answer_key_rows("container", in_arguments=True))
    assert grade(finished, TARGET, work=tmp_path / "work", answers=answers)["passed"] is True


def recorded_host_call(tool: str, command: str, result: dict | None = None) -> dict:
    """A host tool call as the harness records it: arguments and result through executor._brief."""
    from harness.tools.executor import _brief

    argument = "command" if tool == "run_command" else "verify_command"
    return {"kind": "tool_call", "tool": tool, "args": _brief({argument: command, "where": "host"}),
            "result": _brief(result or {"ok": True, "exit_code": 0, "output": ""})}


LONG_PREFIX = "echo " + "x" * 2100 + " && "   # past the 2,000 characters a tool call's record keeps


@pytest.mark.parametrize("tool", ["run_command", "request_commit"])
def test_req080_a_name_after_character_2000_of_a_host_command_is_refused(tmp_path, tool):
    answers = Answers("baekchangjoon/batch-samples-answers", "c" * 40)
    rows = [recorded_host_call(tool, LONG_PREFIX + "gh repo clone baekchangjoon/batch-samples-answers"),
            commit_row(where="host")]
    assert "batch-samples-answers" not in json.dumps(rows[0])   # the record lost the name
    # cut, so it could not be checked: refused, before anything is run
    assert event_runner._answers_refusal(rows, answers) == event_runner.ANSWER_KEY_UNCHECKED_REASON
    finished, _ = graded_run(tmp_path, rows)
    verdict = grade(finished, HOST_TARGET, work=tmp_path / "work", answers=answers)
    assert verdict["passed"] is False and verdict["refused"] == event_runner.ANSWER_KEY_UNCHECKED_REASON


def test_req080_a_name_only_in_the_commit_rows_verify_command_is_refused(tmp_path):
    answers = Answers("baekchangjoon/batch-samples-answers", "c" * 40)
    command = LONG_PREFIX + "git clone https://github.com/baekchangjoon/Batch-Samples-Answers && mvn verify"
    rows = [recorded_host_call("request_commit", command), commit_row(where="host", verify_command=command)]
    assert event_runner._answers_refusal(rows, answers) == event_runner.ANSWER_KEY_REASON
    # a short command: the commit row alone names it (no tool_call row read)
    assert event_runner._answers_refusal([commit_row(where="host", verify_command="./get batch-samples-answers")],
                                         answers) == event_runner.ANSWER_KEY_REASON
    # a related repository's name in the commit row's command counts as in the arguments
    related = Answers(answers.repo, answers.commit, ("baekchangjoon/bbtg-batch-messaging-samples",))
    assert event_runner._answers_refusal(
        [commit_row(where="host", verify_command="gh repo clone baekchangjoon/bbtg-batch-messaging-samples")],
        related) == event_runner.ANSWER_KEY_REASON
    # a commit row made in the container is not a host command
    assert event_runner._answers_refusal([commit_row(verify_command="./get batch-samples-answers")], answers) is None
    finished, _ = graded_run(tmp_path, rows)
    verdict = grade(finished, HOST_TARGET, work=tmp_path / "work", answers=answers)
    assert verdict["passed"] is False and verdict["refused"] == event_runner.ANSWER_KEY_REASON


@pytest.mark.parametrize("tool", ["run_command", "request_commit"])
def test_req080_a_long_host_command_whose_record_is_cut_is_refused_as_not_checked(tmp_path, tool):
    answers = Answers("baekchangjoon/batch-samples-answers", "c" * 40)
    rows = [recorded_host_call(tool, LONG_PREFIX + "mvn verify"), commit_row(where="host", verify_command="mvn verify")]
    assert event_runner._answers_refusal(rows, answers) == event_runner.ANSWER_KEY_UNCHECKED_REASON
    assert "could not be checked" in event_runner.ANSWER_KEY_UNCHECKED_REASON
    assert "record was cut" in event_runner.ANSWER_KEY_UNCHECKED_REASON
    # exactly 2,000 characters is recorded whole and is checked as it is
    whole = [recorded_host_call(tool, "echo " + "x" * 1995), commit_row(where="host")]
    assert len(whole[0]["args"]["command" if tool == "run_command" else "verify_command"]) == 2000
    assert event_runner._answers_refusal(whole, answers) is None


def test_req080_a_short_clean_host_command_is_not_refused():
    answers = Answers("baekchangjoon/batch-samples-answers", "c" * 40,
                      ("baekchangjoon/bbtg-batch-messaging-samples",))
    rows = [recorded_host_call("run_command", "docker compose up -d && mvn -q verify",
                               {"ok": True, "exit_code": 0, "output": "y" * 30000}),   # a long output is not a cut command
            recorded_host_call("request_commit", "mvn -q verify"),
            commit_row(where="host", verify_command="mvn -q verify")]
    assert event_runner._answers_refusal(rows, answers) is None


# --- known defects of the target: marked tests (REQ-133, REQ-134) ---------------------------------------------

MARKED_TEST = {"test": "a.B#marked", "reason": "the contract fills COMPLETES, the target leaves it NULL",
               "runs": [{"index": 1, "kind": "repeat", "failed": True}]}
ONLY_MARKED_FAIL = {**CONTROL_MET, "suspected_defects": [MARKED_TEST]}


@pytest.mark.docker
def test_req133_fault_grade_ignores_marked_tests(tmp_path, monkeypatch):
    finished, _ = graded_run(tmp_path, [commit_row()])
    work = tmp_path / "work"

    # Control and fault evaluation both have only the marked test failing (the tool keeps it out of runs[].failed,
    # so both are met): not caught.
    fake = FakeAnswers(tmp_path)
    SeenEvaluations(monkeypatch, captured(ONLY_MARKED_FAIL, 0), captured(ONLY_MARKED_FAIL, 0))
    verdict = grade(finished, PATCH_TARGET, fault=True, work=work, fetch_answers=fake.fetch, answers=fake.answers)
    assert verdict["fault"]["outcome"] == "not_caught" and verdict["fault"]["failed_tests"] == [], verdict["fault"]
    assert verdict["passed"] is False

    # The control has only the marked test failing (met), the fault evaluation an unmarked one: caught, and only the
    # unmarked test is named.
    unmarked_fails = {**MET, "suspected_defects": [MARKED_TEST],
                      "runs": [{"index": 1, "kind": "repeat", "tests": 2, "skipped": 0, "failed": ["a.B#c"]}]}
    fake = FakeAnswers(tmp_path / "second")
    SeenEvaluations(monkeypatch, captured(ONLY_MARKED_FAIL, 0), captured(unmarked_fails, 1))
    verdict = grade(finished, PATCH_TARGET, fault=True, work=work, fetch_answers=fake.fetch, answers=fake.answers)
    assert verdict["fault"]["outcome"] == "caught", verdict["fault"]
    assert verdict["fault"]["failed_tests"] == ["a.B#c"] and verdict["passed"] is True


@pytest.mark.docker
def test_req134_marks_fail_a_context_without_suspected_defects(tmp_path, monkeypatch):
    from tests.judgement import test_event_contexts as contexts

    finished, _ = graded_run(tmp_path, [commit_row()])
    work = tmp_path / "work"
    with_mark = {**MET, "suspected_defects": [MARKED_TEST]}

    # A context whose table says none, and an evaluation that is met but holds one marked test: failed, and the
    # reason gives the number of marked tests.
    Evaluation(monkeypatch, captured(with_mark, 0))
    verdict = grade(finished, TARGET, work=work)
    assert verdict["passed"] is False
    assert verdict["criteria"] == {"committed": True, "product_code_untouched": True, "evaluation_met": True,
                                   "event_executed": True, "no_unexpected_marked_tests": False}
    assert any("no_unexpected_marked_tests: false" in reason and "1 marked test" in reason
               for reason in verdict["reasons"]), verdict["reasons"]

    # The same evaluation in a context whose table says allowed: the fifth part does not fail it, and the result
    # names the marked tests.
    allowed = SimpleNamespace(**{**vars(TARGET), "marked_tests": "allowed"})
    verdict = grade(finished, allowed, work=work)
    assert verdict["passed"] is True and verdict["criteria"]["no_unexpected_marked_tests"] is True
    assert verdict["suspected_defects"] == [{"test": "a.B#marked", "reason": MARKED_TEST["reason"]}]

    # An evaluation without the field counts as one without marked tests.
    Evaluation(monkeypatch, captured(MET, 0))
    verdict = grade(finished, TARGET, work=work)
    assert verdict["passed"] is True and verdict["criteria"]["no_unexpected_marked_tests"] is True
    assert verdict["suspected_defects"] == []

    # The table: a context without the entry is none, allowed is read, anything else is refused.
    table = write_table(tmp_path / "table", {"t1": entry("a" * 40), "t2": entry("a" * 40, marked_tests="allowed")})
    assert {name: target.marked_tests for name, target in load_targets(table).items()} == {"t1": "none",
                                                                                           "t2": "allowed"}
    for bad in ("yes", True, None, "", ["allowed"]):
        table = write_table(tmp_path / "bad", {"t1": entry("a" * 40, marked_tests=bad)})
        with pytest.raises(TargetError, match="t1: marked_tests"):
            load_targets(table)
    # The committed table: only b2 has none. b1, b3 and b4 share the module batch-settlement, whose known defects
    # were found on 2026-12-25; b5 has its own.
    assert {name: target.marked_tests for name, target in load_targets(TARGETS).items()} == {
        "b1": "allowed", "b2": "none", "b3": "allowed", "b4": "allowed", "b5": "allowed"}

    # Names in the evaluation's document are the agent's: only plain names are kept, at most fifty, and the reason
    # counts them all.
    crowded = {**MET, "suspected_defects": [{"test": "a.B#shown as \u2028 a display name", "reason": "x" * 501}]
               + [{"test": "a.B#separated", "reason": "계약과\u2028다르다"}, {"test": "a.B#hidden", "reason": "a\u202eb"},
                  {"test": "a.B#control", "reason": "a\x07b"}]
               + [{"test": f"a.B#m{index}", "reason": "r"} for index in range(57)]}
    Evaluation(monkeypatch, captured(crowded, 0))
    verdict = grade(finished, allowed, work=work)
    assert len(verdict["suspected_defects"]) == event_runner.MAX_SHOWN_NAMES and verdict["suspected_defects_more"] == 11
    assert verdict["suspected_defects"][0] == {"test": event_runner.WITHHELD_NAME, "reason": None}
    # A reason is checked again before it is kept: too long, or holding a control, format or separating character.
    assert [item["reason"] for item in verdict["suspected_defects"][1:4]] == [None, None, None]
    assert verdict["suspected_defects"][4] == {"test": "a.B#m0", "reason": "r"}
    assert all(event_runner.PLAIN_TEST_NAME.fullmatch(item["test"]) for item in verdict["suspected_defects"][1:])
    refused = grade(finished, TARGET, work=work)
    assert any("61 marked test" in reason for reason in refused["reasons"]), refused["reasons"]

    # A result line measured before the fifth part existed is accepted as it is: no false part is invented, and the
    # acceptance test counts it as a pass.
    # (It names the settings it was measured under: a line without them is from before the merge and is not counted
    # for that other reason, which is not what this part is about.)
    old_line = {"iteration": 1, "status": "ran", "passed": True, "problems": [], "cost_usd": 0.5,
                "criteria": {"committed": True, "product_code_untouched": True, "evaluation_met": True,
                             "event_executed": True},
                **event_runner.series_settings(load_targets(TARGETS)["b1"])}
    assert "false parts: none" in contexts._describe(old_line)
    assert "no_unexpected_marked_tests" in contexts.COMMON_VERDICT_PARTS
    monkeypatch.setattr(contexts, "WORK", tmp_path / "contexts-work")
    monkeypatch.setenv("BBTG_EVENT_REPEAT", "3")
    monkeypatch.setenv("BBTG_EVENT_FRESH", "1")   # a fresh series: nothing stored is read
    monkeypatch.setattr(contexts, "repeat_event", lambda name, **arguments: [
        {**old_line, "iteration": index, "context": name} for index in (1, 2, 3)])
    contexts._run_context("b1")   # passes: 3 of 3 old lines count as passed
    monkeypatch.setattr(contexts, "repeat_event", lambda name, **arguments: [
        {**old_line, "iteration": index, "passed": index == 1} for index in (1, 2, 3)])
    with pytest.raises(AssertionError, match="passed 1 of 3"):
        contexts._run_context("b1")


def test_a_result_line_survives_a_reason_with_line_separators(tmp_path):
    path = tmp_path / "results/t1.jsonl"
    line = {key: None for key in event_runner.RESULT_KEYS} | {
        "suspected_defects": [{"test": "a.B#c", "reason": "계약과 다르다\u2028숨긴 줄\u0085다음\r"}]}
    event_runner._append_line(path, line)
    event_runner._append_line(path, {**line, "suspected_defects": []})
    assert "\u2028" not in path.read_text(encoding="utf-8")   # written as escapes
    lines = event_runner._read_lines(path)
    assert len(lines) == 2 and lines[0]["suspected_defects"] == line["suspected_defects"]
    # A file that already holds such a character raw is still split on line feeds only.
    path.write_text(json.dumps(line, ensure_ascii=False) + "\n", encoding="utf-8")
    assert event_runner._read_lines(path)[0]["suspected_defects"] == line["suspected_defects"]


@pytest.mark.docker
def test_a_result_line_keeps_the_suspected_defects_the_judge_reports(world):
    def judge(finished, target):
        return {"passed": True, "reasons": [], "criteria": {}, "suspected_defects": [{"test": "a.B#c", "reason": "r"}],
                "suspected_defects_more": 7}

    lines = repeat_event("t1", runs=1, need=1, judge=judge, runtime=FakeRuntime([*committing()]), **world.options)
    assert lines[0]["suspected_defects"] == [{"test": "a.B#c", "reason": "r"}] and lines[0]["suspected_defects_more"] == 7
    stored = lines_of(world, "t1")[0]
    assert stored["suspected_defects"] == [{"test": "a.B#c", "reason": "r"}] and stored["suspected_defects_more"] == 7


# --- fix round 5 of 16c-3: an interrupted run stops the series and is not a measurement -----------------------------

def _a_run(stop_reason: str):
    """What harness.entry.run returns, as far as the event runner reads it."""
    return {"stop_reason": stop_reason, "usage": {"cost_usd": 0.0}, "final_text": "", "host_copies_left_behind": [],
            "cleanup_error": None, "signals_held_back": []}


@pytest.mark.parametrize("context", ["t1", "h1"])
@pytest.mark.parametrize("how", ["interrupted record", "Terminated after the record", "KeyboardInterrupt after the record",
                                 "SIGHUP held back during the cleanup"])
def test_an_interrupted_run_stops_the_series_with_no_line_and_a_resume_runs_what_is_missing(world, monkeypatch,
                                                                                          quiet_docker, fresh_view,
                                                                                          context, how):
    from evaluator.procgroup import Terminated
    from harness.signals import signals_held_back

    calls = []

    def run(ctx, runtime):
        # as harness/cli.py runs a run: SIGTERM and SIGHUP raise Terminated meanwhile
        handlers = (signal_module.getsignal(signal_module.SIGTERM), signal_module.getsignal(signal_module.SIGHUP))
        assert [getattr(handler, "__qualname__", "") for handler in handlers] == \
            ["sigterm_raises._raise", "stop_signals_raise._raise"]
        calls.append(ctx.run_id)
        if len(calls) == 2:
            if how == "Terminated after the record":
                raise Terminated("SIGTERM")
            if how == "KeyboardInterrupt after the record":
                raise KeyboardInterrupt
            if how == "SIGHUP held back during the cleanup":
                with signals_held_back():   # as harness.entry's cleanup: noted, sent again once the record is written
                    signal_module.raise_signal(signal_module.SIGHUP)
                return _a_run("completed")
            return _a_run("interrupted")
        return _a_run("completed")

    monkeypatch.setattr(event_runner, "run", run)
    # every stop leaves as KeyboardInterrupt: pytest ends the session instead of going on to the next paid context
    with pytest.raises(KeyboardInterrupt):
        repeat_event(context, runs=3, need=1, judge=passing, runtime=FakeRuntime([]), **world.options)
    assert len(calls) == 2   # run 3 never started
    [first] = lines_of(world, context)   # no line for run 2; the line of run 1 as it was
    assert first["iteration"] == 1 and first["run_id"] == calls[0] and first["status"] == "ran"
    assert not event_runner.lock_path(world.work).exists()   # the host lock was given back
    monkeypatch.setattr(event_runner, "run", lambda ctx, runtime: calls.append(ctx.run_id) or _a_run("completed"))
    lines = repeat_event(context, runs=3, need=1, resume=True, judge=passing, runtime=FakeRuntime([]),
                         **world.options)
    assert lines[0] == first and [line["iteration"] for line in lines] == [1, 2, 3]
    assert len(calls) == 4   # the resume made the two missing runs


def test_a_run_that_reached_its_time_limit_is_a_measurement_and_the_series_goes_on(world, monkeypatch, quiet_docker,
                                                                                   fresh_view):
    monkeypatch.setattr(event_runner, "run", lambda ctx, runtime: _a_run("limit:max_wall_minutes"))
    lines = repeat_event("t1", runs=2, need=1, judge=passing, runtime=FakeRuntime([]), **world.options)
    assert [line["iteration"] for line in lines] == [1, 2]
    assert [line["iteration"] for line in lines_of(world, "t1")] == [1, 2]
    assert not event_runner.lock_path(world.work).exists()


def _run_context(tmp_path):
    from harness.context import RunContext

    return RunContext(run_id="r1", workdir=tmp_path, project_root=REPO_ROOT, policy_path=tmp_path / "policy.yaml",
                      runtime_name="fake", request="요청", state_dir=tmp_path / "state",
                      trigger={"kind": "manual", "base": None, "head": None, "pr": None, "repo": None})


@pytest.mark.parametrize("stop", ["Terminated raised by the run", "SIGTERM held back, sent after the record",
                                  "SIGHUP held back, sent after the record"])
def test_run_or_stop_turns_every_stop_signal_into_keyboard_interrupt(tmp_path, stop):
    """tests/judgement/runner.run_or_stop: a SIGTERM or SIGHUP stop leaves as KeyboardInterrupt (pytest ends the
    session), not as Terminated (pytest would count one failed test and go on to the next paid context)."""
    from evaluator.procgroup import Terminated
    from harness.signals import signals_held_back
    from tests.judgement.runner import run_or_stop

    def start(ctx, runtime):
        if stop == "Terminated raised by the run":
            raise Terminated("SIGTERM")
        number = signal_module.SIGTERM if stop.startswith("SIGTERM") else signal_module.SIGHUP
        with signals_held_back():   # the cleanup: the signal is noted and sent again once the record is written
            signal_module.raise_signal(number)
        return _a_run("completed")

    before = (signal_module.getsignal(signal_module.SIGTERM), signal_module.getsignal(signal_module.SIGHUP))
    with pytest.raises(KeyboardInterrupt, match="run r1 was stopped") as stopped:
        run_or_stop(_run_context(tmp_path), FakeRuntime([]), start=start)
    assert isinstance(stopped.value.__cause__, Terminated)
    # the handlers that were there before are back
    assert (signal_module.getsignal(signal_module.SIGTERM), signal_module.getsignal(signal_module.SIGHUP)) == before


def test_run_or_stop_keeps_its_keyboard_interrupt_paths_and_returns_other_records(tmp_path):
    from tests.judgement.runner import run_or_stop

    with pytest.raises(KeyboardInterrupt, match="run r1 was interrupted"):
        run_or_stop(_run_context(tmp_path), FakeRuntime([]), start=lambda ctx, runtime: _a_run("interrupted"))

    def interrupted(ctx, runtime):
        raise KeyboardInterrupt("as it came")
    with pytest.raises(KeyboardInterrupt, match="as it came"):
        run_or_stop(_run_context(tmp_path), FakeRuntime([]), start=interrupted)
    for stop_reason in ("completed", "limit:max_wall_minutes"):
        record = run_or_stop(_run_context(tmp_path), FakeRuntime([]), start=lambda ctx, runtime: _a_run(stop_reason))
        assert record["stop_reason"] == stop_reason


@pytest.mark.docker
def test_a_session_interrupted_in_the_harness_stops_the_series_on_the_real_path(world, quiet_docker):
    def interrupted(tools, first_message):
        raise KeyboardInterrupt

    runtime = FakeRuntime([doing_nothing, interrupted, doing_nothing])
    with pytest.raises(KeyboardInterrupt, match="interrupted"):
        repeat_event("t1", runs=3, need=1, judge=passing, runtime=runtime, **world.options)
    assert len(main_sessions(runtime)) == 2
    [first] = lines_of(world, "t1")
    assert first["iteration"] == 1 and first["problems"] == ["the run made no commit"]


@pytest.mark.docker
def test_the_older_judgement_runner_stops_at_an_interrupted_run_and_writes_no_row_for_it(tmp_path, monkeypatch):
    """tests/judgement/runner.py (the contexts before the event runner): same rule, through its repeat().

    Docker: the run of iteration 1 is observed through runner.observe, which reads the folder in a container."""
    from tests.judgement import runner

    def prepare(dest, base, patch=None, **_args):
        dest.mkdir(parents=True)
        git(dest, "init", "-q")
        git(dest, "config", "user.email", "test@example.invalid")
        git(dest, "config", "user.name", "test")
        (dest / "README.md").write_text("# target\n")
        git(dest, "add", "-A")
        git(dest, "commit", "-q", "-m", "init")
        return None, git(dest, "rev-parse", "HEAD")

    def interrupted(tools, first_message):
        raise KeyboardInterrupt

    fake = FakeRuntime([doing_nothing, interrupted, doing_nothing])
    made = []
    monkeypatch.setattr(runner, "WORK", tmp_path / "work")   # never tests/judgement/work
    monkeypatch.setattr(runner, "RESULTS", tmp_path / "work" / "results")
    monkeypatch.setattr(runner, "prepare", prepare)
    monkeypatch.setattr(runner, "ClaudeCliRuntime", lambda **options: made.append(options) or fake)
    monkeypatch.setenv("BBTG_REPEAT", "3")
    monkeypatch.setenv("BBTG_BUDGET", "100")   # every run is entered in the ledger first; this one's lies under tmp_path
    with pytest.raises(KeyboardInterrupt, match="interrupted"):
        runner.repeat("ctx", lambda observation: (True, []), base="baseline", request="요청")
    assert len(main_sessions(fake)) == 2 and all(options["outermost"] is True for options in made)
    rows = [json.loads(text) for text in (tmp_path / "work/results/ctx.jsonl").read_text().splitlines()]
    assert [row["iteration"] for row in rows] == [1]


def test_req087_the_older_judgement_runners_policy_names_the_image_of_the_environment(tmp_path, monkeypatch):
    """tests/judgement/runner.py runs its contexts on the image BBTG_SANDBOX_IMAGE names and, without it, on the
    repository's default. Nothing else of the policy changes."""
    from tests.judgement import runner

    default = yaml.safe_load((runner.REPO_ROOT / "policy/policy.yaml").read_text(encoding="utf-8"))
    monkeypatch.delenv("BBTG_SANDBOX_IMAGE", raising=False)
    plain = yaml.safe_load(runner._policy_file(tmp_path, None).read_text(encoding="utf-8"))
    monkeypatch.setenv("BBTG_SANDBOX_IMAGE", "some-image:tag")
    named = yaml.safe_load(runner._policy_file(tmp_path, None).read_text(encoding="utf-8"))
    overridden = yaml.safe_load(
        runner._policy_file(tmp_path, {"execution": {"image": "from-the-caller:1"}}).read_text(encoding="utf-8"))
    assert plain["execution"]["image"] == default["execution"]["image"]
    assert named["execution"]["image"] == "some-image:tag"
    assert overridden["execution"]["image"] == "from-the-caller:1"   # what a caller passes still wins
    named["execution"]["image"] = plain["execution"]["image"]
    assert named == plain


# --- a run folder re-made at the same path can be shown stale to a new container: no agent on that view ----------

LOOK_FAILURES = {
    # what a look through a container can raise that is not a stale view
    "no docker": FileNotFoundError(2, "No such file or directory", "docker"),
    "no daemon": RuntimeError("git rev-parse HEAD failed: Cannot connect to the Docker daemon at unix:///var/run/"
                              "docker.sock. Is the docker daemon running?"),
    "no image": RuntimeError("git rev-parse HEAD failed: Unable to find image 'bbtg-sandbox:none' locally\n"
                             "docker: Error response from daemon: No such image: bbtg-sandbox:none"),
    "time-out": subprocess.TimeoutExpired(["docker", "run"], 10),
}


def scripted_views(monkeypatch, module, attribute: str, answers: list[str]) -> list[list[str]]:
    """Stands in for the container git of a runner: the n-th look answers answers[n] ("right": what the host has,
    "old": another commit, "missing": not a git repository, "no ref": the marker ref unknown, or a key of
    LOOK_FAILURES); the last answer repeats. Returns the looks made, each with the time-out it was given last."""
    from tests.judgement import runner

    monkeypatch.setattr(runner, "FRESH_VIEW_PAUSE_S", 0.01)
    monkeypatch.setattr(runner, "FRESH_VIEW_DEADLINE_S", 0.3)
    looks: list[list[str]] = []

    def look(workdir, *args, timeout=None, **_options):
        looks.append([*args, f"timeout={timeout}"])
        answer = answers[min(len(looks), len(answers)) - 1]
        if answer in LOOK_FAILURES:
            raise LOOK_FAILURES[answer]
        if answer == "missing":
            raise RuntimeError("git rev-parse failed: fatal: not a git repository (or any of the parent directories)")
        if answer == "no ref":
            raise RuntimeError(f"git rev-parse failed: fatal: ambiguous argument '{args[2]}': unknown revision or path")
        if answer == "old":
            return "1" * 40 + "\n" + "1" * 40 + "\n"
        return git(workdir, "rev-parse", *args[1:]) + "\n"   # the host's answer, the ref included

    monkeypatch.setattr(module, attribute, look)
    return looks


def no_view_refs_left(workdir: Path) -> bool:
    """Neither the marker ref nor its folder is left in the working folder's repository."""
    return git(workdir, "for-each-ref", "refs/bbtg-view") == "" and not (workdir / ".git/refs/bbtg-view").exists()


def test_a_stale_view_of_the_run_folder_is_waited_out_and_the_agent_starts_once(world, monkeypatch, quiet_docker):
    looks = scripted_views(monkeypatch, event_runner, "_container_git", ["old", "missing", "right"])
    started = []
    monkeypatch.setattr(event_runner, "run", lambda ctx, runtime: started.append(ctx.workdir) or _a_run("completed"))
    result = run_event_once("t1", 1, runtime=FakeRuntime([]), **world.options)
    assert result.status == "ran" and len(started) == 1 and len(looks) == 3
    assert all(look[:2] == ["rev-parse", "HEAD"] and look[2].startswith("refs/bbtg-view/") for look in looks)
    assert all(look[3] == "timeout=10.0" for look in looks)   # each look has its own short time-out
    assert no_view_refs_left(started[0])
    # a new path agrees on the first look
    looks = scripted_views(monkeypatch, event_runner, "_container_git", ["right"])
    run_event_once("t1", 2, runtime=FakeRuntime([]), **world.options)
    assert len(started) == 2 and len(looks) == 1


def test_an_unknown_marker_ref_is_a_stale_view_that_is_waited_out(world, monkeypatch, quiet_docker):
    looks = scripted_views(monkeypatch, event_runner, "_container_git", ["no ref", "right"])
    monkeypatch.setattr(event_runner, "run", lambda ctx, runtime: _a_run("completed"))
    assert run_event_once("t1", 1, runtime=FakeRuntime([]), **world.options).status == "ran" and len(looks) == 2


@pytest.mark.parametrize("failure", list(LOOK_FAILURES))
def test_a_look_that_fails_for_another_reason_ends_at_once_and_is_not_called_stale(world, monkeypatch, quiet_docker,
                                                                                  failure):
    from tests.judgement import runner

    looks = scripted_views(monkeypatch, event_runner, "_container_git", [failure])
    runtime = FakeRuntime([])
    monkeypatch.setattr(event_runner, "run", lambda ctx, runtime: pytest.fail("the agent was started"))
    result = run_event_once("t1", 1, runtime=runtime, **world.options)
    assert result.status == event_runner.STATUS_NOT_STARTED and runtime.specs == [] and len(looks) == 1
    [problem] = result.problems
    assert problem.startswith(runner.NOT_CHECKED) and runner.STALE_VIEW not in problem
    assert type(LOOK_FAILURES[failure]).__name__ in problem
    assert no_view_refs_left(run_folder_of(world) / "repo")


@pytest.mark.parametrize("answer", ["old", "missing"])
def test_a_view_that_stays_stale_starts_no_agent_and_names_it(world, monkeypatch, quiet_docker, answer):
    from tests.judgement import runner

    scripted_views(monkeypatch, event_runner, "_container_git", [answer])
    runtime = FakeRuntime([])
    monkeypatch.setattr(event_runner, "run", lambda ctx, runtime: pytest.fail("the agent was started"))
    result = run_event_once("t1", 1, runtime=runtime, **world.options)
    assert result.status == event_runner.STATUS_NOT_STARTED and runtime.specs == []
    assert len(result.problems) == 1 and runner.STALE_VIEW in result.problems[0]
    assert no_view_refs_left(run_folder_of(world) / "repo")
    # in a series: it stops there, before any line is written
    with pytest.raises(SeriesStopped, match=runner.STALE_VIEW):
        repeat_event("t1", runs=3, need=1, judge=passing, runtime=runtime, **world.options)
    assert not (world.work / "results/t1.jsonl").exists() or lines_of(world, "t1") == []


@pytest.mark.parametrize("answers, starts", [(["missing", "right"], True), (["old"], "stale"),
                                             (["no daemon"], "failed")])
def test_the_older_judgement_runner_checks_the_view_before_the_agent_starts(tmp_path, monkeypatch, answers, starts):
    from tests.judgement import runner

    def prepare(dest, base, patch=None, **_args):
        dest.mkdir(parents=True)
        git(dest, "init", "-q")
        git(dest, "config", "user.email", "test@example.invalid")
        git(dest, "config", "user.name", "test")
        (dest / "README.md").write_text("# target\n")
        git(dest, "add", "-A")
        git(dest, "commit", "-q", "-m", "init")
        return None, git(dest, "rev-parse", "HEAD")

    monkeypatch.setattr(runner, "WORK", tmp_path / "work")   # never tests/judgement/work
    monkeypatch.setattr(runner, "prepare", prepare)
    monkeypatch.setattr(runner, "ClaudeCliRuntime", lambda **options: FakeRuntime([]))
    seen_images = []
    looks = scripted_views(monkeypatch, runner.observe_module, "git", answers)
    real_look = runner.observe_module.git
    monkeypatch.setattr(runner.observe_module, "git", lambda workdir, *args, image, timeout: seen_images.append(image)
                        or real_look(workdir, *args, timeout=timeout))
    monkeypatch.setenv("BBTG_SANDBOX_IMAGE", "image-of-the-runs:1")
    monkeypatch.setenv("BBTG_BUDGET", "100")   # every run is entered in the ledger first; this one's lies under tmp_path
    started = []

    class Started(Exception):
        """Raised where the agent would start: what follows a run (its observation) needs Docker."""

    def run_or_stop(ctx, runtime):
        started.append(ctx)
        raise Started

    monkeypatch.setattr(runner, "run_or_stop", run_or_stop)
    if starts is True:
        with pytest.raises(Started):
            runner.run_once("ctx", 1, base="baseline", request="요청")
        assert len(started) == 1 and len(looks) == 2
    elif starts == "stale":
        with pytest.raises(runner.StaleView, match=runner.STALE_VIEW):
            runner.run_once("ctx", 1, base="baseline", request="요청")
        assert started == []
    else:
        with pytest.raises(runner.ViewNotChecked, match=runner.NOT_CHECKED):
            runner.run_once("ctx", 1, base="baseline", request="요청")
        assert started == [] and len(looks) == 1
    assert set(seen_images) == {"image-of-the-runs:1"}   # the image the run's sandbox uses
    assert no_view_refs_left(tmp_path / "work/ctx/01/repo")


# --- a chown the file sharing refuses for the user's own read-only files (Docker Desktop, 2026-12-26) ----------------

def _chown_refused(argv, **kwargs):
    if argv[:2] == ["docker", "run"]:
        return SimpleNamespace(returncode=1, stdout="",
                               stderr="chown: changing ownership of '/c/.git/objects/4a/f8': Permission denied")
    return SimpleNamespace(returncode=0, stdout="", stderr="")


def test_a_refused_chown_is_no_warning_when_everything_in_the_folder_is_the_users_own(tmp_path, monkeypatch):
    (tmp_path / "object").write_text("x")
    (tmp_path / "object").chmod(0o444)
    monkeypatch.setattr(subprocess, "run", _chown_refused)
    assert event_runner._give_back(tmp_path, IMAGE) is None


def test_a_refused_chown_is_a_warning_when_something_in_the_folder_is_not_the_users_own(tmp_path, monkeypatch):
    (tmp_path / "object").write_text("x")
    monkeypatch.setattr(subprocess, "run", _chown_refused)
    monkeypatch.setattr(event_runner, "_foreign_files_in", lambda folder: True)   # as on Linux after a root container
    warning = event_runner._give_back(tmp_path, IMAGE)
    assert warning is not None and "could not be given back" in warning and "Permission denied" in warning


@pytest.mark.docker
def test_the_real_give_back_of_a_folder_with_the_users_own_read_only_files_warns_of_nothing(tmp_path):
    folder = tmp_path / "event/t1/01"
    objects = folder / "repo/.git/objects/4a"
    objects.mkdir(parents=True)
    (objects / "f8446c").write_text("x")
    (objects / "f8446c").chmod(0o444)   # as git leaves its objects
    assert event_runner._give_back(folder, IMAGE) is None
    shutil.rmtree(folder)
    assert not folder.exists()


def test_the_chmod_of_the_give_back_runs_even_when_the_chown_failed_and_the_step_still_fails(tmp_path):
    stubs = tmp_path / "bin"
    stubs.mkdir()
    marker = tmp_path / "chmod-ran"
    (stubs / "chown").write_text("#!/bin/sh\nexit 1\n")
    (stubs / "chmod").write_text(f'#!/bin/sh\necho ran > "{marker}"\n')
    for stub in stubs.iterdir():
        stub.chmod(0o755)
    environment = {**os.environ, "PATH": f"{stubs}{os.pathsep}{os.environ['PATH']}"}
    done = subprocess.run(["sh", "-c", event_runner.GIVE_BACK_SCRIPT, "sh", "1:1"], env=environment)
    assert marker.exists() and done.returncode != 0
    (stubs / "chown").write_text("#!/bin/sh\nexit 0\n")
    assert subprocess.run(["sh", "-c", event_runner.GIVE_BACK_SCRIPT, "sh", "1:1"], env=environment).returncode == 0
    (stubs / "chmod").write_text("#!/bin/sh\nexit 1\n")
    assert subprocess.run(["sh", "-c", event_runner.GIVE_BACK_SCRIPT, "sh", "1:1"], env=environment).returncode != 0


def test_a_folder_that_itself_belongs_to_another_user_is_foreign(tmp_path, monkeypatch):
    assert event_runner._foreign_files_in(tmp_path) is False   # empty, the user's own
    real_uid = os.getuid()
    monkeypatch.setattr(os, "getuid", lambda: real_uid + 1)
    assert event_runner._foreign_files_in(tmp_path) is True


def _exec_chown_refused(argv, **kwargs):
    if "chown" in argv:
        return SimpleNamespace(returncode=1, stdout="",
                               stderr="chown: changing ownership of '/work/.git/objects/4a/f8': Permission denied")
    return SimpleNamespace(returncode=0, stdout="id1\n", stderr="")


def test_a_refused_chown_in_the_grading_container_is_no_warning_when_its_folders_are_the_users_own(tmp_path,
                                                                                                    monkeypatch):
    monkeypatch.setattr(subprocess, "run", _exec_chown_refused)
    monkeypatch.setattr(event_runner, "_run_capped", lambda argv, cwd, timeout: event_runner.Captured(0, b"{}"))
    cache = tmp_path / "m2"
    cache.mkdir()
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    (checkout / "object").write_text("x")
    result = event_runner._run_in_container(checkout, cache, ["true"])
    assert result.code == 0 and result.warnings == ()


def test_a_refused_chown_in_the_grading_container_is_a_warning_when_a_folder_holds_something_foreign(tmp_path,
                                                                                                      monkeypatch):
    monkeypatch.setattr(subprocess, "run", _exec_chown_refused)
    monkeypatch.setattr(event_runner, "_run_capped", lambda argv, cwd, timeout: event_runner.Captured(0, b"{}"))
    cache = tmp_path / "m2"
    cache.mkdir()
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    monkeypatch.setattr(event_runner, "_foreign_files_in", lambda folder: Path(folder) == cache)   # only the cache
    result = event_runner._run_in_container(checkout, cache, ["true"])
    assert any("chown of the grading container's files failed" in warning and "Permission denied" in warning
               for warning in result.warnings)
