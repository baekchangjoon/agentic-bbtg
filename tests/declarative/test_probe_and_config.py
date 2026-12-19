"""Task 4: the build environment's ``probe``, the ``declarative.*`` settings and
the ``guard-calls`` run artifact (REQ-008, REQ-011, REQ-017, REQ-027)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from agentic_bbtg import gates, pipeline, schemas
from agentic_bbtg.config.load import load_config, load_defaults
from agentic_bbtg.declarative import probe as probe_mod
from agentic_bbtg.declarative.probe import ProbeError, ProbeResponse
from agentic_bbtg.gitstore import RefStore
from agentic_bbtg.progress import RunArtifacts

BASE = "http://sut:8080"


class FakeCurl:
    """Build-runner double for one ``curl`` call: writes ``payload`` to the ``-o``
    file under the build root, like curl in the build container does."""

    def __init__(self, root: Path, payload: bytes | None = b"", returncode: int = 0,
                 output: str = "", timed_out: bool = False):
        self.root = root
        self.payload = payload
        self.result = gates.BuildResult(returncode, output, 0.1, timed_out)
        self.calls: list[tuple[list[str], float]] = []

    def run(self, command, timeout):
        self.calls.append((list(command), timeout))
        if self.payload is not None:
            (self.root / command[command.index("-o") + 1]).write_bytes(self.payload)
        return self.result


def _probe(runner, root, method="GET", path="/owners/1", headers=None, timeout=10):
    return probe_mod.run_probe(runner, root, BASE, method, path, headers or {}, timeout)


# ------------------------------------------------------------------- parsing
def test_probe_parses_status_headers_body(tmp_path):
    raw = b'HTTP/1.1 404 \r\nContent-Type: application/json\r\n\r\n{"a":1}'
    runner = FakeCurl(tmp_path, raw)
    res = _probe(runner, tmp_path)
    assert res == ProbeResponse(404, {"content-type": "application/json"}, '{"a":1}')
    assert probe_mod.parse_http_response(raw.decode()) == res  # text works too


@pytest.mark.parametrize("raw, status, headers, body", [
    (b"HTTP/2 200 \r\ncontent-type: text/plain\r\n\r\nok", 200, {"content-type": "text/plain"}, "ok"),
    (b"HTTP/1.1 200 OK\nX-A: 1\n\nline", 200, {"x-a": "1"}, "line"),
    (b"HTTP/1.1 204 No Content\r\nX-A: 1\r\n\r\n", 204, {"x-a": "1"}, ""),
    (b"HTTP/1.1 204 No Content\r\nX-A: 1\r\n", 204, {"x-a": "1"}, ""),
    (b"HTTP/1.1 200 OK\r\n\r\n", 200, {}, ""),
    (b"HTTP/1.1 200 OK\r\nA: 1\r\n\r\nfirst\r\n\r\nsecond\n\nthird", 200, {"a": "1"},
     "first\r\n\r\nsecond\n\nthird"),
    (b"HTTP/1.1 100 Continue\r\n\r\nHTTP/1.1 201 Created\r\nLocation: /x\r\n\r\n{}", 201,
     {"location": "/x"}, "{}"),
    (b"HTTP/1.1 100 Continue\n\nHTTP/1.1 103 Early Hints\nLink: </a>\n\nHTTP/2 200 \nb: 2\n\nx",
     200, {"b": "2"}, "x"),
    (b"HTTP/1.1 200 OK\r\nSet-Cookie: a=1\r\nSet-Cookie: b=2\r\nX: y: z\r\n\r\n", 200,
     {"set-cookie": "a=1, b=2", "x": "y: z"}, ""),
    (b"HTTP/1.1 200 OK\r\nA: 1\r\n\r\nHTTP/1.1 500 not a header block\r\n\r\nbody", 200,
     {"a": "1"}, "HTTP/1.1 500 not a header block\r\n\r\nbody"),
    ("HTTP/1.1 200 OK\r\n\r\n한글 \ud55c".encode(), 200, {}, "한글 한"),
    (b"HTTP/1.1 200 OK\r\n\r\n\xff\xfe", 200, {}, "\ufffd\ufffd"),
])
def test_parse_http_response_variants(raw, status, headers, body):
    assert probe_mod.parse_http_response(raw) == ProbeResponse(status, headers, body)


@pytest.mark.parametrize("raw", [b"", b"curl: (7) Failed to connect", b"HTTP/1.1 abc\r\n\r\n",
                                 b"\r\n\r\nHTTP/1.1 200 OK\r\n\r\n", b"HTTP/1.1 99 x\r\n\r\n"])
def test_parse_http_response_rejects_non_http(raw):
    with pytest.raises(ProbeError):
        probe_mod.parse_http_response(raw)


def test_body_over_the_cap_keeps_status_and_the_first_chars(tmp_path):
    body = "".join(f"{i:07d}\n" for i in range(5000))  # 40000 chars
    raw = b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\n\r\n" + body.encode()
    res = _probe(FakeCurl(tmp_path, raw), tmp_path)
    assert res.status == 200
    assert res.headers == {"content-type": "text/plain"}
    assert res.body == body[:probe_mod.MAX_BODY_CHARS]
    assert len(res.body) == 4000


def test_response_over_the_read_cap_is_cut_not_loaded(tmp_path):
    raw = b"HTTP/1.1 200 OK\r\n\r\n" + b"x" * (probe_mod.MAX_READ_BYTES * 3)
    res = _probe(FakeCurl(tmp_path, raw), tmp_path)
    assert (res.status, res.body) == (200, "x" * 4000)


def test_max_filesize_exit_still_returns_what_was_captured(tmp_path):
    raw = b"HTTP/1.1 200 OK\r\nContent-Length: 99999999\r\n\r\n"
    res = _probe(FakeCurl(tmp_path, raw, returncode=63, output="curl: (63) too big"), tmp_path)
    assert (res.status, res.body) == (200, "")


# ------------------------------------------------------------------ failures
def test_probe_reports_connection_failure(tmp_path):
    runner = FakeCurl(tmp_path, None, returncode=7,
                      output="curl: (7) Failed to connect to sut port 8080")
    with pytest.raises(ProbeError, match="Failed to connect"):
        _probe(runner, tmp_path)


@pytest.mark.parametrize("kw", [
    {"payload": b"HTTP/1.1 200 OK\r\n\r\npartial", "returncode": 28, "output": "curl: (28) timed out"},
    {"payload": None, "returncode": -1, "output": "docker exec timed out", "timed_out": True},
    {"payload": None, "returncode": 0},
    {"payload": b"not http", "returncode": 0},
])
def test_probe_failures_raise_probe_error_and_leave_no_file(tmp_path, kw):
    with pytest.raises(ProbeError):
        _probe(FakeCurl(tmp_path, **kw), tmp_path)
    assert list(tmp_path.iterdir()) == []


def test_probe_does_not_follow_a_symlink_at_the_output_name(tmp_path):
    secret = tmp_path / "secret"
    secret.write_bytes(b"HTTP/1.1 200 OK\r\n\r\ntop secret")

    class Planting(FakeCurl):
        def run(self, command, timeout):
            (self.root / command[command.index("-o") + 1]).symlink_to(secret)
            return self.result

    with pytest.raises(ProbeError):
        _probe(Planting(tmp_path, None), tmp_path)
    assert secret.exists() and sorted(p.name for p in tmp_path.iterdir()) == ["secret"]


# ---------------------------------------------------------------- the command
def test_probe_runs_one_curl_built_from_parts(tmp_path):
    runner = FakeCurl(tmp_path, b"HTTP/1.1 200 OK\r\n\r\n")
    _probe(runner, tmp_path, path="/stats/owners/{ownerId}/pets?x=[1]&y=a%20b",
           headers={"Accept": "application/json", "X-Request-Id": ""}, timeout=7)
    ((argv, timeout),) = runner.calls
    name = argv[argv.index("-o") + 1]
    assert "/" not in name and name.startswith(".probe-")
    assert argv == ["curl", "-sS", "-i", "--globoff", "--noproxy", "*", "--max-time", "7",
                    "--max-filesize", str(probe_mod.MAX_FILE_BYTES), "-o", name, "-X", "GET",
                    "-H", "Accept: application/json", "-H", "X-Request-Id;",
                    "http://sut:8080/stats/owners/{ownerId}/pets?x=[1]&y=a%20b"]
    assert timeout > 7
    assert list(tmp_path.iterdir()) == []  # the capture file is removed


def test_head_uses_curls_head_mode(tmp_path):
    runner = FakeCurl(tmp_path, b"HTTP/1.1 200 OK\r\nContent-Length: 12\r\n\r\n")
    res = _probe(runner, tmp_path, method="HEAD", timeout=2.5)
    argv = runner.calls[0][0]
    assert "--head" in argv and "-X" not in argv
    assert argv[argv.index("--max-time") + 1] == "2.5"
    assert res == ProbeResponse(200, {"content-length": "12"}, "")


@pytest.mark.parametrize("kw", [
    {"method": "POST"}, {"method": "get"}, {"method": "GET -X DELETE"}, {"method": None},
    {"path": ""}, {"path": "owners"}, {"path": "//evil.example/x"}, {"path": "http://evil/x"},
    {"path": "/a b"}, {"path": "/a\tb"}, {"path": "/a\r\nHost: evil"}, {"path": "/a\x00"},
    {"path": "/a\u00a0b"}, {"path": "/a\\b"}, {"path": None}, {"path": "/\x7f"},
    {"headers": {"Accept": "1\r\nX-B: 2"}}, {"headers": {"Accept": "1\n"}},
    {"headers": {"Accept\r\nB": "1"}}, {"headers": {"Accept ": "1"}}, {"headers": {" Accept": "1"}},
    {"headers": {"X A": "1"}}, {"headers": {"": "1"}}, {"headers": {"@file": "1"}},
    {"headers": {"Accept": 1}}, {"headers": {"Accept": "a\x00b"}}, {"headers": ["Accept: 1"]},
    {"headers": {"Accept:": "1"}}, {"headers": {7: "1"}},
    {"timeout": 0}, {"timeout": -1}, {"timeout": float("inf")}, {"timeout": float("nan")},
    {"timeout": "10"}, {"timeout": True},
])
def test_bad_parts_raise_value_error_before_any_command(tmp_path, kw):
    runner = FakeCurl(tmp_path, b"HTTP/1.1 200 OK\r\n\r\n")
    with pytest.raises(ValueError):
        _probe(runner, tmp_path, **kw)
    assert runner.calls == [] and list(tmp_path.iterdir()) == []


DENIED_HEADERS = ["X-HTTP-Method-Override", "X-HTTP-Method", "X-Method-Override", "Host",
                  "Content-Length", "Transfer-Encoding", "Content-Type", "X-Foo",
                  "x-http-method-override", "HOST", "Connection", "Forwarded", "X-Forwarded-For"]


@pytest.mark.parametrize("name", DENIED_HEADERS)
def test_header_outside_the_allowlist_is_refused_before_any_command(tmp_path, name):
    runner = FakeCurl(tmp_path, b"HTTP/1.1 200 OK\r\n\r\n")
    with pytest.raises(ValueError, match=name):  # the message names the header
        _probe(runner, tmp_path, headers={"Accept": "*/*", name: "DELETE"})
    with pytest.raises(ValueError, match=name):
        probe_mod.check_request("GET", "/owners", {name: "1"}, 10)
    assert runner.calls == [] and list(tmp_path.iterdir()) == []


def test_allowed_headers_pass_in_any_case(tmp_path):
    assert probe_mod.ALLOWED_HEADERS == (
        "accept", "accept-language", "accept-encoding", "authorization", "cookie", "if-none-match",
        "if-modified-since", "user-agent", "x-request-id", "x-correlation-id", "x-api-key")
    mixed = {"ACCEPT": "application/json", "Accept-Language": "ko", "accept-encoding": "gzip",
             "AuthoriZation": "Bearer x", "cOOKIE": "a=1", "If-None-Match": '"v1"',
             "IF-MODIFIED-SINCE": "Sat, 19 Dec 2026 00:00:00 GMT", "User-Agent": "probe",
             "X-Request-ID": "r1", "x-Correlation-Id": "c1", "X-API-Key": "k"}
    assert sorted(name.lower() for name in mixed) == sorted(probe_mod.ALLOWED_HEADERS)
    runner = FakeCurl(tmp_path, b"HTTP/1.1 200 OK\r\n\r\n")
    assert _probe(runner, tmp_path, headers=mixed).status == 200
    argv = runner.calls[0][0]
    sent = [argv[index + 1] for index, part in enumerate(argv) if part == "-H"]
    assert sent == [f"{name}: {value}" for name, value in mixed.items()]  # as written, in order


@pytest.mark.parametrize("headers", [
    {"Accept": "a", "accept": "b"}, {"X-Api-Key": "1", "x-api-key": "2", "Cookie": "c"},
    {"COOKIE": "a=1", "Cookie": "b=2"},
])
def test_header_names_differing_only_by_case_are_refused(tmp_path, headers):
    runner = FakeCurl(tmp_path, b"HTTP/1.1 200 OK\r\n\r\n")
    with pytest.raises(ValueError, match="more than once"):
        _probe(runner, tmp_path, headers=headers)
    assert runner.calls == []


@pytest.mark.parametrize("path", [
    "/owners?_method=DELETE", "/owners?a=1&_METHOD=put", "/owners?%5Fmethod=delete",
    "/owners?%5fMethod=delete", "/owners?_method", "/owners?a=1;_method=DELETE",
    "/owners?_%6Dethod=PUT", "/owners?a=1&&_method=PATCH#top", "/owners?x=?&_method=DELETE",
    # any parameter whose name contains "method", however it is written (D-36)
    "/owners?.method=DELETE", "/owners?_method[x]=PUT", "/owners?%255Fmethod=delete",
    "/owners?X-HTTP-Method-Override=PUT", "/owners?httpMethod=delete", "/owners?my_method=1",
    "/owners?method=DELETE", "/owners?%256Dethod=PUT", "/owners?%25256Dethod=PUT",
    "/owners?a=1&x-http-METHOD-override=PUT", "/owners?_method%3DDELETE", "/owners?+_method+=PUT",
])
def test_req035_method_override_in_the_query_is_refused(tmp_path, path):
    runner = FakeCurl(tmp_path, b"HTTP/1.1 200 OK\r\n\r\n")
    with pytest.raises(ValueError, match="'method'"):
        _probe(runner, tmp_path, path=path)
    assert runner.calls == [] and list(tmp_path.iterdir()) == []


def test_req035_parameter_name_encoded_too_deeply_is_refused(tmp_path):
    """Three rounds of decoding are tried; a name that still changes after that
    is refused rather than guessed at."""
    runner = FakeCurl(tmp_path, b"HTTP/1.1 200 OK\r\n\r\n")
    with pytest.raises(ValueError, match="encoded"):
        _probe(runner, tmp_path, path="/owners?%2525256Dethod=PUT")
    assert runner.calls == []


@pytest.mark.parametrize("path", [
    "/owners?lastName=Davis&page=2", "/owners?x=_method", "/owners?q=method",
    "/owners/_method", "/owners/method", "/owners?a=%5Fmethod", "/owners#_method=DELETE",
    "/owners?bad=%zz&c=%", "/owners?", "/owners?q=X-HTTP-Method-Override",
])
def test_req035_ordinary_query_passes(tmp_path, path):
    runner = FakeCurl(tmp_path, b"HTTP/1.1 200 OK\r\n\r\n")
    assert _probe(runner, tmp_path, path=path).status == 200
    assert runner.calls[0][0][-1] == BASE + path


def test_probe_tool_schema_carries_the_header_allowlist():
    from jsonschema import Draft202012Validator

    from agentic_bbtg.declarative.policy import TOOL_ARGUMENTS

    schema = TOOL_ARGUMENTS["probe-sut"][0]["headers"]
    for name in probe_mod.ALLOWED_HEADERS:
        assert name in schema["description"]
    validator = Draft202012Validator(schema)
    for name in (*probe_mod.ALLOWED_HEADERS, "ACCEPT", "X-Api-Key", "If-None-Match"):
        assert validator.is_valid({name: "x"}), name
    for name in (*DENIED_HEADERS, "Accept ", "xAccept", "Accept\n", "accept-languagex", ""):
        assert not validator.is_valid({name: "x"}), name
    assert schema["maxProperties"] == 20
    assert schema["additionalProperties"] == {"type": "string", "maxLength": 1024}
    # the query rule is told to the agent where it writes the path
    assert "contains 'method'" in TOOL_ARGUMENTS["probe-sut"][0]["path"]["description"]


@pytest.mark.parametrize("base", ["http://sut", "https://sut:8080", "http://sut:8080/",
                                  "http://sut:8080 -o x", "sut:8080", "http://a@sut:1"])
def test_bad_base_url_is_refused(tmp_path, base):
    runner = FakeCurl(tmp_path, b"HTTP/1.1 200 OK\r\n\r\n")
    with pytest.raises(ValueError):
        probe_mod.run_probe(runner, tmp_path, base, "GET", "/", {}, 5)
    assert runner.calls == []


# --------------------------------------------------------- ContainerBuild.probe
def _container_build(tmp_path, runner, problem=None, port=9090):
    build = pipeline.ContainerBuild.__new__(pipeline.ContainerBuild)  # no docker
    build.workdir = tmp_path
    build.runner = runner
    build.generation_problem = problem
    build.settings = SimpleNamespace(sut=SimpleNamespace(port=port))
    return build


def test_container_build_probes_the_sut_alias(tmp_path):
    runner = FakeCurl(tmp_path, b'HTTP/1.1 200 \r\nContent-Type: application/json\r\n\r\n[]')
    build = _container_build(tmp_path, runner)
    res = build.probe("GET", "/owners", {"Accept": "application/json"}, 10)
    assert res == ProbeResponse(200, {"content-type": "application/json"}, "[]")
    assert runner.calls[0][0][-1] == "http://sut:9090/owners"


def test_container_build_without_services_cannot_probe(tmp_path):
    runner = FakeCurl(tmp_path, b"HTTP/1.1 200 OK\r\n\r\n")
    build = _container_build(tmp_path, runner, problem="containers.sut.image is not set")
    with pytest.raises(ValueError):
        build.probe("POST", "/owners", {}, 10)
    with pytest.raises(ProbeError, match="containers.sut.image"):
        build.probe("GET", "/owners", {}, 10)
    assert runner.calls == []


def test_pipeline_exports_the_probe_types():
    assert pipeline.ProbeResponse is ProbeResponse and pipeline.ProbeError is ProbeError
    assert "probe" in vars(pipeline.BuildEnvironment)
    assert not issubclass(ProbeError, ValueError)


# ------------------------------------------------------------- test doubles
def test_fake_build_probe_returns_configured_response(tmp_path):
    from test_pipeline import FakeBuild

    build = FakeBuild(tmp_path)
    assert build.probe("GET", "/x", {"A": "b"}, 10) == ProbeResponse(200, {}, "")
    build.probe_response = ProbeResponse(404, {"x": "y"}, "nope")
    assert build.probe("HEAD", "/y", {}, 3) == ProbeResponse(404, {"x": "y"}, "nope")
    assert build.probes == [("GET", "/x", {"A": "b"}, 10), ("HEAD", "/y", {}, 3)]
    assert build.runner.calls == []  # never through the Maven double


def test_e2e_build_probe_returns_configured_response(tmp_path):
    from e2e.harness.entry import E2EBuild

    build = E2EBuild(tmp_path)
    assert build.probe("GET", "/x", {}, 10) == ProbeResponse(200, {}, "")
    build.probe_response = ProbeResponse(500, {}, "boom")
    assert build.probe("GET", "/x", {}, 10) == ProbeResponse(500, {}, "boom")
    assert build.probes == [("GET", "/x", {}, 10), ("GET", "/x", {}, 10)]


# -------------------------------------------------------------------- config
DECLARATIVE_DEFAULTS = {"probes_per_target": 5, "tool_calls_per_run": 80,
                        "session_timeout_sec": 1500, "probe_timeout_sec": 10}


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", "-c", "user.name=test", "-c", "user.email=test@example.com", *args],
                   cwd=cwd, check=True, capture_output=True, text=True)


def _load(tmp_path: Path, *, org=None, repo=None, env=None, args=None):
    org_path = tmp_path / "org-policy.yaml"
    org_path.write_text(yaml.safe_dump(org or {}))
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    (root / "README").write_text("x\n")
    if repo is not None:
        (root / "agentic-bbtg.yaml").write_text(yaml.safe_dump(repo))
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "init")
    return load_config(org_policy=org_path, repo_root=root, default_branch="main",
                       env=env or {}, args=args or {}, pr_head=None)


def test_declarative_defaults_load(tmp_path):
    assert load_defaults()["declarative"] == DECLARATIVE_DEFAULTS
    cfg = _load(tmp_path)
    assert cfg.values["declarative"] == DECLARATIVE_DEFAULTS
    assert cfg.changes == []


def test_repo_config_cannot_raise_declarative_limits(tmp_path):
    cfg = _load(tmp_path, repo={"declarative": {"tool_calls_per_run": 500}})
    assert cfg.values["declarative"] == DECLARATIVE_DEFAULTS
    (change,) = cfg.changes
    assert (change.layer, change.key, change.value, change.action, change.reason, change.policy) \
        == ("repo", "declarative.tool_calls_per_run", 500, "ignored", "not-overridable", 80)


@pytest.mark.parametrize("key", sorted(DECLARATIVE_DEFAULTS))
def test_only_the_org_policy_changes_declarative_settings(tmp_path, key):
    env_name = f"AGENTIC_BBTG__DECLARATIVE__{key.upper()}"
    cfg = _load(tmp_path, org={"declarative": {key: 3}}, repo={"declarative": {key: 1}},
                env={env_name: "2"}, args={f"declarative.{key}": 9999})
    assert cfg.values["declarative"] == {**DECLARATIVE_DEFAULTS, key: 3}
    assert sorted((c.layer, c.action, c.reason) for c in cfg.changes) == [
        (layer, "ignored", "not-overridable") for layer in ("args", "env", "repo")]


@pytest.mark.parametrize("section", [
    {"tool_calls_per_run": 0}, {"session_timeout_sec": 0}, {"probe_timeout_sec": 0},
    {"probes_per_target": -1}, {"tool_calls_per_run": "80"}, {"probe_timeout_sec": 1.5},
    {"runs_per_target": 3},
])
def test_org_policy_with_bad_declarative_values_stops_the_load(tmp_path, section):
    with pytest.raises(schemas.SchemaError):
        _load(tmp_path, org={"declarative": section})


def test_unknown_declarative_key_in_the_repo_file_is_dropped(tmp_path):
    cfg = _load(tmp_path, repo={"declarative": {"runs_per_target": 99}})
    assert cfg.values["declarative"] == DECLARATIVE_DEFAULTS
    assert [(c.key, c.reason) for c in cfg.changes] == [
        ("declarative.runs_per_target", "unknown-key")]


# --------------------------------------------------------- guard-calls artifact
CALLS = [
    {"ts": "2026-12-20T10:00:00+09:00", "tool": "probe-sut",
     "target": "GET /stats/owners/{ownerId}/pets", "reason": "see the 404 body",
     "alternatives": "read the controller", "outcome": "ok",
     "detail": {"status": 404, "body": "{}"}, "rejection": None},
    {"ts": "2026-12-20T10:00:01+09:00", "tool": "run", "target": None, "reason": None,
     "alternatives": None, "outcome": "rejected", "detail": None,
     "rejection": "reason is required"},
]


def _artifacts(remote: str, tmp_path: Path, name: str = "a") -> RunArtifacts:
    store = RefStore(remote, "agentic-bbtg/records", tmp_path / f"w-{name}", jitter_ms=5)
    return RunArtifacts(store, "run-1", buffer_dir=tmp_path / f"buf-{name}")


def test_guard_calls_artifact_round_trips(bare_remote, tmp_path):
    doc = {"run_id": "run-1", "calls": CALLS}
    arts = _artifacts(bare_remote, tmp_path)
    assert arts.read_json("guard-calls") is None
    assert arts.write_json("guard-calls", doc) == "runs/run-1/guard-calls.json"
    assert arts.read_json("guard-calls") == doc
    assert _artifacts(bare_remote, tmp_path, "b").read_json("guard-calls")["calls"] == CALLS
    raw = arts.store.read().files["runs/run-1/guard-calls.json"]
    assert json.loads(raw) == doc


@pytest.mark.parametrize("bad", [
    {"run_id": "run-1"},
    {"run_id": "run-1", "calls": [{k: v for k, v in CALLS[0].items() if k != "rejection"}]},
    {"run_id": "run-1", "calls": [{**CALLS[0], "body": "x"}]},
    {"run_id": "run-1", "calls": [{**CALLS[0], "tool": ""}]},
    {"run_id": "run-1", "calls": [{**CALLS[0], "outcome": 1}]},
    {"run_id": "run-1", "calls": [{**CALLS[0], "alternatives": ["read the controller"]}]},
    {"run_id": "run-1", "calls": CALLS, "extra": 1},
    {"run_id": "", "calls": []},
])
def test_guard_calls_outside_the_schema_are_not_written(bare_remote, tmp_path, bad):
    arts = _artifacts(bare_remote, tmp_path)
    with pytest.raises(schemas.SchemaError):
        arts.write_json("guard-calls", bad)
    assert arts.read_json("guard-calls") is None


def test_read_json_checks_name_and_stored_shape(bare_remote, tmp_path):
    arts = _artifacts(bare_remote, tmp_path)
    for name in ("backlog", "../plan", "guard-calls.json", ""):
        with pytest.raises(ValueError):
            arts.read_json(name)
    arts.write_json("gates", {"run_id": "run-1", "targets": []})
    assert arts.read_json("gates") == {"run_id": "run-1", "targets": []}
    arts.store.update(lambda snap: {"runs/run-1/guard-calls.json": b'{"run_id": "run-1"}'},
                      message="x")
    with pytest.raises(schemas.SchemaError):
        arts.read_json("guard-calls")
