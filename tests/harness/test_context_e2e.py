"""Outer-loop acceptance tests for the context store (REQ-181, 183, 184, 193, 199, 244).

The harness runs out of process (`bbtg run --runtime claude`) with a stand-in `claude` on PATH that talks to the real
tool server (tests/harness/context_support.py). The policy is the default one (main_role: judge_only): the tests that
write hand the work to a delegated session, as the main agent does.
"""
from __future__ import annotations

import hashlib
import json
import subprocess
from datetime import datetime
from pathlib import Path

from harness.policy import load_policy
from tests.harness.context_support import (bare_repo, commit_count, decision_rows, fake_claude_env, run_bbtg,
                                           run_id_of, seen_by_fakes, tool_calls, write_context_policy)

SERVICE = "order-service"
DELEGATE = {"tool": "delegate", "args": {"mode": "session", "task": "쓴다"}}


def _valid_manifest() -> dict:
    return {
        "format": "bbtg.manifest",
        "format_version": 1,
        "service": SERVICE,
        "targets": [{"endpoint": "POST /orders", "tests": ["OrderApiTest#createsAnOrder"], "status": "protected"}],
        "protection": {"covered": "POST /orders의 성공과 입력 오류", "gaps": ["결제 실패 경로"],
                       "stopped_because": "시험용 실행"},
    }


def _valid_note() -> dict:
    return {"format": "bbtg.note", "format_version": 1, "title": "주문이 결제를 부른다", "about": [SERVICE, "payment-service"],
            "body": "주문 서비스가 결제 서비스의 POST /pay를 부르고, 실패하면 주문을 FAILED로 둔다",
            "basis": "OrderService.place", "status": "current"}


def _assert_default_role(project_root: Path) -> None:
    assert load_policy(project_root / "policy/policy.yaml").main_role == "judge_only"


def _answer(row: dict) -> dict:
    """The recorded result of a tool call, checked to be a real answer and not a refusal of the call itself."""
    result = row["result"]
    assert result.get("ok") is True, result
    return result


def _git_copies(root: Path, own: Path | None = None) -> list[Path]:
    """Folders under root that hold a git repository (a .git folder, or a bare one), other than `own`."""
    found = []
    for path in root.rglob("*"):
        if not path.is_dir() or path == own:
            continue
        if path.name == ".git" or ((path / "HEAD").is_file() and (path / "objects").is_dir()):
            found.append(path)
    return found


# --- support: the stand-in reaches the real tool server, at depth 0 and in a delegated session ----------------------

def test_support_the_fake_claude_calls_real_tools_in_the_main_and_a_delegated_session(workdir, project_root, tmp_path):
    write_context_policy(project_root, {"stores": []})
    _assert_default_role(project_root)
    read = {"tool": "read_file", "args": {"path": "README.md"}}
    env = fake_claude_env(tmp_path, {0: [read, DELEGATE], 1: [read]})

    done = run_bbtg(env, workdir, project_root)

    run_id_of(done)
    rows = tool_calls(workdir, "read_file")
    assert sorted(row["depth"] for row in rows) == [0, 1]
    assert all(_answer(row)["content"] == "# target\n" for row in rows)
    assert sorted(entry["depth"] for entry in seen_by_fakes(env)) == [0, 1]


# --- REQ-181 -----------------------------------------------------------------------------------------------------------

def test_req181_stores_are_listed_without_their_locations(workdir, project_root, tmp_path):
    bare = bare_repo(tmp_path)
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "api.md").write_text("# API\n")
    write_context_policy(project_root, {
        "service": SERVICE,
        "stores": [
            {"name": "traces", "kind": "repo_folder", "access": "read_write"},
            {"name": "shared", "kind": "git_repo", "location": str(bare), "branch": "main", "access": "read_write"},
            {"name": "docs", "kind": "folder", "location": str(docs), "access": "read_only"},
        ],
    })
    _assert_default_role(project_root)
    env = fake_claude_env(tmp_path, {0: [{"tool": "context_stores", "args": {}}]})

    done = run_bbtg(env, workdir, project_root)

    run_id_of(done)
    [row] = tool_calls(workdir, "context_stores")
    answer = _answer(row)
    stores = {store["name"]: store for store in answer["stores"]}
    assert set(stores) == {"traces", "shared", "docs"}
    agent_formats = [{"kind": "manifest", "format": "bbtg.manifest", "version": 1},
                     {"kind": "note", "format": "bbtg.note", "version": 1}]
    expected = {"traces": ("repo_folder", False, agent_formats), "shared": ("git_repo", False, agent_formats),
                "docs": ("folder", True, [])}
    for name, (kind, read_only, write_formats) in expected.items():
        store = stores[name]
        assert store["kind"] == kind and store["read_only"] is read_only, store
        assert [{key: found[key] for key in ("kind", "format", "version")}
                for found in sorted(store["write_formats"], key=lambda entry: entry["kind"])] == write_formats, store
        assert isinstance(store["item_kinds"], list) and store["item_kinds"], store
        assert isinstance(store["query_help"], str) and store["query_help"].strip(), store
        assert "\n" not in store["query_help"].strip(), store
    for name in ("traces", "shared"):
        assert {"manifest", "note"} <= set(stores[name]["item_kinds"]), stores[name]
    # no location anywhere: not in the answer, not in what the run printed, not in what the agent was given
    main = [entry for entry in seen_by_fakes(env) if entry["depth"] == 0]
    told = [json.dumps(answer, ensure_ascii=False), done.stdout,
            *(entry["system_prompt"] + entry["message"] for entry in main)]
    for location in {str(bare), str(bare.resolve()), str(docs), str(docs.resolve())}:
        for text in told:
            assert location not in text


# --- REQ-183 -----------------------------------------------------------------------------------------------------------

def test_req183_a_delegated_session_writes_a_manifest_that_is_stored(workdir, project_root, tmp_path):
    write_context_policy(project_root, {"service": SERVICE, "stores": [{"name": "traces", "kind": "repo_folder", "access": "read_write"}]})
    _assert_default_role(project_root)
    claimed = {"written_by": {"run_id": "made-up-run", "agent_id": "made-up-agent"},
               "written_at": "2000-01-01T00:00:00+00:00"}
    manifest = {**_valid_manifest(), **claimed}
    env = fake_claude_env(tmp_path, {
        0: [DELEGATE],
        1: [{"tool": "context_write", "args": {"store": "traces", "kind": "manifest", "data": manifest}},
            {"tool": "context_write", "args": {"store": "traces", "kind": "note", "id": "notes/order-pays.json",
                                               "data": _valid_note()}}],
    })

    done = run_bbtg(env, workdir, project_root)

    run_id = run_id_of(done)
    writes = tool_calls(workdir, "context_write")
    assert len(writes) == 2 and {row["depth"] for row in writes} == {1}
    writer = writes[0]["agent_id"]
    for row in writes:
        answer = _answer(row)
        assert answer["written"] is True and answer["revision"], answer
    stored = json.loads((workdir / ".bbtg/manifest.json").read_text(encoding="utf-8"))
    assert stored["written_by"] == {"run_id": run_id, "agent_id": writer}   # the code's, not the agent's
    record = json.loads((workdir / ".bbtg/runs" / f"{run_id}.json").read_text(encoding="utf-8"))
    written_at = datetime.fromisoformat(stored["written_at"])
    assert datetime.fromisoformat(record["started_at"]) <= written_at <= datetime.fromisoformat(record["ended_at"])
    for key in ("format", "format_version", "service", "targets", "protection"):
        assert stored[key] == manifest[key]
    note = json.loads((workdir / ".bbtg/notes/order-pays.json").read_text(encoding="utf-8"))
    assert {key: note[key] for key in _valid_note()} == _valid_note()


def test_req193_without_a_service_in_the_policy_the_target_folders_name_is_the_service(workdir, project_root, tmp_path):
    write_context_policy(project_root, {"stores": [{"name": "traces", "kind": "repo_folder", "access": "read_write"}]})
    _assert_default_role(project_root)
    named = {**_valid_manifest(), "service": workdir.name}
    env = fake_claude_env(tmp_path, {
        0: [DELEGATE],
        1: [{"tool": "context_write", "args": {"store": "traces", "kind": "manifest", "data": _valid_manifest()}},
            {"tool": "context_write", "args": {"store": "traces", "kind": "manifest", "data": named}}],
    })

    done = run_bbtg(env, workdir, project_root)

    run_id_of(done)
    refused, stored = tool_calls(workdir, "context_write")
    assert _answer(refused)["written"] is False and _answer(refused)["errors"][0]["at"] == "service", refused
    assert _answer(stored)["written"] is True, stored
    assert json.loads((workdir / ".bbtg/manifest.json").read_text(encoding="utf-8"))["service"] == workdir.name
    main = [entry for entry in seen_by_fakes(env) if entry["depth"] == 0]
    assert any(f"context.service): {workdir.name}" in entry["system_prompt"] + entry["message"] for entry in main)


# --- REQ-184 -----------------------------------------------------------------------------------------------------------

def test_req184_a_manifest_off_the_format_is_refused_and_not_stored(workdir, project_root, tmp_path):
    write_context_policy(project_root, {"service": SERVICE, "stores": [{"name": "traces", "kind": "repo_folder", "access": "read_write"}]})
    _assert_default_role(project_root)
    manifest = _valid_manifest()
    manifest["protection"] = {**manifest["protection"], "x": "모르는 키"}
    # two delegated sessions, each makes the same refused write: the count is kept per (store, id) across sessions
    env = fake_claude_env(tmp_path, {
        0: [DELEGATE, DELEGATE],
        1: [{"tool": "context_write", "args": {"store": "traces", "kind": "manifest", "data": manifest}}],
    })

    done = run_bbtg(env, workdir, project_root)

    run_id_of(done)
    writes = tool_calls(workdir, "context_write")
    assert len(writes) == 2 and {row["depth"] for row in writes} == {1}
    assert writes[0]["agent_id"] != writes[1]["agent_id"]
    for count, row in enumerate(writes, start=1):
        answer = _answer(row)
        assert answer["written"] is False, answer
        assert answer["errors"][0]["at"] == "protection.x" and answer["errors"][0]["problem"], answer
        assert answer["rejections_for_item"] == count, answer
    assert not (workdir / ".bbtg/manifest.json").exists()
    assert not (workdir / ".bbtg/notes").exists()


# --- REQ-193 (first criterion) -------------------------------------------------------------------------------------

def test_req193_a_write_to_a_git_repo_store_lands_as_one_commit(workdir, project_root, tmp_path):
    bare = bare_repo(tmp_path)
    write_context_policy(project_root, {
        "service": SERVICE,
        "stores": [{"name": "shared", "kind": "git_repo", "location": str(bare), "branch": "main",
                    "access": "read_write"}],
    })
    _assert_default_role(project_root)
    before = commit_count(bare)
    env = fake_claude_env(tmp_path, {
        0: [DELEGATE],
        1: [{"tool": "context_write", "args": {"store": "shared", "kind": "manifest", "data": _valid_manifest()}}],
    })

    done = run_bbtg(env, workdir, project_root)

    run_id = run_id_of(done)
    [row] = tool_calls(workdir, "context_write")
    answer = _answer(row)
    assert row["depth"] == 1 and answer["written"] is True, answer
    assert commit_count(bare) == before + 1
    shown = subprocess.run(["git", "--git-dir", str(bare), "show", f"main:{SERVICE}/manifest.json"], check=True,
                           capture_output=True, text=True).stdout
    stored = json.loads(shown)
    assert stored["written_by"]["run_id"] == run_id
    for key in ("format", "format_version", "service", "targets", "protection"):
        assert stored[key] == _valid_manifest()[key]
    # the run's copy of the store is gone, and none was ever put into the working folder
    state_dir = project_root / ".run-state" / run_id
    assert _git_copies(state_dir) == []
    assert _git_copies(workdir, own=workdir / ".git") == []
    for root in (state_dir, workdir):
        assert list(root.rglob(f"{SERVICE}/manifest.json")) == []


# --- REQ-199 (first and second criteria) -----------------------------------------------------------------------------

def test_req199_the_run_record_names_its_formats(workdir, project_root, tmp_path):
    write_context_policy(project_root, {"stores": [{"name": "traces", "kind": "repo_folder", "access": "read_write"}]})
    _assert_default_role(project_root)
    env = fake_claude_env(tmp_path, {0: [{"tool": "context_stores", "args": {}}]})

    done = run_bbtg(env, workdir, project_root)

    run_id = run_id_of(done)
    record = json.loads((workdir / ".bbtg/runs" / f"{run_id}.json").read_text(encoding="utf-8"))
    assert record.get("format") == "bbtg.run", sorted(record)
    assert record.get("format_version") == 1, sorted(record)
    assert record.get("decisions_format") == {"name": "bbtg.decisions", "version": 1}, sorted(record)
    lines = (workdir / ".bbtg/decisions" / f"{run_id}.jsonl").read_text(encoding="utf-8").splitlines()
    assert lines and all("kind" in json.loads(line) for line in lines if line.strip())


# --- REQ-244 -----------------------------------------------------------------------------------------------------------

def test_req244_the_main_agent_reads_a_document_from_a_folder_store(workdir, project_root, tmp_path):
    docs = tmp_path / "docs"
    docs.mkdir()
    body = "POST /orders takes an order and answers 201 with its id."   # ASCII: length and SHA-256 need no encoding
    (docs / "design.md").write_text(body, encoding="utf-8")
    write_context_policy(project_root, {
        "stores": [{"name": "docs", "kind": "folder", "location": str(docs), "access": "read_only"}],
    })
    _assert_default_role(project_root)
    env = fake_claude_env(tmp_path, {0: [{"tool": "context_list", "args": {"store": "docs"}},
                                         {"tool": "context_read", "args": {"store": "docs", "id": "design.md"}}]})

    done = run_bbtg(env, workdir, project_root)

    run_id_of(done)
    [listed] = tool_calls(workdir, "context_list")
    [read] = tool_calls(workdir, "context_read")
    assert listed["depth"] == 0 and read["depth"] == 0
    assert "design.md" in [item["id"] for item in _answer(listed)["items"]]
    answer = _answer(read)
    assert answer["store"] == "docs" and answer["id"] == "design.md", answer
    assert answer["length"] == len(body), answer
    assert answer["sha256"] == hashlib.sha256(body.encode("utf-8")).hexdigest(), answer
    assert body in done.stdout   # the body itself reached the agent, whose final text the run prints
    # no session was handed out
    assert tool_calls(workdir, "delegate") == []
    assert {row["depth"] for row in decision_rows(workdir) if row.get("kind") == "session"} == {0}
