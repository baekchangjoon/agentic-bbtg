import json
import os
import re
import shutil
import subprocess
import threading
import uuid
from pathlib import Path

import pytest
import yaml

from tests.harness.outside_support import (THREAD_PREFIX, all_stores, fakes, open_run,  # noqa: F401 (fixtures)
                                           open_store, outside, second_fakes, unused_port)

REPO_ROOT = Path(__file__).resolve().parents[2]


def git(workdir: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(workdir), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def workdir(tmp_path: Path) -> Path:
    path = tmp_path / "target-repo"
    path.mkdir()
    git(path, "init", "-q")
    git(path, "config", "user.email", "test@example.invalid")
    git(path, "config", "user.name", "test")
    (path / "README.md").write_text("# target\n")
    git(path, "add", "-A")
    git(path, "commit", "-q", "-m", "init")
    return path


def write_policy(project_root: Path, **overrides) -> None:
    """Overrides use the flat test vocabulary and are mapped onto the YAML layout."""
    path = project_root / "policy/policy.yaml"
    data = yaml.safe_load(path.read_text())
    for key, value in overrides.items():
        if key == "actions":
            data["actions"] = value
        elif key == "limits":
            data["limits"].update(value)
        elif key == "format_rules":
            data["format_rules"] = value
        elif key == "secrets":
            data["secrets"] = value
        elif key == "agent":   # tests that do not name the role keep the one the fixture set
            data["agent"] = {"main_role": (data.get("agent") or {}).get("main_role", "judge_only"), **value}
        elif key == "notify":
            data["notify"] = value
        elif key == "evaluation":
            data["evaluation"] = value
        elif key == "notify_channel":
            data["notify"]["channel"] = value
        elif key == "final_check_enabled":
            data["final_check"]["enabled"] = value
        elif key == "clean_run":
            data["final_check"]["clean_run"] = value
        elif key == "host_commands":
            data["execution"]["host_commands"] = value
        elif key == "mounts":
            data["execution"]["mounts"] = value
        elif key == "context":
            data["context"] = value
        elif key == "tests":   # the whole item: what is written here may be of any shape
            data["tests"] = value
        else:
            raise KeyError(key)
    path.write_text(yaml.safe_dump(data, allow_unicode=True))


def named_skills(body: str, names: list[str]) -> list[str]:
    """The names that occur in `body` as a whole name. Boundaries are ASCII only, so that a Korean particle
    attached to a name (`run-tests를`) still counts, while a longer word or path (`surefire-reports`) does not."""
    return [name for name in names if re.search(rf"(?<![A-Za-z0-9_-]){re.escape(name)}(?![A-Za-z0-9_-])", body)]


def write_policy_image(project_root: Path, image: str) -> None:
    path = project_root / "policy/policy.yaml"
    data = yaml.safe_load(path.read_text())
    data["execution"]["image"] = image
    path.write_text(yaml.safe_dump(data, allow_unicode=True))


def add_skill(project_root: Path, name: str, summary: str, body: str = "## 목표\n시험용\n",
               use_when: str = "", head: str = "") -> None:
    folder = project_root / "skills" / name
    folder.mkdir(parents=True, exist_ok=True)
    # head keeps the earlier way of asking for a flag ("own_session: true"); it is written as metadata
    description = f"{summary}. 쓸 때: {use_when}" if use_when else summary
    flags = [key for key in ("own_session", "read_only") if f"{key}: true" in head]
    metadata = "metadata:\n" + "".join(f'  {key.replace("_", "-")}: "true"\n' for key in flags) if flags else ""
    (folder / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: {json.dumps(description, ensure_ascii=False)}\n{metadata}---\n{body}")


@pytest.fixture
def project_root(tmp_path: Path) -> Path:
    root = tmp_path / "project"
    (root / "agent/context").mkdir(parents=True)
    (root / "policy").mkdir()
    shutil.copy(REPO_ROOT / "policy/policy.yaml", root / "policy/policy.yaml")
    # These tests exercise one tool at a time from whichever session is at hand, so every session
    # has every tool here. The split of roles that ships as the default is tested in test_roles.py.
    data = yaml.safe_load((root / "policy/policy.yaml").read_text())
    data["agent"] = {**(data.get("agent") or {}), "main_role": "judge_and_work"}
    # the second, clean run of the final check doubles every commit: on only where a test is about it
    data["final_check"] = {**(data.get("final_check") or {}), "clean_run": False}
    (root / "policy/policy.yaml").write_text(yaml.safe_dump(data, allow_unicode=True))
    image = os.environ.get("BBTG_SANDBOX_IMAGE")
    if image:
        write_policy_image(root, image)
    definition = REPO_ROOT / "agent/context/test-definition.md"
    (root / "agent/context/test-definition.md").write_text(
        definition.read_text() if definition.exists() else "REST Assured\n"
    )
    (root / "agent/main.md").write_text("# 메인 에이전트 (시험용)\n")
    (root / "agent/context/goal.md").write_text("# 목표 (시험용)\n")
    add_skill(root, "sample-skill", "시험용 스킬")
    return root


@pytest.fixture
def make_ctx(workdir: Path, project_root: Path, request, tmp_path):
    from harness.context import RunContext

    def factory(**overrides):
        values = dict(
            run_id="run-" + uuid.uuid4().hex[:8],
            workdir=workdir,
            project_root=project_root,
            policy_path=project_root / "policy/policy.yaml",
            runtime_name="fake",
            request="테스트 요청",
            trigger={"kind": "manual", "base": None, "head": None, "pr": None, "repo": None},
        )
        values.update(overrides)
        values.setdefault("state_dir", tmp_path / "run-state" / values["run_id"])
        request.node._bbtg_run_ids.append(values["run_id"])
        return RunContext(**values)

    return factory


def record_start_of(ctx) -> None:
    """What entry.run does before the first session, for a test that builds its executor itself. Called through the
    entry module, so that it starts no container in a test without the docker mark (_no_start_record_without_docker)."""
    from harness import entry
    from harness.policy import load_policy
    from harness.sandbox import Sandbox

    entry.record_start(ctx.state_dir, Sandbox(ctx.run_id, ctx.workdir, load_policy(ctx.policy_path, ctx).image,
                                              kind="git"))


def write_test(workdir: Path, name: str, content: str = "x") -> None:
    """A new file where the default policy has a run put them (tests.dir)."""
    path = workdir / "src/bbtg" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)


class SpyNotifier:
    def __init__(self, ok: bool = True):
        self.sent = []
        self.ok = ok

    def send(self, title, body, context):
        from types import SimpleNamespace

        from harness.notify.base import NotifyResult

        self.sent.append(SimpleNamespace(title=title, body=body, context=context))
        return NotifyResult(self.ok, "sent" if self.ok else "transport failed")


@pytest.fixture
def fake_runtime():
    from harness.runtime.fake import FakeRuntime

    def factory(scripts, **kwargs):
        return FakeRuntime(scripts, **kwargs)

    return factory


@pytest.fixture
def executor_with_policy(make_ctx, project_root):
    """Builds a main-agent ToolExecutor after applying policy overrides."""
    from harness.context import AgentRef
    from harness.runtime.fake import FakeRuntime
    from harness.tools.executor import build_executor

    def factory(notifier=None, runtime=None, **overrides):
        if overrides:
            write_policy(project_root, **overrides)
        ctx = make_ctx()
        runtime = runtime or FakeRuntime([], notifier=notifier)
        built = build_executor(ctx, AgentRef("main", None, 0), runtime, notifier)
        record_start_of(ctx)
        return built

    return factory


@pytest.fixture
def executor(executor_with_policy):
    return executor_with_policy()


def fake_docker(fake_bin: Path) -> Path:
    """A `docker` in fake_bin that notes its arguments there and fails, except that it says the sandbox image is there
    (a run without one is refused). For a harness run as a child process, where no fixture keeps it from starting a
    container: put fake_bin first on its PATH."""
    docker = fake_bin / "docker"
    docker.write_text(f'#!/bin/sh\necho "$*" >> "{fake_bin}/docker-calls"\n'
                      '[ "$1 $2" = "image inspect" ] && exit 0\nexit 1\n')
    docker.chmod(0o755)
    return docker


def docker_ps(label: str) -> list[str]:
    out = subprocess.run(
        ["docker", "ps", "-a", "--filter", f"label={label}", "--format", "{{.Names}}"],
        capture_output=True, text=True, check=True,
    ).stdout.split()
    return out


@pytest.fixture(autouse=True)
def _no_start_record_without_docker(request):
    """entry.run lists the starting files in a container. A test without the docker mark starts none, so there the
    listing does nothing. Not through the monkeypatch fixture: taking it here would set it up early for every test,
    and so undo what a test patches only after that test's own fixtures have checked it."""
    with pytest.MonkeyPatch.context() as patch:
        if not request.node.get_closest_marker("docker"):
            patch.setattr("harness.entry.record_start", lambda state_dir, sandbox: None)
            patch.setattr("harness.entry.require_image", lambda image: None)   # nor does it ask Docker for the image
        yield


@pytest.fixture(autouse=True)
def _remove_test_containers(request):
    """Removes only the containers this test's runs started (label bbtg-run=<run_id>)."""
    created: list[str] = []
    request.node._bbtg_run_ids = created
    yield
    if request.node.get_closest_marker("docker"):
        from harness.sandbox import Sandbox

        for run_id in created:
            Sandbox.remove_for_run(run_id)
            assert docker_ps(f"bbtg-run={run_id}") == []


@pytest.fixture(scope="session", autouse=True)
def _no_fake_service_left():
    yield
    left = [thread.name for thread in threading.enumerate() if thread.name.startswith(THREAD_PREFIX)]
    assert left == []
