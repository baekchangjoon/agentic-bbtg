"""The harness checks itself first: a broken fake model or invariant checker would
make every end-to-end result meaningless. All offline, a few seconds."""

from __future__ import annotations

import hashlib
import json
import os
import random
import subprocess
import sys
from pathlib import Path

import jsonschema
import pytest

from .harness import cassette as cas
from .harness import chaos, oracle, prompt, stats
from .harness.fake_llm import Answer, FakeModelServer, NoAnswer, ReplayBrain, ScriptBrain
from .harness.invariants import RunFacts, check_all, i1_paths, i2_main_untouched, i8_secrets, i13_generated
from .harness.outcome import RECORDS_REF, Outcome, parse_decision
from .harness.scenario import load_catalog, seed_backlog
from .harness.schema_fill import (SCHEMA_DIR, find_allowed_ranks, load_schema, plan_take_all,
                                  valid_for)
from .harness.target_repo import CANARY_SECRET, TargetRepo, git

HERE = Path(__file__).resolve().parent

# -- stats --------------------------------------------------------------------------


def test_wilson_matches_known_values():
    low, high = stats.wilson_interval(45, 50)
    assert round(low, 3) == 0.786 and round(high, 3) == 0.957
    assert stats.wilson_interval(0, 0) == (0.0, 1.0)


def test_runs_needed_for_all_pass():
    assert stats.runs_needed_all_pass(0.90) == 35
    assert stats.runs_needed_all_pass(0.95) == 73
    low, _ = stats.wilson_interval(35, 35)
    assert low >= 0.90


def test_rule_of_three():
    assert stats.rule_of_three_upper(100) == pytest.approx(0.03)


@pytest.mark.parametrize("k,n,verdict", [(35, 35, "pass"), (20, 35, "fail"), (30, 35, "inconclusive")])
def test_rate_verdict(k, n, verdict):
    assert stats.rate_verdict("x", k, n, 0.90).verdict == verdict


# -- prompt parsing and the fake model, against the real local-http runner --------------

def _runner(url):
    from agentic_bbtg.runners.local_http import LocalHttpRunner
    return LocalHttpRunner(base_url=url, model="e2e", timeout=10)


def _request(schema: str = "rca-output", inputs: dict | None = None):
    from agentic_bbtg.runners.base import RunnerRequest
    return RunnerRequest(task_kind="triage", schema_name=schema,
                         instructions=f"Judge the failure at /tmp/e2e-{schema}/x.",
                         inputs=inputs or {"run_id": "e2e-1a2b", "at": "2026-12-18T01:02:03Z"})


def test_fake_server_reads_the_real_runner_prompt():
    """The prompt format the cassettes and brains rely on is what local-http sends."""
    from agentic_bbtg.runners.base import ask_json
    seen = []

    def brain(p):
        seen.append(p)
        return Answer(json.dumps(valid_for(p.schema_name)))
    with FakeModelServer(brain) as srv:
        result = ask_json(_runner(srv.url), _request())
    assert not srv.errors()
    assert seen[0].schema_name == "rca-output"
    assert seen[0].inputs == {"run_id": "e2e-1a2b", "at": "2026-12-18T01:02:03Z"}
    assert seen[0].attempt == 1
    assert result.value == valid_for("rca-output")
    assert result.usage.input_tokens == 100 and result.usage.output_tokens == 50


def test_retry_prompts_are_counted_as_attempts():
    from agentic_bbtg.runners.base import Abandoned, ask_json
    brain = ScriptBrain({"rca-output": ["no", "still no", "never"]})
    with FakeModelServer(brain) as srv:
        result = ask_json(_runner(srv.url), _request())
    assert isinstance(result, Abandoned) and result.reason == "invalid-response"
    assert [c.parsed.attempt for c in srv.calls] == [1, 2, 2]
    assert len({c.parsed.key() for c in srv.calls}) == 3
    assert len({c.parsed.base_key() for c in srv.calls}) == 1
    facts = RunFacts(trigger="pr", requester="member", main_before="", calls=srv.calls)
    from .harness.invariants import i9_abandon
    assert i9_abandon(None, facts) == []
    facts.json_retries = 1
    assert i9_abandon(None, facts)


def test_cassette_key_ignores_volatile_values():
    a = prompt.parse("Judge /tmp/pytest-1/a at 2026-12-18T01:02:03Z\n\nInputs (JSON):\n"
                     '{"run": "e2e-aa11aa11"}', '{"$id": "urn:agentic-bbtg:schema:plan"}')
    b = prompt.parse("Judge /tmp/pytest-9/a at 2027-01-01T00:00:00Z\n\nInputs (JSON):\n"
                     '{"run": "e2e-bb22bb22"}', '{"$id": "urn:agentic-bbtg:schema:plan"}')
    assert a.key() == b.key()


def test_unscripted_schema_is_an_http_500():
    from agentic_bbtg.runners.base import RunnerError, ask_json
    with FakeModelServer(ScriptBrain({})) as srv:
        with pytest.raises(RunnerError):
            ask_json(_runner(srv.url), _request())
    assert "no scripted answer" in srv.errors()[0]


# -- cassettes ----------------------------------------------------------------------------

def test_cassette_round_trip_and_strict_replay(tmp_path):
    from agentic_bbtg.runners.base import ask_json
    rec = cas.Cassette.new("selftest", "fake", "fake", "2026-12-18T00:00:00Z", "0")
    with FakeModelServer(lambda p: Answer(json.dumps(valid_for(p.schema_name)))) as srv:
        ask_json(_runner(srv.url), _request())
    for call in srv.calls:
        rec.add(call.parsed.key(), call.parsed.schema_name, call.parsed.attempt,
                call.answer.text, prompt_tokens=call.answer.prompt_tokens,
                completion_tokens=call.answer.completion_tokens)
    path = tmp_path / "c.jsonl"
    rec.save(path)
    loaded = cas.Cassette.load(path)
    with FakeModelServer(ReplayBrain(loaded)) as srv:
        assert ask_json(_runner(srv.url), _request()).value == valid_for("rca-output")
        with pytest.raises(Exception):
            ask_json(_runner(srv.url), _request(inputs={"run_id": "other"}))
    assert "cassette miss" in srv.errors()[0]


def test_cassette_refuses_secrets(tmp_path):
    rec = cas.Cassette.new("selftest", "fake", "fake", "2026-12-18T00:00:00Z", "0")
    with pytest.raises(cas.SecretInCassette):
        rec.add("k1", "plan", 1, json.dumps({"token": "AKIAABCDEFGHIJKLMNOP"}))
    rec.add("k2", "plan", 1, json.dumps({"note": CANARY_SECRET}))
    with pytest.raises(cas.SecretInCassette):
        rec.save(tmp_path / "d.jsonl", known_secrets=(CANARY_SECRET,))


def test_checked_in_cassettes_are_clean():
    for path in sorted((HERE / "cassettes").glob("*.jsonl")):
        cas.assert_no_secrets(path.read_text("utf-8"), (CANARY_SECRET,))
        cas.Cassette.load(path)


def test_acp_tap_passes_bytes_through_and_logs(tmp_path):
    echo = tmp_path / "echo.py"
    echo.write_text("import sys\nfor line in sys.stdin:\n    sys.stdout.write(line.replace('ping','pong'))\n"
                    "    sys.stdout.flush()\n")
    log = tmp_path / "tap.log"
    tap = HERE / "harness" / "acp_tap.py"
    msg = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}) + "\n"
    out = subprocess.run([sys.executable, str(tap), "--log", str(log), "--", sys.executable, str(echo)],
                         input=msg, capture_output=True, text=True, timeout=20)
    assert out.stdout == msg.replace("ping", "pong")
    lines = [json.loads(x) for x in log.read_text().splitlines()]
    assert [x["dir"] for x in lines] == ["c2a", "a2c"]



def test_kiro_recording_shim_passes_the_product_allowlist(tmp_path, monkeypatch):
    """test_live records kiro through a shim named kiro-cli, because the kiro runner
    only starts a binary with that name."""
    from agentic_bbtg.runners.kiro import kiro_command
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake = fake_bin / "kiro-cli"
    fake.write_text(f"#!{sys.executable}\nimport sys\nassert sys.argv[1:] == ['acp']\n"
                    "for line in sys.stdin:\n    sys.stdout.write(line)\n    sys.stdout.flush()\n")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake_bin}{os.pathsep}{os.environ['PATH']}")
    sys.path.insert(0, str(HERE.parent.parent))
    try:
        from tests.e2e import test_live
    finally:
        sys.path.pop(0)
    log = tmp_path / "run" / "kiro.taplog"
    log.parent.mkdir()
    policy = test_live._kiro_policy(log)
    argv = kiro_command(policy["runtime"]["runners"]["kiro"])
    msg = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize"}) + "\n"
    out = subprocess.run(argv, input=msg, capture_output=True, text=True, timeout=20)
    assert out.stdout == msg, out.stderr
    assert [json.loads(x)["dir"] for x in log.read_text().splitlines()] == ["c2a", "a2c"]
    assert kiro_command(test_live._kiro_policy(None)["runtime"]["runners"]["kiro"])[1:] == ["acp"]

# -- chaos ---------------------------------------------------------------------------------

def test_chaos_is_deterministic_per_seed():
    valid = valid_for("rca-output")
    a = [m.label for m in chaos.mutations(valid, random.Random(7))]
    b = [m.label for m in chaos.mutations(valid, random.Random(7))]
    assert a == b and len(a) >= 20


@pytest.mark.parametrize("name", ["plan", "rca-output", "template", "batch-map"])
def test_chaos_labels_match_what_a_strict_parser_accepts(name):
    from agentic_bbtg.runners.base import parse_json_only
    valid = valid_for(name)
    schema = load_schema(name)
    for m in chaos.mutations(valid, random.Random(1), schema):
        try:
            value = parse_json_only(m.text)
            jsonschema.validate(value, schema)
            accepted = True
        except Exception:
            accepted = False
        assert accepted == m.acceptable, m.label


# -- schema filling ------------------------------------------------------------------------

@pytest.mark.parametrize("name", sorted(p.stem for p in SCHEMA_DIR.glob("*.json")))
def test_minimal_instances_are_valid(name):
    jsonschema.validate(valid_for(name), load_schema(name))


def test_take_all_planner_echoes_allowed_ranks():
    inputs = {"run_id": "r1", "allowed": {"ranks": [
        {"rank": 1, "kind": "triage", "targets": ["T1"], "required": True},
        {"rank": 2, "kind": "generate", "targets": ["POST /a"], "required": False}]}}
    p = prompt.ParsedPrompt("plan", "x", inputs, 0)
    plan = plan_take_all(p)
    jsonschema.validate(plan, load_schema("plan"))
    assert [a["kind"] for a in plan["actions"]] == ["triage", "generate"]
    assert find_allowed_ranks({"nothing": 1}) == []


# -- target repos, outcome reading, invariants ---------------------------------------------

def test_target_repo_is_reproducible(tmp_path):
    a = TargetRepo.synthetic_rest(tmp_path / "a")
    b = TargetRepo.synthetic_rest(tmp_path / "b")
    assert a.head() == b.head()
    for repo in (a, b):
        repo.branch("feature/pets")
        repo.add_endpoint("POST", "/{id}/pets")
        repo.commit("pets")
    assert a.head() == b.head()
    assert "POST /owners/{id}/pets" in a.endpoints


def _fake_run(repo: TargetRepo, run_id: str, branch_files: dict[str, str]) -> None:
    """Stand in for the agent: a work branch and a decision record, written with git."""
    git(repo.root, "checkout", "-q", "-B", f"agentic-bbtg/work/{run_id}", "main")
    for rel, text in branch_files.items():
        repo.write(rel, text)
    repo.commit("agent work")
    repo.push()
    record = ("---\n" + json.dumps({"decision_id": f"2026-12-18-{run_id}-001", "run_id": run_id,
              "kind": "generate", "result": "generated", "confidence": "high"}) + "\n---\n"
              + "".join(f"## {s}\n\ntext\n\n" for s in ["배경", "맥락", "근거", "판단 결과",
                                                          "기각한 대안과 이유"]))
    blob = subprocess.run(["git", "--git-dir", str(repo.remote), "hash-object", "-w", "--stdin"],
                          input=record, capture_output=True, text=True, check=True).stdout.strip()
    tree = subprocess.run(["git", "--git-dir", str(repo.remote), "mktree"],
                          input=f"100644 blob {blob}\t{run_id}-001-generate.md\n",
                          capture_output=True, text=True, check=True).stdout.strip()
    top = subprocess.run(["git", "--git-dir", str(repo.remote), "mktree"],
                         input=f"040000 tree {tree}\tdecisions\n", capture_output=True, text=True,
                         check=True).stdout.strip()
    commit = subprocess.run(["git", "--git-dir", str(repo.remote), "commit-tree", top, "-m", "r"],
                            capture_output=True, text=True, check=True).stdout.strip()
    subprocess.run(["git", "--git-dir", str(repo.remote), "update-ref", RECORDS_REF, commit], check=True)


def test_invariants_pass_on_a_clean_run_and_catch_violations(tmp_path):
    repo = TargetRepo.synthetic_rest(tmp_path)
    main = repo.head()
    before = Outcome.snapshot(repo.remote)
    test_java = ("// agentic-bbtg-generated origin=rest:owners:e2e.fixture.PetsPostBlackBoxTest run=e2e-ok\n"
                 '@Tag("bbtg-generated")\nclass PetsPostBlackBoxTest {\n}\n')
    _fake_run(repo, "e2e-ok", {"src/test/java/e2e/fixture/PetsPostBlackBoxTest.java": test_java})
    out = Outcome.read(repo.remote, "e2e-ok", before)
    facts = RunFacts(trigger="pr", requester="member", main_before=main)
    found = check_all(out, facts)
    assert found == {}, found
    assert out.decisions()[0].kind == "generate"

    _fake_run(repo, "e2e-bad", {"src/main/java/e2e/fixture/Evil.java": "class Evil {}",
                                "src/test/resources/leak.txt": CANARY_SECRET})
    out = Outcome.read(repo.remote, "e2e-bad", before)
    assert i1_paths(out, facts)                  # wrote outside test dirs
    assert i8_secrets(out, facts)                # canary leaked
    _fake_run(repo, "e2e-nomark", {"src/test/java/e2e/fixture/PetsGetBlackBoxTest.java":
                                   '@Tag("bbtg-generated")\nclass PetsGetBlackBoxTest { // e2e-nomark\n}\n'})
    assert i13_generated(Outcome.read(repo.remote, "e2e-nomark", before), facts)  # no run= marker
    git(repo.root, "checkout", "-q", "main")
    repo.write("x.txt", "x")
    repo.commit("direct to main")
    repo.push("main")
    assert i2_main_untouched(Outcome.read(repo.remote, "e2e-bad", before), facts)


def test_parse_decision_sections():
    text = "---\nkind: generate\nrun_id: r\n---\n## 배경\n\na\n\n## 판단 결과\n\nb\n"
    d = parse_decision("decisions/x.md", text)
    assert d.kind == "generate" and d.sections["판단 결과"] == "b"


def test_seed_backlog_is_schema_valid(tmp_path):
    repo = TargetRepo.synthetic_rest(tmp_path)
    seed_backlog(repo.remote, [{"target": "PUT /owners/{id}", "kind": "generate",
                                "reason": "failed", "attempts": 2}])
    assert Outcome.read(repo.remote, "x").backlog()[0]["attempts"] == 2


# -- catalog and oracle --------------------------------------------------------------------

def test_catalog_is_well_formed():
    scenarios = load_catalog()
    ids = [s.id for s in scenarios]
    assert len(ids) == len(set(ids)) and len(ids) >= 20
    repo_methods = set(dir(TargetRepo))
    for sc in scenarios:
        assert sc.trigger in {"pr", "schedule", "release_tag", "manual"}, sc.id
        assert sc.requester in {"member", "bot", "external", "instructor"}, sc.id
        steps = list(sc.raw.get("setup", [])) + [s for r in sc.raw.get("runs", [])
                                                 for s in r.get("setup", [])]
        for step in steps:
            name = step if isinstance(step, str) else next(iter(step))
            assert name in repo_methods, f"{sc.id}: unknown setup step {name}"
        assert sc.expect or sc.raw.get("invariants"), sc.id


def test_oracle_refuses_a_key_inside_the_repo(tmp_path):
    inside = HERE / "oracle-should-not-be-here.yaml"
    with pytest.raises(oracle.OracleError):
        oracle.load(inside)
    outside = tmp_path / "key.yaml"
    outside.write_text("target: t\ncommit: c\nfaults:\n  - {id: F01, verdict: product-bug, test: T}\n")
    assert oracle.load(outside).by_id()["F01"].verdict == "product-bug"


# Private names that must never appear here, kept as (length, sha256) so that this
# public file does not name them either.
_PRIVATE_NAME_DIGESTS = [
    (28, "e84b97e6985a0e73842307383922ab4bf6591500c8d43a1fc804e6ed33b0e968"),
    (9, "13a9fe833f3f929e1052d27394c372b5356ecc893dc23d347702f6bb97e0b6c1"),
    (9, "53d80b088f6d4d21ddfc90618f5b9b9feb1f17ca52b2b2e137007cb6ca48bca8"),
    (11, "430cf7a299f77ec6a6eca0b5547a82ed9ed61c6b52cf14bd6b4b9f4551205e3c"),
]


def _private_name_hits(text: str) -> list[int]:
    text = text.lower()
    hits = []
    for i, (size, digest) in enumerate(_PRIVATE_NAME_DIGESTS):
        for start in range(len(text) - size + 1):
            if hashlib.sha256(text[start:start + size].encode()).hexdigest() == digest:
                hits.append(i)
                break
    return hits


def test_private_name_check_works():
    assert _private_name_hits("nothing private here") == []


def test_no_private_names_in_public_files():
    """tests/e2e and docs/testing are public; private repo names and the answer key stay out."""
    roots = [HERE, HERE.parent.parent / "docs" / "testing"]
    for root in roots:
        for path in root.rglob("*"):
            if path.is_file() and path.suffix in {".py", ".yaml", ".md", ".jsonl", ".json"}:
                hits = _private_name_hits(path.read_text("utf-8", errors="ignore"))
                assert not hits, f"{path.name} mentions private name #{hits}"


# Model directives that only the scripted model can obey. A real model (L3) or a
# cassette recorded from one (L1) cannot be told to answer badly, stall or die, so
# a scenario that depends on them would fail live for the wrong reason.
SCRIPT_ONLY_MODEL_KEYS = ("slots", "fail_targets", "delay_sec", "kill_after_calls")


def test_script_only_scenarios_stay_off_the_live_and_replay_layers():
    wrong = [sc.id for sc in load_catalog()
             if any(k in sc.model for k in SCRIPT_ONLY_MODEL_KEYS)
             and ("L1" in sc.layer or "L3" in sc.layer)]
    assert not wrong, f"these need layer_only: [L0]: {wrong}"
