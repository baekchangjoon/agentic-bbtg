"""Fixture for the end-to-end acceptance tests of ``run-declarative`` (test_at_e2e.py).

``declarative_run(script, ...)`` builds a target repository with a pull request,
writes the agent's script and runs the product out of process::

    python tests/declarative/e2e_entry.py run-declarative --repo <checkout>
        --remote <bare remote> --trigger pr --event <event.json>
        --org-policy <policy.yaml> --run-id <id> --state-dir <dir> [--policy <file>]

What is real: the CLI, configuration, rule table, guard, guard server, MCP proxy,
session, gates, records and git. What is a double: the agent
(``scripted_agent.py`` behind a shim named ``kiro-cli``, which plays the script the
test wrote, in the order the test wrote it) and the build place
(``e2e_entry.DeclarativeBuild``: no containers, no Maven).

It returns a :class:`DeclarativeOutcome`: what a reviewer could read afterwards
(exit code, output, the agent's log, the remote's branches and record refs), read
with plain git and plain files.

Every run is checked for leftovers when the test ends (:meth:`DeclarativeOutcome.leaks`):
the product, the agent and the MCP proxy are gone, and so are the guard's socket
directory and the agent's profile directory. Only processes and directories this
run made are looked at and, if they are still there, removed.

Git: this machine's global git configuration has a ``core.hooksPath`` whose
post-checkout hook writes into fresh repositories, and the e2e harness's
``git_env()`` drops ``GIT_CONFIG_GLOBAL``. So for the length of a test ``HOME``
points at an empty directory (the harness and the product both pass ``HOME`` on
to git), and the product also gets ``GIT_CONFIG_GLOBAL=/dev/null`` and
``GIT_CONFIG_NOSYSTEM=1``.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import pytest
import yaml

from e2e.harness.driver import BASE_POLICY, deep_merge
from e2e.harness.outcome import Decision, Outcome
from e2e.harness.target_repo import TargetRepo

HERE = Path(__file__).resolve().parent
SRC = HERE.parents[1] / "src"
ENTRY = HERE / "e2e_entry.py"
SCRIPTED_AGENT = HERE / "scripted_agent.py"
SUBCOMMAND = "run-declarative"
BUILD_PLAN_ENV = "AGENTIC_BBTG_DECL_BUILD"
WORK_PREFIX = "agentic-bbtg/work/"
PR_BRANCH = "feature/declarative"
RUN_TIMEOUT_SEC = 180.0      # hard limit of one product run
GONE_WAIT_SEC = 10.0         # how long leftovers get to go away
HANG_WAIT_SEC = 90.0         # how long the agent gets to reach its hang step
SOCKET_DIR_PREFIX = "abg-"                    # declarative/server.py
PROFILE_DIR_PREFIX = "agentic-bbtg-guard-"    # declarative/session.py

TARGET_A = "POST /owners/{id}/pets"
TARGET_B = "PUT /owners/{id}"
DEFAULT_ENDPOINTS = (TARGET_A, TARGET_B)

_STRIPPED_ENV = ("KIRO_", "ANTHROPIC_", "AWS_", "JIRA_", "OPENAI_")


def generated_class(target: str) -> str:
    """The generated class of a REST target (name rule {PathPascal}{Method}BlackBoxTest)."""
    method, path = target.split(" ", 1)
    pascal = "".join(w[:1].upper() + w[1:] for w in re.split(r"[^A-Za-z0-9]+", path) if w)
    return f"{pascal}{method.capitalize()}BlackBoxTest"


def process_gone(pid: int) -> bool:
    """True when ``pid`` is not running (a zombie not yet reaped counts as gone)."""
    out = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True)
    state = out.stdout.strip()
    return not state or state.startswith("Z")


def _wait_until(condition: Callable[[], bool], timeout: float) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if condition():
            return True
        time.sleep(0.05)
    return bool(condition())


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text("utf-8"))
    except (OSError, ValueError):
        return None


@dataclass
class LiveRun:
    """A run whose agent is waiting in a ``hang`` step: what a test may inspect."""

    snapshot_dir: Path           # the agent session's working directory
    state_dir: Path
    temp_root: Path              # the product's TMPDIR
    agent_log: dict
    private_files: list[Path]    # the script, the agent's log, the build plan

    def snapshot_files(self) -> list[Path]:
        return sorted(p for p in self.snapshot_dir.rglob("*") if p.is_file() or p.is_symlink())


@dataclass
class DeclarativeOutcome:
    run_id: str
    exit_code: int
    stdout: str
    stderr: str
    seconds: float
    command: list[str]
    remote: Path
    pr_head: str                 # the PR branch's tip before the run
    targets: tuple[str, ...]
    state_dir: Path
    temp_root: Path
    base: Path                   # everything of this run but temp_root
    agent_log_file: Path
    script_file: Path
    build_plan_file: Path
    records: Outcome
    product_pid: int
    inspected: bool = False      # the during_hang callback ran
    _checked: bool = field(default=False, repr=False)

    # -- what the product said ---------------------------------------------------

    @property
    def output(self) -> str:
        return self.stdout + "\n" + self.stderr

    @property
    def result(self) -> dict | None:
        """The JSON line the CLI prints when a run got as far as a result."""
        for line in reversed(self.stdout.splitlines()):
            line = line.strip()
            if line.startswith("{"):
                try:
                    doc = json.loads(line)
                except ValueError:
                    continue
                if isinstance(doc, dict):
                    return doc
        return None

    def summary(self) -> str:
        return (f"exit {self.exit_code} after {self.seconds:.1f}s: {' '.join(self.command)}\n"
                f"--- stdout\n{self.stdout[-3000:]}\n--- stderr\n{self.stderr[-3000:]}")

    # -- what the agent saw --------------------------------------------------------

    @property
    def agent_log(self) -> dict | None:
        """The scripted agent's log, or None when no agent process was started."""
        return _read_json(self.agent_log_file)

    @property
    def agent_started(self) -> bool:
        return self.agent_log_file.exists()

    @property
    def prompts(self) -> list[str]:
        """Full text of every prompt the agent received."""
        return list((self.agent_log or {}).get("prompts") or [])

    @property
    def mcp_results(self) -> list[dict]:
        """``{"tool", "args", "result"}`` of every guard call the agent made."""
        return list((self.agent_log or {}).get("mcp_results") or [])

    def replies(self, tool: str | None = None, target: str | None = None) -> list[dict]:
        """The guard's replies as the agent got them through the MCP proxy:
        ``{"tool", "target", "is_error", "outcome", "detail", "unmet"}``."""
        out = []
        for entry in self.mcp_results:
            args = entry.get("args") or {}
            if tool is not None and entry.get("tool") != tool:
                continue
            if target is not None and args.get("target") != target:
                continue
            result = (entry.get("result") or {}).get("result") or {}
            content = result.get("content") or [{}]
            try:
                reply = json.loads(content[0].get("text") or "{}")
            except ValueError:
                reply = {}
            out.append({"tool": entry.get("tool"), "target": args.get("target"),
                        "is_error": result.get("isError"), "outcome": reply.get("outcome"),
                        "detail": reply.get("detail"), "unmet": reply.get("unmet")})
        return out

    # -- what the run left on the remote ---------------------------------------------

    @property
    def work_branch(self) -> str:
        return f"{WORK_PREFIX}{self.run_id}"

    @property
    def commits(self) -> list[str]:
        """Commits of the work branch on top of the PR's head (newest first)."""
        if self.records.branch_sha(self.work_branch) is None:
            return []
        return self.records.commits_on(self.work_branch, self.pr_head)

    @property
    def committed_files(self) -> list[str]:
        if self.records.branch_sha(self.work_branch) is None:
            return []
        return self.records.changed_paths(self.pr_head, self.work_branch)

    def committed_test(self, target: str) -> str | None:
        """The committed test class of ``target`` (its text), or None."""
        name = f"/{generated_class(target)}.java"
        for path in self.committed_files:
            if path.endswith(name):
                return self.records.text(f"refs/heads/{self.work_branch}", path)
        return None

    @property
    def guard_calls(self) -> list[dict]:
        """``runs/<run-id>/guard-calls.json``: one entry per guard call."""
        doc = self.records.run_artifact("guard-calls")
        return list((doc or {}).get("calls") or [])

    def call_sequence(self) -> list[tuple[str, str | None]]:
        return [(c.get("tool"), c.get("target")) for c in self.guard_calls]

    @property
    def backlog(self) -> list[dict]:
        return self.records.backlog()

    def backlog_reasons(self) -> dict[str, str]:
        """target -> reason, of this run's backlog entries."""
        return {b["target"]: b["reason"] for b in self.backlog
                if b.get("last_run") == self.run_id}

    def backlog_notes(self) -> dict[str, str]:
        """target -> note (the agent's own reason for a deferred target), of this
        run's backlog entries that have one."""
        return {b["target"]: b["note"] for b in self.backlog
                if b.get("last_run") == self.run_id and "note" in b}

    @property
    def cost(self) -> dict | None:
        """``runs/<run-id>/cost.json``: what the run spent and its caps."""
        return self.records.run_artifact("cost")

    def decisions(self, kind: str | None = None) -> list[Decision]:
        found = self.records.decisions()
        return [d for d in found if kind is None or d.kind == kind]

    # -- leftovers ------------------------------------------------------------------

    def _pids(self) -> dict[str, int]:
        log = self.agent_log or {}
        pids = {"product": self.product_pid}
        if isinstance(log.get("pid"), int):
            pids["scripted agent"] = log["pid"]
        if isinstance(log.get("mcp_pid"), int):
            pids["MCP proxy"] = log["mcp_pid"]
        return pids

    def _processes_naming_this_run(self) -> dict[int, str]:
        """Processes whose command line names a path only this run has."""
        marks = (str(self.temp_root), str(self.base))
        out = subprocess.run(["ps", "-axo", "pid=,command="], capture_output=True, text=True)
        found = {}
        for line in out.stdout.splitlines():
            pid, _, command = line.strip().partition(" ")
            if pid.isdigit() and int(pid) != os.getpid() and any(m in command for m in marks):
                found[int(pid)] = command[:300]
        return found

    def _temp_dirs(self) -> list[Path]:
        """The guard's socket directory and the agent's profile directory of this run."""
        dirs = []
        log = self.agent_log or {}
        if isinstance(log.get("cwd"), str):
            dirs.append(Path(log["cwd"]))
        command = log.get("mcp_command") or []
        if "--socket" in command[:-1]:
            dirs.append(Path(command[command.index("--socket") + 1]).parent)
        if self.temp_root.is_dir():
            dirs += [p for p in self.temp_root.iterdir()
                     if p.name.startswith((SOCKET_DIR_PREFIX, PROFILE_DIR_PREFIX))]
        return sorted(set(dirs))

    def leaks(self, wait: float = GONE_WAIT_SEC) -> list[str]:
        """What this run left behind: processes it started and temporary
        directories it made. Empty when it cleaned up."""
        _wait_until(lambda: all(process_gone(pid) for pid in self._pids().values())
                    and not self._processes_naming_this_run()
                    and not any(p.exists() for p in self._temp_dirs()), wait)
        found = [f"{name} (pid {pid}) is still running"
                 for name, pid in self._pids().items() if not process_gone(pid)]
        known = set(self._pids().values())
        found += [f"process {pid} is still running: {command}"
                  for pid, command in self._processes_naming_this_run().items()
                  if pid not in known]
        found += [f"temporary directory left: {p}" for p in self._temp_dirs() if p.exists()]
        return found

    def assert_clean(self) -> None:
        leaks = self.leaks()
        self._checked = True
        assert not leaks, "the run left something behind:\n" + "\n".join(leaks)

    def _remove_leftovers(self) -> None:
        """Kill, by PID, only what this run started; remove only its directories."""
        pids = set(self._pids().values()) | set(self._processes_naming_this_run())
        for pid in pids:
            if not process_gone(pid):
                try:
                    os.kill(pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass
        for path in self._temp_dirs():
            shutil.rmtree(path, ignore_errors=True)
        shutil.rmtree(self.temp_root, ignore_errors=True)


def _short_temp_root(fallback: Path) -> Path:
    """A directory for the product's TMPDIR, short enough that the guard's socket
    (``<TMPDIR>/abg-xxxxxxxx/g.sock``, at most 104 bytes on macOS) stays in it."""
    try:
        return Path(tempfile.mkdtemp(prefix="abt-", dir="/tmp")).resolve()
    except OSError:
        path = fallback / "tmp"
        path.mkdir(parents=True, exist_ok=True)
        return path


def _calls_before_hang(script: dict) -> int | None:
    count = 0
    for step in script.get("steps") or []:
        if step.get("hang"):
            return count
        if "call" in step:
            count += 1
    return None


class DeclarativeRunner:
    """The ``declarative_run`` fixture: call it once per product run."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str):
        self.tmp_path = tmp_path
        self.name = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:40]
        self.outcomes: list[DeclarativeOutcome] = []
        self.temp_roots: list[Path] = []
        # an empty HOME: git (the harness's and the product's) reads no global config
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
        self.home = home

    # -- the pieces -------------------------------------------------------------------

    def build_repo(self, base: Path, endpoints: tuple[str, ...]) -> TargetRepo:
        """A member's PR that adds ``endpoints`` to a service whose one existing
        endpoint already has a generated test: each added endpoint is a generate target."""
        repo = TargetRepo.synthetic_rest(base / "target")
        repo.add_existing_generated_test()
        repo.commit("existing generated test")
        repo.push()
        repo.branch(PR_BRANCH)
        for target in endpoints:
            method, path = target.split(" ", 1)
            assert path.startswith("/owners"), f"the fixture's controller is /owners: {target}"
            repo.add_endpoint(method, path[len("/owners"):])
        repo.commit("add endpoints")
        repo.push()
        assert repo.endpoints[1:] == list(endpoints)
        return repo

    @staticmethod
    def write_shim(directory: Path, script_file: Path, log_file: Path) -> Path:
        """An executable named ``kiro-cli`` that runs the scripted agent. It sets the
        agent's script and log itself: the product gives its runner an allowlisted
        environment, so variables of the test would not reach the agent."""
        directory.mkdir(parents=True, exist_ok=True)
        shim = directory / "kiro-cli"
        shim.write_text("#!/bin/sh\n"
                        f"export SCRIPTED_AGENT_SCRIPT={shlex.quote(str(script_file))}\n"
                        f"export SCRIPTED_AGENT_LOG={shlex.quote(str(log_file))}\n"
                        f'exec {shlex.quote(sys.executable)} '
                        f'{shlex.quote(str(SCRIPTED_AGENT))} "$@"\n')
        shim.chmod(0o755)
        return shim

    def environment(self, shim: Path, temp_root: Path, build_plan: Path) -> dict[str, str]:
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(_STRIPPED_ENV) and k != "SECRETARY_ROOT"}
        env.update({
            "PYTHONPATH": str(SRC), "NO_COLOR": "1", "AGENTIC_BBTG_E2E": "1",
            "PATH": f"{shim.parent}{os.pathsep}{env.get('PATH', '')}",
            "HOME": str(self.home), "TMPDIR": str(temp_root),
            "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1",
            BUILD_PLAN_ENV: str(build_plan),
        })
        env.pop("XDG_CONFIG_HOME", None)
        return env

    # -- one run ------------------------------------------------------------------------

    def __call__(self, script: dict, *, policy: dict | None = None,
                 org_policy_overrides: dict | None = None, build: dict | None = None,
                 endpoints: tuple[str, ...] = DEFAULT_ENDPOINTS,
                 during_hang: Callable[[LiveRun], None] | None = None,
                 timeout: float = RUN_TIMEOUT_SEC,
                 _subcommand: str = SUBCOMMAND) -> DeclarativeOutcome:
        """Run the product once on a fresh repository and return what it left.

        ``script``: the agent's script (scripted_agent.py), played as written.
        ``policy``: a policy document for ``--policy`` (default: the packaged one).
        ``org_policy_overrides``: merged over the organisation policy.
        ``build``: the build double's plan (e2e_entry.py).
        ``endpoints``: the REST targets the PR adds.
        ``during_hang``: called with a :class:`LiveRun` once the agent made every
        call before its ``hang`` step, while the product is still running.
        """
        index = len(self.outcomes) + 1
        base = self.tmp_path / f"run{index}"
        temp_root = _short_temp_root(base)
        self.temp_roots.append(temp_root)
        run_id = f"decl-{self.name}-{index}"
        repo = self.build_repo(base, tuple(endpoints))

        private = base / "private"   # never under the repository or the state directory
        private.mkdir(parents=True)
        script_file = private / "agent-script.json"
        script_file.write_text(json.dumps(script, ensure_ascii=False), "utf-8")
        log_file = private / "agent-log.json"
        build_plan = private / "build-plan.json"
        build_plan.write_text(json.dumps(build or {}, ensure_ascii=False), "utf-8")
        shim = self.write_shim(base / "shim", script_file, log_file)

        org_policy = deep_merge(BASE_POLICY, {
            "runtime": {"default": "kiro",
                        "runners": {"kiro": {"command": [str(shim), "acp"]}}},
            "containers": {"allow_host_agent": True},
        })
        org_policy = deep_merge(org_policy, org_policy_overrides or {})
        org_policy_file = base / "org-policy.yaml"
        org_policy_file.write_text(yaml.safe_dump(org_policy, allow_unicode=True,
                                                  sort_keys=True), "utf-8")
        event_file = base / "event.json"
        event_file.write_text(json.dumps({"author": "e2e-member", "author_kind": "member",
                                          "head": PR_BRANCH, "number": 40 + index}), "utf-8")
        state_dir = base / "state"
        command = [sys.executable, str(ENTRY), _subcommand, "--repo", str(repo.root),
                   "--remote", str(repo.remote), "--trigger", "pr", "--event", str(event_file),
                   "--org-policy", str(org_policy_file), "--run-id", run_id,
                   "--state-dir", str(state_dir)]
        if policy is not None:
            policy_file = base / "policy.yaml"
            policy_file.write_text(yaml.safe_dump(policy, allow_unicode=True, sort_keys=False),
                                   "utf-8")
            command += ["--policy", str(policy_file)]

        refs_before = Outcome.snapshot(repo.remote)
        pr_head = repo.remote_head(PR_BRANCH)
        env = self.environment(shim, temp_root, build_plan)
        stdout_file, stderr_file = base / "stdout.txt", base / "stderr.txt"
        inspected, timed_out = False, False
        inspection_failure: BaseException | None = None
        started = time.monotonic()
        with stdout_file.open("w") as out, stderr_file.open("w") as err:
            # its own process group, so a run that overstays can be ended as a whole
            popen = subprocess.Popen(command, cwd=repo.root, env=env, stdout=out, stderr=err,
                                     stdin=subprocess.DEVNULL, start_new_session=True)
            try:
                if during_hang is not None:
                    try:
                        inspected = self._inspect(popen, script, log_file, during_hang,
                                                  LiveRun, state_dir, temp_root,
                                                  [script_file, log_file, build_plan])
                    except Exception as exc:  # raised below, once the run has ended
                        inspection_failure = exc
                try:
                    popen.wait(max(1.0, timeout - (time.monotonic() - started)))
                except subprocess.TimeoutExpired:
                    timed_out = True
            finally:
                if popen.poll() is None:
                    try:
                        os.killpg(popen.pid, signal.SIGKILL)
                    except (ProcessLookupError, PermissionError):
                        pass
                    popen.wait(10)
        outcome = DeclarativeOutcome(
            run_id=run_id, exit_code=popen.returncode,
            stdout=stdout_file.read_text("utf-8", errors="replace"),
            stderr=stderr_file.read_text("utf-8", errors="replace"),
            seconds=time.monotonic() - started, command=command, remote=repo.remote,
            pr_head=pr_head, targets=tuple(endpoints), state_dir=state_dir,
            temp_root=temp_root, base=base, agent_log_file=log_file, script_file=script_file,
            build_plan_file=build_plan, records=Outcome.read(repo.remote, run_id, refs_before),
            product_pid=popen.pid, inspected=inspected)
        self.outcomes.append(outcome)
        if inspection_failure is not None:
            raise inspection_failure
        if timed_out:
            pytest.fail(f"the run did not end within {timeout:g}s and was killed\n"
                        + outcome.summary())
        if during_hang is not None and not inspected:
            pytest.fail("the product ended before the agent reached its hang step\n"
                        + outcome.summary())
        return outcome

    @staticmethod
    def _inspect(popen, script, log_file, during_hang, live_type, state_dir, temp_root,
                 private_files) -> bool:
        """Wait for the agent to hang, then let the test look. False when the
        product ended first."""
        wanted = _calls_before_hang(script)
        assert wanted is not None, "during_hang needs a script with a hang step"
        end = time.monotonic() + HANG_WAIT_SEC
        while time.monotonic() < end:
            log = _read_json(log_file) or {}
            if log.get("prompts") and len(log.get("mcp_results") or []) >= wanted \
                    and isinstance(log.get("session_cwd"), str):
                if popen.poll() is not None:
                    return False
                during_hang(live_type(Path(log["session_cwd"]), state_dir, temp_root, log,
                                      list(private_files)))
                return True
            if popen.poll() is not None:
                return False
            time.sleep(0.05)
        return False

    # -- the end of the test ------------------------------------------------------------

    def finish(self) -> list[str]:
        """Leftovers of every run, collected first and then removed."""
        leaks: list[str] = []
        try:
            for outcome in self.outcomes:
                leaks += [f"{outcome.run_id}: {leak}" for leak in outcome.leaks()]
        finally:
            for outcome in self.outcomes:
                outcome._remove_leftovers()
            for root in self.temp_roots:
                shutil.rmtree(root, ignore_errors=True)
        return leaks


@pytest.fixture
def declarative_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                    request: pytest.FixtureRequest):
    """``declarative_run(script, *, policy=None, org_policy_overrides=None, build=None,
    endpoints=(TARGET_A, TARGET_B), during_hang=None) -> DeclarativeOutcome``.

    After the test, every run must have left no process and no temporary
    directory behind (REQ-028's cleanup on every exit path)."""
    runner = DeclarativeRunner(tmp_path, monkeypatch, request.node.name)
    try:
        yield runner
    finally:
        leaks = runner.finish()
    assert not leaks, "run-declarative left something behind:\n" + "\n".join(leaks)
