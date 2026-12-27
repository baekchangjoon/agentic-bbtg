"""The `git_repo` adapter (Task 8a): a git repository shared by several services, kept as a copy in the run's state
folder. The common layer `ContextService` is built directly with a policy `context`; the remote is a local bare
repository under tmp_path (tests/harness/context_support.py::bare_repo). No network, no Docker.

Every test runs with an empty global git configuration of its own (GIT_CONFIG_GLOBAL) and without the system one, so
the user's git configuration is neither read nor touched. Fake `ssh` and `git` executables sit in a folder of the test
put first on PATH for that test only; every process they start writes its PID, which the test ends in `finally`.
"""
from __future__ import annotations

import json
import multiprocessing
import os
import random
import signal
import subprocess
import time
from pathlib import Path

import pytest

from harness.context import AgentRef
from harness.context_store.adapter import StoreConfig, StoreRuntime
from harness.context_store.adapters import git_repo
from harness.context_store.adapters.git_repo import GitRepoAdapter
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


def copy_of(svc: ContextService) -> Path:
    return Path(svc.ctx.state_dir) / "context" / "shared"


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
    for svc in (first, other):   # both copies hold the remote's text; nothing was lost
        stored = json.loads((copy_of(svc) / MANIFEST).read_text(encoding="utf-8"))
        assert stored["protection"]["covered"] == "POST /orders (other run)"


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


def test_req194_a_push_that_is_always_refused_is_tried_four_times_with_growing_pauses(shared, tmp_path):
    marks = tmp_path / "pre-receive-calls"
    _always_reject(shared.bare, marks)
    head_before = git(shared.bare, "rev-parse", "main")
    pauses: list[float] = []
    adapter = adapter_for(shared.bare, tmp_path, sleep=pauses.append, random=random.Random(7))

    result = adapter.write("notes/x.json", json.dumps(valid_note()), None)

    assert result.written is False and result.conflict is False and result.error, result
    assert marks.read_text().splitlines() == ["called"] * 4
    assert len(pauses) == 3
    for pause, base in zip(pauses, (1, 2, 4)):
        assert base <= pause <= base * 1.5, pauses
    assert git(shared.bare, "rev-parse", "main") == head_before
    copy = tmp_path / "adapter-state" / "run-a" / "context" / "shared"
    assert git(copy, "rev-parse", "HEAD") == head_before   # the copy is as it was before the write
    assert git(copy, "status", "--porcelain", "--untracked-files=all") == ""
    assert not (copy / "notes").exists()


def test_req194_no_retry_starts_after_the_deadline_of_the_call(shared, tmp_path):
    marks = tmp_path / "pre-receive-calls"
    _always_reject(shared.bare, marks)
    pauses: list[float] = []
    adapter = adapter_for(shared.bare, tmp_path, sleep=pauses.append, random=random.Random(7), deadline_s=0.9)
    adapter.list(None)   # the copy is made before the call whose deadline is measured

    result = adapter.write("notes/x.json", json.dumps(valid_note()), None)

    assert result.written is False and result.error and "time" in result.error, result
    assert marks.read_text().splitlines() == ["called"]
    assert pauses == []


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
    assert not (copy_of(svc) / "notes").is_symlink()   # core.symlinks=false: the link was not made on the host


def test_req195_the_copy_has_the_settings_that_keep_its_content_from_running_on_the_host(shared):
    svc = shared()
    assert svc.list("shared", None, None)["ok"] is True
    copy = copy_of(svc)
    expected = {"core.hooksPath": "/dev/null", "core.fsmonitor": "false", "core.symlinks": "false",
                "protocol.allow": "never", "protocol.ssh.allow": "always", "protocol.https.allow": "always",
                "protocol.file.allow": "always"}
    for key, value in expected.items():
        assert git(copy, "config", "--local", "--get", key) == value, key


def test_req195_a_copy_of_a_local_repository_shares_no_file_with_it(shared):
    svc = shared()
    assert svc.list("shared", None, None)["ok"] is True
    objects = [path for path in (copy_of(svc) / ".git" / "objects").rglob("*") if path.is_file()]
    assert objects
    shared_files = [str(path) for path in objects if path.stat().st_nlink > 1]
    assert shared_files == []   # cloned with --no-hardlinks: no inode is shared with the source repository


def test_req195_a_planted_hook_and_fsmonitor_do_not_run(shared, tmp_path):
    svc = shared()
    assert svc.list("shared", None, None)["ok"] is True
    copy = copy_of(svc)
    marker = tmp_path / "ran-on-the-host"
    hook = copy / ".git" / "hooks" / "pre-commit"
    hook.write_text(f"#!/bin/sh\ntouch '{marker}'\n")
    hook.chmod(0o755)
    hooks = tmp_path / "other-hooks"
    hooks.mkdir()
    for name in ("pre-commit", "post-commit", "pre-push", "reference-transaction", "post-checkout"):
        (hooks / name).write_text(f"#!/bin/sh\ntouch '{marker}'\n")
        (hooks / name).chmod(0o755)
    git(copy, "config", "--local", "core.hooksPath", str(hooks))
    git(copy, "config", "--local", "core.fsmonitor", f"touch '{marker}'; echo")

    answer = svc.write("shared", "note", "notes/x.json", valid_note(), None)

    assert answer["written"] is True, answer
    assert not marker.exists()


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
