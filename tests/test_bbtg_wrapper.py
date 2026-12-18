"""Task 20: run bbtg analysis scripts from an external bbtg checkout.

bbtg is used as an external dependency (``bbtg.home``), never copied into this
repository. The default tests build a tiny fake bbtg tree in ``tmp_path``: the
stand-in script below is written for these tests and only reports what it was
given (argv, cwd, environment) and writes one artifact, like the real tools do,
under ``.bbtg/artifacts/<tool>/``.

Tests marked ``bbtg`` run against a real checkout named by the environment
variable ``AGENTIC_BBTG_BBTG_HOME`` (deselected by default).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from agentic_bbtg import bbtg, schemas
from agentic_bbtg.bbtg import (BbtgError, BbtgRunFailed, BbtgSettings, BbtgTreeModified,
                               TOOLS)
from agentic_bbtg.config import load as config_load
from agentic_bbtg.config.load import load_defaults

VERSION = "1.1.6"

FAKE_TOOL = r'''
import json, os, subprocess, sys, time
args = sys.argv[1:]
tool = os.path.basename(os.path.dirname(os.path.abspath(__file__)))
out = os.path.join(".bbtg", "artifacts", tool)
os.makedirs(out, exist_ok=True)
with open(os.path.join(out, "result.json"), "w") as f:
    json.dump({"tool": tool, "argv": args}, f)
print(json.dumps({"argv": args, "cwd": os.getcwd(), "env": dict(os.environ),
                  "script": os.path.abspath(__file__),
                  "ignore_environment": sys.flags.ignore_environment,
                  "dont_write_bytecode": sys.flags.dont_write_bytecode}))
print("to-stderr", file=sys.stderr)
if "--touch-src" in args:
    open("touched.txt", "w").write("x")
if "--link" in args:
    os.symlink("/etc/hostname", os.path.join(out, "link"))
if "--sleep" in args:
    if "--child" in args:
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
        open(args[args.index("--child") + 1], "w").write(str(p.pid))
    time.sleep(float(args[args.index("--sleep") + 1]))
if "--exit" in args:
    sys.exit(int(args[args.index("--exit") + 1]))
'''


def make_fake_bbtg(root: Path, version: str | None = VERSION) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    if version is not None:
        (root / ".claude-plugin").mkdir(exist_ok=True)
        (root / ".claude-plugin" / "plugin.json").write_text(
            json.dumps({"name": "fake", "version": version, "other": "ignored"}))
    (root / "skills" / "common_lib").mkdir(parents=True, exist_ok=True)
    for tool in TOOLS.values():
        script = root / tool.script
        script.parent.mkdir(parents=True, exist_ok=True)
        script.write_text(FAKE_TOOL)
    return root


@pytest.fixture
def home(tmp_path: Path) -> Path:
    return make_fake_bbtg(tmp_path / "bbtg")


@pytest.fixture
def module(tmp_path: Path) -> Path:
    m = tmp_path / "repo" / "svc"
    (m / "src" / "main" / "java").mkdir(parents=True)
    (m / "src" / "main" / "java" / "A.java").write_text("class A {}\n")
    (m / "pom.xml").write_text("<project/>\n")
    return m


def _settings(home: Path, **kw) -> BbtgSettings:
    cfg = {"bbtg": {"home": str(home), "expected_version": VERSION, **kw}}
    return BbtgSettings.from_config(cfg)


def _run(home, module, out, *args, **kw):
    settings = kw.pop("settings", None) or _settings(home)
    return bbtg.run(kw.pop("tool", "dependency-map"), module, out, list(args),
                    settings=settings, **kw)


def _stdout(manifest_path: Path) -> dict:
    return json.loads((manifest_path.parent / "stdout.txt").read_text().splitlines()[0])


# --- tool table and allow list -------------------------------------------------------


def test_tool_table_is_the_fixed_allowlist():
    assert set(TOOLS) == {"dependency-map", "find-external-calls", "inspect-stack",
                          "inspect-auth", "assess-coverage", "server-coverage",
                          "triage-ci-failures", "troubleshoot-failures"}
    for name, tool in TOOLS.items():
        assert tool.script.startswith("skills/") and tool.script.endswith(".py")
        assert ".." not in tool.script.split("/")
    assert "common_lib" not in TOOLS


@pytest.mark.parametrize("tool", ["common_lib", "generate-tests", "rm", "../x", "", None])
def test_tool_outside_allowlist_is_refused(home, module, tmp_path, tool):
    with pytest.raises(BbtgError, match="not an allowed bbtg tool"):
        bbtg.run(tool, module, tmp_path / "out", [], settings=_settings(home))
    assert not (tmp_path / "out").exists()


# --- argv, cwd, interpreter ----------------------------------------------------------


def test_runs_tool_script_from_module_dir_with_args(home, module, tmp_path):
    mp = _run(home, module, tmp_path / "out", "--file", "src/main/java/A.java")
    seen = _stdout(mp)
    assert seen["argv"] == ["--file", "src/main/java/A.java"]
    assert Path(seen["cwd"]) == module.resolve()
    assert Path(seen["script"]) == (home / TOOLS["dependency-map"].script).resolve()
    assert seen["ignore_environment"] == 1 and seen["dont_write_bytecode"] == 1
    m = bbtg.load_manifest(mp)
    assert m["tool"] == "dependency-map" and m["status"] == "ok" and m["exit_code"] == 0
    assert m["argv"] == ["--file", "src/main/java/A.java"]
    assert m["script"] == TOOLS["dependency-map"].script
    assert (mp.parent / "stderr.txt").read_text().strip() == "to-stderr"


def test_each_tool_runs_its_own_script(home, module, tmp_path):
    for i, name in enumerate(TOOLS):
        args = ["analyze", "reports"] if name == "triage-ci-failures" else []
        mp = bbtg.run(name, module, tmp_path / f"out{i}", args, settings=_settings(home))
        assert Path(_stdout(mp)["script"]) == (home / TOOLS[name].script).resolve()


def test_configured_python_is_used(home, module, tmp_path):
    py = tmp_path / "py"
    py.write_text(f"#!/bin/sh\necho wrapped >&2\nexec {sys.executable} \"$@\"\n")
    py.chmod(0o755)
    mp = _run(home, module, tmp_path / "out", settings=_settings(home, python=str(py)))
    assert "wrapped" in (mp.parent / "stderr.txt").read_text()


def test_missing_python_is_a_bbtg_error(home, module, tmp_path):
    with pytest.raises(BbtgError, match="cannot start"):
        _run(home, module, tmp_path / "out", settings=_settings(home, python=str(tmp_path / "nopy")))
    assert not (module / ".bbtg").exists()


def test_relative_python_is_refused(home):
    with pytest.raises(BbtgError, match="bbtg.python"):
        _settings(home, python="python3")


# --- environment ---------------------------------------------------------------------


SECRETS = {
    "GITHUB_TOKEN": "ghp_secretsecretsecret", "JIRA_TOKEN": "jira-secret-value",
    "AWS_SECRET_ACCESS_KEY": "aws-secret-value-123", "PYTHONPATH": "/evil",
    "LD_PRELOAD": "/evil.so", "GIT_DIR": "/elsewhere", "DOCKER_HOST": "tcp://x:2375",
    "INNOCENT": "ghp_secretsecretsecret",
}


def test_environment_is_an_allow_list(home, module, tmp_path):
    environ = {"PATH": os.environ["PATH"], "HOME": "/home/x", "LANG": "C.UTF-8", **SECRETS}
    mp = _run(home, module, tmp_path / "out", environ=environ)
    env = _stdout(mp)["env"]
    for name in SECRETS:
        assert name not in env
    assert env["PATH"] == os.environ["PATH"] and env["HOME"] == "/home/x"
    assert "ghp_secret" not in json.dumps(env)
    m = bbtg.load_manifest(mp)
    assert set(m["env_names"]) <= set(env)
    assert not set(SECRETS) & set(m["env_names"])


def test_extra_env_is_passed_but_credentials_are_refused(home, module, tmp_path):
    mp = _run(home, module, tmp_path / "out", extra_env={"DOCKER_HOST": "tcp://sidecar:2375"})
    assert _stdout(mp)["env"]["DOCKER_HOST"] == "tcp://sidecar:2375"
    with pytest.raises(BbtgError, match="GITHUB_TOKEN"):
        _run(home, module, tmp_path / "out2", extra_env={"GITHUB_TOKEN": "x" * 20})
    with pytest.raises(BbtgError, match="carries the value"):
        _run(home, module, tmp_path / "out3", extra_env={"X_URL": "https://u:ghp_secretsecretsecret@h"},
             environ={"PATH": os.environ["PATH"], "GITHUB_TOKEN": "ghp_secretsecretsecret"})
    for name in ("PYTHONPATH", "LD_PRELOAD", "PYTHONHOME"):
        with pytest.raises(BbtgError, match=name):
            _run(home, module, tmp_path / f"o-{name}", extra_env={name: "/x"})


def test_credential_flag_values_are_redacted_in_manifest(home, module, tmp_path):
    mp = _run(home, module, tmp_path / "out", "--db-password", "s3cret-pw", "--token=abc123",
              "--db-user", "clinic", tool="server-coverage")
    m = bbtg.load_manifest(mp)
    assert m["argv"] == ["--db-password", "***", "--token=***", "--db-user", "clinic"]
    assert "s3cret-pw" not in mp.read_text()
    assert _stdout(mp)["argv"][1] == "s3cret-pw"  # the tool itself got the value


# --- timeout and exit status ---------------------------------------------------------


def _alive(pid: int) -> bool:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except FileNotFoundError:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        return True
    return stat.rsplit(")", 1)[1].split()[0] != "Z"


def test_timeout_kills_the_process_group(home, module, tmp_path):
    pidfile = tmp_path / "child.pid"
    t0 = time.monotonic()
    with pytest.raises(BbtgRunFailed) as err:
        _run(home, module, tmp_path / "out", "--sleep", "60", "--child", str(pidfile),
             timeout_sec=1.5, allowed_paths=[tmp_path])
    assert time.monotonic() - t0 < 20
    assert err.value.status == "timeout"
    m = bbtg.load_manifest(err.value.manifest_path)
    assert m["status"] == "timeout" and m["timeout_sec"] == 1.5
    pid = int(pidfile.read_text())
    deadline = time.monotonic() + 5
    while _alive(pid) and time.monotonic() < deadline:
        time.sleep(0.1)
    assert not _alive(pid)


def test_default_timeout_comes_from_config(home):
    assert _settings(home).timeout_sec == 600
    assert _settings(home, timeout_sec=5).timeout_sec == 5


def test_nonzero_exit_raises_or_is_reported(home, module, tmp_path):
    with pytest.raises(BbtgRunFailed) as err:
        _run(home, module, tmp_path / "out", "--exit", "3")
    assert err.value.status == "failed"
    assert bbtg.load_manifest(err.value.manifest_path)["exit_code"] == 3
    mp = _run(home, module, tmp_path / "out2", "--exit", "3", check=False)
    m = bbtg.load_manifest(mp)
    assert m["status"] == "failed" and m["exit_code"] == 3


# --- checkout and version ------------------------------------------------------------


def test_version_is_read_from_plugin_json(home):
    assert bbtg.checkout_version(home) == VERSION


def test_missing_plugin_json_fails_closed(tmp_path, module):
    home = make_fake_bbtg(tmp_path / "nov", version=None)
    with pytest.raises(BbtgError, match="plugin.json"):
        _run(home, module, tmp_path / "out")
    assert not (module / ".bbtg").exists()


@pytest.mark.parametrize("text", ["{", "[]", '{"version": 7}', '{"name": "x"}',
                                  '{"version": "1.1.6\\n"}', '{"version": ""}'])
def test_unreadable_version_fails_closed(home, module, tmp_path, text):
    (home / ".claude-plugin" / "plugin.json").write_text(text)
    with pytest.raises(BbtgError, match="version"):
        _run(home, module, tmp_path / "out")


def test_version_mismatch_fails_by_default(home, module, tmp_path):
    s = _settings(home, expected_version="1.9.0")
    with pytest.raises(BbtgError, match=r"1\.1\.6.*1\.9\.0|1\.9\.0.*1\.1\.6"):
        _run(home, module, tmp_path / "out", settings=s)
    assert not (tmp_path / "out").exists()


def test_version_mismatch_may_only_warn(home, module, tmp_path):
    s = _settings(home, expected_version="1.9.0", on_version_mismatch="warn")
    m = bbtg.load_manifest(_run(home, module, tmp_path / "out", settings=s))
    assert m["status"] == "ok" and m["bbtg_version"] == VERSION
    assert any("1.9.0" in w for w in m["warnings"])


def test_no_expected_version_runs_with_a_warning(home, module, tmp_path):
    m = bbtg.load_manifest(_run(home, module, tmp_path / "out",
                                settings=_settings(home, expected_version="")))
    assert m["status"] == "ok" and any("expected_version" in w for w in m["warnings"])


@pytest.mark.parametrize("value", ["", "relative/bbtg"])
def test_home_must_be_an_absolute_path(value, module, tmp_path):
    with pytest.raises(BbtgError, match="bbtg.home"):
        bbtg.run("dependency-map", module, tmp_path / "out", [],
                 settings=BbtgSettings.from_config({"bbtg": {"home": value}}))


def test_home_must_exist_and_hold_common_lib(home, module, tmp_path):
    with pytest.raises(BbtgError, match="bbtg.home"):
        _run(tmp_path / "nowhere", module, tmp_path / "out")
    import shutil
    shutil.rmtree(home / "skills" / "common_lib")
    with pytest.raises(BbtgError, match="common_lib"):
        _run(home, module, tmp_path / "out")


def test_script_link_out_of_home_is_refused(home, module, tmp_path):
    script = home / TOOLS["dependency-map"].script
    elsewhere = tmp_path / "evil.py"
    elsewhere.write_text(FAKE_TOOL)
    script.unlink()
    script.symlink_to(elsewhere)
    with pytest.raises(BbtgError, match="outside bbtg.home"):
        _run(home, module, tmp_path / "out")


def test_missing_script_is_refused(home, module, tmp_path):
    (home / TOOLS["inspect-auth"].script).unlink()
    with pytest.raises(BbtgError, match="inspect-auth"):
        _run(home, module, tmp_path / "out", tool="inspect-auth")


# --- arguments -----------------------------------------------------------------------


def test_triage_runs_only_the_local_analyze_subcommand(home, module, tmp_path):
    for sub in ("list-todo", "download", "update", "analyze-all", "--help"):
        with pytest.raises(BbtgError, match="analyze"):
            _run(home, module, tmp_path / "out", sub, tool="triage-ci-failures")
    with pytest.raises(BbtgError, match="analyze"):
        _run(home, module, tmp_path / "out", tool="triage-ci-failures")
    mp = _run(home, module, tmp_path / "ok", "analyze", "reports", tool="triage-ci-failures")
    assert bbtg.load_manifest(mp)["status"] == "ok"


def test_triage_refused_when_checkout_holds_a_secrets_file(home, module, tmp_path):
    (home / "skills" / ".env").write_text("GITHUB_TOKEN=x\n")
    with pytest.raises(BbtgError, match=r"\.env"):
        _run(home, module, tmp_path / "out", "analyze", "reports", tool="triage-ci-failures")


def test_inspect_stack_may_not_generate_infra(home, module, tmp_path):
    for arg in ("--generate-test-infra", "--generate-test-infra=1"):
        with pytest.raises(BbtgError, match="--generate-test-infra"):
            _run(home, module, tmp_path / "out", "--path", ".", arg, tool="inspect-stack")


@pytest.mark.parametrize("args", [["--file", "/etc/passwd"], ["--output=/tmp/x"],
                                  ["--file", "../other/A.java"], ["--src-root", "src/../../x"]])
def test_path_arguments_must_stay_in_module(home, module, tmp_path, args):
    with pytest.raises(BbtgError, match="outside the module"):
        _run(home, module, tmp_path / "out", *args)


def test_url_and_name_options_are_not_paths(home, module, tmp_path):
    mp = _run(home, module, tmp_path / "out", "--src-root", "src/main/java", "--endpoint", "/owners",
              tool="inspect-auth")
    assert _stdout(mp)["argv"][-1] == "/owners"
    mp = _run(home, module, tmp_path / "out2", "--server-url=http://localhost:8080/x/../y",
              "--start-cmd", "/usr/bin/env true", tool="server-coverage")
    assert bbtg.load_manifest(mp)["status"] == "ok"
    with pytest.raises(BbtgError, match="outside the module"):
        _run(home, module, tmp_path / "out3", "--src-root", "/etc", "--endpoint", "/owners",
             tool="inspect-auth")


def test_allowed_paths_admit_outside_reads(home, module, tmp_path):
    reports = tmp_path / "reports"
    reports.mkdir()
    mp = _run(home, module, tmp_path / "out", "--report-dir", str(reports),
              tool="assess-coverage", allowed_paths=[reports])
    assert _stdout(mp)["argv"] == ["--report-dir", str(reports)]
    inside = module / "target" / "site"
    mp = _run(home, module, tmp_path / "out2", "--report-dir", str(inside), tool="assess-coverage")
    assert bbtg.load_manifest(mp)["status"] == "ok"


@pytest.mark.parametrize("bad", ["a\x00b", 3, b"x"])
def test_non_text_arguments_are_refused(home, module, tmp_path, bad):
    with pytest.raises(BbtgError):
        _run(home, module, tmp_path / "out", bad)


# --- outputs and the module tree -----------------------------------------------------


def test_artifacts_are_moved_into_out_dir_and_tree_left_clean(home, module, tmp_path):
    mp = _run(home, module, tmp_path / "out")
    assert mp == tmp_path / "out" / "bbtg-run.json"
    art = tmp_path / "out" / "bbtg" / "artifacts" / "dependency-map" / "result.json"
    assert json.loads(art.read_text())["tool"] == "dependency-map"
    assert not (module / ".bbtg").exists()
    m = bbtg.load_manifest(mp)
    schemas.validate("bbtg-run", m)
    paths = {f["path"] for f in m["files"]}
    assert paths == {"stdout.txt", "stderr.txt", "bbtg/artifacts/dependency-map/result.json"}
    import hashlib
    for f in m["files"]:
        data = (mp.parent / f["path"]).read_bytes()
        assert f["sha256"] == hashlib.sha256(data).hexdigest() and f["size"] == len(data)
    assert m["tree_changes"] == []


def test_existing_bbtg_files_are_kept(home, module, tmp_path):
    ref = module / ".bbtg" / "references" / "schema.sql"
    ref.parent.mkdir(parents=True)
    ref.write_text("create table t (id int);\n")
    mp = _run(home, module, tmp_path / "out")
    assert ref.read_text() == "create table t (id int);\n"
    assert not (module / ".bbtg" / "artifacts").exists()
    paths = {f["path"] for f in bbtg.load_manifest(mp)["files"]}
    assert "bbtg/references/schema.sql" not in paths


def test_changed_existing_artifact_is_collected(home, module, tmp_path):
    old = module / ".bbtg" / "artifacts" / "dependency-map" / "result.json"
    old.parent.mkdir(parents=True)
    old.write_text("{}")
    mp = _run(home, module, tmp_path / "out")
    assert json.loads((mp.parent / "bbtg/artifacts/dependency-map/result.json").read_text())["tool"]
    assert old.read_text() != "{}"  # a changed file that existed before stays in place


def test_change_outside_bbtg_fails_closed(home, module, tmp_path):
    with pytest.raises(BbtgTreeModified) as err:
        _run(home, module, tmp_path / "out", "--touch-src")
    m = bbtg.load_manifest(err.value.manifest_path)
    assert m["tree_changes"] == ["touched.txt"]


def test_server_coverage_may_write_the_tree(home, module, tmp_path):
    mp = _run(home, module, tmp_path / "out", "--touch-src", tool="server-coverage")
    m = bbtg.load_manifest(mp)
    assert m["status"] == "ok" and m["tree_changes"] == ["touched.txt"]
    assert any("touched.txt" in w for w in m["warnings"])


def test_links_left_by_a_tool_are_not_collected(home, module, tmp_path):
    mp = _run(home, module, tmp_path / "out", "--link")
    m = bbtg.load_manifest(mp)
    assert {"path": "bbtg/artifacts/dependency-map/link", "reason": "symlink"} in m["skipped"]
    assert not (mp.parent / "bbtg" / "artifacts" / "dependency-map" / "link").exists()
    assert not (module / ".bbtg").exists()


def test_out_dir_must_be_new_and_outside_module(home, module, tmp_path):
    with pytest.raises(BbtgError, match="out_dir"):
        _run(home, module, module / "out")
    used = tmp_path / "used"
    used.mkdir()
    (used / "x").write_text("x")
    with pytest.raises(BbtgError, match="out_dir"):
        _run(home, module, used)
    empty = tmp_path / "empty"
    empty.mkdir()
    assert _run(home, module, empty).parent == empty


def test_module_dir_must_be_a_directory(home, tmp_path):
    with pytest.raises(BbtgError, match="module_dir"):
        _run(home, tmp_path / "missing", tmp_path / "out")


def test_module_dir_inside_home_is_refused(home, tmp_path):
    with pytest.raises(BbtgError, match="module_dir"):
        _run(home, home / "skills", tmp_path / "out")


# --- context store entries -----------------------------------------------------------


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
                          cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def test_context_entry_material(home, module, tmp_path):
    m = bbtg.load_manifest(_run(home, module, tmp_path / "out"))
    assert m["context"] == {"item": "bbtg-dependency-map",
                            "producer": f"bbtg/dependency-map@{VERSION}",
                            "inputs": list(TOOLS["dependency-map"].context_inputs),
                            "path": "bbtg-dependency-map/stdout.txt"}
    for name, tool in TOOLS.items():
        if tool.context_inputs is None:
            continue
        for g in tool.context_inputs:
            from agentic_bbtg.context.digest import check_glob
            check_glob(g)


def test_result_tools_have_no_context_entry(home, module, tmp_path):
    for name in ("assess-coverage", "server-coverage", "troubleshoot-failures"):
        m = bbtg.load_manifest(_run(home, module, tmp_path / f"o-{name}", tool=name))
        assert m["context"] is None


def test_item_name_can_be_chosen(home, module, tmp_path):
    m = bbtg.load_manifest(_run(home, module, tmp_path / "out", item="deps-owner"))
    assert m["context"]["item"] == "deps-owner"
    assert m["context"]["path"] == "deps-owner/stdout.txt"
    with pytest.raises(BbtgError, match="item"):
        _run(home, module, tmp_path / "out2", item="../x")


def test_save_to_context_and_hit(home, module, tmp_path):
    from agentic_bbtg.context.manifest import ContextManifest, HIT
    from agentic_bbtg.context.store import PathContextStore
    repo = module.parent
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "c")
    rev = _git(repo, "rev-parse", "HEAD")
    mp = _run(home, module, tmp_path / "out")
    ctx = ContextManifest(PathContextStore(tmp_path / "ctx", "example/clinic"), repo,
                          "example/clinic",
                          clock=lambda: datetime(2026, 12, 18, tzinfo=timezone.utc))
    entry = bbtg.save_to_context(mp, ctx, run_id="run-1", base_commit=rev, module_rel="svc")
    assert entry["producer"] == f"bbtg/dependency-map@{VERSION}"
    assert entry["inputs"] == [f"svc/{g}" for g in TOOLS["dependency-map"].context_inputs]
    res = ctx.resolve("bbtg-dependency-map", entry["producer"], entry["inputs"], rev,
                      "changed_only", None)
    assert res.status == HIT
    assert json.loads(res.files["bbtg-dependency-map/stdout.txt"].decode().splitlines()[0])
    assert "bbtg-dependency-map/bbtg/artifacts/dependency-map/result.json" in res.files
    assert "bbtg-dependency-map/stderr.txt" not in res.files


def test_save_to_context_refuses_failed_or_result_runs(home, module, tmp_path):
    mp = _run(home, module, tmp_path / "out", "--exit", "2", check=False)
    with pytest.raises(BbtgError, match="status"):
        bbtg.save_to_context(mp, object(), run_id="r", base_commit="0" * 40)
    mp = _run(home, module, tmp_path / "out2", tool="assess-coverage")
    with pytest.raises(BbtgError, match="context"):
        bbtg.save_to_context(mp, object(), run_id="r", base_commit="0" * 40)


def test_tampered_output_file_is_refused(home, module, tmp_path):
    mp = _run(home, module, tmp_path / "out")
    (mp.parent / "stdout.txt").write_text("changed")
    with pytest.raises(BbtgError, match="sha256"):
        bbtg.context_files(mp)


# --- configuration -------------------------------------------------------------------


def test_defaults_have_an_empty_bbtg_section():
    d = load_defaults()["bbtg"]
    assert d == {"home": "", "expected_version": "", "on_version_mismatch": "fail",
                 "timeout_sec": 600, "python": ""}


def test_bbtg_section_is_org_only():
    assert not [p for p in config_load.STRICTNESS if p.startswith("bbtg")]


def test_schema_rejects_bad_bbtg_values():
    from agentic_bbtg.schemas import SchemaError
    base = load_defaults()
    for bad in ({"on_version_mismatch": "ignore"}, {"timeout_sec": 0},
                {"expected_version": "latest"}, {"extra": 1}):
        cfg = {**base, "bbtg": {**base["bbtg"], **bad}}
        with pytest.raises(SchemaError):
            schemas.validate("config", cfg)


def test_settings_reject_bad_values(home):
    with pytest.raises(BbtgError):
        BbtgSettings.from_config({"bbtg": {"home": str(home), "on_version_mismatch": "maybe"}})
    with pytest.raises(BbtgError):
        BbtgSettings.from_config({"bbtg": {"home": str(home), "timeout_sec": -1}})


def test_package_ships_no_bbtg_source():
    """bbtg is an external dependency: only the wrapper and NOTICE live here."""
    pkg = Path(bbtg.__file__).parent
    assert sorted(p.name for p in pkg.iterdir() if p.name != "__pycache__") == \
        ["NOTICE.md", "__init__.py", "runner.py"]
    assert "not vendored" in (pkg / "NOTICE.md").read_text()


# --- real checkout (pytest -m bbtg, AGENTIC_BBTG_BBTG_HOME=<bbtg checkout>) ------------

REAL_HOME = os.environ.get("AGENTIC_BBTG_BBTG_HOME", "")
real = pytest.mark.bbtg


def _real_home() -> Path:
    if not REAL_HOME:
        pytest.skip("AGENTIC_BBTG_BBTG_HOME is not set")
    return Path(REAL_HOME)


def _real_settings() -> BbtgSettings:
    home = _real_home()
    return BbtgSettings.from_config({"bbtg": {"home": str(home),
                                              "expected_version": bbtg.checkout_version(home),
                                              "python": sys.executable}})


@real
def test_real_checkout_has_every_tool():
    home = _real_home()
    assert bbtg.checkout_version(home)
    assert (home / bbtg.LIBRARY_DIR).is_dir()
    for tool in TOOLS.values():
        assert (home / tool.script).is_file(), tool.script


SELFTESTS = ["common_lib", "dependency-map", "find-external-calls", "assess-coverage",
             "server-coverage", "troubleshoot-failures"]


@real
@pytest.mark.parametrize("skill", SELFTESTS)
def test_real_selftests_pass(skill):
    home = _real_home()
    if not (home / "skills" / skill / "selftest.py").is_file():
        pytest.skip(f"{skill} has no selftest in this checkout")
    res = subprocess.run([sys.executable, "tests/run_selftests.py", "--skill", skill],
                         cwd=home, capture_output=True, text=True, timeout=900)
    assert res.returncode == 0, res.stdout[-2000:] + res.stderr[-2000:]


@real
def test_real_fixture_tests_pass():
    home = _real_home()
    pytest.importorskip("tree_sitter", reason="bbtg's run_tests.py needs tree-sitter")
    res = subprocess.run([sys.executable, "tests/run_tests.py"], cwd=home,
                         capture_output=True, text=True, timeout=1800)
    assert res.returncode == 0, res.stdout[-3000:] + res.stderr[-2000:]


# A small petclinic-like Spring module written for these tests.
CLINIC = {
    "pom.xml": """<project><modelVersion>4.0.0</modelVersion>
<parent><groupId>org.springframework.boot</groupId><artifactId>spring-boot-starter-parent</artifactId><version>3.2.5</version></parent>
<groupId>org.example</groupId><artifactId>clinic</artifactId><version>0.0.1</version>
<properties><java.version>17</java.version></properties>
<dependencies>
<dependency><groupId>org.springframework.boot</groupId><artifactId>spring-boot-starter-web</artifactId></dependency>
<dependency><groupId>org.springframework.boot</groupId><artifactId>spring-boot-starter-data-jpa</artifactId></dependency>
<dependency><groupId>com.mysql</groupId><artifactId>mysql-connector-j</artifactId></dependency>
</dependencies></project>
""",
    "src/main/resources/application.yml": """spring:
  datasource:
    url: jdbc:mysql://localhost:3306/clinic
    username: clinic
server:
  port: 8080
""",
    "src/main/java/org/example/clinic/owner/Owner.java": """package org.example.clinic.owner;
import jakarta.persistence.*;
@Entity
@Table(name = "owners")
public class Owner {
    @Id @GeneratedValue private Long id;
    private String lastName;
    public Long getId() { return id; }
    public String getLastName() { return lastName; }
}
""",
    "src/main/java/org/example/clinic/owner/OwnerRepository.java": """package org.example.clinic.owner;
import java.util.List;
import org.springframework.data.jpa.repository.JpaRepository;
import org.springframework.data.jpa.repository.Query;
public interface OwnerRepository extends JpaRepository<Owner, Long> {
    @Query("SELECT o FROM Owner o WHERE o.lastName LIKE :lastName%")
    List<Owner> findByLastName(String lastName);
}
""",
    "src/main/java/org/example/clinic/owner/OwnerService.java": """package org.example.clinic.owner;
import java.util.List;
import org.springframework.stereotype.Service;
import org.example.clinic.visit.VisitClient;
@Service
public class OwnerService {
    private final OwnerRepository owners;
    private final VisitClient visits;
    public OwnerService(OwnerRepository owners, VisitClient visits) { this.owners = owners; this.visits = visits; }
    public List<Owner> find(String lastName) { return owners.findByLastName(lastName); }
    public Owner get(Long id) { visits.countVisits(id); return owners.findById(id).orElseThrow(); }
    public Owner save(Owner owner) { return owners.save(owner); }
}
""",
    "src/main/java/org/example/clinic/owner/OwnerController.java": """package org.example.clinic.owner;
import java.util.List;
import org.springframework.web.bind.annotation.*;
@RestController
@RequestMapping("/owners")
public class OwnerController {
    private final OwnerService service;
    public OwnerController(OwnerService service) { this.service = service; }
    @GetMapping
    public List<Owner> list(@RequestParam String lastName) { return service.find(lastName); }
    @GetMapping("/{id}")
    public Owner get(@PathVariable Long id) { return service.get(id); }
    @PostMapping
    public Owner create(@RequestBody Owner owner) { return service.save(owner); }
}
""",
    "src/main/java/org/example/clinic/visit/VisitClient.java": """package org.example.clinic.visit;
import org.springframework.stereotype.Component;
import org.springframework.web.client.RestTemplate;
@Component
public class VisitClient {
    private final RestTemplate rest = new RestTemplate();
    public Integer countVisits(Long ownerId) {
        return rest.getForObject("http://visits-service/visits/count?owner=" + ownerId, Integer.class);
    }
}
""",
}
CONTROLLER = "src/main/java/org/example/clinic/owner/OwnerController.java"


def _clinic(root: Path) -> Path:
    """Two modules side by side; only ``clinic`` is analysed (run from its directory)."""
    mod = root / "clinic"
    for rel, text in CLINIC.items():
        (mod / rel).parent.mkdir(parents=True, exist_ok=True)
        (mod / rel).write_text(text)
    other = root / "other" / "src" / "main" / "resources"
    other.mkdir(parents=True)
    (other / "application.yml").write_text("spring:\n  datasource:\n    url: jdbc:postgresql://db/other\n")
    return mod


def _direct(home: Path, tool: str, mod: Path, args: list[str]) -> tuple[str, dict[str, bytes]]:
    """Run the tool the way bbtg documents it (from the module, full environment)."""
    res = subprocess.run([sys.executable, str(home / TOOLS[tool].script), *args], cwd=mod,
                         capture_output=True, text=True, timeout=600, check=True)
    base = mod / ".bbtg"
    files = {str(p.relative_to(base)): p.read_bytes() for p in sorted(base.rglob("*")) if p.is_file()}
    import shutil
    shutil.rmtree(base)
    return res.stdout, files


def _wrapped(mp: Path) -> tuple[str, dict[str, bytes]]:
    m = bbtg.load_manifest(mp)
    files = {f["path"][len("bbtg/"):]: (mp.parent / f["path"]).read_bytes()
             for f in m["files"] if f["path"].startswith("bbtg/")}
    return (mp.parent / "stdout.txt").read_text(), files


@real
@pytest.mark.parametrize("tool,args", [
    ("dependency-map", ["--file", CONTROLLER]),
    ("find-external-calls", ["--file", CONTROLLER, "--include-di-analysis"]),
    ("inspect-auth", ["--src-root", "src/main/java", "--endpoint", "/owners"]),
])
def test_real_outputs_match_running_bbtg_directly(tmp_path, tool, args):
    settings = _real_settings()
    mod = _clinic(tmp_path / "repo")
    direct_out, direct_files = _direct(settings.home, tool, mod, args)
    mp = bbtg.run(tool, mod, tmp_path / "out", args, settings=settings)
    out, files = _wrapped(mp)
    assert files == direct_files and files
    assert out == direct_out
    assert not (mod / ".bbtg").exists()
    assert bbtg.load_manifest(mp)["tree_changes"] == []


@real
def test_real_endpoints_and_dependencies(tmp_path):
    settings = _real_settings()
    mod = _clinic(tmp_path / "repo")
    mp = bbtg.run("dependency-map", mod, tmp_path / "out", ["--file", CONTROLLER],
                  settings=settings)
    _, files = _wrapped(mp)
    md = files["artifacts/dependency-map/OwnerController.md"].decode()
    for row in ("| GET | /owners | list |", "| GET | /owners/{id} | get |",
                "| POST | /owners | create |"):
        assert row in md
    for dep in ("OwnerService.find", "OwnerRepository.findByLastName", "OWNERS"):
        assert dep in md
    mp = bbtg.run("find-external-calls", mod, tmp_path / "out2",
                  ["--file", CONTROLLER, "--include-di-analysis"], settings=settings)
    _, files = _wrapped(mp)
    calls = json.loads(files["artifacts/find-external-calls/OwnerController.json"])
    assert "VisitClient" in json.dumps(calls)


@real
def test_real_inspect_stack_reads_the_module_not_its_neighbour(tmp_path):
    settings = _real_settings()
    mod = _clinic(tmp_path / "repo")
    mp = bbtg.run("inspect-stack", mod, tmp_path / "out", ["--path", "."], settings=settings)
    out = (mp.parent / "stdout.txt").read_text()
    stack = json.JSONDecoder().raw_decode(out[out.index("{"):])[0]
    text = json.dumps(stack).lower()
    assert "mysql" in text and "postgresql" not in text
    direct_out, _ = _direct(settings.home, "inspect-stack", mod, ["--path", "."])
    d = json.JSONDecoder().raw_decode(direct_out[direct_out.index("{"):])[0]
    for doc in (stack, d):
        doc.get("analysis_meta", {}).pop("timestamp", None)
        doc.get("analysis_meta", {}).pop("scan_duration_ms", None)
    assert stack == d
