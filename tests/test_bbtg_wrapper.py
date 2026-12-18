"""Task 20: run bbtg analysis scripts from an external bbtg checkout.

bbtg is used as an external dependency (``bbtg.home``), never copied into this
repository. The default tests build a tiny fake bbtg tree in ``tmp_path``: the
stand-in script below is written for these tests and only reports what it was
given (argv, cwd, environment) and writes one artifact under
``.bbtg/artifacts/<tool>/``. Its other actions are chosen by the variable
``FAKE_BBTG`` (passed through ``extra_env``), so the tool's argv holds only
allow-listed options.

Tests marked ``bbtg`` run against a temporary clone of a real checkout named by
the environment variable ``AGENTIC_BBTG_BBTG_HOME`` (deselected by default); the
checkout itself is not written.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from agentic_bbtg import bbtg, schemas
from agentic_bbtg.bbtg import (BbtgError, BbtgRunFailed, BbtgSettings, BbtgTreeModified,
                               TOOLS, Tool)
from agentic_bbtg.bbtg import runner
from agentic_bbtg.config import load as config_load
from agentic_bbtg.config.load import load_defaults

VERSION = "1.1.6"

FAKE_TOOL = r'''
import json, os, shutil, subprocess, sys, time
args = sys.argv[1:]
act = dict(a.partition("=")[::2] for a in os.environ.get("FAKE_BBTG", "").split(",") if a)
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
if "touch-src" in act:
    open("touched.txt", "w").write("x")
if "write" in act:
    open(act["write"], "w").write("written by the tool")
if "write-home" in act:
    open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "new.txt"), "w").write("x")
if "link" in act:
    os.symlink("/etc/hostname", os.path.join(out, "link"))
if "replace-bbtg" in act:
    shutil.rmtree(".bbtg")
    os.symlink(act["replace-bbtg"], ".bbtg")
if "sleep" in act:
    if "child" in act:
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
        open(act["child"], "w").write(str(p.pid))
    time.sleep(float(act["sleep"]))
if "exit" in act:
    sys.exit(int(act["exit"]))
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


# Tools made up for these tests (not bbtg tools): one that runs in place and may
# write the module, one whose output is a run result (no context entry).
IN_PLACE = "in-place-probe"
RESULT = "result-probe"


@pytest.fixture
def probes(home, monkeypatch) -> None:
    for name, tool in ((IN_PLACE, Tool(f"skills/{IN_PLACE}/cli.py",
                                       {"--dir": runner.PATH, "--api-token": runner.VALUE},
                                       writes_tree=True, view=False)),
                       (RESULT, Tool(f"skills/{RESULT}/cli.py", {"--dir": runner.PATH}))):
        script = home / tool.script
        script.parent.mkdir(parents=True, exist_ok=True)
        script.write_text(FAKE_TOOL)
        monkeypatch.setitem(runner.TOOLS, name, tool)


def _settings(home: Path, **kw) -> BbtgSettings:
    cfg = {"bbtg": {"home": str(home), "expected_version": VERSION, **kw}}
    return BbtgSettings.from_config(cfg)


def _run(home, module, out, *args, **kw):
    settings = kw.pop("settings", None) or _settings(home)
    fake = kw.pop("fake", None)
    if fake:
        kw["extra_env"] = {**kw.get("extra_env", {}), "FAKE_BBTG": fake}
    return bbtg.run(kw.pop("tool", "dependency-map"), module, out, list(args),
                    settings=settings, **kw)


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
                          cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def _git_home(home: Path) -> str:
    """Make the fake checkout a git repository with one commit; returns HEAD."""
    _git(home, "init", "-q", "-b", "main")
    _git(home, "add", "-A")
    _git(home, "commit", "-q", "-m", "fake bbtg")
    return _git(home, "rev-parse", "HEAD")


def _stdout(manifest_path: Path) -> dict:
    return json.loads((manifest_path.parent / "stdout.txt").read_text().splitlines()[0])


# --- tool table and allow list -------------------------------------------------------


def test_tool_table_is_the_fixed_allowlist():
    """Only the tools and options the orchestrator passes (re-review 2, Minor 1)."""
    P, V, F = runner.PATH, runner.VALUE, runner.FLAG
    assert {n: dict(t.options) for n, t in TOOLS.items()} == {
        "dependency-map": {"--file": P, "--method": V},
        "find-external-calls": {"--file": P, "--method": V, "--include-di-analysis": F},
        "inspect-stack": {"--path": P},
        "inspect-auth": {"--src-root": P, "--endpoint": V},
    }
    for name, tool in TOOLS.items():
        assert tool.view and not tool.writes_tree and tool.context_inputs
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
    assert seen["argv"] == ["--file=src/main/java/A.java"]
    # a read-only copy of the module, under the module's own name
    assert Path(seen["cwd"]).name == module.name and Path(seen["cwd"]) != module.resolve()
    assert not Path(seen["cwd"]).exists()  # the view is removed after the run
    assert Path(seen["script"]) == (home / TOOLS["dependency-map"].script).resolve()
    assert seen["ignore_environment"] == 1 and seen["dont_write_bytecode"] == 1
    m = bbtg.load_manifest(mp)
    assert m["tool"] == "dependency-map" and m["status"] == "ok" and m["exit_code"] == 0
    assert m["argv"] == ["--file=src/main/java/A.java"] and m["view"] == "copy"
    assert m["script"] == TOOLS["dependency-map"].script
    assert (mp.parent / "stderr.txt").read_text().strip() == "to-stderr"


def test_each_tool_runs_its_own_script(home, module, tmp_path):
    for i, name in enumerate(TOOLS):
        mp = bbtg.run(name, module, tmp_path / f"out{i}", [], settings=_settings(home))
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


def test_credential_flag_values_are_redacted_in_manifest(home, module, tmp_path, probes):
    mp = _run(home, module, tmp_path / "out", "--api-token", "s3cret-pw", "--dir", "src",
              tool=IN_PLACE)
    m = bbtg.load_manifest(mp)
    assert m["argv"] == ["--api-token=***", "--dir=src"]
    assert "s3cret-pw" not in mp.read_text()
    assert _stdout(mp)["argv"][0] == "--api-token=s3cret-pw"  # the tool itself got it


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
        _run(home, module, tmp_path / "out", fake=f"sleep=60,child={pidfile}",
             timeout_sec=1.5)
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
        _run(home, module, tmp_path / "out", fake="exit=3")
    assert err.value.status == "failed"
    assert bbtg.load_manifest(err.value.manifest_path)["exit_code"] == 3
    mp = _run(home, module, tmp_path / "out2", fake="exit=3", check=False)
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


def test_inspect_stack_may_not_generate_infra(home, module, tmp_path):
    for arg in ("--generate-test-infra", "--generate-test-infra=1"):
        with pytest.raises(BbtgError, match="--generate-test-infra"):
            _run(home, module, tmp_path / "out", "--path", ".", arg, tool="inspect-stack")
    assert not (tmp_path / "out").exists()


@pytest.mark.parametrize("arg", ["--generate", "--gen", "--generate-test", "--g", "--sav",
                                 "--no-save", "--pat=.", "-p", "--", "--PATH=."])
def test_partial_or_unknown_options_are_refused(home, module, tmp_path, arg):
    """argparse would expand a unique prefix (``--generate`` -> the denied option)."""
    with pytest.raises(BbtgError, match="not an allowed option"):
        _run(home, module, tmp_path / "out", "--path", ".", arg, tool="inspect-stack")
    assert not (tmp_path / "out").exists()


def test_option_shapes_are_checked(home, module, tmp_path):
    with pytest.raises(BbtgError, match="takes no value"):
        _run(home, module, tmp_path / "o1", "--include-di-analysis=1", "--file=A.java",
             tool="find-external-calls")
    with pytest.raises(BbtgError, match="needs a value"):
        _run(home, module, tmp_path / "o2", "--file")
    with pytest.raises(BbtgError, match="unexpected argument"):
        _run(home, module, tmp_path / "o3", "--file", "A.java", "extra")
    with pytest.raises(BbtgError, match="unexpected argument"):
        _run(home, module, tmp_path / "o4", "analyze", "--file", "A.java")
    # a value that looks like an option is bound to its option (--name=value)
    mp = _run(home, module, tmp_path / "o5", "--method", "--generate-test-infra",
              "--file", "A.java")
    assert _stdout(mp)["argv"] == ["--method=--generate-test-infra", "--file=A.java"]


@pytest.mark.parametrize("tool,args,match", [
    ("dependency-map", ["--file", "/etc/passwd"], "must be relative"),
    ("dependency-map", ["--file", "~/x.java"], "must be relative"),
    ("dependency-map", ["--output=/tmp/x"], "not an allowed option"),
    ("dependency-map", ["--file", "../other/A.java"], r"may not hold '\.\.'"),
    ("inspect-auth", ["--src-root", "src/../../x"], r"may not hold '\.\.'"),
    ("inspect-auth", ["--src-root", "src/main/.."], r"may not hold '\.\.'"),
    ("inspect-stack", ["--path", ".."], r"may not hold '\.\.'"),
])
def test_path_arguments_must_stay_in_module(home, module, tmp_path, tool, args, match):
    with pytest.raises(BbtgError, match=match):
        _run(home, module, tmp_path / "out", *args, tool=tool)
    assert not (tmp_path / "out").exists()


def test_url_and_name_options_are_not_paths(home, module, tmp_path):
    mp = _run(home, module, tmp_path / "out", "--src-root", "src/main/java", "--endpoint", "/owners",
              tool="inspect-auth")
    assert _stdout(mp)["argv"][-1] == "--endpoint=/owners"
    mp = _run(home, module, tmp_path / "out2", "--endpoint=/owners/../x", "--src-root=src",
              tool="inspect-auth")
    assert bbtg.load_manifest(mp)["status"] == "ok"
    with pytest.raises(BbtgError, match="must be relative"):
        _run(home, module, tmp_path / "out3", "--src-root", "/etc", "--endpoint", "/owners",
             tool="inspect-auth")


def test_absolute_paths_are_refused_even_inside_the_module(home, module, tmp_path):
    """Input paths are given relative to the module, never as absolute paths."""
    with pytest.raises(BbtgError, match="must be relative"):
        _run(home, module, tmp_path / "out", f"--path={module}", tool="inspect-stack")
    with pytest.raises(BbtgError, match="must be relative"):
        _run(home, module, tmp_path / "out", "--file", str(module / "src/main/java/A.java"))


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
    assert old.read_text() == "{}"  # the tool changed its read-only copy, not the module


def test_changed_existing_artifact_in_place(home, module, tmp_path, probes):
    old = module / ".bbtg" / "artifacts" / IN_PLACE / "result.json"
    old.parent.mkdir(parents=True)
    old.write_text("{}")
    mp = _run(home, module, tmp_path / "out", tool=IN_PLACE)
    assert json.loads((mp.parent / f"bbtg/artifacts/{IN_PLACE}/result.json").read_text())["tool"]
    assert old.read_text() != "{}"  # a changed file that existed before stays in place
    assert bbtg.load_manifest(mp)["view"] == "in_place"


def test_change_outside_bbtg_fails_closed(home, module, tmp_path):
    with pytest.raises(BbtgTreeModified) as err:
        _run(home, module, tmp_path / "out", fake="touch-src")
    m = bbtg.load_manifest(err.value.manifest_path)
    assert m["tree_changes"] == ["touched.txt"]
    assert not (module / "touched.txt").exists()  # it went into the read-only copy


def test_tree_writing_tool_may_write_the_tree(home, module, tmp_path, probes):
    mp = _run(home, module, tmp_path / "out", fake="touch-src", tool=IN_PLACE)
    m = bbtg.load_manifest(mp)
    assert m["status"] == "ok" and m["tree_changes"] == ["touched.txt"]
    assert any("touched.txt" in w for w in m["warnings"])


def test_links_left_by_a_tool_are_not_collected(home, module, tmp_path):
    mp = _run(home, module, tmp_path / "out", fake="link")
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


# --- links and resolved paths (review Important 1, 2) --------------------------------


def _victim(tmp_path: Path) -> Path:
    victim = tmp_path / "victim"
    (victim / "artifacts" / "dependency-map").mkdir(parents=True)
    (victim / "artifacts" / "dependency-map" / "result.json").write_text("keep")
    return victim


@pytest.mark.parametrize("tool", ["dependency-map", IN_PLACE])
def test_planted_bbtg_link_is_refused_before_the_run(home, module, tmp_path, tool, probes):
    victim = _victim(tmp_path)
    (module / ".bbtg").symlink_to(victim)
    with pytest.raises(BbtgError, match=r"\.bbtg is a link"):
        _run(home, module, tmp_path / "out", tool=tool)
    assert not (tmp_path / "out").exists()
    assert (victim / "artifacts" / "dependency-map" / "result.json").read_text() == "keep"
    assert sorted(p.name for p in victim.rglob("*")) == ["artifacts", "dependency-map",
                                                          "result.json"]


def test_bbtg_link_to_home_is_refused(home, module, tmp_path, probes):
    (module / ".bbtg").symlink_to(home)
    with pytest.raises(BbtgError, match=r"\.bbtg is a link"):
        _run(home, module, tmp_path / "out", tool=IN_PLACE)


@pytest.mark.parametrize("rel", ["artifacts", "artifacts/dependency-map",
                                 "artifacts/dependency-map/result.json"])
def test_link_deeper_in_bbtg_is_refused(home, module, tmp_path, rel, probes):
    victim = _victim(tmp_path)
    link = module / ".bbtg" / rel
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(victim / rel)
    with pytest.raises(BbtgError, match=f"\\.bbtg/{rel} is a link"):
        _run(home, module, tmp_path / "out", tool=IN_PLACE)
    assert (victim / "artifacts" / "dependency-map" / "result.json").read_text() == "keep"


def test_special_file_or_file_as_bbtg_is_refused(home, module, tmp_path):
    (module / ".bbtg").write_text("x")
    with pytest.raises(BbtgError, match="not a directory"):
        _run(home, module, tmp_path / "out")
    (module / ".bbtg").unlink()
    (module / ".bbtg").mkdir()
    os.mkfifo(module / ".bbtg" / "pipe")
    with pytest.raises(BbtgError, match="special file"):
        _run(home, module, tmp_path / "out")


@pytest.mark.parametrize("tool", ["dependency-map", IN_PLACE])
def test_tool_leaving_bbtg_as_a_link_fails(home, module, tmp_path, tool, probes):
    victim = _victim(tmp_path)
    with pytest.raises(BbtgTreeModified, match=r"\.bbtg") as err:
        _run(home, module, tmp_path / "out", fake=f"replace-bbtg={victim}", tool=tool)
    m = bbtg.load_manifest(err.value.manifest_path)
    assert ".bbtg" in m["tree_changes"]
    assert [f["path"] for f in m["files"]] == ["stdout.txt", "stderr.txt"]
    assert not os.path.lexists(module / ".bbtg")
    assert (victim / "artifacts" / "dependency-map" / "result.json").read_text() == "keep"


def test_out_dir_through_a_link_into_home_is_refused(home, module, tmp_path):
    (tmp_path / "to-home").symlink_to(home)
    before = sorted(p.relative_to(home) for p in home.rglob("*"))
    with pytest.raises(BbtgError, match="out_dir must be outside bbtg.home"):
        _run(home, module, tmp_path / "to-home" / "out")
    with pytest.raises(BbtgError, match="out_dir"):
        _run(home, module, tmp_path / "to-home")
    assert sorted(p.relative_to(home) for p in home.rglob("*")) == before


def test_out_dir_through_a_link_into_module_is_refused(home, module, tmp_path):
    (tmp_path / "to-module").symlink_to(module)
    (tmp_path / "to-repo").symlink_to(module.parent)
    for out in (tmp_path / "to-module" / "out", tmp_path / "to-repo" / "svc" / "out",
                tmp_path / "to-repo" / "svc" / "a" / "b"):
        with pytest.raises(BbtgError, match="out_dir must be outside module_dir"):
            _run(home, module, out)
    assert sorted(p.name for p in module.iterdir()) == ["pom.xml", "src"]


def test_out_dir_containing_module_or_home_is_refused(home, module, tmp_path):
    with pytest.raises(BbtgError, match="out_dir must be outside module_dir"):
        _run(home, module, module.parent)
    nested = make_fake_bbtg(tmp_path / "tools" / "bbtg")
    with pytest.raises(BbtgError, match="out_dir must be outside bbtg.home"):
        _run(nested, module, nested.parent)


def test_out_dir_given_through_a_link_is_resolved(home, module, tmp_path):
    real = tmp_path / "real-outs"
    real.mkdir()
    (tmp_path / "outs").symlink_to(real)
    mp = _run(home, module, tmp_path / "outs" / "run1")
    assert mp == real / "run1" / bbtg.MANIFEST_NAME
    with pytest.raises(BbtgError, match="not a link"):
        (tmp_path / "out-link").symlink_to(tmp_path / "empty-target")
        (tmp_path / "empty-target").mkdir()
        _run(home, module, tmp_path / "out-link")


def test_paths_are_resolved_through_links(home, module, tmp_path):
    (tmp_path / "home-link").symlink_to(home)
    (tmp_path / "repo-link").symlink_to(module.parent)
    mp = _run(tmp_path / "home-link", tmp_path / "repo-link" / "svc", tmp_path / "out")
    m = bbtg.load_manifest(mp)
    assert m["module_dir"] == str(module.resolve())
    assert Path(_stdout(mp)["script"]) == (home / TOOLS["dependency-map"].script).resolve()
    # a module reached through a link to bbtg.home is still inside bbtg.home
    (tmp_path / "to-skills").symlink_to(home / "skills")
    with pytest.raises(BbtgError, match="module_dir must not overlap bbtg.home"):
        _run(home, tmp_path / "to-skills" / "common_lib", tmp_path / "out2")
    with pytest.raises(BbtgError, match="module_dir must not overlap bbtg.home"):
        _run(home, home.parent, tmp_path / "out3")


@pytest.mark.parametrize("tool,opt", [("dependency-map", "--file"), (IN_PLACE, "--dir")])
def test_path_argument_through_a_link_out_of_the_module_is_refused(home, module, tmp_path,
                                                                   probes, tool, opt):
    (tmp_path / "secret").mkdir()
    (tmp_path / "secret" / "A.java").write_text("class S {}\n")
    (module / "src" / "escape").symlink_to(tmp_path / "secret")
    with pytest.raises(BbtgError, match="outside the module"):
        _run(home, module, tmp_path / "out", opt, "src/escape/A.java", tool=tool)
    assert not (tmp_path / "out").exists()


def test_output_paths_cannot_be_given_re_review_probe_a(home, module, tmp_path):
    """Re-review 2, probe (a): ``--output=../../<repo>/<mod>/out.json`` resolved
    inside the real module but, from the view, wrote to ``$TMPDIR/<repo>/<mod>``.
    Callers cannot pass an output path at all now, nor climb with ``..``."""
    rel = f"../../{module.parent.name}/{module.name}"
    stray = Path(runner.tempfile.gettempdir()) / module.parent.name / module.name
    for tool, args in (("dependency-map", [f"--output={rel}/out.json"]),
                       ("dependency-map", ["--file", f"{rel}/src/main/java/A.java"])):
        with pytest.raises(BbtgError, match="not an allowed option|may not hold"):
            _run(home, module, tmp_path / "out", *args, tool=tool)
    assert not stray.exists()
    assert not (tmp_path / "out").exists()


def test_link_then_dotdot_in_place_re_review_probe_b(home, module, tmp_path, probes):
    """Re-review 2, probe (b): with a link ``sub -> <elsewhere>/inner``,
    ``sub/../x`` collapsed as text is ``<module>/x``, but the OS opens
    ``<elsewhere>/x``. It is refused, and the check itself resolves links before
    ``..`` (it does not collapse ``..`` as text)."""
    elsewhere = tmp_path / "elsewhere"
    (elsewhere / "inner").mkdir(parents=True)
    (module / "sub").symlink_to(elsewhere / "inner")
    with pytest.raises(BbtgError):
        _run(home, module, tmp_path / "out", "--dir=sub/../x", tool=IN_PLACE)
    with pytest.raises(BbtgError, match="outside the module"):
        _run(home, module, tmp_path / "out", "--dir=sub/x", tool=IN_PLACE)
    assert not (tmp_path / "out").exists() and sorted(os.listdir(elsewhere)) == ["inner"]
    parsed = [("--dir", "sub/../x", runner.PATH)]
    with pytest.raises(BbtgError, match="outside the module"):
        runner._check_paths(IN_PLACE, parsed, module.resolve())
    # without the link the same text stays inside
    (module / "sub").unlink()
    (module / "sub").mkdir()
    runner._check_paths(IN_PLACE, parsed, module.resolve())


def test_paths_are_checked_again_in_the_view(home, module, tmp_path, monkeypatch):
    """The check runs against the directory the tool really runs in, after the
    view is made: a link that appears only in the view is caught."""
    (tmp_path / "secret").mkdir()
    (tmp_path / "secret" / "A.java").write_text("class S {}\n")
    copy = runner._copy_view

    def planting_copy(src, dest):
        n = copy(src, dest)
        (dest / "src" / "esc").symlink_to(tmp_path / "secret")
        return n

    monkeypatch.setattr(runner, "_copy_view", planting_copy)
    with pytest.raises(BbtgError, match="outside the module"):
        _run(home, module, tmp_path / "out", "--file", "src/esc/A.java")
    assert not (tmp_path / "out").exists()
    assert not list(Path(runner.tempfile.gettempdir()).glob("agentic-bbtg-view-*/svc/src/esc"))


# --- read-only view ------------------------------------------------------------------


def test_read_only_tools_never_write_the_module(home, module, tmp_path):
    before = {p: p.stat().st_mtime_ns for p in module.rglob("*")}
    with pytest.raises(BbtgTreeModified):
        _run(home, module, tmp_path / "out", fake="touch-src", tool="find-external-calls")
    assert {p: p.stat().st_mtime_ns for p in module.rglob("*")} == before
    assert not (module / ".bbtg").exists()


def test_relative_paths_are_passed_as_given(home, module, tmp_path):
    mp = _run(home, module, tmp_path / "out", "--path=.", tool="inspect-stack")
    assert _stdout(mp)["argv"] == ["--path=."]
    assert bbtg.load_manifest(mp)["argv"] == ["--path=."]


def test_write_to_the_real_module_is_caught(home, module, tmp_path):
    target = module / "src" / "main" / "java" / "A.java"
    with pytest.raises(BbtgTreeModified, match="outside its read-only view") as err:
        _run(home, module, tmp_path / "out", fake=f"write={target}")
    assert "src/main/java/A.java" in bbtg.load_manifest(err.value.manifest_path)["tree_changes"]


def test_view_leaves_out_links_and_git(home, module, tmp_path):
    (module / ".git").mkdir()
    (module / ".git" / "config").write_text("[core]\n")
    (module / "src" / "hosts").symlink_to("/etc/hosts")
    mp = _run(home, module, tmp_path / "out", fake="")
    m = bbtg.load_manifest(mp)
    assert any("1 link(s)" in w for w in m["warnings"])
    assert _stdout(mp)["env"]["GIT_CEILING_DIRECTORIES"] == str(Path(_stdout(mp)["cwd"]).parent)


# --- checkout pinned by commit (review Important 5) ----------------------------------


def test_expected_commit_is_checked(home, module, tmp_path):
    head = _git_home(home)
    m = bbtg.load_manifest(_run(home, module, tmp_path / "out",
                                settings=_settings(home, expected_commit=head)))
    assert m["bbtg_commit"] == head and m["expected_commit"] == head and not m["bbtg_dirty"]
    assert not any("expected_commit" in w for w in m["warnings"])
    assert head[:12] in m["context"]["producer"]
    other = "0" * 40
    with pytest.raises(BbtgError, match="expected_commit"):
        _run(home, module, tmp_path / "out2", settings=_settings(home, expected_commit=other))
    assert not (tmp_path / "out2").exists()
    m = bbtg.load_manifest(_run(home, module, tmp_path / "out3", settings=_settings(
        home, expected_commit=other, on_version_mismatch="warn")))
    assert any(other in w for w in m["warnings"])


def test_version_is_still_a_secondary_check(home, module, tmp_path):
    head = _git_home(home)
    with pytest.raises(BbtgError, match="1.9.0"):
        _run(home, module, tmp_path / "out",
             settings=_settings(home, expected_commit=head, expected_version="1.9.0"))


def test_expected_commit_needs_a_git_checkout(home, module, tmp_path):
    with pytest.raises(BbtgError, match="not a git checkout"):
        _run(home, module, tmp_path / "out", settings=_settings(home, expected_commit="a" * 40))


def test_unpinned_checkout_runs_with_a_warning(home, module, tmp_path):
    head = _git_home(home)
    m = bbtg.load_manifest(_run(home, module, tmp_path / "out"))
    assert m["bbtg_commit"] == head
    assert any("expected_commit is not set" in w for w in m["warnings"])


@pytest.mark.parametrize("change", ["modify", "untracked"])
def test_dirty_checkout_fails_closed(home, module, tmp_path, change):
    head = _git_home(home)
    if change == "modify":
        (home / TOOLS["dependency-map"].script).write_text(FAKE_TOOL + "\n# local change\n")
    else:
        (home / "skills" / "common_lib" / "extra.py").write_text("x = 1\n")
    with pytest.raises(BbtgError, match="uncommitted changes"):
        _run(home, module, tmp_path / "out", settings=_settings(home, expected_commit=head))
    m = bbtg.load_manifest(_run(home, module, tmp_path / "out2", settings=_settings(
        home, expected_commit=head, on_dirty="warn")))
    assert m["bbtg_dirty"] is True and any("uncommitted" in w for w in m["warnings"])


@pytest.mark.parametrize("edit", ["a", "b"])
def test_producer_depends_on_dirty_file_content(home, module, tmp_path, edit):
    """Re-review 2, Minor 3: with on_dirty: warn, two different edits of the same
    files give different producers (git status lists names only)."""
    head = _git_home(home)
    settings = _settings(home, expected_commit=head, on_dirty="warn")
    script = home / TOOLS["dependency-map"].script
    producers = []
    for text in ("\n# edit one\n", "\n# edit two\n"):
        script.write_text(FAKE_TOOL + text)
        if edit == "b":
            (home / "skills" / "common_lib" / "extra.py").write_text(text)
        producers.append(bbtg.context_key("dependency-map", module, settings=settings)["producer"])
        m = bbtg.load_manifest(_run(home, module, tmp_path / f"o{len(producers)}",
                                    settings=settings))
        assert m["context"]["producer"] == producers[-1] and m["bbtg_dirty"]
    assert producers[0] != producers[1]
    script.write_text(FAKE_TOOL)
    if edit == "b":
        (home / "skills" / "common_lib" / "extra.py").unlink()
    clean = _settings(home, expected_commit=head)
    assert bbtg.context_key("dependency-map", module, settings=clean)["producer"] not in producers


def test_edit_of_a_dirty_file_during_a_run_fails(home, module, tmp_path):
    head = _git_home(home)
    extra = home / "skills" / "common_lib" / "extra.py"
    extra.write_text("x = 1\n")
    with pytest.raises(BbtgTreeModified, match="changed the bbtg checkout"):
        _run(home, module, tmp_path / "out", fake=f"write={extra}",
             settings=_settings(home, expected_commit=head, on_dirty="warn"))


def test_checkout_changed_after_the_check_is_refused(home, module, tmp_path, monkeypatch):
    head = _git_home(home)
    extra = home / "skills" / "common_lib" / "extra.py"
    extra.write_text("x = 1\n")
    copy = runner._copy_view

    def editing_copy(src, dest):
        extra.write_text("x = 2\n")
        return copy(src, dest)

    monkeypatch.setattr(runner, "_copy_view", editing_copy)
    with pytest.raises(BbtgError, match="changed after it was checked"):
        _run(home, module, tmp_path / "out",
             settings=_settings(home, expected_commit=head, on_dirty="warn"))
    assert not (tmp_path / "out").exists()


def test_write_into_the_checkout_during_a_run_fails(home, module, tmp_path):
    head = _git_home(home)
    with pytest.raises(BbtgTreeModified, match="changed the bbtg checkout"):
        _run(home, module, tmp_path / "out", fake="write-home",
             settings=_settings(home, expected_commit=head))


def test_checkout_inside_another_repository_is_not_taken_for_git(tmp_path, module):
    outer = tmp_path / "outer"
    home = make_fake_bbtg(outer / "bbtg")
    _git_home(outer)
    assert bbtg.checkout_commit(home) == ""


# --- context store entries -----------------------------------------------------------


def test_context_entry_material(home, module, tmp_path):
    m = bbtg.load_manifest(_run(home, module, tmp_path / "out"))
    producer = m["context"].pop("producer")
    assert m["context"] == {"item": "bbtg-dependency-map",
                            "inputs": list(TOOLS["dependency-map"].context_inputs),
                            "path": "bbtg-dependency-map/stdout.txt"}
    assert re.fullmatch(rf"bbtg/dependency-map@{re.escape(VERSION)}#[0-9a-f]{{16}}", producer)
    for name, tool in TOOLS.items():
        if tool.context_inputs is None:
            continue
        for g in tool.context_inputs:
            from agentic_bbtg.context.digest import check_glob
            check_glob(g)


def test_result_tools_have_no_context_entry(home, module, tmp_path, probes):
    for name in (RESULT, IN_PLACE):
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
    assert entry["producer"] == bbtg.load_manifest(mp)["context"]["producer"]
    assert entry["inputs"] == [f"svc/{g}" for g in TOOLS["dependency-map"].context_inputs]
    res = ctx.resolve("bbtg-dependency-map", entry["producer"], entry["inputs"], rev,
                      "changed_only", None)
    assert res.status == HIT
    assert json.loads(res.files["bbtg-dependency-map/stdout.txt"].decode().splitlines()[0])
    assert "bbtg-dependency-map/bbtg/artifacts/dependency-map/result.json" in res.files
    assert "bbtg-dependency-map/stderr.txt" not in res.files


def test_save_to_context_refuses_failed_or_result_runs(home, module, tmp_path, probes):
    mp = _run(home, module, tmp_path / "out", fake="exit=2", check=False)
    with pytest.raises(BbtgError, match="status"):
        bbtg.save_to_context(mp, object(), run_id="r", base_commit="0" * 40)
    mp = _run(home, module, tmp_path / "out2", tool=RESULT)
    with pytest.raises(BbtgError, match="context"):
        bbtg.save_to_context(mp, object(), run_id="r", base_commit="0" * 40)


def test_tampered_output_file_is_refused(home, module, tmp_path):
    mp = _run(home, module, tmp_path / "out")
    (mp.parent / "stdout.txt").write_text("changed")
    with pytest.raises(BbtgError, match="sha256"):
        bbtg.context_files(mp)


# --- context key (review Important 4) ------------------------------------------------


def _producer(home, module, tmp_path, name, *args, tool="dependency-map", **kw):
    return bbtg.load_manifest(_run(home, module, tmp_path / name, *args, tool=tool,
                                   **kw))["context"]["producer"]


def test_producer_depends_on_arguments(home, module, tmp_path):
    a = _producer(home, module, tmp_path, "o1", "--file", "src/main/java/A.java")
    b = _producer(home, module, tmp_path, "o2", "--file=src/main/java/A.java")
    c = _producer(home, module, tmp_path, "o3", "--file", "src/main/java/B.java")
    d = _producer(home, module, tmp_path, "o4", "--file", "src/main/java/A.java",
                  "--method", "get")
    assert a == b and len({a, c, d}) == 3


def test_producer_depends_on_tool_name(home, module, tmp_path):
    a = _producer(home, module, tmp_path, "o1", "--file", "A.java")
    b = _producer(home, module, tmp_path, "o2", "--file", "A.java", tool="find-external-calls")
    assert a.split("@")[1].split("#")[1] != b.split("@")[1].split("#")[1]


def test_producer_depends_on_module_content(home, module, tmp_path):
    a = _producer(home, module, tmp_path, "o1")
    (module / "src" / "main" / "java" / "A.java").write_text("class A { int x; }\n")
    b = _producer(home, module, tmp_path, "o2")
    (module / "README.md").write_text("docs\n")
    c = _producer(home, module, tmp_path, "o3")
    assert len({a, b, c}) == 3


def test_producer_is_taken_over_the_view(home, module, tmp_path, monkeypatch):
    """Re-review 2, Minor 4: the key digests the bytes the tool reads (the view
    as made), not the module as it was before the lock and the copy."""
    before = bbtg.context_key("dependency-map", module, settings=_settings(home))
    copy = runner._copy_view

    def changing_copy(src, dest):
        n = copy(src, dest)
        (dest / "src" / "main" / "java" / "A.java").write_text("class A { int seen; }\n")
        return n

    monkeypatch.setattr(runner, "_copy_view", changing_copy)
    ran = bbtg.load_manifest(_run(home, module, tmp_path / "out"))["context"]["producer"]
    monkeypatch.setattr(runner, "_copy_view", copy)
    assert ran != before["producer"]
    (module / "src" / "main" / "java" / "A.java").write_text("class A { int seen; }\n")
    assert bbtg.context_key("dependency-map", module, settings=_settings(home))["producer"] == ran


def test_links_and_git_left_out_of_the_view_do_not_change_the_key(home, module, tmp_path):
    a = bbtg.context_key("dependency-map", module, settings=_settings(home))
    (module / ".git").mkdir()
    (module / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
    (module / "src" / "hosts").symlink_to("/etc/hosts")
    b = bbtg.context_key("dependency-map", module, settings=_settings(home))
    assert a == b
    assert bbtg.load_manifest(_run(home, module, tmp_path / "out"))["context"] == b


def test_producer_depends_on_bbtg_commit(home, module, tmp_path):
    first = _git_home(home)
    a = _producer(home, module, tmp_path, "o1", settings=_settings(home, expected_commit=first))
    (home / "skills" / "common_lib" / "more.py").write_text("y = 2\n")
    _git(home, "add", "-A")
    _git(home, "commit", "-q", "-m", "next")
    second = _git(home, "rev-parse", "HEAD")
    b = _producer(home, module, tmp_path, "o2", settings=_settings(home, expected_commit=second))
    assert first[:12] in a and second[:12] in b and a.split("#")[1] != b.split("#")[1]


def test_context_key_matches_the_run(home, module, tmp_path, probes):
    args = ["--file", "src/main/java/A.java"]
    key = bbtg.context_key("dependency-map", module, args, settings=_settings(home))
    m = bbtg.load_manifest(_run(home, module, tmp_path / "out", *args))
    assert key == m["context"]
    assert bbtg.context_key(RESULT, module, settings=_settings(home)) is None


def test_different_arguments_do_not_hit_each_other(home, module, tmp_path):
    from agentic_bbtg.context.manifest import ContextManifest, HIT, REFRESH
    from agentic_bbtg.context.store import PathContextStore
    repo = module.parent
    (module / "src" / "main" / "java" / "B.java").write_text("class B {}\n")
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "c")
    rev = _git(repo, "rev-parse", "HEAD")
    ctx = ContextManifest(PathContextStore(tmp_path / "ctx", "example/clinic"), repo,
                          "example/clinic",
                          clock=lambda: datetime(2026, 12, 18, tzinfo=timezone.utc))
    mp = _run(home, module, tmp_path / "out", "--file", "src/main/java/A.java")
    entry = bbtg.save_to_context(mp, ctx, run_id="run-1", base_commit=rev, module_rel="svc")
    other = bbtg.context_key("dependency-map", module, ["--file", "src/main/java/B.java"],
                             settings=_settings(home))
    res = ctx.resolve(other["item"], other["producer"], entry["inputs"], rev, "changed_only", None)
    assert res.status == REFRESH and res.reason == "producer-changed"
    same = bbtg.context_key("dependency-map", module, ["--file", "src/main/java/A.java"],
                            settings=_settings(home))
    res = ctx.resolve(same["item"], same["producer"], entry["inputs"], rev, "changed_only", None)
    assert res.status == HIT


# --- configuration -------------------------------------------------------------------


def test_defaults_have_an_empty_bbtg_section():
    d = load_defaults()["bbtg"]
    assert d == {"home": "", "expected_commit": "", "expected_version": "",
                 "on_version_mismatch": "fail", "on_dirty": "fail", "timeout_sec": 600,
                 "python": ""}


def test_bbtg_section_is_org_only():
    assert not [p for p in config_load.STRICTNESS if p.startswith("bbtg")]


def test_schema_rejects_bad_bbtg_values():
    from agentic_bbtg.schemas import SchemaError
    base = load_defaults()
    for bad in ({"on_version_mismatch": "ignore"}, {"timeout_sec": 0},
                {"expected_version": "latest"}, {"extra": 1}, {"on_dirty": "ignore"},
                {"expected_commit": "83ea6fd"}, {"expected_commit": "A" * 40}):
        cfg = {**base, "bbtg": {**base["bbtg"], **bad}}
        with pytest.raises(SchemaError):
            schemas.validate("config", cfg)


def test_settings_reject_bad_values(home):
    with pytest.raises(BbtgError):
        BbtgSettings.from_config({"bbtg": {"home": str(home), "on_version_mismatch": "maybe"}})
    with pytest.raises(BbtgError):
        BbtgSettings.from_config({"bbtg": {"home": str(home), "timeout_sec": -1}})
    with pytest.raises(BbtgError, match="on_dirty"):
        BbtgSettings.from_config({"bbtg": {"home": str(home), "on_dirty": "maybe"}})
    for bad in ("83ea6fd", "g" * 40, "A" * 40, 7):
        with pytest.raises(BbtgError, match="expected_commit"):
            BbtgSettings.from_config({"bbtg": {"home": str(home), "expected_commit": bad}})


def test_package_ships_no_bbtg_source():
    """bbtg is an external dependency: only the wrapper and NOTICE live here."""
    pkg = Path(bbtg.__file__).parent
    assert sorted(p.name for p in pkg.iterdir() if p.name != "__pycache__") == \
        ["NOTICE.md", "__init__.py", "runner.py"]
    assert "not vendored" in (pkg / "NOTICE.md").read_text()


# --- real checkout (pytest -m bbtg, AGENTIC_BBTG_BBTG_HOME=<bbtg checkout>) ------------

REAL_HOME = os.environ.get("AGENTIC_BBTG_BBTG_HOME", "")
real = pytest.mark.bbtg
# The pin in NOTICE.md.
PINNED_COMMIT = "83ea6fdb51934a6202084aeb660d92de8e0e9b56"
PINNED_VERSION = "1.1.6"


@pytest.fixture(scope="session")
def _real_clone(tmp_path_factory) -> Path:
    """A clone of the checkout's HEAD in a temporary directory: the tests and the
    tools write only there, never into the checkout itself."""
    if not REAL_HOME:
        pytest.skip("AGENTIC_BBTG_BBTG_HOME is not set")
    clone = tmp_path_factory.mktemp("bbtg-real") / "bbtg"
    subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "clone", "-q", "--no-hardlinks",
                    "--", REAL_HOME, str(clone)], check=True, capture_output=True)
    return clone


@pytest.fixture
def real_home(_real_clone) -> Path:
    return _real_clone


def _real_settings(home: Path) -> BbtgSettings:
    return BbtgSettings.from_config({"bbtg": {"home": str(home),
                                              "expected_commit": bbtg.checkout_commit(home),
                                              "expected_version": bbtg.checkout_version(home),
                                              "python": sys.executable}})


@real
def test_real_checkout_is_the_pinned_commit(real_home):
    assert bbtg.checkout_commit(Path(REAL_HOME)) == PINNED_COMMIT
    assert bbtg.checkout_commit(real_home) == PINNED_COMMIT
    assert bbtg.checkout_version(real_home) == PINNED_VERSION
    checked = bbtg.check_checkout(BbtgSettings.from_config({"bbtg": {
        "home": REAL_HOME, "expected_commit": PINNED_COMMIT,
        "expected_version": PINNED_VERSION}}))
    assert not checked.dirty and not checked.warnings


@real
def test_real_checkout_has_every_tool(real_home):
    home = real_home
    assert (home / bbtg.LIBRARY_DIR).is_dir()
    for tool in TOOLS.values():
        assert (home / tool.script).is_file(), tool.script


SELFTESTS = ["common_lib", *TOOLS]


@real
@pytest.mark.parametrize("skill", SELFTESTS)
def test_real_selftests_pass(real_home, skill):
    home = real_home
    if not (home / "skills" / skill / "selftest.py").is_file():
        pytest.skip(f"{skill} has no selftest in this checkout")
    res = subprocess.run([sys.executable, "-B", "tests/run_selftests.py", "--skill", skill],
                         cwd=home, capture_output=True, text=True, timeout=900)
    assert res.returncode == 0, res.stdout[-2000:] + res.stderr[-2000:]


@real
def test_real_fixture_tests_pass(real_home):
    home = real_home
    pytest.importorskip("tree_sitter", reason="bbtg's run_tests.py needs tree-sitter")
    res = subprocess.run([sys.executable, "-B", "tests/run_tests.py"], cwd=home,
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
    res = subprocess.run([sys.executable, "-B", str(home / TOOLS[tool].script), *args], cwd=mod,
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
def test_real_outputs_match_running_bbtg_directly(real_home, tmp_path, tool, args):
    settings = _real_settings(real_home)
    mod = _clinic(tmp_path / "repo")
    direct_out, direct_files = _direct(settings.home, tool, mod, args)
    mp = bbtg.run(tool, mod, tmp_path / "out", args, settings=settings)
    out, files = _wrapped(mp)
    assert files == direct_files and files
    assert out == direct_out
    assert not (mod / ".bbtg").exists()
    assert bbtg.load_manifest(mp)["tree_changes"] == []


@real
def test_real_endpoints_and_dependencies(real_home, tmp_path):
    settings = _real_settings(real_home)
    mod = _clinic(tmp_path / "repo")
    mp = bbtg.run("dependency-map", mod, tmp_path / "out", ["--file", CONTROLLER],
                  settings=settings)
    out, files = _wrapped(mp)
    text = out + "".join(b.decode(errors="replace") for b in files.values())
    for word in ("/owners/{id}", "GET", "POST", "OwnerService", "OwnerRepository",
                 "findByLastName", "OWNERS"):
        assert word in text, word
    mp = bbtg.run("find-external-calls", mod, tmp_path / "out2",
                  ["--file", CONTROLLER, "--include-di-analysis"], settings=settings)
    out, files = _wrapped(mp)
    assert "VisitClient" in out + "".join(b.decode(errors="replace") for b in files.values())


def _json(out: str) -> Any:
    return json.JSONDecoder().raw_decode(out[out.index("{"):])[0]


def _drop_differing(a: Any, b: Any) -> tuple[Any, Any]:
    """Drop the keys whose values differ between two runs of the same input
    (times and durations), recursively."""
    if isinstance(a, dict) and isinstance(b, dict):
        keys = [k for k in a if k in b]
        pairs = {k: _drop_differing(a[k], b[k]) for k in keys}
        return ({k: p[0] for k, p in pairs.items() if p[0] == p[1]},
                {k: p[1] for k, p in pairs.items() if p[0] == p[1]})
    return a, b


@real
def test_real_inspect_stack_reads_the_module_not_its_neighbour(real_home, tmp_path):
    settings = _real_settings(real_home)
    mod = _clinic(tmp_path / "repo")
    mp = bbtg.run("inspect-stack", mod, tmp_path / "out", ["--path", "."], settings=settings)
    stack = _json((mp.parent / "stdout.txt").read_text())
    text = json.dumps(stack).lower()
    assert "mysql" in text and "postgresql" not in text
    d1 = _json(_direct(settings.home, "inspect-stack", mod, ["--path", "."])[0])
    d2 = _json(_direct(settings.home, "inspect-stack", mod, ["--path", "."])[0])
    stable, _ = _drop_differing(d1, d2)
    wrapped, direct = _drop_differing(stack, stable)
    assert wrapped == direct and set(stack) == set(d1)
    assert "mysql" in json.dumps(direct).lower()
