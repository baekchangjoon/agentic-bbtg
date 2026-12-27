"""Shared helpers for the evaluator tests. The evaluator is always called out of process."""
from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import textwrap
import uuid
from dataclasses import dataclass
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_RULES_DIR = REPO_ROOT / "evaluator" / "rules"
BBTG_EVAL = Path(sys.executable).parent / "bbtg-eval"
COMMANDS_WITH_JSON = ("format", "full")


@dataclass(frozen=True)
class EvalRun:
    code: int
    stdout: str
    data: dict | None
    stderr: str = ""


def run_eval(cwd: Path, *args: str, env: dict[str, str] | None = None) -> EvalRun:
    """Run the installed `bbtg-eval` in `cwd`; for format/full the JSON result is read back.

    `env` adds variables to the inherited environment.
    """
    with tempfile.TemporaryDirectory() as scratch:
        json_path = Path(scratch) / "result.json"
        command = [str(BBTG_EVAL), *args]
        if args and args[0] in COMMANDS_WITH_JSON and "--json" not in args:
            command += ["--json", str(json_path)]
        completed = subprocess.run(command, cwd=cwd, capture_output=True, text=True,
                                   env={**os.environ, **(env or {})})
        data = json.loads(json_path.read_text(encoding="utf-8")) if json_path.exists() else None
    return EvalRun(code=completed.returncode, stdout=completed.stdout, data=data, stderr=completed.stderr)


def rules_dir(tmp_path: Path, **levels: str) -> Path:
    """A copy of the bundled rules folder; keyword names use `_` for `-` (no_fixed_wait="warn")."""
    index = 0
    while (target := tmp_path / f"rules-{index}").exists():
        index += 1
    shutil.copytree(DEFAULT_RULES_DIR, target)
    config_path = target / "config.yaml"
    config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    for name, level in levels.items():
        config["rules"].setdefault(name.replace("_", "-"), {})["level"] = level
    config_path.write_text(yaml.safe_dump(config, allow_unicode=True), encoding="utf-8")
    return target


@pytest.fixture(autouse=True)
def no_tool_containers_left(request):
    """`--base` on the host runs git in throwaway containers labelled bbtg-eval-tool."""
    yield
    if request.node.get_closest_marker("docker"):
        left = subprocess.run(["docker", "ps", "-aq", "--filter", "label=bbtg-eval-tool"],
                              capture_output=True, text=True).stdout.split()
        assert left == []


TEST_LABEL = "bbtg-eval-test"
SANDBOX_IMAGE = os.environ.get("BBTG_SANDBOX_IMAGE", "bbtg-sandbox:local")
"""The image test commands start containers from: it exists locally, so nothing is pulled."""


def docker_ids(kind: str, label: str) -> list[str]:
    """Ids (names for volumes) of the resources carrying exactly `label=<value>`; kind: container, network, volume."""
    listing = {"container": ["ps", "-aq"], "network": ["network", "ls", "-q"], "volume": ["volume", "ls", "-q"]}
    return subprocess.run(["docker", *listing[kind], "--filter", f"label={label}"],
                          capture_output=True, text=True, check=True).stdout.split()


@pytest.fixture
def test_label(request):
    """A value unique to this test. Every container, network and volume a test command creates carries
    `bbtg-eval-test=<value>` (use $LABEL in commands as `--label bbtg-eval-test=<value>`); at the end,
    on every exit path, only those are removed and none may be left."""
    value = f"{request.node.name[:40]}-{uuid.uuid4().hex[:12]}".replace("[", "-").replace("]", "").replace("_", "-")
    label = f"{TEST_LABEL}={value}"
    try:
        yield value
    finally:
        for kind, remove in (("container", ["rm", "-f", "-v"]), ("network", ["network", "rm"]),
                             ("volume", ["volume", "rm", "-f"])):
            try:  # a failure on one kind must not skip the others; the assertion below still decides
                found = docker_ids(kind, label)
                if found:
                    subprocess.run(["docker", *remove, *found], capture_output=True)
            except (OSError, subprocess.CalledProcessError):
                pass
        assert [docker_ids(kind, label) for kind in ("container", "network", "volume")] == [[], [], []]


STRUCTURE_RULE_NAMES = ("out_of_process", "db_compare", "parallel_on", "event_declared", "suspected_defect_reason",
                        "rest_db_fixture", "rest_stub_fixture", "coverage_per_test")


def patterns_only(tmp_path: Path, **levels: str) -> Path:
    """A rules folder copy with every structure rule off, so only pattern rules decide the verdict."""
    return rules_dir(tmp_path, **{**dict.fromkeys(STRUCTURE_RULE_NAMES, "off"), **levels})


def structure_only(tmp_path: Path, *names: str) -> Path:
    """A rules folder copy where of the structure rules only the named ones are on (names use `_`)."""
    return patterns_only(tmp_path, **dict.fromkeys(names, "block"))


@pytest.fixture
def coverage_off(tmp_path: Path) -> Path:
    return rules_dir(tmp_path, coverage_per_test="off")


@pytest.fixture
def structure_off(tmp_path: Path) -> Path:
    """For tests about choosing files and the result frame, where no rule should decide the verdict."""
    return patterns_only(tmp_path)


FORMAT_RULE_NAMES = (*STRUCTURE_RULE_NAMES, "no_in_process_boot", "no_fixed_wait", "no_unexplained_skip")


def format_off(tmp_path: Path, **levels: str) -> Path:
    """A rules folder copy with every rule off except the named ones, so Semgrep is not even started."""
    return rules_dir(tmp_path, **{**dict.fromkeys(FORMAT_RULE_NAMES, "off"), **levels})


FAKE_RUNNER = Path(__file__).resolve().parent / "fake_runner.py"


def fake_command(tmp_path: Path, plan: dict) -> str:
    """Writes `plan` (see fake_runner.py) to a fresh folder `fake-<n>` and returns the command running it."""
    index = 0
    while (folder := tmp_path / f"fake-{index}").exists():
        index += 1
    folder.mkdir()
    plan_path = folder / "plan.json"
    plan_path.write_text(json.dumps(plan), encoding="utf-8")
    return f"python3 {shlex.quote(str(FAKE_RUNNER))} {shlex.quote(str(plan_path))}"


def java(tmp_path: Path, relative: str, source: str) -> Path:
    path = tmp_path / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(source).lstrip(), encoding="utf-8")
    return path


def git(workdir: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(workdir), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def init_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    git(path, "init", "-q")
    git(path, "config", "user.email", "test@example.invalid")
    git(path, "config", "user.name", "test")
    return path


def commit_all(path: Path, message: str) -> str:
    git(path, "add", "-A")
    git(path, "commit", "-q", "-m", message)
    return git(path, "rev-parse", "HEAD")
