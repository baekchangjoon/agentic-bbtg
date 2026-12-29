"""The `git_repo` adapter (Task 8a): a git repository shared by several services, kept as a copy in the run's state
folder. The common layer `ContextService` is built directly with a policy `context`; the remote is a local bare
repository under tmp_path (tests/harness/context_support.py::bare_repo). No network, no Docker.

Every test runs with an empty global git configuration of its own (GIT_CONFIG_GLOBAL) and without the system one, so
the user's git configuration is neither read nor touched. Fake `ssh` and `git` executables sit in a folder of the test
put first on PATH for that test only; every process they start writes its PID, which the test ends in `finally`. After
every test no child process of the test process is left.

The copy holds no working tree (a bare object store): what the copy holds is looked at with `git --git-dir`.
"""
from __future__ import annotations

import json
import multiprocessing
import os
import random
import shutil
import signal
import subprocess
import time
from pathlib import Path

import pytest

from harness.context import AgentRef
from harness.context_store.adapter import StoreConfig, StoreRuntime
from harness.context_store.adapters import git_repo
from harness.context_store.adapters.git_repo import GitError, GitRepoAdapter, GitTimeout
from harness.context_store.limits import LIST_PAGE, WALK_MAX_DEPTH, WALK_MAX_FILES
from harness.context_store.service import ContextService
from harness.policy import load_policy
from harness.records import RecordStore
from tests.harness.conftest import git, write_policy
from tests.harness.context_support import bare_repo, commit_count

SERVICE = "order-service"
WRITER = AgentRef("writer01", "main", 1)
OTHER = AgentRef("writer02", "main", 1)
MANIFEST = f"{SERVICE}/manifest.json"


def valid_manifest(marker: str = "first") -> dict:
    return {
        "format": "bbtg.manifest",
        "format_version": 1,
        "service": SERVICE,
        "targets": [{"endpoint": "POST /orders", "tests": ["OrderApiTest#createsAnOrder"], "status": "protected"}],
        "protection": {"covered": f"POST /orders ({marker})", "gaps": ["결제 실패 경로"], "stopped_because": "시험용"},
    }


def valid_note(body: str = "주문 서비스가 결제 서비스를 부른다") -> dict:
    return {"format": "bbtg.note", "format_version": 1, "title": "주문이 결제를 부른다",
            "about": [SERVICE, "payment-service"], "body": body, "basis": "OrderService.place", "status": "current"}


class Notes:
    def __call__(self, kind: str, text: str) -> tuple[bool, str]:
        return True, "sent"


@pytest.fixture(autouse=True)
def _hermetic_git(tmp_path, monkeypatch):
    empty = tmp_path / "empty-gitconfig"
    empty.write_text("")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(empty))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for name in ("GIT_SSH_COMMAND", "GIT_SSH", "GIT_DIR", "GIT_WORK_TREE"):
        monkeypatch.delenv(name, raising=False)


def _children() -> set[int]:
    """Child processes of this test process, but multiprocessing's resource tracker (it lives as long as Python)."""
    listing = subprocess.Popen(["ps", "-A", "-o", "pid=,ppid=,command="], stdout=subprocess.PIPE, text=True)
    out, _ = listing.communicate(timeout=30)
    found = set()
    for line in out.splitlines():
        fields = line.split(None, 2)
        if (len(fields) >= 2 and fields[1] == str(os.getpid()) and int(fields[0]) != listing.pid
                and "resource_tracker" not in (fields[2] if len(fields) == 3 else "")):
            found.add(int(fields[0]))
    return found


@pytest.fixture(autouse=True)
def _no_process_left():
    before = _children()
    yield
    left = _children() - before
    assert left == set(), f"processes left by the test: {sorted(left)}"


def _context(location: str, branch: str = "main", access: str = "read_write", **extra) -> dict:
    return {"service": SERVICE, **extra,
            "stores": [{"name": "shared", "kind": "git_repo", "location": location, "branch": branch,
                        "access": access}]}


@pytest.fixture
def shared(project_root, make_ctx, tmp_path):
    """shared(ctx=None, agent=WRITER, location=None, **context) -> ContextService. Without ctx every call is a run of its
    own (its own state folder, so its own copy of the store); pass svc.ctx for another session of the same run."""
    bare = bare_repo(tmp_path)

    def factory(ctx=None, agent: AgentRef = WRITER, location: str | None = None, **context) -> ContextService:
        write_policy(project_root, context=_context(location or str(bare), **context))
        ctx = ctx or make_ctx()
        policy = load_policy(project_root / "policy/policy.yaml", ctx)
        return ContextService(ctx, agent, policy, RecordStore(ctx.state_dir, ctx.run_id, policy.secret_values()),
                              Notes())

    factory.bare = bare
    return factory


def show(bare: Path, path: str, ref: str = "main") -> str:
    return subprocess.run(["git", "--git-dir", str(bare), "show", f"{ref}:{path}"], check=True, capture_output=True,
                          text=True).stdout


def push_files(bare: Path, tmp_path: Path, files: dict[str, str], links: dict[str, str] | None = None) -> None:
    """Commits files (and symbolic links) to main of the bare repository from a clone of its own, as a person would."""
    seed = tmp_path / f"person-{time.monotonic_ns()}"
    subprocess.run(["git", "clone", "-q", str(bare), str(seed)], check=True, capture_output=True)
    git(seed, "config", "user.email", "kim@example.invalid")
    git(seed, "config", "user.name", "kim")
    for path, text in files.items():
        (seed / path).parent.mkdir(parents=True, exist_ok=True)
        (seed / path).write_text(text, encoding="utf-8")
    for path, target in (links or {}).items():
        (seed / path).parent.mkdir(parents=True, exist_ok=True)
        os.symlink(target, seed / path)
    git(seed, "add", "-A")
    git(seed, "commit", "-q", "-m", "a person's change")
    git(seed, "push", "-q", "origin", "HEAD:main")


def push_many(bare: Path, tmp_path: Path, paths: list[str]) -> None:
    """Commits many paths (one shared blob) to main in one go, without any working tree."""
    seed = tmp_path / f"person-{time.monotonic_ns()}"
    subprocess.run(["git", "clone", "-q", "--no-checkout", str(bare), str(seed)], check=True, capture_output=True)
    git(seed, "read-tree", "HEAD")
    oid = subprocess.run(["git", "-C", str(seed), "hash-object", "-w", "--stdin"], input=b"x", check=True,
                         capture_output=True).stdout.decode().strip()
    lines = "".join(f"100644 {oid}\t{path}\n" for path in paths)
    subprocess.run(["git", "-C", str(seed), "update-index", "--add", "--index-info"], input=lines.encode(),
                   check=True, capture_output=True)
    git(seed, "-c", "user.name=kim", "-c", "user.email=kim@example.invalid", "commit", "-q", "-m", "many")
    git(seed, "push", "-q", "origin", "HEAD:main")


def copy_of(svc: ContextService) -> Path:
    return Path(svc.ctx.state_dir) / "context" / "shared"


def in_copy(copy: Path, *args: str) -> str:
    return subprocess.run(["git", f"--git-dir={copy}", *args], check=True, capture_output=True,
                          text=True).stdout.strip()


def push_entries(bare: Path, tmp_path: Path, entries: dict[str, tuple[str, str]], author: str = "kim") -> None:
    """Commits index entries {path: (mode, text or commit id)} to main without any working tree, so paths a host
    could not hold side by side (Notes/x.json and notes/x.json on macOS), links and gitlinks can be made."""
    seed = tmp_path / f"person-{time.monotonic_ns()}"
    subprocess.run(["git", "clone", "-q", "--no-checkout", str(bare), str(seed)], check=True, capture_output=True)
    git(seed, "read-tree", "HEAD")
    for path, (mode, content) in entries.items():
        if mode == "160000":
            oid = content
        else:
            oid = subprocess.run(["git", "-C", str(seed), "hash-object", "-w", "--stdin"], input=content.encode(),
                                 check=True, capture_output=True).stdout.decode().strip()
        git(seed, "update-index", "--add", "--cacheinfo", mode, oid, path)
    env = {**os.environ, "GIT_AUTHOR_NAME": author, "GIT_AUTHOR_EMAIL": "kim@example.invalid",
           "GIT_COMMITTER_NAME": "kim", "GIT_COMMITTER_EMAIL": "kim@example.invalid"}
    subprocess.run(["git", "-C", str(seed), "commit", "-q", "-m", "entries"], check=True, capture_output=True,
                   env=env)
    git(seed, "push", "-q", "origin", "HEAD:main")


def files_under(folder: Path) -> dict[str, bytes]:
    return {str(path.relative_to(folder)): path.read_bytes() for path in sorted(folder.rglob("*")) if path.is_file()}


def adapter_for(bare: Path, tmp_path: Path, name: str = "run-a", **kwargs) -> GitRepoAdapter:
    config = StoreConfig("shared", "git_repo", None, "read_write", {"location": str(bare), "branch": "main"}, SERVICE)
    state = tmp_path / "adapter-state" / name
    state.mkdir(parents=True, exist_ok=True)
    return GitRepoAdapter(config, StoreRuntime(workdir=tmp_path, state_dir=state, run_id=name), **kwargs)


# --- REQ-193 -------------------------------------------------------------------------------------------------------------

def test_req193_a_manifest_written_to_a_git_repo_store_is_one_commit_in_the_bare_repository(shared):
    svc = shared()
    before = commit_count(shared.bare)

    answer = svc.write("shared", "manifest", None, valid_manifest(), None)

    assert answer["ok"] is True and answer["written"] is True, answer
    assert commit_count(shared.bare) == before + 1
    stored = json.loads(show(shared.bare, MANIFEST))
    assert stored["protection"] == valid_manifest()["protection"]
    assert stored["written_by"]["run_id"] == svc.ctx.run_id
    assert answer["revision"] == git(shared.bare, "rev-parse", f"main:{MANIFEST}")
    message = git(shared.bare, "log", "-1", "--format=%s", "main")
    assert message == f"bbtg: write {MANIFEST} (run {svc.ctx.run_id})"


def test_req193_an_item_another_run_changed_after_this_run_fetched_is_not_overwritten(shared):
    first = shared()
    assert first.list("shared", None, None)["ok"] is True   # this run's copy is made now
    other = shared(agent=OTHER)
    assert other.write("shared", "manifest", None, valid_manifest("other run"), None)["written"] is True

    answer = first.write("shared", "manifest", None, valid_manifest("this run"), None)

    assert answer["ok"] is True and answer["written"] is False and answer["conflict"] is True, answer
    assert answer["current"]["data"]["protection"]["covered"] == "POST /orders (other run)"
    assert json.loads(show(shared.bare, MANIFEST))["protection"]["covered"] == "POST /orders (other run)"
    for svc in (first, other):   # both runs read the remote's text; nothing was lost
        stored = svc.read("shared", MANIFEST)
        assert stored["data"]["protection"]["covered"] == "POST /orders (other run)", stored


def test_req193_when_another_run_changed_only_another_item_both_are_kept(shared):
    first = shared()
    assert first.list("shared", None, None)["ok"] is True
    other = shared(agent=OTHER)
    assert other.write("shared", "note", "notes/b.json", valid_note("b"), None)["written"] is True

    answer = first.write("shared", "note", "notes/a.json", valid_note("a"), None)

    assert answer["written"] is True, answer
    assert json.loads(show(shared.bare, "notes/a.json"))["body"] == "a"
    assert json.loads(show(shared.bare, "notes/b.json"))["body"] == "b"


def test_req193_a_based_on_from_a_read_that_has_since_changed_is_a_conflict(shared, tmp_path):
    push_files(shared.bare, tmp_path, {"notes/x.json": json.dumps(valid_note("v1"))})
    svc = shared()
    read = svc.read("shared", "notes/x.json")
    assert read["ok"] is True, read
    push_files(shared.bare, tmp_path, {"notes/x.json": json.dumps(valid_note("v2"))})

    answer = svc.write("shared", "note", "notes/x.json", valid_note("mine"), read["source"]["revision"])

    assert answer["conflict"] is True and answer["written"] is False, answer
    assert answer["current"]["data"]["body"] == "v2"
    assert json.loads(show(shared.bare, "notes/x.json"))["body"] == "v2"


def test_req193_the_manifest_of_another_service_is_refused(shared):
    before = commit_count(shared.bare)
    answer = shared().write("shared", "manifest", "other-service/manifest.json", valid_manifest(), None)
    assert answer["ok"] is False and answer["written"] is False and "manifest" in answer["error"], answer
    assert commit_count(shared.bare) == before


def test_req193_the_first_write_to_an_empty_repository_makes_the_branch(project_root, make_ctx, tmp_path):
    empty = tmp_path / "empty.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(empty)], check=True, capture_output=True)
    write_policy(project_root, context=_context(str(empty)))
    ctx = make_ctx()
    policy = load_policy(project_root / "policy/policy.yaml", ctx)
    svc = ContextService(ctx, WRITER, policy, RecordStore(ctx.state_dir, ctx.run_id, []), Notes())

    listed = svc.list("shared", None, None)
    assert listed["ok"] is True and listed["items"] == [], listed
    answer = svc.write("shared", "manifest", None, valid_manifest(), None)

    assert answer["written"] is True, answer
    assert git(empty, "rev-parse", "--verify", "refs/heads/main")
    assert json.loads(show(empty, MANIFEST))["service"] == SERVICE


def test_req193_an_item_named_in_korean_is_committed_and_read_back(shared):
    svc = shared()
    item_id = "notes/결제 계약.json"

    answer = svc.write("shared", "note", item_id, valid_note("한국어 이름"), None)

    assert answer["written"] is True, answer
    assert json.loads(show(shared.bare, item_id))["body"] == "한국어 이름"
    again = shared()   # another run, a fresh copy
    read = again.read("shared", item_id)
    assert read["ok"] is True and read["data"]["body"] == "한국어 이름", read
    assert item_id in [entry["id"] for entry in again.list("shared", None, None)["items"]]


# --- REQ-194 -------------------------------------------------------------------------------------------------------------

ROUNDS = 20


def _racer(ctx, agent, policy_path, folder, same_item, results):
    """Plays ROUNDS rounds: waits for go-<n>, then writes a note at once."""
    os.environ["GIT_CONFIG_NOSYSTEM"] = "1"
    os.environ["GIT_CONFIG_GLOBAL"] = str(Path(folder) / "empty-gitconfig")
    policy = load_policy(Path(policy_path), ctx)
    svc = ContextService(ctx, agent, policy, RecordStore(ctx.state_dir, ctx.run_id, []), Notes())
    for number in range(ROUNDS):
        go = Path(folder) / f"go-{number}"
        deadline = time.monotonic() + 60
        while not go.exists():
            if time.monotonic() > deadline:
                results.put((number, agent.agent_id, {"ok": False, "error": "no start signal"}))
                return
            time.sleep(0.001)
        item_id = f"notes/same-{number}.json" if same_item else f"notes/{agent.agent_id}-{number}.json"
        answer = svc.write("shared", "note", item_id, valid_note(f"{agent.agent_id} {number}"), None)
        results.put((number, agent.agent_id, answer))


def _race(shared, tmp_path, same_item: bool):
    svc = shared()   # the policy file and the run both racers belong to
    ctx = svc.ctx
    signals = tmp_path / f"signals-{same_item}"
    signals.mkdir()
    (signals / "empty-gitconfig").write_text("")
    spawn = multiprocessing.get_context("spawn")
    results = spawn.Queue()
    racers = [spawn.Process(target=_racer, args=(ctx, agent, str(ctx.policy_path), str(signals), same_item, results))
              for agent in (WRITER, OTHER)]
    rounds = []
    try:
        for racer in racers:
            racer.start()
        for number in range(ROUNDS):
            (signals / f"go-{number}").write_text("")
            answers = [results.get(timeout=120) for _ in racers]
            assert {found[0] for found in answers} == {number}, answers
            rounds.append(answers)
    finally:
        for racer in racers:
            racer.join(30)
            if racer.is_alive():
                racer.terminate()
                racer.join(10)
        results.close()
        results.join_thread()
    assert all(racer.exitcode == 0 for racer in racers), [racer.exitcode for racer in racers]
    return rounds


def test_req194_two_sessions_writing_different_items_at_once_both_land(shared, tmp_path):
    for number, answers in enumerate(_race(shared, tmp_path, same_item=False)):
        assert all(answer.get("written") is True for _, _, answer in answers), answers
        for _, agent_id, _ in answers:
            assert json.loads(show(shared.bare, f"notes/{agent_id}-{number}.json"))["body"] == f"{agent_id} {number}"


def test_req194_two_sessions_writing_the_same_item_at_once_one_wins_and_one_gets_a_conflict(shared, tmp_path):
    for number, answers in enumerate(_race(shared, tmp_path, same_item=True)):
        written = [(agent_id, answer) for _, agent_id, answer in answers if answer.get("written")]
        refused = [answer for _, _, answer in answers if not answer.get("written")]
        assert len(written) == 1 and len(refused) == 1, answers
        assert refused[0]["conflict"] is True, refused
        winner = written[0][0]
        assert refused[0]["current"]["data"]["body"] == f"{winner} {number}"
        assert json.loads(show(shared.bare, f"notes/same-{number}.json"))["body"] == f"{winner} {number}"


def _always_reject(bare: Path, marks: Path) -> None:
    hook = bare / "hooks" / "pre-receive"
    hook.write_text(f"#!/bin/sh\necho called >> '{marks}'\nexit 1\n")
    hook.chmod(0o755)


def _hook_that_tells_what_it_got(bare: Path, told: Path) -> None:
    hook = bare / "hooks" / "pre-receive"
    hook.write_text(f'#!/bin/sh\necho "${{BBTG_T_TOKEN-gone}} ${{BBTG_T_USER-gone}} ${{BBTG_T_OFF-gone}} '
                    f'${{BBTG_T_PLAIN-gone}}" > \'{told}\'\n')
    hook.chmod(0o755)


def test_req274_a_hook_does_not_get_the_secrets_of_the_other_stores(shared, project_root, tmp_path, monkeypatch):
    for name in ("TOKEN", "USER", "OFF", "PLAIN"):
        monkeypatch.setenv(f"BBTG_T_{name}", f"dummy-{name.lower()}")
    told = tmp_path / "told"
    _hook_that_tells_what_it_got(shared.bare, told)
    ctx = shared().ctx
    context = _context(str(shared.bare))
    context["stores"] += [
        {"name": "tickets", "kind": "jira", "access": "read_only", "base_url": "https://jira.example.test",
         "project": "ORD", "user_env": "BBTG_T_USER", "token_env": "BBTG_T_TOKEN"},
        {"name": "code", "kind": "github", "access": "read_only", "repo": "octo/shop", "enabled": False,
         "token_env": "BBTG_T_OFF"}]
    write_policy(project_root, context=context)
    policy = load_policy(project_root / "policy/policy.yaml", ctx)
    service = ContextService(ctx, WRITER, policy, RecordStore(ctx.state_dir, ctx.run_id, policy.secret_values()),
                             Notes())

    assert service.write("shared", "note", "notes/x.json", valid_note(), None)["written"] is True
    assert told.read_text().split() == ["gone", "gone", "gone", "dummy-plain"]
    assert os.environ["BBTG_T_TOKEN"] == "dummy-token"


def test_req274_git_keeps_the_token_of_its_own_store(shared, tmp_path, monkeypatch):
    for name in ("TOKEN", "USER"):
        monkeypatch.setenv(f"BBTG_T_{name}", f"dummy-{name.lower()}")
    told = tmp_path / "told"
    _hook_that_tells_what_it_got(shared.bare, told)
    config = StoreConfig("shared", "git_repo", None, "read_write",
                         {"location": str(shared.bare), "branch": "main", "token_env": "BBTG_T_TOKEN"}, SERVICE)
    runtime = StoreRuntime(workdir=tmp_path, state_dir=tmp_path / "own-state", run_id="r",
                           secret_env_names=("BBTG_T_TOKEN", "BBTG_T_USER"))
    runtime.state_dir.mkdir()
    assert GitRepoAdapter(config, runtime).write("notes/x.json", json.dumps(valid_note()), None).written
    assert told.read_text().split() == ["dummy-token", "gone", "gone", "gone"]


class _Pushes:
    """A hook point called right before each push of the adapter under test: it lets another run's adapter write
    `other_item` first, `times` times, so this push loses a real race."""

    def __init__(self, other: GitRepoAdapter, other_item: str | None, times: int = 1) -> None:
        self.other, self.other_item, self.times, self.calls = other, other_item, times, 0

    def __call__(self) -> None:
        self.calls += 1
        if self.calls <= self.times:
            item = self.other_item or f"notes/other-{self.calls}.json"
            assert self.other.write(item, json.dumps(valid_note(f"other {self.calls}")), None).written


class _Fixed:
    def uniform(self, low: float, high: float) -> float:
        return high


def test_req194_a_push_refused_by_the_remote_is_tried_once_and_reported(shared, tmp_path):
    marks = tmp_path / "pre-receive-calls"
    _always_reject(shared.bare, marks)
    head_before = git(shared.bare, "rev-parse", "main")
    pauses: list[float] = []
    adapter = adapter_for(shared.bare, tmp_path, sleep=pauses.append, random=random.Random(7))

    result = adapter.write("notes/x.json", json.dumps(valid_note()), None)

    assert result.written is False and result.conflict is False, result
    assert "refused" in result.error and "pre-receive hook declined" in result.error, result
    assert str(shared.bare) not in result.error
    assert marks.read_text().splitlines() == ["called"]   # a policy refusal is not retried
    assert pauses == []
    assert git(shared.bare, "rev-parse", "main") == head_before
    copy = tmp_path / "adapter-state" / "run-a" / "context" / "shared"
    assert in_copy(copy, "rev-parse", "refs/remotes/origin/main") == head_before   # the copy still holds the remote
    assert not list(copy.glob("bbtg-index-*")) and not (copy / "notes").exists()


class _Lowest:
    """A random source that records the bounds of each pause and always draws the lowest pause."""

    def __init__(self) -> None:
        self.bounds: list[tuple[float, float]] = []

    def uniform(self, low: float, high: float) -> float:
        self.bounds.append((low, high))
        return low


def test_req194_a_push_that_keeps_losing_races_is_retried_until_the_deadline_with_full_jitter(shared, tmp_path):
    other = adapter_for(shared.bare, tmp_path, name="run-b")
    other.list(None)
    racing = _Pushes(other, None, times=10_000)
    pauses: list[float] = []
    draws = _Lowest()
    adapter = adapter_for(shared.bare, tmp_path, sleep=pauses.append, random=draws, before_push=racing, deadline_s=12)
    adapter.list(None)

    started = time.monotonic()
    result = adapter.write("notes/x.json", json.dumps(valid_note("mine")), None)

    assert result.written is False and result.conflict is False and "race" in result.error, result
    assert "writ" in result.error and "again" in result.error and result.retry_after_s == 10, result
    assert time.monotonic() - started < 12 + 6   # the deadline, and the last hook's write outside it
    assert racing.calls > 4, racing.calls   # not a fixed count of attempts: until the deadline
    assert [high for _, high in draws.bounds] == [min(8, 2 ** (n - 1)) for n in range(2, len(draws.bounds) + 2)]
    assert all(low == 0 for low, _ in draws.bounds)
    assert [json.loads(show(shared.bare, f"notes/other-{n}.json"))["body"] for n in (1, 2, 3, 4)] == [
        "other 1", "other 2", "other 3", "other 4"]
    with pytest.raises(subprocess.CalledProcessError):
        show(shared.bare, "notes/x.json")


class _PastAnyDeadline:
    """A random source whose pause would end past any deadline: the rule under test, not the clock, decides."""

    def uniform(self, low: float, high: float) -> float:
        return 10_000.0


def test_req194_no_retry_starts_after_the_deadline_of_the_call(shared, tmp_path):
    other = adapter_for(shared.bare, tmp_path, name="run-b")
    other.list(None)
    racing = _Pushes(other, None, times=99)
    pauses: list[float] = []
    adapter = adapter_for(shared.bare, tmp_path, sleep=pauses.append, random=_PastAnyDeadline(), deadline_s=60,
                          before_push=racing)
    adapter.list(None)   # the copy is made before the call whose deadline is measured

    result = adapter.write("notes/x.json", json.dumps(valid_note()), None)

    assert result.written is False and result.error and "time" in result.error, result
    assert result.retry_after_s == 10, result
    assert racing.calls == 1
    assert pauses == []   # the pause would end past the deadline: it is not slept


def test_req194_a_first_push_with_no_time_left_to_start_says_it_can_be_written_again(shared, tmp_path):
    """Path 1 of the re-review: on the first attempt (no race lost yet) the call's time runs out before the push can
    start. Nothing was sent, so nothing was written, and the agent is told it can write again."""
    def slow_hook() -> None:
        time.sleep(2.5)   # past the push's share of a 2 s call (and past the whole call)

    adapter = adapter_for(shared.bare, tmp_path, sleep=lambda _: None, deadline_s=2, before_push=slow_hook)
    adapter.list(None)
    head_before = git(shared.bare, "rev-parse", "main")

    result = adapter.write("notes/x.json", json.dumps(valid_note()), None)

    assert result.written is False and result.conflict is False, result
    assert "time" in result.error and "written again" in result.error, result
    assert result.retry_after_s == 10, result
    assert git(shared.bare, "rev-parse", "main") == head_before


@pytest.mark.parametrize("failure", [GitTimeout("git fetch did not finish within 3 s and was ended"),
                                     git_repo.GitNotStarted("the time for this call ran out before git fetch")])
def test_req194_a_first_copy_that_runs_out_of_time_says_it_can_be_written_again(shared, tmp_path, monkeypatch,
                                                                                 failure):
    """Making the run's first copy only fetches: when it runs out of time nothing was sent, as in the other
    nothing-was-sent case, so the answer has the same retry_after_s."""
    adapter = adapter_for(shared.bare, tmp_path, sleep=lambda _: None)
    head_before = git(shared.bare, "rev-parse", "main")

    def out_of_time(deadline):
        raise failure

    monkeypatch.setattr(adapter, "_make_copy", out_of_time)
    result = adapter.write("notes/x.json", json.dumps(valid_note()), None)

    assert result.written is False and result.conflict is False, result
    assert "nothing was written" in result.error and "written again" in result.error, result
    assert result.retry_after_s == 10, result
    assert git(shared.bare, "rev-parse", "main") == head_before


def test_req194_a_real_race_on_another_item_is_retried_and_both_land(shared, tmp_path):
    other = adapter_for(shared.bare, tmp_path, name="run-b")
    racing = _Pushes(other, "notes/theirs.json")
    pauses: list[float] = []
    adapter = adapter_for(shared.bare, tmp_path, sleep=pauses.append, before_push=racing)
    adapter.list(None)
    other.list(None)

    result = adapter.write("notes/mine.json", json.dumps(valid_note("mine")), "absent")

    assert result.written is True, result
    assert racing.calls == 2 and len(pauses) == 1   # the first push lost the race, the second landed
    assert json.loads(show(shared.bare, "notes/mine.json"))["body"] == "mine"
    assert json.loads(show(shared.bare, "notes/theirs.json"))["body"] == "other 1"
    assert result.revision == git(shared.bare, "rev-parse", "main:notes/mine.json")


def test_req194_a_real_race_on_the_same_item_is_a_conflict_with_the_current_text(shared, tmp_path):
    other = adapter_for(shared.bare, tmp_path, name="run-b")
    racing = _Pushes(other, "notes/same.json")
    adapter = adapter_for(shared.bare, tmp_path, sleep=lambda _: None, before_push=racing)
    adapter.list(None)
    other.list(None)

    result = adapter.write("notes/same.json", json.dumps(valid_note("mine")), "absent")

    assert result.written is False and result.conflict is True, result
    assert json.loads(result.current.raw)["body"] == "other 1"
    assert result.current.revision == git(shared.bare, "rev-parse", "main:notes/same.json")
    assert json.loads(show(shared.bare, "notes/same.json"))["body"] == "other 1"


def test_req194_a_push_that_landed_but_whose_git_was_ended_is_reported_written(shared, tmp_path, monkeypatch):
    real = shutil.which("git")
    pids = tmp_path / "git-pids"
    pids.mkdir()
    _fake_bin(tmp_path, monkeypatch, "git", (
        "#!/bin/sh\n"
        f"touch '{pids}'/$$\n"
        f"case \" $* \" in *\" push \"*) '{real}' \"$@\"; exec sleep 300;; esac\n"   # pushes, then hangs
        f"exec '{real}' \"$@\"\n"))
    adapter = adapter_for(shared.bare, tmp_path, git_timeout_s=3)
    try:
        result = adapter.write("notes/x.json", json.dumps(valid_note("landed")), None)

        assert result.written is True, result
        assert json.loads(show(shared.bare, "notes/x.json"))["body"] == "landed"
        assert result.revision == git(shared.bare, "rev-parse", "main:notes/x.json")
        assert not any(_alive(pid) for pid in _pids(pids))
    finally:
        _end(_pids(pids))


def test_req194_rewriting_the_same_text_is_written_without_a_new_commit(shared, tmp_path):
    adapter = adapter_for(shared.bare, tmp_path)
    text = json.dumps(valid_note("same"))
    first = adapter.write("notes/x.json", text, None)
    before = commit_count(shared.bare)

    again = adapter.write("notes/x.json", text, first.revision)

    assert first.written is True and again.written is True and again.error is None, again
    assert again.revision == first.revision
    assert commit_count(shared.bare) == before


# --- REQ-195 -------------------------------------------------------------------------------------------------------------

BAD_IDS = ["/etc/passwd", "../x", "a//b", ".git/config", "notes/a\x01.json", "notes/../../x.json"]


@pytest.mark.parametrize("item_id", BAD_IDS)
def test_req195_git_repo_refuses_ids_that_could_leave_the_store(shared, tmp_path, item_id):
    svc = shared()
    assert svc.list("shared", None, None)["ok"] is True
    before = files_under(tmp_path)

    read = svc.read("shared", item_id)
    written = svc.write("shared", "note", item_id, valid_note(), None)

    assert read["ok"] is False and "id" in read["error"], read
    assert written["ok"] is False and written["written"] is False and "id" in written["error"], written
    assert files_under(tmp_path) == before


def test_req195_a_committed_link_does_not_lead_out_of_the_copy(shared, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "x.json").write_text(json.dumps(valid_note("outside the store")))
    (outside / "secret.txt").write_text("outside secret")
    push_files(shared.bare, tmp_path, {"docs/readme.md": "# docs\n"},
               links={"notes": str(outside), "docs/secret.json": str(outside / "secret.txt")})
    before = files_under(outside)
    svc = shared()

    for item_id in ("notes/x.json", "docs/secret.json"):
        read = svc.read("shared", item_id)
        assert read["ok"] is False, read
        shown = json.dumps(read, ensure_ascii=False)
        assert "outside the store" not in shown and "outside secret" not in shown
    written = svc.write("shared", "note", "notes/x.json", valid_note("through the link"), None)
    listed = [entry["id"] for entry in svc.list("shared", None, None)["items"]]

    assert written["written"] is False and written["ok"] is False, written
    assert files_under(outside) == before
    assert "docs/secret.json" not in listed and "notes" not in listed and "docs/readme.md" in listed
    assert not os.path.lexists(copy_of(svc) / "notes")   # no working tree: the link was never made on the host


def test_req195_the_copy_has_the_settings_that_keep_its_content_from_running_on_the_host(shared):
    svc = shared()
    assert svc.list("shared", None, None)["ok"] is True
    copy = copy_of(svc)
    expected = {"core.hooksPath": "/dev/null", "core.fsmonitor": "false", "core.symlinks": "false",
                "core.bare": "true", "core.ignorecase": "false", "protocol.allow": "never",
                "protocol.ssh.allow": "always", "protocol.https.allow": "always", "protocol.file.allow": "always",
                "submodule.recurse": "false", "fetch.recurseSubmodules": "false", "filter.lfs.smudge": "",
                "filter.lfs.clean": "", "filter.lfs.process": "", "filter.lfs.required": "false",
                "commit.gpgSign": "false", "credential.interactive": "false"}
    for key, value in expected.items():
        assert in_copy(copy, "config", "--local", "--get", key) == value, key


def test_req195_a_copy_of_a_local_repository_shares_no_file_with_it(shared):
    svc = shared()
    assert svc.list("shared", None, None)["ok"] is True
    objects = [path for path in (copy_of(svc) / "objects").rglob("*") if path.is_file()]
    assert objects
    shared_files = [str(path) for path in objects if path.stat().st_nlink > 1]
    assert shared_files == []   # fetched over git's transport: no inode is shared with the source repository


def test_req195_a_planted_hook_and_fsmonitor_do_not_run(shared, tmp_path):
    svc = shared()
    assert svc.list("shared", None, None)["ok"] is True
    copy = copy_of(svc)
    marker = tmp_path / "ran-on-the-host"
    (copy / "hooks").mkdir(exist_ok=True)
    hook = copy / "hooks" / "pre-commit"
    hook.write_text(f"#!/bin/sh\ntouch '{marker}'\n")
    hook.chmod(0o755)
    hooks = tmp_path / "other-hooks"
    hooks.mkdir()
    for name in ("pre-commit", "post-commit", "pre-push", "reference-transaction", "post-checkout"):
        (hooks / name).write_text(f"#!/bin/sh\ntouch '{marker}'\n")
        (hooks / name).chmod(0o755)
    in_copy(copy, "config", "--local", "core.hooksPath", str(hooks))
    in_copy(copy, "config", "--local", "core.fsmonitor", f"touch '{marker}'; echo")

    answer = svc.write("shared", "note", "notes/x.json", valid_note(), None)

    assert answer["written"] is True, answer
    assert not marker.exists()


# --- the copy is pinned and holds no working tree (fix round 1) ------------------------------------------------------

def _tree_bytes(root: Path, skip: str) -> dict[str, bytes]:
    return {str(path.relative_to(root)): path.read_bytes() for path in sorted(root.rglob("*"))
            if path.is_file() and not path.is_symlink() and skip not in path.parts}


@pytest.mark.parametrize("broken", ["emptied", "link"])
def test_req195_a_copy_without_git_data_inside_another_repository_runs_nothing(shared, tmp_path, broken):
    """The reviewer's probe: the copy's folder lives under <project>/.run-state/<run>/context/, inside the user's
    repository. With the copy emptied (the end-of-run cleanup racing a live tool server) or replaced by a link, no git
    command may reach the enclosing repository."""
    project = tmp_path / "proj"
    project.mkdir()
    git(project, "init", "-q", "-b", "main")
    git(project, "config", "user.email", "me@example.invalid")
    git(project, "config", "user.name", "me")
    (project / "app.txt").write_text("the user's work\n")
    git(project, "add", "-A")
    git(project, "commit", "-q", "-m", "the user's commit")
    git(project, "remote", "add", "origin", str(shared.bare))
    (project / "dirty.txt").write_text("not committed\n")
    user_head = git(project, "rev-parse", "refs/heads/main")
    remote_head = git(shared.bare, "rev-parse", "main")
    state = project / ".run-state" / "r1"
    copy = state / "context" / "shared"
    if broken == "emptied":
        copy.mkdir(parents=True)
        (copy / "leftover.txt").write_text("x")
    else:
        copy.parent.mkdir(parents=True)
        copy.symlink_to(project / ".git", target_is_directory=True)
    before = _tree_bytes(project, ".run-state")
    config = StoreConfig("shared", "git_repo", None, "read_write", {"location": str(shared.bare), "branch": "main"},
                         SERVICE)
    adapter = GitRepoAdapter(config, StoreRuntime(workdir=project, state_dir=state, run_id="r1"),
                             sleep=lambda _: None)

    written = adapter.write("notes/x.json", "{}", None)
    with pytest.raises(GitError, match="copy"):
        adapter.read("notes/x.json")
    with pytest.raises(GitError, match="copy"):
        adapter.list(None)
    with pytest.raises(GitError, match="copy"):
        adapter.baseline("notes/x.json")

    assert written.written is False and "copy" in written.error, written
    assert _tree_bytes(project, ".run-state") == before   # refs, index, objects and working tree, byte for byte
    assert git(project, "rev-parse", "refs/heads/main") == user_head
    assert git(shared.bare, "rev-parse", "main") == remote_head
    if broken == "emptied":
        assert sorted(path.name for path in copy.iterdir()) == ["leftover.txt"]


def test_req195_filters_and_attributes_of_the_fetched_repository_do_not_run(shared, tmp_path, monkeypatch):
    push_files(shared.bare, tmp_path, {".gitattributes": "notes/*.json filter=evil diff=evil\n*.md filter=lfs\n",
                                       "notes/x.json": json.dumps(valid_note("before")), "docs/a.md": "# a\n"})
    marker = tmp_path / "a-filter-ran"
    evil = f"touch '{marker}'; cat"
    global_config = tmp_path / "evil-global-gitconfig"   # only this test's own global configuration
    global_config.write_text(
        f'[filter "evil"]\n\tsmudge = {evil}\n\tclean = {evil}\n\tprocess = {evil}\n\trequired = true\n'
        f'[filter "lfs"]\n\tsmudge = {evil}\n\tclean = {evil}\n\tprocess = {evil}\n\trequired = true\n'
        f'[diff "evil"]\n\ttextconv = {evil}\n'
        '[submodule]\n\trecurse = true\n[log]\n\tshowSignature = true\n')
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(global_config))
    svc = shared()
    text = valid_note("after")

    listed = svc.list("shared", None, None)
    read = svc.read("shared", "notes/x.json")
    written = svc.write("shared", "note", "notes/x.json", text, None)
    shown = svc.read("shared", "docs/a.md")

    assert listed["ok"] is True and read["ok"] is True and written["written"] is True, (listed, read, written)
    assert shown["ok"] is True and shown["text"] == "# a\n", shown
    assert not marker.exists()
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "empty-gitconfig"))
    stored = json.loads(show(shared.bare, "notes/x.json"))   # stored as written: no clean filter touched it
    assert stored["body"] == "after"
    assert not os.path.lexists(copy_of(svc) / "notes") and not os.path.lexists(copy_of(svc) / ".gitattributes")


def test_req195_a_submodule_is_neither_fetched_nor_listed_nor_read(shared, tmp_path):
    inner = bare_repo(tmp_path / "inner")
    push_files(inner, tmp_path, {"inner-only.txt": "a commit the shared repository does not have"})
    inner_head = git(inner, "rev-parse", "main")
    push_entries(shared.bare, tmp_path, {
        ".gitmodules": ("100644", f'[submodule "vendor"]\n\tpath = vendor\n\turl = {inner}\n'),
        "vendor": ("160000", inner_head)})
    svc = shared()

    listed = [entry["id"] for entry in svc.list("shared", None, None)["items"]]
    read = svc.read("shared", "vendor")
    inside = svc.read("shared", "vendor/README.md")
    written = svc.write("shared", "note", "notes/x.json", valid_note(), None)

    assert "vendor" not in listed and ".gitmodules" in listed, listed
    assert read["ok"] is False and "submodule" in read["error"], read
    assert inside["ok"] is False and "submodule" in inside["error"], inside
    assert written["written"] is True, written
    copy = copy_of(svc)
    assert not (copy / "modules").exists()
    missing = subprocess.run(["git", f"--git-dir={copy}", "cat-file", "-e", inner_head], capture_output=True)
    assert missing.returncode != 0   # the submodule's commit was never fetched


def test_req195_names_that_differ_only_in_case_are_two_items(shared, tmp_path):
    push_entries(shared.bare, tmp_path, {"Notes/x.json": ("100644", "upper"), "notes/x.json": ("100644", "lower")})
    adapter = adapter_for(shared.bare, tmp_path)

    listed = [entry.id for entry in adapter.list(None)]
    upper, lower = adapter.read("Notes/x.json"), adapter.read("notes/x.json")

    assert {"Notes/x.json", "notes/x.json"} <= set(listed), listed
    assert (upper.raw, lower.raw) == ("upper", "lower")
    assert upper.revision == git(shared.bare, "rev-parse", "main:Notes/x.json")
    assert lower.revision == git(shared.bare, "rev-parse", "main:notes/x.json")
    assert upper.revision != lower.revision
    result = adapter.write("notes/x.json", "lower 2", lower.revision)
    assert result.written is True, result
    assert show(shared.bare, "Notes/x.json") == "upper" and show(shared.bare, "notes/x.json") == "lower 2"


def test_req196_a_blob_larger_than_a_read_is_read_only_up_to_the_limit(shared, tmp_path):
    push_entries(shared.bare, tmp_path, {"docs/big.txt": ("100644", "a" * (git_repo._READ_BYTES * 3))})

    answer = shared().read("shared", "docs/big.txt")

    assert answer["ok"] is True and answer["truncated"] is True, {k: answer[k] for k in answer if k != "text"}
    assert answer["source"]["revision"] == git(shared.bare, "rev-parse", "main:docs/big.txt")


def test_req196_an_author_name_holding_separators_does_not_corrupt_the_listing(shared, tmp_path):
    push_files(shared.bare, tmp_path, {"notes/plain.json": "{}"})
    push_entries(shared.bare, tmp_path, {"notes/odd.json": ("100644", "{}")},
                 author="evil\x1e\x1fname\nnotes/fake.json")

    listed = {entry["id"]: entry for entry in shared().list("shared", None, None)["items"]}

    assert sorted(listed) == ["README.md", "notes/odd.json", "notes/plain.json"]
    assert listed["notes/odd.json"]["author"] == "evil\x1e\x1fnamenotes/fake.json"   # git drops the newline
    assert listed["notes/plain.json"]["author"] == "kim" and listed["README.md"]["author"] == "test"
    assert all(entry["written_at"] for entry in listed.values())


# --- fix round 2 -----------------------------------------------------------------------------------------------------

def _slow_pre_receive(bare: Path) -> None:
    hook = bare / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\ncat >/dev/null\nsleep 1\nexit 0\n")
    hook.chmod(0o755)


WRITER_DEADLINE_S = 90.0   # each racing write's own deadline: bounds the test's time


def _natural_writer(bare: str, folder: str, name: str, item: str, go: str, results) -> None:
    """One run's adapter: waits for the start signal, then writes its item with the real pauses."""
    os.environ["GIT_CONFIG_NOSYSTEM"] = "1"
    os.environ["GIT_CONFIG_GLOBAL"] = str(Path(folder) / "empty-gitconfig")
    adapter = adapter_for(Path(bare), Path(folder), name=name, deadline_s=WRITER_DEADLINE_S)
    deadline = time.monotonic() + 60
    while not Path(go).exists() and time.monotonic() < deadline:
        time.sleep(0.001)
    result = adapter.write(item, json.dumps(valid_note(name)), None)
    results.put((name, result.written, result.error))


def _overlapping_writes(bare: Path, tmp_path: Path, names: list[str], label: str) -> list[tuple]:
    folder = tmp_path / f"natural-{label}"
    folder.mkdir()
    (folder / "empty-gitconfig").write_text("")
    for name in names:   # every run's copy is made before the race
        adapter_for(bare, folder, name=name).list(None)
    go = folder / "go"
    spawn = multiprocessing.get_context("spawn")
    results = spawn.Queue()
    writers = [spawn.Process(target=_natural_writer,
                             args=(str(bare), str(folder), name, f"notes/{name}.json", str(go), results))
               for name in names]
    answers = []
    try:
        for writer in writers:
            writer.start()
        time.sleep(1.0)   # the interpreters are up and polling
        go.write_text("")
        answers = [results.get(timeout=WRITER_DEADLINE_S + 60) for _ in writers]
    finally:
        for writer in writers:
            writer.join(30)
            if writer.is_alive() and writer.pid is not None:
                os.kill(writer.pid, signal.SIGKILL)
                writer.join(10)
        results.close()
        results.join_thread()
    return answers


def test_req194_two_pushes_that_overlap_at_the_remote_both_land(shared, tmp_path):
    """The reviewer's probe p6/run3: a pre-receive that takes a second makes two pushes from the same head overlap;
    the loser is refused by the remote's ref update ("failed to update ref"), sees the head moved, and retries."""
    _slow_pre_receive(shared.bare)

    answers = _overlapping_writes(shared.bare, tmp_path, ["run0", "run1"], "two")

    assert sorted(written for _, written, _ in answers) == [True, True], answers
    for name in ("run0", "run1"):
        assert json.loads(show(shared.bare, f"notes/{name}.json"))["body"] == name


def _remote_paths(bare: Path) -> set[str]:
    return set(git(bare, "ls-tree", "-r", "--name-only", "main").split("\n"))


def test_req194_eight_runs_writing_at_once_all_land(shared, tmp_path):
    """What is guaranteed: no text is lost and no written=True is false. With losers retrying until the deadline all
    eight land well within it on this machine."""
    for round_number in range(3):
        names = [f"r{round_number}w{index}" for index in range(8)]

        answers = _overlapping_writes(shared.bare, tmp_path, names, f"eight-{round_number}")

        present = _remote_paths(shared.bare)
        for name, written, error in answers:
            assert (f"notes/{name}.json" in present) is bool(written), (name, written, error)
        assert all(written for _, written, _ in answers), answers
        for name in names:
            assert json.loads(show(shared.bare, f"notes/{name}.json"))["body"] == name


def test_req245_a_store_with_more_files_than_a_listing_holds_is_an_error(shared, tmp_path):
    push_many(shared.bare, tmp_path, [f"docs/f{index}.md" for index in range(WALK_MAX_FILES)])   # + README.md

    answer = shared().list("shared", None, None)

    assert answer["ok"] is False and str(WALK_MAX_FILES) in answer["error"], answer


def test_req245_a_store_with_as_many_files_as_a_listing_holds_is_listed(shared, tmp_path):
    push_many(shared.bare, tmp_path, [f"docs/f{index}.md" for index in range(WALK_MAX_FILES - 1)])

    answer = shared().list("shared", None, None)

    assert answer["ok"] is True and len(answer["items"]) == LIST_PAGE and answer["next_cursor"], answer.get("error")


@pytest.mark.parametrize("folders, listed", [(WALK_MAX_DEPTH + 1, False), (WALK_MAX_DEPTH, True)])
def test_req245_a_store_nested_deeper_than_a_listing_goes_is_an_error(shared, tmp_path, folders, listed):
    deep = "/".join(f"d{index}" for index in range(folders)) + "/x.md"
    push_many(shared.bare, tmp_path, [deep])

    answer = shared().list("shared", None, None)

    if listed:
        assert answer["ok"] is True and deep in [entry["id"] for entry in answer["items"]], answer
    else:
        assert answer["ok"] is False and str(WALK_MAX_DEPTH) in answer["error"], answer


def test_req194_a_push_whose_outcome_cannot_be_checked_in_time_is_reported_unconfirmed(shared, tmp_path, monkeypatch):
    real = shutil.which("git")
    pids = tmp_path / "git-pids"
    pids.mkdir()
    pushed = tmp_path / "push-started"
    _fake_bin(tmp_path, monkeypatch, "git", (
        "#!/bin/sh\n"
        f"touch '{pids}'/$$\n"
        f"case \" $* \" in *\" push \"*) touch '{pushed}'; exec sleep 300;; esac\n"   # the push hangs
        f"if [ -e '{pushed}' ]; then case \" $* \" in *\" fetch \"*) exec sleep 300;; esac; fi\n"   # so does the check
        f"exec '{real}' \"$@\"\n"))
    adapter = adapter_for(shared.bare, tmp_path, deadline_s=6)
    try:
        started = time.monotonic()
        result = adapter.write("notes/x.json", json.dumps(valid_note()), None)

        assert result.written is False and result.conflict is False, result
        assert "could not be confirmed" in result.error and "does not hold" not in result.error, result
        assert "read the item before writing it again" in result.error and result.retry_after_s == 10, result
        assert time.monotonic() - started < 6 + 2 * 10 + 3   # the deadline and two groups' grace at most
        assert not any(_alive(pid) for pid in _pids(pids))
    finally:
        _end(_pids(pids))


def test_req195_a_protocol_allowed_by_the_environment_does_not_reopen_ext(shared, tmp_path, monkeypatch):
    marker = tmp_path / "ext-ran"
    fake_location = tmp_path / "fake.git"
    global_config = tmp_path / "instead-gitconfig"
    global_config.write_text(f'[url "ext::sh -c touch% {marker}% #"]\n\tinsteadOf = {fake_location}\n')
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(global_config))
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "ext:file")
    monkeypatch.setenv("GIT_TRACE", str(tmp_path / "trace"))

    answer = shared(location=str(fake_location)).list("shared", None, None)

    assert answer["ok"] is False, answer
    assert not marker.exists() and not (tmp_path / "trace").exists()


def test_req195_a_global_split_index_leaves_nothing_in_the_copy(shared, tmp_path, monkeypatch):
    global_config = tmp_path / "split-gitconfig"
    global_config.write_text("[core]\n\tsplitIndex = true\n[init]\n\tdefaultObjectFormat = sha256\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(global_config))
    svc = shared()

    answer = svc.write("shared", "note", "notes/x.json", valid_note(), None)

    assert answer["written"] is True, answer   # a sha256 default does not break a sha1 remote
    assert [path.name for path in copy_of(svc).iterdir() if path.name.startswith(("sharedindex", "bbtg-index"))] == []


def test_req193_a_sha256_remote_is_read_and_written(project_root, make_ctx, tmp_path):
    bare = tmp_path / "sha256.git"
    subprocess.run(["git", "init", "-q", "--bare", "--object-format=sha256", "-b", "main", str(bare)], check=True)
    push_files(bare, tmp_path, {"notes/x.json": json.dumps(valid_note("sha256"))})
    write_policy(project_root, context=_context(str(bare)))
    ctx = make_ctx()
    policy = load_policy(project_root / "policy/policy.yaml", ctx)
    svc = ContextService(ctx, WRITER, policy, RecordStore(ctx.state_dir, ctx.run_id, []), Notes())

    read = svc.read("shared", "notes/x.json")
    written = svc.write("shared", "note", "notes/y.json", valid_note("y"), None)

    assert read["ok"] is True and read["data"]["body"] == "sha256", read
    assert len(read["source"]["revision"]) == 64
    assert written["written"] is True, written
    assert json.loads(show(bare, "notes/y.json"))["body"] == "y"


def test_req193_rewriting_an_executable_item_keeps_its_mode(shared, tmp_path):
    push_entries(shared.bare, tmp_path, {"tools/run.sh": ("100755", "echo 1\n")})
    adapter = adapter_for(shared.bare, tmp_path)

    result = adapter.write("tools/run.sh", "echo 2\n", None)
    created = adapter.write("tools/new.sh", "echo 3\n", None)

    assert result.written is True and created.written is True, (result, created)
    listing = git(shared.bare, "ls-tree", "main", "--", "tools/run.sh", "tools/new.sh")
    modes = {line.split("\t")[1]: line.split(" ")[0] for line in listing.splitlines()}
    assert modes == {"tools/run.sh": "100755", "tools/new.sh": "100644"}


def _crafted_commit(bare: Path, tmp_path: Path, tree_entries: bytes, author_line: bytes) -> None:
    """Puts a hand-made tree and commit on main of the bare repository (as a hostile pusher could)."""
    def run(*args, data=None):
        return subprocess.run(["git", f"--git-dir={bare}", *args], input=data, check=True,
                              capture_output=True).stdout.decode().strip()
    tree = run("hash-object", "-t", "tree", "-w", "--literally", "--stdin", data=tree_entries)
    parent = run("rev-parse", "main")
    commit = (f"tree {tree}\nparent {parent}\n".encode() + author_line
              + b"\ncommitter kim <kim@example.invalid> 1798358594 +0900\n\ncrafted\n")
    oid = run("hash-object", "-t", "commit", "-w", "--literally", "--stdin", data=commit)
    run("update-ref", "refs/heads/main", oid)


def test_req245_a_tree_naming_an_item_twice_lists_it_once(shared, tmp_path):
    blob = subprocess.run(["git", f"--git-dir={shared.bare}", "hash-object", "-w", "--stdin"], input=b"{}",
                          check=True, capture_output=True).stdout.decode().strip()
    entry = b"100644 x.json\0" + bytes.fromhex(blob)
    _crafted_commit(shared.bare, tmp_path, entry + entry, b"author kim <kim@example.invalid> 1798358594 +0900")

    listed = [item.id for item in adapter_for(shared.bare, tmp_path).list(None)]

    assert listed == ["x.json"]


def test_req196_an_author_header_that_cannot_be_read_gives_no_author_or_time(shared, tmp_path):
    blob = subprocess.run(["git", f"--git-dir={shared.bare}", "hash-object", "-w", "--stdin"], input=b"{}",
                          check=True, capture_output=True).stdout.decode().strip()
    _crafted_commit(shared.bare, tmp_path, b"100644 x.json\0" + bytes.fromhex(blob),
                    b"author ev\0il <kim@example.invalid> 1798358594 +0900")
    adapter = adapter_for(shared.bare, tmp_path)

    [summary] = adapter.list(None)
    item = adapter.read("x.json")

    for found in (summary, item):
        assert found.author is None and found.written_at is None, found


# --- REQ-196 and REQ-191 -------------------------------------------------------------------------------------------------

def test_req196_an_item_carries_the_author_time_and_blob_of_its_last_commit(shared, tmp_path):
    push_files(shared.bare, tmp_path, {"notes/x.json": json.dumps(valid_note())})
    expected_time = git(shared.bare, "log", "-1", "--format=%aI", "main")

    answer = shared().read("shared", "notes/x.json")

    assert answer["ok"] is True, answer
    for key in ("store", "id", "kind", "title", "author", "written_at", "format", "source", "links", "trust",
                "truncated"):
        assert key in answer, key
    assert answer["kind"] == "note" and answer["trust"] == "data"
    assert answer["author"] == "kim" and answer["written_at"] == expected_time
    assert answer["source"]["adapter"] == "git_repo"
    assert answer["source"]["revision"] == git(shared.bare, "rev-parse", "main:notes/x.json")


def test_req191_a_manifest_a_person_broke_in_the_shared_repository_is_read_as_text_with_errors(shared, tmp_path):
    broken = {**valid_manifest(), "protection": "사람이 고침"}
    raw = json.dumps(broken, ensure_ascii=False)
    push_files(shared.bare, tmp_path, {MANIFEST: raw})

    answer = shared().read("shared", MANIFEST)

    assert answer["ok"] is True, answer
    assert answer["kind"] == "manifest" and answer["text"] == raw and "data" not in answer
    assert [error["at"] for error in answer["format"]["errors"]] == ["protection"]


# --- REQ-240 -------------------------------------------------------------------------------------------------------------

def test_req240_a_location_that_does_not_exist_is_an_error_without_the_location(shared, tmp_path):
    missing = tmp_path / "no-such-repository.git"
    svc = shared(location=str(missing))

    answer = svc.list("shared", None, None)

    assert answer["ok"] is False and answer["error"], answer
    assert str(missing) not in answer["error"] and "no-such-repository" not in answer["error"]
    assert svc.stores()["ok"] is True   # the next call works


def _fake_bin(tmp_path: Path, monkeypatch, name: str, body: str) -> Path:
    folder = tmp_path / f"fake-{name}-bin"
    folder.mkdir()
    script = folder / name
    script.write_text(body)
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{folder}{os.pathsep}{os.environ['PATH']}")
    return folder


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def _end(pids: list[int]) -> None:
    for pid in pids:
        if _alive(pid):
            os.kill(pid, signal.SIGKILL)


def _pids(folder: Path) -> list[int]:
    return [int(path.name) for path in folder.iterdir() if path.name.isdigit()]


def test_req240_an_address_that_would_ask_for_a_password_fails_instead_of_waiting(shared, tmp_path, monkeypatch):
    pids = tmp_path / "ssh-pids"
    pids.mkdir()
    asked = tmp_path / "ssh-args"
    _fake_bin(tmp_path, monkeypatch, "ssh", (
        "#!/bin/sh\n"
        f"touch '{pids}'/$$\n"
        f"echo \"$@\" >> '{asked}'\n"
        "case \" $* \" in *BatchMode=yes*) echo 'Permission denied (publickey).' >&2; exit 255;; esac\n"
        "exec sleep 300\n"))   # without BatchMode it would sit waiting for a password
    svc = shared(location="ssh://git@example.invalid/team/context.git")
    try:
        started = time.monotonic()
        answer = svc.list("shared", None, None)
        assert time.monotonic() - started < 30
        assert answer["ok"] is False and answer["error"], answer
        assert "example.invalid" not in answer["error"]
        assert "BatchMode=yes" in asked.read_text()
        assert _pids(pids) and not any(_alive(pid) for pid in _pids(pids))
    finally:
        _end(_pids(pids))


def test_req240_a_git_that_hangs_is_ended_within_the_time_limit(shared, tmp_path, monkeypatch):
    pids = tmp_path / "git-pids"
    pids.mkdir()
    svc = shared()
    _fake_bin(tmp_path, monkeypatch, "git", f"#!/bin/sh\ntouch '{pids}'/$$\nexec sleep 300\n")
    monkeypatch.setattr(git_repo, "GIT_TIMEOUT_S", 2)
    try:
        started = time.monotonic()
        answer = svc.list("shared", None, None)
        assert time.monotonic() - started < 2 + 10 + 5   # the limit, the group's grace, slack
        assert answer["ok"] is False and answer["error"], answer
        assert _pids(pids), "the fake git was not started"
        assert not any(_alive(pid) for pid in _pids(pids))
    finally:
        _end(_pids(pids))


def test_req240_the_deadline_of_the_call_bounds_list_and_read(shared, tmp_path, monkeypatch):
    adapter_for(shared.bare, tmp_path).list(None)   # the copy is made with the real git
    pids = tmp_path / "git-pids"
    pids.mkdir()
    _fake_bin(tmp_path, monkeypatch, "git", f"#!/bin/sh\ntouch '{pids}'/$$\nexec sleep 300\n")
    adapter = adapter_for(shared.bare, tmp_path, git_timeout_s=60, deadline_s=2)
    try:
        for call in (lambda: adapter.list(None), lambda: adapter.read("README.md")):
            started = time.monotonic()
            with pytest.raises(GitTimeout):
                call()
            assert time.monotonic() - started < 2 + 10 + 3   # the deadline, the group's grace, slack
        assert len(_pids(pids)) == 2
        assert not any(_alive(pid) for pid in _pids(pids))
    finally:
        _end(_pids(pids))


# --- REQ-243 -------------------------------------------------------------------------------------------------------------

REFUSED_LOCATIONS = ["ext::sh -c touch% /tmp/pwned", "--upload-pack=touch /tmp/pwned", "-oProxyCommand=x",
                     "https://user:pass@example.invalid/x.git", "https://token123@example.invalid/x.git",
                     "file:///tmp/x.git", "fd::17", "http://example.invalid/x.git", "git://example.invalid/x.git",
                     "relative/path.git", "~/x.git", "ssh://-oProxyCommand=x/y"]
ACCEPTED_LOCATIONS = ["ssh://example.invalid/x.git", "ssh://git@example.invalid/team/x.git",
                      "git@example.invalid:team/x.git", "https://example.invalid/team/x.git"]


@pytest.mark.parametrize("location", REFUSED_LOCATIONS)
def test_req243_a_dangerous_location_is_refused_when_the_policy_is_read(project_root, make_ctx, location):
    write_policy(project_root, context=_context(location))
    with pytest.raises(ValueError) as refused:
        load_policy(project_root / "policy/policy.yaml", make_ctx())
    assert "location" in str(refused.value)
    assert location not in str(refused.value) and "example.invalid" not in str(refused.value)


@pytest.mark.parametrize("location", ACCEPTED_LOCATIONS)
def test_req243_the_supported_addresses_are_accepted(project_root, make_ctx, location):
    write_policy(project_root, context=_context(location))
    store = load_policy(project_root / "policy/policy.yaml", make_ctx()).context.store("shared")
    assert store.options["location"] == location


@pytest.mark.parametrize("branch", ["-x", "a..b", "a b", "a;b", "--upload-pack=x", ""])
def test_req243_a_bad_branch_is_refused(project_root, make_ctx, tmp_path, branch):
    write_policy(project_root, context=_context(str(tmp_path / "x.git"), branch=branch))
    with pytest.raises(ValueError, match="branch"):
        load_policy(project_root / "policy/policy.yaml", make_ctx())


@pytest.mark.parametrize("service", [None, "a/b", "..", ".x"])
def test_req243_a_git_repo_store_needs_a_good_service_name(project_root, make_ctx, tmp_path, service):
    context = _context(str(tmp_path / "x.git"))
    del context["service"]
    if service is not None:
        context["service"] = service
    write_policy(project_root, context=context)
    with pytest.raises(ValueError, match="service"):
        load_policy(project_root / "policy/policy.yaml", make_ctx())


def test_req243_a_location_in_the_working_folder_is_refused(project_root, make_ctx, workdir):
    inside = workdir / "context.git"
    subprocess.run(["git", "init", "-q", "--bare", str(inside)], check=True, capture_output=True)
    write_policy(project_root, context=_context(str(inside)))
    with pytest.raises(ValueError) as refused:
        load_policy(project_root / "policy/policy.yaml", make_ctx())
    assert "working folder" in str(refused.value) and str(inside) not in str(refused.value)


# --- REQ-245 and REQ-247 -------------------------------------------------------------------------------------------------

def test_req245_a_glob_query_lists_only_matching_items(shared, tmp_path):
    push_files(shared.bare, tmp_path, {"docs/a.md": "a", "docs/deep/b.md": "b", "notes/c.json": "{}", "d.txt": "d"})

    answer = shared().list("shared", "**/*.md", None)

    assert answer["ok"] is True, answer
    assert sorted(entry["id"] for entry in answer["items"]) == ["README.md", "docs/a.md", "docs/deep/b.md"]
    authors = {entry["id"]: entry["author"] for entry in answer["items"]}
    assert authors == {"README.md": "test", "docs/a.md": "kim", "docs/deep/b.md": "kim"}
    assert all(entry["written_at"] for entry in answer["items"])


def test_req247_with_the_format_check_off_a_good_manifest_is_still_refused_by_a_git_repo_store(shared):
    before = commit_count(shared.bare)
    answer = shared(format_check="off").write("shared", "manifest", None, valid_manifest(), None)
    assert answer["written"] is False and "format_check" in answer["error"], answer
    assert commit_count(shared.bare) == before


# --- what the store tells about itself ----------------------------------------------------------------------------------

def test_req181_the_store_describes_itself_without_its_location(shared):
    svc = shared()
    [entry] = [found for found in svc.stores()["stores"] if found["name"] == "shared"]
    assert entry["kind"] == "git_repo" and entry["read_only"] is False and "error" not in entry, entry
    assert {"manifest", "note", "document"} <= set(entry["item_kinds"])
    assert sorted(found["kind"] for found in entry["write_formats"]) == ["manifest", "note"]
    assert str(shared.bare) not in json.dumps(entry, ensure_ascii=False)



# --- fix round 3 -----------------------------------------------------------------------------------------------------

def _fast_import(bare: Path, stream: str) -> None:
    subprocess.run(["git", f"--git-dir={bare}", "fast-import", "--quiet"], input=stream.encode(), check=True,
                   capture_output=True)


def test_req245_a_history_longer_than_a_listing_reads_still_lists_every_item(tmp_path):
    """The reviewer's probe s1 (5,000 files, 200 commits touching every file: ~19 MB of log), made small: the byte limit
    is lowered through the constructor. The log is cut at the limit and what was read is used; the tree listing is
    still whole."""
    bare = tmp_path / "long.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    old = [f"docs/old-{index:03d}.md" for index in range(100)]
    busy = [f"docs/busy-{index:03d}.md" for index in range(200)]
    parts = ["blob\nmark :1\ndata 2\nx\n",
             "commit refs/heads/main\nauthor first <f@example.invalid> 1700000000 +0000\n"
             "committer k <k@example.invalid> 1700000000 +0000\ndata 3\nold\n",
             *(f"M 100644 :1 {path}\n" for path in old), "\n"]
    for number in range(60):
        parts.append(f"blob\nmark :{number + 2}\ndata {len(str(number))}\n{number}\n")
        parts.append(f"commit refs/heads/main\nauthor busy <b@example.invalid> {1700000100 + number} +0000\n"
                     f"committer k <k@example.invalid> {1700000100 + number} +0000\ndata 4\nbusy\n")
        parts.extend(f"M 100644 :{number + 2} {path}\n" for path in busy)
        parts.append("\n")
    _fast_import(bare, "".join(parts))
    log_bytes = len(subprocess.run(["git", f"--git-dir={bare}", "log", "-z", "--format=%x01%H%x00%aI%x00%an",
                                    "--name-only", "main"], capture_output=True, check=True).stdout)
    adapter = adapter_for(bare, tmp_path, listing_bytes=64 * 1024)
    assert log_bytes > 3 * 64 * 1024

    listed = {summary.id: summary for summary in adapter.list(None)}

    assert sorted(listed) == sorted(old + busy)
    assert all(listed[path].author == "busy" and listed[path].written_at for path in busy)
    assert all(listed[path].author is None and listed[path].written_at is None for path in old)
    small = adapter_for(bare, tmp_path, name="run-small", listing_bytes=1000)
    with pytest.raises(ValueError, match="larger than"):
        small.list(None)   # the tree listing is never cut: a partial listing is an error


def test_req194_a_rejected_push_that_landed_is_reported_written(shared, tmp_path):
    """The reviewer's probe landed: the remote took the push but said it was rejected."""
    for based_on in (None, "absent"):
        item = f"notes/x-{based_on}.json"
        adapter = adapter_for(shared.bare, tmp_path, name=f"run-{based_on}", sleep=lambda _: None)
        real, outcomes = adapter._push, []

        def lying_push(commit, deadline, real=real, outcomes=outcomes):
            outcome, problem = real(commit, deadline)
            outcomes.append(outcome)
            if outcome == "pushed" and len(outcomes) == 1:
                return "rejected", "[remote rejected] (internal error)"
            return outcome, problem

        adapter._push = lying_push

        result = adapter.write(item, "{}\n", based_on)

        assert result.written is True and result.conflict is False and result.current is None, result
        assert result.revision == git(shared.bare, "rev-parse", f"main:{item}")
        assert outcomes == ["pushed"]


def test_req194_a_refused_push_keeps_its_reason_when_the_store_cannot_be_reached_afterwards(shared, tmp_path):
    adapter = adapter_for(shared.bare, tmp_path, sleep=lambda _: None)
    adapter.list(None)
    gone = tmp_path / "moved-away.git"

    def push_then_vanish(commit, deadline):
        os.rename(shared.bare, gone)
        return "rejected", "[remote rejected] (REASON-XYZ)"

    adapter._push = push_then_vanish
    try:
        result = adapter.write("notes/x.json", "{}\n", "absent")
    finally:
        os.rename(gone, shared.bare)

    assert result.written is False, result
    assert "the push was refused: [remote rejected] (REASON-XYZ)" in result.error, result
    assert "could not be reached afterwards" in result.error and "fetch" in result.error, result


def test_req194_a_refused_push_keeps_its_reason_when_the_time_runs_out_afterwards(shared, tmp_path):
    adapter = adapter_for(shared.bare, tmp_path, sleep=lambda _: None, deadline_s=4)
    adapter.list(None)

    def slow_refusal(commit, deadline):
        time.sleep(max(0.0, deadline - time.monotonic()) + 1.5)   # past the reserve too
        return "rejected", "[remote rejected] (REASON-XYZ)"

    adapter._push = slow_refusal

    result = adapter.write("notes/x.json", "{}\n", "absent")

    assert result.written is False, result
    assert "REASON-XYZ" in result.error and "could not be reached afterwards" in result.error, result
    assert "time" in result.error, result


def test_req193_an_empty_sha256_remote_gets_its_first_item(tmp_path):
    bare = tmp_path / "empty-sha256.git"
    subprocess.run(["git", "init", "-q", "--bare", "--object-format=sha256", "-b", "main", str(bare)], check=True)
    adapter = adapter_for(bare, tmp_path)

    assert adapter.list(None) == []
    first = adapter.write("notes/x.json", "{}\n", "absent")
    second = adapter.write("notes/y.json", "[]\n", "absent")

    assert first.written is True and second.written is True, (first, second)
    assert len(first.revision) == 64
    assert show(bare, "notes/x.json") == "{}\n" and show(bare, "notes/y.json") == "[]\n"
    copy = tmp_path / "adapter-state" / "run-a" / "context" / "shared"
    assert in_copy(copy, "rev-parse", "--show-object-format") == "sha256"
    assert not [path for path in copy.parent.iterdir() if ".tmp-" in path.name or "probe" in path.name]


@pytest.mark.parametrize("object_format, length", [("sha256", 64), ("sha1", 40)])
def test_req193_a_remote_with_other_branches_but_not_the_named_one_gets_its_first_item(tmp_path, object_format, length):
    bare = tmp_path / f"other-{object_format}.git"
    subprocess.run(["git", "init", "-q", "--bare", f"--object-format={object_format}", "-b", "main", str(bare)],
                   check=True)
    push_files(bare, tmp_path, {"a.txt": "a"})
    git(bare, "branch", "-m", "main", "other")
    adapter = adapter_for(bare, tmp_path)

    result = adapter.write("notes/x.json", "{}\n", "absent")

    assert result.written is True and len(result.revision) == length, result
    assert show(bare, "notes/x.json") == "{}\n"


def test_req193_an_empty_sha1_remote_stays_sha1_under_a_sha256_default(tmp_path, monkeypatch):
    global_config = tmp_path / "sha256-default-gitconfig"
    global_config.write_text("[init]\n\tdefaultObjectFormat = sha256\n")
    bare = tmp_path / "empty-sha1.git"
    subprocess.run(["git", "init", "-q", "--bare", "--object-format=sha1", "-b", "main", str(bare)], check=True)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(global_config))
    adapter = adapter_for(bare, tmp_path)

    result = adapter.write("notes/x.json", "{}\n", "absent")

    assert result.written is True and len(result.revision) == 40, result


def test_req195_trace_and_curl_debug_variables_are_dropped_and_cookie_redaction_is_kept(shared, tmp_path,
                                                                                        monkeypatch):
    dropped = {"GIT_CURL_VERBOSE": "1", "GIT_CURL_FTP_NO_EPSV": "1", "GIT_TRACE": "1", "GIT_TRACE_PACKET": "1",
               "GIT_TRACE_CURL": "1", "GIT_TRACE2": "1", "GIT_TRACE2_EVENT": str(tmp_path / "t2"),
               "GIT_TRACE2_PERF": "1", "GIT_TR2_X": "1"}
    for key, value in dropped.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("GIT_REDACT_COOKIES", "session")
    adapter = adapter_for(shared.bare, tmp_path)

    env = adapter._git_env()
    adapter.list(None)

    assert not set(dropped) & set(env), sorted(set(dropped) & set(env))
    assert env["GIT_REDACT_COOKIES"] == "session"
    assert not (tmp_path / "t2").exists()


def test_req195_single_entry_lookups_read_a_bounded_amount(shared, tmp_path, monkeypatch):
    """A crafted tree naming one path many times (millions, at worst) is read only up to a byte limit."""
    blob = subprocess.run(["git", f"--git-dir={shared.bare}", "hash-object", "-w", "--stdin"], input=b"{}",
                          check=True, capture_output=True).stdout.decode().strip()
    entry = b"100644 x.json\0" + bytes.fromhex(blob)
    _crafted_commit(shared.bare, tmp_path, entry * 2000, b"author kim <kim@example.invalid> 1798358594 +0900")
    monkeypatch.setattr(git_repo, "_LOOKUP_BYTES", 300)
    adapter = adapter_for(shared.bare, tmp_path)
    limits: list[tuple[str, int | None]] = []
    real_spawn = adapter._spawn

    def spying(argv, **options):
        limits.append((" ".join(argv), options.get("limit")))
        return real_spawn(argv, **options)

    adapter.list(None)
    adapter._spawn = spying

    item = adapter.read("x.json")

    assert item.raw == "{}" and item.revision == blob
    lookups = [limit for command, limit in limits if " ls-tree " in command or " log -1 " in command]
    assert lookups and all(limit == 300 for limit in lookups), limits


def test_req240_a_git_older_than_the_minimum_is_refused_with_a_clear_error(shared, tmp_path, monkeypatch):
    real = shutil.which("git")
    _fake_bin(tmp_path, monkeypatch, "git", (
        "#!/bin/sh\n"
        "if [ \"$1\" = --version ]; then echo 'git version 2.28.1'; exit 0; fi\n"
        f"exec '{real}' \"$@\"\n"))
    adapter = adapter_for(shared.bare, tmp_path)

    with pytest.raises(GitError, match=r"2\.29"):
        adapter.list(None)
    result = adapter.write("notes/x.json", "{}\n", None)

    assert result.written is False and "2.29" in result.error and "2.28" in result.error, result
    assert not (tmp_path / "adapter-state" / "run-a" / "context" / "shared").exists()
