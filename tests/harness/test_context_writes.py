"""The write half of the common layer `ContextService` (Task 5b): format, slots, the version to compare against,
the lock, conflicts and what the decisions record keeps of a write.

The service is built directly, with the real `repo_folder` store (`traces`) and fake adapters from
tests/harness/context_support.py.
"""
from __future__ import annotations

import copy
import hashlib
import json
import multiprocessing
import os
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from harness.context import AgentRef
from harness.context_store.adapter import WriteResult
from harness.context_store.limits import READ_LIMIT
from harness.context_store.locks import store_lock
from harness.context_store.service import ContextService, record_view
from harness.policy import load_policy
from harness.records import RecordStore
from tests.harness.conftest import write_policy
from tests.harness.context_support import fake_adapter_module

SERVICE = "order-service"
WRITER = AgentRef("writer01", "main", 1)
OTHER = AgentRef("writer02", "main", 1)
GIT_ADDRESS = "git@example.invalid:secret-org/secret-repo.git"
SECRET = "s3cr3t-dummy-value"


def valid_manifest() -> dict:
    return {
        "format": "bbtg.manifest",
        "format_version": 1,
        "service": SERVICE,
        "targets": [{"endpoint": "POST /orders", "tests": ["OrderApiTest#createsAnOrder"], "status": "protected"}],
        "protection": {"covered": "POST /orders의 성공과 입력 오류", "gaps": ["결제 실패 경로"],
                       "stopped_because": "시험용 실행"},
    }


def valid_note(body: str = "주문 서비스가 결제 서비스의 POST /pay를 부른다") -> dict:
    return {"format": "bbtg.note", "format_version": 1, "title": "주문이 결제를 부른다",
            "about": [SERVICE, "payment-service"], "body": body, "basis": "OrderService.place", "status": "current"}


class Notes:
    """A notify stand-in: (kind, text) -> (ok, message), every call kept."""

    def __init__(self, ok: bool = True):
        self.calls: list[tuple[str, str]] = []
        self.ok = ok

    def __call__(self, kind: str, text: str) -> tuple[bool, str]:
        self.calls.append((kind, text))
        return self.ok, "sent" if self.ok else "transport failed"


@pytest.fixture
def build(make_ctx, project_root, monkeypatch):
    """build(stores, adapters, service=SERVICE (a falsy value leaves it out of the policy), agent=WRITER, lock_wait_s=30, notes=None, context_extra=None,
    **policy_overrides) -> ContextService. Every service built in one test shares one run (one state folder)."""
    made: dict = {"notes": Notes()}

    def factory(stores: list[dict] | None = None, adapters: list[Path] = (), service: str | None = SERVICE,
                agent: AgentRef = WRITER, lock_wait_s: float = 30.0, notes: Notes | None = None,
                context_extra: dict | None = None, **policy_overrides) -> ContextService:
        if adapters:
            monkeypatch.setenv("BBTG_CONTEXT_ADAPTER_PATHS", os.pathsep.join(str(folder) for folder in adapters))
        context: dict = {"stores": stores or [], **(context_extra or {})}
        if service:
            context["service"] = service
        write_policy(project_root, context=context, **policy_overrides)
        ctx = made.get("ctx") or make_ctx()
        made["ctx"] = ctx
        policy = load_policy(project_root / "policy/policy.yaml", ctx)
        records = RecordStore(ctx.state_dir, ctx.run_id, policy.secret_values())
        made["records"] = records
        if notes is not None:
            made["notes"] = notes
        return ContextService(ctx, agent, policy, records, made["notes"], lock_wait_s=lock_wait_s)

    factory.made = made
    return factory


def put(workdir: Path, item_id: str, text: str) -> Path:
    path = workdir / ".bbtg" / item_id
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def fake(tmp_path: Path, kind: str, **options) -> Path:
    return fake_adapter_module(tmp_path, kind=kind, versions=("1",), **options)


def rw_store(tmp_path: Path, name: str = "ext", kind: str = "fake_rw", rows: list[dict] | None = None,
             **store_options) -> tuple[dict, Path]:
    state = tmp_path / f"{name}-state.json"
    state.write_text(json.dumps(rows or []), encoding="utf-8")
    return {"name": name, "kind": kind, "access": "read_write", "state_file": str(state), **store_options}, state


def files_under(folder: Path) -> dict[str, bytes]:
    return {str(path.relative_to(folder)): path.read_bytes() for path in sorted(folder.rglob("*")) if path.is_file()}


# --- REQ-183 ------------------------------------------------------------------------------------------------------------

def test_req183_a_manifest_in_the_format_is_stored_and_who_wrote_it_is_filled_by_the_code(build, workdir):
    svc = build()
    claimed = {"written_by": {"run_id": "made-up-run", "agent_id": "made-up-agent"},
               "written_at": "2000-01-01T00:00:00+00:00"}
    before = datetime.now(timezone.utc).replace(microsecond=0)   # the stamp is kept to the millisecond

    answer = svc.write("traces", "manifest", None, {**valid_manifest(), **claimed}, None)

    after = datetime.now(timezone.utc)
    path = workdir / ".bbtg/manifest.json"
    text = path.read_text(encoding="utf-8")
    assert answer == {"ok": True, "written": True, "id": "manifest.json", "revision": sha(text)}, answer
    stored = json.loads(text)
    assert text == json.dumps(stored, ensure_ascii=False, indent=2) + "\n"
    assert stored["written_by"] == {"run_id": build.made["ctx"].run_id, "agent_id": WRITER.agent_id}
    assert before <= datetime.fromisoformat(stored["written_at"]) <= after
    assert {key: stored[key] for key in valid_manifest()} == valid_manifest()


def test_req183_a_note_is_stored_at_its_place(build, workdir):
    answer = build().write("traces", "note", "notes/order-pays.json", valid_note(), None)

    assert answer["ok"] is True and answer["written"] is True and answer["id"] == "notes/order-pays.json", answer
    stored = json.loads((workdir / ".bbtg/notes/order-pays.json").read_text(encoding="utf-8"))
    assert {key: stored[key] for key in valid_note()} == valid_note()
    assert stored["written_by"]["agent_id"] == WRITER.agent_id


def test_req183_a_manifest_given_its_own_id_is_stored_there_too(build, workdir):
    answer = build().write("traces", "manifest", "manifest.json", valid_manifest(), None)
    assert answer["written"] is True and (workdir / ".bbtg/manifest.json").is_file()


# --- REQ-184 ------------------------------------------------------------------------------------------------------------

def _broken(change: str) -> tuple[dict, str]:
    manifest = valid_manifest()
    if change == "top":
        manifest["mood"] = "calm"
        return manifest, "mood"
    if change == "protection":
        manifest["protection"]["x"] = "모르는 키"
        return manifest, "protection.x"
    if change == "basis":
        manifest["suspected_defects"] = [{"expected": "201", "actual": "500", "reason": "r",
                                          "basis": "contract | code | convention"}]
        return manifest, "suspected_defects[0].basis"
    if change == "missing":
        del manifest["protection"]
        return manifest, ""
    manifest["format_version"] = 0
    return manifest, "format_version"


@pytest.mark.parametrize("change", ["top", "protection", "basis", "missing"])
def test_req184_a_manifest_off_the_format_is_refused_with_where_and_why(build, workdir, change):
    put(workdir, "manifest.json", json.dumps(valid_manifest()))
    before = files_under(workdir / ".bbtg")
    data, at = _broken(change)

    answer = build().write("traces", "manifest", None, data, None)

    assert answer["ok"] is True and answer["written"] is False, answer
    assert answer["rejections_for_item"] == 1
    assert [error["at"] for error in answer["errors"]] == [at], answer
    assert all(error["problem"] for error in answer["errors"])
    assert files_under(workdir / ".bbtg") == before


@pytest.mark.parametrize("format_check", ["enforce", "off"])
def test_req184_a_manifest_naming_another_service_is_refused_in_traces(build, workdir, format_check):
    svc = build(service=SERVICE, context_extra={"format_check": format_check})

    answer = svc.write("traces", "manifest", None, {**valid_manifest(), "service": "payment-service"}, None)

    assert answer["ok"] is True and answer["written"] is False, answer
    assert answer["rejections_for_item"] == 1
    assert [error["at"] for error in answer["errors"]] == ["service"]
    assert SERVICE in answer["errors"][0]["problem"]
    assert not (workdir / ".bbtg/manifest.json").exists()


def test_req184_a_manifest_naming_another_service_is_refused_in_a_shared_store(build, tmp_path):
    store, state = rw_store(tmp_path, name="shared", kind="fake_shared")
    svc = build([store], [fake(tmp_path, "fake_shared", writable=True, shared=True)], service=SERVICE)
    before = state.read_text(encoding="utf-8")

    answer = svc.write("shared", "manifest", None, {**valid_manifest(), "service": "payment-service"}, None)

    assert answer["written"] is False and [error["at"] for error in answer["errors"]] == ["service"], answer
    assert state.read_text(encoding="utf-8") == before


def test_req193_without_a_service_in_the_policy_a_manifest_must_carry_the_target_folders_name(build, workdir):
    svc = build(service="")   # the policy names none: the fixture's target folder is "target-repo"

    refused = svc.write("traces", "manifest", None, {**valid_manifest(), "service": "payment-service"}, None)
    assert refused["written"] is False and [error["at"] for error in refused["errors"]] == ["service"], refused

    stored = svc.write("traces", "manifest", None, {**valid_manifest(), "service": "target-repo"}, None)
    assert stored["ok"] is True and stored["written"] is True, stored


def test_req184_a_manifest_naming_the_policys_service_is_stored(build, workdir):
    answer = build(service=SERVICE).write("traces", "manifest", None, {**valid_manifest(), "service": SERVICE}, None)
    assert answer["written"] is True, answer
    assert (workdir / ".bbtg/manifest.json").exists()


def test_req184_a_second_refused_write_of_the_same_item_counts_two_across_sessions(build, workdir):
    data, _ = _broken("protection")
    first = build(agent=WRITER).write("traces", "manifest", None, data, None)
    second = build(agent=OTHER).write("traces", "manifest", None, data, None)
    other_item = build(agent=OTHER).write("traces", "note", "notes/a.json", {"format": "bbtg.note"}, None)

    assert first["rejections_for_item"] == 1 and second["rejections_for_item"] == 2
    assert other_item["rejections_for_item"] == 1
    counts = json.loads((build.made["ctx"].state_dir / "context/rejections/traces.json").read_text(encoding="utf-8"))
    assert counts == {"manifest.json": 2, "notes/a.json": 1}
    assert not (workdir / ".bbtg").exists()


def test_req184_unknown_keys_under_extra_are_stored(build, workdir):
    answer = build().write("traces", "manifest", None, {**valid_manifest(), "extra": {"mood": "calm"}}, None)
    assert answer["written"] is True, answer
    assert json.loads((workdir / ".bbtg/manifest.json").read_text())["extra"] == {"mood": "calm"}


@pytest.mark.parametrize("data", ['{"format": "bbtg.manifest"}', [], None, 3])
def test_req184_data_that_is_not_an_object_is_refused_with_errors(build, workdir, data):
    answer = build().write("traces", "manifest", None, data, None)

    assert answer["ok"] is True and answer["written"] is False, answer
    assert answer["errors"] == [{"at": "", "problem": "must be a JSON object"}]
    assert answer["rejections_for_item"] == 1
    assert not (workdir / ".bbtg").exists()


# --- REQ-185 ------------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("kind", ["run", "decisions", "document"])
def test_req185_the_records_the_code_writes_cannot_be_written_by_the_agent(build, workdir, kind):
    item_id = {"run": "runs/x.json", "decisions": "decisions/x.jsonl", "document": "notes/a.json"}[kind]

    answer = build().write("traces", kind, item_id, {"format": f"bbtg.{kind}", "format_version": 1}, None)

    assert answer["ok"] is False and answer["written"] is False and "manifest" in answer["error"], answer
    assert not (workdir / ".bbtg").exists()


@pytest.mark.parametrize("format_check", ["enforce", "off"])
@pytest.mark.parametrize(("format_name", "version"), [("bbtg.manifest", 99), ("bbtg.manifest", 0), ("other", 1),
                                                      (None, None)])
def test_req247_format_and_format_version_are_filled_by_the_tool_like_written_by(build, workdir, format_check,
                                                                                 format_name, version):
    """The code knows the format and version it writes (as it knows who wrote): a written item never carries a
    version this harness did not write, so it is never refused afterwards as "newer"."""
    data = {key: value for key, value in valid_manifest().items() if key not in ("format", "format_version")}
    if format_name is not None:
        data |= {"format": format_name, "format_version": version}
    svc = build(context_extra={"format_check": format_check})

    first = svc.write("traces", "manifest", None, data, None)
    assert first["ok"] is True and first["written"] is True, first
    stored = json.loads((workdir / ".bbtg/manifest.json").read_text(encoding="utf-8"))
    assert (stored["format"], stored["format_version"]) == ("bbtg.manifest", 1)
    again = svc.write("traces", "manifest", None, data, first["revision"])
    assert again["ok"] is True and again["written"] is True, again


# --- REQ-190 (write side) -------------------------------------------------------------------------------------------------

def test_req190_an_item_of_a_newer_version_than_known_is_not_overwritten(build, workdir):
    newer = json.dumps({**valid_manifest(), "format_version": 99})
    path = put(workdir, "manifest.json", newer)

    answer = build().write("traces", "manifest", None, valid_manifest(), None)

    assert answer["ok"] is False and answer["written"] is False and "newer" in answer["error"], answer
    assert path.read_text(encoding="utf-8") == newer


# --- REQ-192 (first criterion) -----------------------------------------------------------------------------------------

def test_req192_a_read_only_store_is_not_written(build, workdir, tmp_path):
    store, state = rw_store(tmp_path, access="read_only")
    store["access"] = "read_only"
    svc = build([{"name": "traces", "kind": "repo_folder", "access": "read_only"}, store],
                [fake(tmp_path, "fake_rw", writable=True)])

    for name in ("traces", "ext"):
        answer = svc.write(name, "note", "notes/a.json", valid_note(), None)
        assert answer["ok"] is False and answer["written"] is False and "read_only" in answer["error"], answer
    assert not (workdir / ".bbtg").exists()
    assert json.loads(state.read_text()) == []


# --- REQ-193 (fourth criterion repo_folder side, fifth criterion fake side) -------------------------------------------

def test_req193_a_stale_based_on_gets_a_conflict_with_the_current_item_in_repo_folder(build, workdir):
    path = put(workdir, "notes/a.json", json.dumps(valid_note("처음")))
    svc = build()
    revision = svc.read("traces", "notes/a.json")["source"]["revision"]
    changed = json.dumps(valid_note("다른 쪽이 고침"), ensure_ascii=False)
    path.write_text(changed, encoding="utf-8")

    answer = svc.write("traces", "note", "notes/a.json", valid_note("덮어쓰려 함"), revision)

    assert answer["ok"] is True and answer["written"] is False and answer["conflict"] is True, answer
    assert answer["current"]["id"] == "notes/a.json" and answer["current"]["data"]["body"] == "다른 쪽이 고침"
    assert answer["current"]["source"]["revision"] == sha(changed)
    assert path.read_text(encoding="utf-8") == changed


def test_req193_another_services_manifest_in_a_shared_store_is_refused(build, tmp_path):
    store, state = rw_store(tmp_path, name="shared", kind="fake_shared")
    svc = build([store], [fake(tmp_path, "fake_shared", writable=True, shared=True)], service=SERVICE)

    refused = svc.write("shared", "manifest", "other-service/manifest.json", valid_manifest(), None)
    plain = svc.write("shared", "manifest", "manifest.json", valid_manifest(), None)
    own = svc.write("shared", "manifest", None, valid_manifest(), None)

    assert refused["ok"] is False and refused["written"] is False and f"{SERVICE}/manifest.json" in refused["error"]
    assert plain["ok"] is False and plain["written"] is False
    assert own["written"] is True and own["id"] == f"{SERVICE}/manifest.json", own
    assert [row["id"] for row in json.loads(state.read_text())] == [f"{SERVICE}/manifest.json"]


# --- the version to compare against ---------------------------------------------------------------------------------------

def test_req193_a_session_that_read_an_item_another_session_changed_gets_a_conflict_then_writes(build, workdir):
    put(workdir, "notes/a.json", json.dumps(valid_note("처음")))
    first = build(agent=WRITER)
    second = build(agent=OTHER)
    assert first.read("traces", "notes/a.json")["ok"] is True
    assert second.write("traces", "note", "notes/a.json", valid_note("둘째가 씀"), None)["written"] is True

    conflict = first.write("traces", "note", "notes/a.json", valid_note("첫째가 씀"), None)

    assert conflict["ok"] is True and conflict["written"] is False and conflict["conflict"] is True, conflict
    assert conflict["current"]["data"]["body"] == "둘째가 씀"
    again = first.write("traces", "note", "notes/a.json", valid_note("첫째가 합쳐 씀"), None)
    assert again["written"] is True, again
    assert json.loads((workdir / ".bbtg/notes/a.json").read_text())["body"] == "첫째가 합쳐 씀"


def test_req193_a_sessions_own_write_is_what_its_next_write_is_compared_with(build, workdir):
    first = build(agent=WRITER)
    second = build(agent=OTHER)
    assert first.write("traces", "note", "notes/a.json", valid_note("첫째"), None)["written"] is True
    assert second.read("traces", "notes/a.json")["ok"] is True
    assert second.write("traces", "note", "notes/a.json", valid_note("둘째"), None)["written"] is True

    answer = first.write("traces", "note", "notes/a.json", valid_note("첫째 다시"), None)

    assert answer["conflict"] is True and answer["current"]["data"]["body"] == "둘째"
    seen = build.made["ctx"].state_dir / "context/seen" / WRITER.agent_id / "traces.json"
    assert json.loads(seen.read_text()) == {"notes/a.json": answer["current"]["source"]["revision"]}


def test_req193_without_a_read_the_store_baseline_is_compared_with(build, tmp_path):
    store, state = rw_store(tmp_path, rows=[{"id": "notes/a.json", "kind": "note", "revision": "1",
                                             "raw": json.dumps(valid_note())}])
    folder = fake(tmp_path, "fake_rw", writable=True)
    first = build([store], [folder], agent=WRITER)
    assert first.stores()["ok"] is True   # the adapter of this session first sees the store here
    second = build([store], [folder], agent=OTHER)
    assert second.write("ext", "note", "notes/a.json", valid_note("둘째"), None)["written"] is True

    answer = first.write("ext", "note", "notes/a.json", valid_note("첫째"), None)

    assert answer["conflict"] is True and answer["current"]["source"]["revision"] == "2", answer
    assert first.write("ext", "note", "notes/a.json", valid_note("첫째"), None)["written"] is True


def test_req193_a_new_item_another_session_created_meanwhile_is_a_conflict(build, tmp_path):
    store, state = rw_store(tmp_path)
    folder = fake(tmp_path, "fake_rw", writable=True)
    first = build([store], [folder], agent=WRITER)
    assert first.stores()["ok"] is True
    assert build([store], [folder], agent=OTHER).write("ext", "note", "notes/n.json", valid_note(), None)["written"]

    answer = first.write("ext", "note", "notes/n.json", valid_note("첫째"), None)

    assert answer["conflict"] is True and answer["current"]["id"] == "notes/n.json", answer


# --- REQ-194 (repo_folder criterion) ----------------------------------------------------------------------------------

ROUNDS = 20


def _racer(ctx, agent, policy_path, folder, results):
    """Plays ROUNDS rounds: waits for go-<n> (it holds the based_on), then writes the manifest at once."""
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
        data = {**valid_manifest(), "extra": {"writer": agent.agent_id, "round": number}}
        results.put((number, agent.agent_id, svc.write("traces", "manifest", None, data, go.read_text())))


def test_req194_two_processes_writing_one_manifest_with_the_same_based_on_one_wins(build, workdir, tmp_path):
    build()   # the policy file and the run the racers load
    ctx = build.made["ctx"]
    signals = tmp_path / "signals"
    signals.mkdir()
    spawn = multiprocessing.get_context("spawn")
    results = spawn.Queue()
    racers = [spawn.Process(target=_racer, args=(ctx, agent, str(ctx.policy_path), str(signals), results))
              for agent in (WRITER, OTHER)]
    try:
        for racer in racers:
            racer.start()
        for number in range(ROUNDS):
            start = json.dumps({**valid_manifest(), "extra": {"round": number, "writer": "seed"}})
            put(workdir, "manifest.json", start)
            (signals / f"go-{number}.tmp").write_text(sha(start))
            os.replace(signals / f"go-{number}.tmp", signals / f"go-{number}")
            answers = [results.get(timeout=60) for _ in racers]
            assert {found[0] for found in answers} == {number}
            written = [answer for _, _, answer in answers if answer.get("written")]
            refused = [answer for _, _, answer in answers if not answer.get("written")]
            assert len(written) == 1 and len(refused) == 1, answers
            assert refused[0]["conflict"] is True and refused[0]["current"]["data"]["extra"]["round"] == number
            stored = json.loads((workdir / ".bbtg/manifest.json").read_text(encoding="utf-8"))   # whole JSON
            winner = next(agent for _, agent, answer in answers if answer.get("written"))
            assert stored["extra"] == {"writer": winner, "round": number}
            assert refused[0]["current"]["source"]["revision"] == written[0]["revision"]
    finally:
        for racer in racers:
            racer.join(10)   # a racer that has given all its answers ends by itself
            if racer.is_alive():
                racer.terminate()
                racer.join(10)
        results.close()
        results.join_thread()
    assert all(racer.exitcode == 0 for racer in racers), [racer.exitcode for racer in racers]


# --- REQ-195 (first criterion, write side) -----------------------------------------------------------------------------

BAD_IDS = ["/etc/passwd", "../x", "notes//b.json", ".git/config", "notes/a\x01.json", "notes/../../x.json"]


@pytest.mark.parametrize("item_id", BAD_IDS)
def test_req195_repo_folder_refuses_ids_that_could_leave_the_store_when_writing(build, workdir, tmp_path, item_id):
    svc = build()
    before = files_under(workdir.parent)
    answer = svc.write("traces", "note", item_id, valid_note(), None)
    assert answer["ok"] is False and answer["written"] is False and "id" in answer["error"], answer
    assert files_under(workdir.parent) == before


@pytest.mark.parametrize("item_id", BAD_IDS)
def test_req195_a_fake_adapter_is_never_asked_to_write_a_refused_id(build, tmp_path, item_id):
    store, state = rw_store(tmp_path)
    svc = build([store], [fake(tmp_path, "fake_rw", writable=True)])
    answer = svc.write("ext", "note", item_id, valid_note(), None)
    assert answer["ok"] is False and answer["written"] is False, answer
    assert json.loads(state.read_text()) == []


@pytest.mark.parametrize(("kind", "item_id"), [("note", None), ("note", "x.json"), ("note", "notes/a.txt"),
                                               ("manifest", "notes/manifest.json")])
def test_req195_an_item_off_its_place_is_refused(build, workdir, kind, item_id):
    data = valid_note() if kind == "note" else valid_manifest()
    answer = build().write("traces", kind, item_id, data, None)
    assert answer["ok"] is False and answer["written"] is False, answer
    assert not (workdir / ".bbtg").exists()


# --- REQ-198 (write side) ------------------------------------------------------------------------------------------------

def test_req198_a_secret_in_a_note_reaches_neither_the_store_nor_the_record(build, workdir, monkeypatch):
    monkeypatch.setenv("FAKE_TOKEN_FOR_TEST", SECRET)
    svc = build(secrets={"env_names": ["FAKE_TOKEN_FOR_TEST"]})
    args = {"store": "traces", "kind": "note", "id": "notes/a.json", "data": valid_note(f"토큰은 {SECRET}이다")}

    answer = svc.write(args["store"], args["kind"], args["id"], args["data"], None)

    stored = (workdir / ".bbtg/notes/a.json").read_text(encoding="utf-8")
    assert answer["written"] is True and SECRET not in stored and "토큰은 ***이다" in stored
    viewed = record_view("context_write", args, answer, redact=build.made["records"].redact)
    assert SECRET not in json.dumps(viewed, ensure_ascii=False) and SECRET not in json.dumps(answer)


def test_req198_a_secret_in_a_refused_write_does_not_reach_the_record(build, workdir, monkeypatch):
    monkeypatch.setenv("FAKE_TOKEN_FOR_TEST", SECRET)
    svc = build(secrets={"env_names": ["FAKE_TOKEN_FOR_TEST"]})
    data = {**valid_manifest(), SECRET: SECRET, "protection": SECRET}

    answer = svc.write("traces", "manifest", None, data, None)

    assert answer["written"] is False and SECRET not in json.dumps(answer, ensure_ascii=False)
    viewed = record_view("context_write", {"store": "traces", "kind": "manifest", "data": data}, answer,
                         redact=build.made["records"].redact)
    assert SECRET not in json.dumps(viewed, ensure_ascii=False)


# --- REQ-240 (fourth and fifth criteria, write side) ----------------------------------------------------------------------

def _hold_lock(state_dir, store, held, release):
    with store_lock(Path(state_dir), store, wait_s=10):
        Path(held).write_text("held")
        deadline = time.monotonic() + 60
        while not Path(release).exists() and time.monotonic() < deadline:
            time.sleep(0.02)


def test_req240_a_lock_another_process_holds_asks_to_try_again_and_a_later_call_writes(build, workdir, tmp_path):
    svc = build(lock_wait_s=2)
    held, release = tmp_path / "held", tmp_path / "release"
    holder = multiprocessing.get_context("spawn").Process(
        target=_hold_lock, args=(str(build.made["ctx"].state_dir), "traces", str(held), str(release)))
    try:
        holder.start()
        deadline = time.monotonic() + 30
        while not held.exists():
            assert time.monotonic() < deadline and holder.is_alive(), "the holder did not take the lock"
            time.sleep(0.02)
        started = time.monotonic()

        busy = svc.write("traces", "manifest", None, valid_manifest(), None)

        assert time.monotonic() - started < 5
        assert busy["ok"] is False and busy["written"] is False and busy["retry_after_s"] == 10, busy
        assert "다른 세션이 쓰는 중" in busy["error"]
        assert not (workdir / ".bbtg").exists()
        release.write_text("go")
        holder.join(30)
    finally:
        if holder.is_alive():
            holder.terminate()
        holder.join(10)
    again = svc.write("traces", "manifest", None, valid_manifest(), None)
    assert again["written"] is True, again


@pytest.mark.parametrize("location", [GIT_ADDRESS, "https://example.invalid/secret-org/secret-repo.git"])
def test_req240_an_adapter_that_raises_on_write_answers_without_the_location(build, tmp_path, location):
    store, _ = rw_store(tmp_path, location=location)
    folder = fake(tmp_path, "fake_rw", writable=True, raises={"write": ("RuntimeError", f"push to {location} failed")})
    svc = build([store], [folder])

    answer = svc.write("ext", "note", "notes/a.json", valid_note(), None)

    assert answer["ok"] is False and answer["written"] is False and "push to" in answer["error"], answer
    for piece in (location, "example.invalid", "secret-org/secret-repo.git"):
        assert piece not in answer["error"]
    assert svc.stores()["ok"] is True


def test_req240_an_unknown_store_is_an_answer(build):
    answer = build().write("nowhere", "manifest", None, valid_manifest(), None)
    assert answer["ok"] is False and answer["written"] is False and "nowhere" in answer["error"]


# --- what the decisions record keeps of a write -----------------------------------------------------------------------

def test_req198_the_record_of_a_write_keeps_no_body_and_shortened_errors(build, workdir, monkeypatch):
    monkeypatch.setenv("FAKE_TOKEN_FOR_TEST", SECRET)
    svc = build(secrets={"env_names": ["FAKE_TOKEN_FOR_TEST"]})
    long_key = "k" * 300
    data = {**valid_manifest(), long_key: 1}
    args = {"store": "traces", "kind": "manifest", "id": None, "data": data, "based_on": None}
    refused = svc.write("traces", "manifest", None, data, None)
    assert refused["errors"][0]["at"] == long_key   # the agent is told in full

    args_view, view = record_view("context_write", args, refused, redact=build.made["records"].redact)

    text = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    assert args_view == {"store": "traces", "kind": "manifest", "id": None, "based_on": None,
                         "data": {"length": len(text), "sha256": sha(text)}}
    assert set(view) == {"ok", "written", "errors", "rejections_for_item"}
    assert view["errors"][0]["at"] == long_key[:200] and len(view["errors"][0]["problem"]) <= 200


def test_req193_the_record_of_a_conflict_keeps_only_where_the_current_item_is(build, workdir):
    path = put(workdir, "notes/a.json", json.dumps(valid_note("처음")))
    svc = build()
    revision = svc.read("traces", "notes/a.json")["source"]["revision"]
    changed = json.dumps(valid_note("바뀜"), ensure_ascii=False)
    path.write_text(changed, encoding="utf-8")
    answer = svc.write("traces", "note", "notes/a.json", valid_note(), revision)

    _, view = record_view("context_write", {"store": "traces", "kind": "note", "id": "notes/a.json",
                                            "data": valid_note(), "based_on": revision}, answer,
                          redact=build.made["records"].redact)

    current_text = json.dumps(answer["current"]["data"], ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    assert view["current"] == {"store": "traces", "id": "notes/a.json", "revision": sha(changed),
                               "length": len(current_text), "sha256": sha(current_text)}
    assert view["conflict"] is True and "바뀜" not in json.dumps(view, ensure_ascii=False)


def test_req198_the_stored_text_is_a_copy_the_agents_data_is_not_changed(build, workdir):
    data = valid_note()
    kept = copy.deepcopy(data)
    build().write("traces", "note", "notes/a.json", data, None)
    assert data == kept


# --- fix round 1 ------------------------------------------------------------------------------------------------------

def test_req184_rejection_counts_of_two_stores_are_kept_apart(build, tmp_path):
    store, _ = rw_store(tmp_path)
    svc = build([store], [fake(tmp_path, "fake_rw", writable=True)])
    broken = {"format": "bbtg.note"}
    assert svc.write("traces", "note", "notes/a.json", broken, None)["rejections_for_item"] == 1
    assert svc.write("ext", "note", "notes/a.json", broken, None)["rejections_for_item"] == 1
    assert svc.write("traces", "note", "notes/a.json", broken, None)["rejections_for_item"] == 2
    folder = build.made["ctx"].state_dir / "context/rejections"
    assert json.loads((folder / "traces.json").read_text()) == {"notes/a.json": 2}
    assert json.loads((folder / "ext.json").read_text()) == {"notes/a.json": 1}
    assert not (build.made["ctx"].state_dir / "context/rejections.json").exists()


def test_req193_an_unread_write_in_repo_folder_is_compared_with_what_the_run_first_saw(build, workdir):
    first = build(agent=WRITER)
    second = build(agent=OTHER)
    assert second.write("traces", "note", "notes/x.json", valid_note("둘째"), None)["written"] is True

    answer = first.write("traces", "note", "notes/x.json", valid_note("첫째"), None)

    assert answer["ok"] is True and answer["written"] is False and answer["conflict"] is True, answer
    assert answer["current"]["data"]["body"] == "둘째"
    assert first.write("traces", "note", "notes/x.json", valid_note("첫째"), None)["written"] is True
    assert json.loads((workdir / ".bbtg/notes/x.json").read_text())["body"] == "첫째"


def test_req193_two_sessions_creating_the_same_new_note_unread_the_second_gets_a_conflict(build, workdir):
    first = build(agent=WRITER)
    second = build(agent=OTHER)
    assert first.write("traces", "note", "notes/n.json", valid_note("첫째"), None)["written"] is True
    answer = second.write("traces", "note", "notes/n.json", valid_note("둘째"), None)
    assert answer["conflict"] is True and answer["current"]["data"]["body"] == "첫째", answer


def test_req193_an_item_from_before_the_run_that_nobody_changed_is_writable_unread(build, workdir):
    put(workdir, "notes/old.json", json.dumps(valid_note("지난 실행")))
    put(workdir, "manifest.json", json.dumps(valid_manifest()))
    svc = build()
    assert svc.write("traces", "note", "notes/old.json", valid_note("새로"), None)["written"] is True
    assert svc.write("traces", "manifest", None, valid_manifest(), None)["written"] is True


def test_req198_an_id_holding_a_secret_is_refused_without_echoing_it(build, workdir, monkeypatch):
    monkeypatch.setenv("FAKE_TOKEN_FOR_TEST", SECRET)
    svc = build(secrets={"env_names": ["FAKE_TOKEN_FOR_TEST"]})
    answer = svc.write("traces", "note", f"notes/{SECRET}.json", valid_note(), None)
    assert answer["ok"] is False and answer["written"] is False and "secret" in answer["error"], answer
    assert SECRET not in json.dumps(answer) and not (workdir / ".bbtg").exists()


@pytest.mark.parametrize("stored", [
    "not json at all",
    "[1, 2]",
    json.dumps({**valid_manifest(), "format_version": "1"}),
    json.dumps({**valid_manifest(), "format": "bbtg.note"}),
    json.dumps({**valid_manifest(), "extra": {"pad": "x" * (READ_LIMIT + 10)}}),
])
def test_req190_a_stored_item_whose_version_cannot_be_told_is_not_overwritten(build, workdir, stored):
    path = put(workdir, "manifest.json", stored)
    answer = build().write("traces", "manifest", None, valid_manifest(), None)
    assert answer["ok"] is False and answer["written"] is False, answer
    assert "cannot be read as bbtg.manifest" in answer["error"], answer
    assert "a person has to fix or remove the item 'manifest.json'" in answer["error"], answer
    assert path.read_text(encoding="utf-8") == stored


@pytest.mark.parametrize("stored", ["", "   \n\t\n"])
def test_req190_an_empty_or_blank_stored_file_is_replaced(build, workdir, stored):
    put(workdir, "manifest.json", stored)
    answer = build().write("traces", "manifest", None, valid_manifest(), None)
    assert answer["written"] is True, answer
    assert json.loads((workdir / ".bbtg/manifest.json").read_text())["format"] == "bbtg.manifest"


def test_req190_a_stored_item_that_starts_with_a_lot_of_blanks_is_cut_on_reading_and_not_replaced(build, workdir):
    stored = " " * 800_010 + json.dumps(valid_note("지울 수 없는 내용"))
    path = put(workdir, "notes/n.json", stored)
    answer = build().write("traces", "note", "notes/n.json", valid_note(), None)
    assert answer["ok"] is False and answer["written"] is False, answer
    assert "cannot be read as bbtg.note" in answer["error"], answer
    assert path.read_text(encoding="utf-8") == stored


def test_req190_a_stored_newer_version_is_not_said_to_need_a_person_to_fix_it(build, workdir):
    put(workdir, "manifest.json", json.dumps({**valid_manifest(), "format_version": 99}))
    answer = build().write("traces", "manifest", None, valid_manifest(), None)
    assert answer["written"] is False and "newer version" in answer["error"], answer
    assert "newer harness is needed to write it" in answer["error"], answer
    assert "fix or remove" not in answer["error"]


def test_req198_a_refused_id_on_read_does_not_echo_a_secret(build, monkeypatch):
    monkeypatch.setenv("FAKE_TOKEN_FOR_TEST", SECRET)
    svc = build(secrets={"env_names": ["FAKE_TOKEN_FOR_TEST"]})
    answer = svc.read("traces", f"notes/../{SECRET}.json")
    assert answer["ok"] is False and "refused" in answer["error"], answer
    assert SECRET not in json.dumps(answer)


def test_req190_half_written_json_is_refused_with_what_the_agent_can_act_on(build, workdir):
    path = put(workdir, "notes/n.json", '{"format": "bbtg.note", "title": "half')
    answer = build().write("traces", "note", "notes/n.json", valid_note(), None)
    assert answer["ok"] is False and answer["written"] is False, answer
    assert "cannot be read as bbtg.note" in answer["error"]
    assert "context_write neither overwrites nor removes" in answer["error"]
    assert "a person has to fix or remove the item 'notes/n.json'" in answer["error"]
    assert str(workdir) not in answer["error"] and path.read_text(encoding="utf-8").endswith('"half')


def test_req190_a_write_over_the_size_limit_is_refused_and_counted_and_nothing_is_stored(build, workdir):
    svc = build()
    big = {**valid_manifest(), "extra": {"pad": "x" * READ_LIMIT}}
    first = svc.write("traces", "manifest", None, big, None)
    second = svc.write("traces", "manifest", None, big, None)
    assert first["ok"] is True and first["written"] is False and "revision" not in first, first
    assert first["errors"][0]["at"] == "" and "limit is 200000" in first["errors"][0]["problem"], first
    assert "characters" in first["errors"][0]["problem"]
    assert (first["rejections_for_item"], second["rejections_for_item"]) == (1, 2)
    assert not (workdir / ".bbtg/manifest.json").exists()


def test_req190_an_item_just_under_the_limit_is_stored_and_can_be_replaced_afterwards(build, workdir):
    svc = build()
    base = len(json.dumps({**valid_manifest(), "extra": {"pad": ""}}, ensure_ascii=False, indent=2)) + 600
    pad = "x" * (READ_LIMIT - base)
    answer = svc.write("traces", "manifest", None, {**valid_manifest(), "extra": {"pad": pad}}, None)
    stored = (workdir / ".bbtg/manifest.json").read_text(encoding="utf-8")
    assert answer["written"] is True and READ_LIMIT - 2000 < len(stored) <= READ_LIMIT, (answer, len(stored))
    again = svc.write("traces", "manifest", None, valid_manifest(), None)
    assert again["written"] is True, again


def test_req198_the_missing_item_text_does_not_echo_a_secret_in_the_id(build, monkeypatch):
    monkeypatch.setenv("FAKE_TOKEN_FOR_TEST", SECRET)
    svc = build(secrets={"env_names": ["FAKE_TOKEN_FOR_TEST"]})
    answer = svc.read("traces", f"notes/{SECRET}.json")
    assert answer["ok"] is False and "no item" in answer["error"], answer
    assert SECRET not in json.dumps(answer)


def test_req189_a_stored_v0_manifest_is_still_replaced(build, workdir):
    v0 = {key: value for key, value in valid_manifest().items() if key not in ("format", "format_version")}
    put(workdir, "manifest.json", json.dumps(v0))
    answer = build().write("traces", "manifest", None, valid_manifest(), None)
    assert answer["written"] is True, answer
    assert json.loads((workdir / ".bbtg/manifest.json").read_text())["format"] == "bbtg.manifest"


def test_req190_an_unmarked_json_object_at_a_notes_place_is_not_overwritten(build, workdir):
    """Only a manifest has an earlier, unmarked form (v0). Of any other item without `format` the version cannot be
    told."""
    path = put(workdir, "notes/x.json", '{"mine": "a person wrote this"}')
    answer = build().write("traces", "note", "notes/x.json", valid_note(), None)
    assert answer["written"] is False and "a person has to" in answer["error"], answer
    assert path.read_text(encoding="utf-8") == '{"mine": "a person wrote this"}'


def test_req190_a_note_written_without_a_format_while_the_check_is_off_can_be_written_again(build, workdir):
    svc = build(context_extra={"format_check": "off"})
    for body in ("first", "second"):
        answer = svc.write("traces", "note", "notes/x.json", {"body": body}, None)
        assert answer["written"] is True, answer
    assert json.loads((workdir / ".bbtg/notes/x.json").read_text(encoding="utf-8"))["body"] == "second"


def test_req240_a_lock_held_while_a_rejection_is_counted_still_gives_the_format_errors(build, workdir):
    """The refusal of the format is the answer; that its count could not be recorded is said beside it."""
    svc = build(lock_wait_s=0.3)
    with store_lock(build.made["ctx"].state_dir, "traces"):
        answer = svc.write("traces", "manifest", None, {"format": "bbtg.manifest"}, None)
    assert answer["ok"] is True and answer["written"] is False, answer
    assert answer["errors"] and all(error["at"] is not None and error["problem"] for error in answer["errors"]), answer
    assert answer["rejections_for_item"] is None and "another session" in answer["count_not_recorded"], answer
    assert not (build.made["ctx"].state_dir / "context/rejections/traces.json").exists()
    assert not (workdir / ".bbtg").exists()


def _unwritable(folder: Path):
    folder.mkdir(parents=True, exist_ok=True)
    folder.chmod(0o500)
    return folder


def test_req198_a_run_state_folder_that_cannot_be_written_is_not_named_in_the_answer(build, workdir):
    svc = build()
    state_dir = Path(build.made["ctx"].state_dir)
    context = _unwritable(state_dir / "context")
    try:
        answer = svc.write("traces", "manifest", None, valid_manifest(), None)
        rejected = svc.write("traces", "manifest", None, {"format": "bbtg.manifest"}, None)
    finally:
        context.chmod(0o700)
    assert answer["ok"] is False and answer["written"] is False, answer
    assert "PermissionError" in answer["error"], answer
    for shown in (answer["error"], json.dumps(rejected)):
        assert str(state_dir) not in shown and str(state_dir.resolve()) not in shown, shown
    assert rejected["written"] is False and rejected["errors"], rejected


def test_req198_a_secret_overlapping_the_run_state_folder_is_hidden_in_one_pass(build, workdir, monkeypatch):
    """The host's folders and the secrets are hidden together over the original text: hiding the folder first would
    cut the secret that runs on past its end and leave that part readable."""
    build()
    state_dir = Path(build.made["ctx"].state_dir)
    secret = f"{state_dir.resolve().name}/context/lo"
    monkeypatch.setenv("FAKE_TOKEN_FOR_TEST", secret)
    svc = build(secrets={"env_names": ["FAKE_TOKEN_FOR_TEST"]})
    context = _unwritable(state_dir / "context")
    try:
        answer = svc.write("traces", "manifest", None, valid_manifest(), None)
        rejected = svc.write("traces", "manifest", None, {"format": "bbtg.manifest"}, None)
    finally:
        context.chmod(0o700)
    assert answer["ok"] is False and "PermissionError" in answer["error"], answer
    for shown in (answer["error"], rejected["count_not_recorded"]):
        assert "context/lo" not in shown and str(state_dir) not in shown, shown


def test_req198_a_working_folder_that_cannot_be_written_is_not_named_in_the_answer(build, workdir):
    svc = build()
    traces = _unwritable(workdir / ".bbtg")
    try:
        answer = svc.write("traces", "manifest", None, valid_manifest(), None)
    finally:
        traces.chmod(0o700)
    assert answer["ok"] is False and answer["written"] is False, answer
    assert str(workdir) not in answer["error"] and str(Path(workdir).resolve()) not in answer["error"], answer


def test_req193_after_a_conflict_without_a_current_item_absent_writes(build, tmp_path):
    store, state = rw_store(tmp_path, rows=[{"id": "notes/a.json", "kind": "note", "raw": "{}", "revision": "1"}])
    svc = build([store], [fake(tmp_path, "fake_rw", writable=True)])
    assert svc.read("ext", "notes/a.json")["ok"] is True
    state.write_text("[]", encoding="utf-8")   # another session removed it meanwhile

    gone = svc.write("ext", "note", "notes/a.json", valid_note(), "1")

    assert gone["conflict"] is True and gone["current"] is None, gone
    assert svc.write("ext", "note", "notes/a.json", valid_note(), "absent")["written"] is True


def test_req240_an_adapter_that_does_not_write_without_a_conflict_gives_a_masked_error(build, tmp_path, monkeypatch):
    store, _ = rw_store(tmp_path, location=GIT_ADDRESS)
    svc = build([store], [fake(tmp_path, "fake_rw", writable=True)])
    adapter = svc._adapter(svc.policy.context.store("ext"))
    monkeypatch.setattr(adapter, "write", lambda item_id, text, based_on: WriteResult(
        written=False, error=f"push to {GIT_ADDRESS} was refused"))

    answer = svc.write("ext", "note", "notes/a.json", valid_note(), None)

    assert answer["ok"] is False and answer["written"] is False and "was refused" in answer["error"], answer
    assert "example.invalid" not in answer["error"] and "secret-org" not in answer["error"]


def test_req194_a_write_the_adapter_gave_up_on_says_it_can_be_written_again(build, tmp_path, monkeypatch):
    store, _ = rw_store(tmp_path, location=GIT_ADDRESS)
    svc = build([store], [fake(tmp_path, "fake_rw", writable=True)])
    adapter = svc._adapter(svc.policy.context.store("ext"))
    monkeypatch.setattr(adapter, "write", lambda item_id, text, based_on: WriteResult(
        written=False, retry_after_s=10.0,
        error=f"the item was not written; pushes to {GIT_ADDRESS} lost races until the time ran out; it can be "
              "written again"))
    args = {"store": "ext", "kind": "note", "id": "notes/a.json", "data": valid_note()}

    answer = svc.write("ext", "note", "notes/a.json", valid_note(), None)

    assert answer["ok"] is False and answer["written"] is False and answer["retry_after_s"] == 10.0, answer
    assert "not written" in answer["error"] and "written again" in answer["error"], answer
    assert "example.invalid" not in answer["error"]
    _, view = record_view("context_write", args, answer, redact=build.made["records"].redact)
    assert view["retry_after_s"] == 10.0, view
    monkeypatch.setattr(adapter, "write", lambda item_id, text, based_on: WriteResult(written=False, error="no"))
    assert "retry_after_s" not in svc.write("ext", "note", "notes/a.json", valid_note(), None)


def test_req193_a_copy_of_another_name_keeps_the_name_an_earlier_run_recorded(build, workdir, project_root, make_ctx,
                                                                              tmp_path):
    first = build(service="")
    assert first.write("traces", "manifest", None, {**valid_manifest(), "service": "target-repo"}, None)["written"]
    renamed = tmp_path / "tmp.AbC123"
    workdir.rename(renamed)   # the next run works in a clone with another folder name

    policy = load_policy(project_root / "policy/policy.yaml", make_ctx(workdir=renamed))
    assert policy.context.service == "target-repo"
