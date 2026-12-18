"""How the end-to-end tests start Agentic BBTG: the one place that knows the CLI.

The tests treat Agentic BBTG as a black box. They write an org policy file, point
``runtime.default`` at ``local-http`` and ``LOCAL_LLM_URL`` at an in-test fake
model (or a recorded cassette, or a real model for the live layer), run the real
``agentic-bbtg run`` command in a subprocess and read only what it leaves behind:
the exit code, the work branches and the three record refs on the bare remote.

``agentic-bbtg run`` does not exist yet (plan task 23). The command line below is
the contract these tests propose. If the implementation picks other flags, change
:func:`run_command` and nothing else. :func:`pipeline_available` decides skip vs
run: the tests skip only while ``agentic_bbtg.pipeline`` is missing, so once the
pipeline lands a mismatch shows up as a failure, not as a silent skip.

Proposed contract (all paths absolute)::

    agentic-bbtg run --repo <work tree> --remote <bare remote url>
                     --trigger pr|schedule|release_tag|manual
                     --event <event.json> --org-policy <policy.yaml>
                     --run-id <id> [--resume]

Exit codes: 0 done (also "nothing to do"), 3 not implemented, 4 environment
problem (env_failure_ratio), 5 stopped by a cap or guardrail with a record, other =
crash. 2 is argparse's usage error, so a 2 always means this file and the CLI
disagree (see :data:`EXIT_USAGE`). The event file carries what a CI adapter would read from the platform:
``{"author": ..., "author_kind": member|bot|external|instructor, "base": "main",
"head": <branch>, "number": <pr>, "tag": <tag>, "instruction": <text>}``.
"""

from __future__ import annotations

import copy
import importlib.util
import json
import os
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import yaml

SRC = Path(__file__).resolve().parents[3] / "src"
EXIT_DONE, EXIT_USAGE, EXIT_NOT_IMPLEMENTED, EXIT_ENVIRONMENT, EXIT_STOPPED = 0, 2, 3, 4, 5


def pipeline_available() -> bool:
    """True once the implementation ships ``agentic_bbtg.pipeline`` (plan task 23)."""
    if str(SRC) not in sys.path:
        sys.path.insert(0, str(SRC))
    try:
        return importlib.util.find_spec("agentic_bbtg.pipeline") is not None
    except ModuleNotFoundError:
        return False


def modules_available(names: list[str]) -> list[str]:
    """Return the names in ``names`` that are not importable yet."""
    if str(SRC) not in sys.path:
        sys.path.insert(0, str(SRC))
    missing = []
    for name in names:
        try:
            if importlib.util.find_spec(name) is None:
                missing.append(name)
        except ModuleNotFoundError:
            missing.append(name)
    return missing


# Small caps so a scenario that loops shows up in seconds, not after 40 prompts.
BASE_POLICY: dict[str, Any] = {
    "runtime": {"default": "local-http", "json_retries": 2, "fallback": "none",
                "runners": {"local-http": {"base_url_env": "LOCAL_LLM_URL", "model": "e2e"}}},
    "budget": {
        "per_run": {"pr": 5, "schedule": 30, "release": 30},
        "credits": {"per_run": {"pr": 50, "schedule": 300, "release": 300}},
        # 1 USD per 1000 tokens: the fake model's 150 tokens a turn cost 0.15 USD.
        "rates": {"tokens": {"e2e": {"input": 0.001, "output": 0.001}}},
    },
    "limits": {"prompts_per_run": 12, "prompt_timeout_sec": 30, "run_timeout_min":
               {"pr": 5, "schedule": 10, "release": 10}},
    "triggers": {"trust": {"members": "write-permission", "bots": ["dependabot", "renovate"],
                           "external": "run-only", "instructors": ["e2e-instructor"]}},
    "jira": {"enabled": False},
    "triage": {"confirmers": {"github_users": ["e2e-confirmer"], "jira_groups": []}},
}


def deep_merge(base: dict, over: dict) -> dict:
    out = copy.deepcopy(base)
    for key, value in over.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = deep_merge(out[key], value)
        else:
            out[key] = copy.deepcopy(value)
    return out


@dataclass
class RunResult:
    run_id: str
    exit_code: int
    stdout: str
    stderr: str
    seconds: float
    command: list[str] = field(default_factory=list)

    def summary(self) -> str:
        tail = (self.stderr or self.stdout)[-2000:]
        return f"exit {self.exit_code} after {self.seconds:.1f}s: {' '.join(self.command)}\n{tail}"


def run_command(*, repo: Path, remote: Path, trigger: str, event: Path, policy: Path,
                run_id: str, resume: bool = False) -> list[str]:
    entry = (["-m", "agentic_bbtg"] if os.environ.get("AGENTIC_BBTG_E2E_BUILD") == "real"
             else [str(Path(__file__).with_name("entry.py"))])
    cmd = [sys.executable, *entry, "run", "--repo", str(repo),
           "--remote", str(remote), "--trigger", trigger, "--event", str(event),
           "--org-policy", str(policy), "--run-id", run_id]
    if resume:
        cmd.append("--resume")
    return cmd


def run_agent(*, workdir: Path, repo: Path, remote: Path, trigger: str, event: dict,
              run_id: str, model_url: str, policy_overrides: dict | None = None,
              extra_env: dict[str, str] | None = None, resume: bool = False,
              timeout: float = 600,
              stop_when: "Callable[[], bool] | None" = None) -> RunResult:
    """Run ``agentic-bbtg run`` once against ``repo`` with the model at ``model_url``."""
    workdir.mkdir(parents=True, exist_ok=True)
    policy = workdir / f"{run_id}-policy.yaml"
    policy.write_text(yaml.safe_dump(deep_merge(BASE_POLICY, policy_overrides or {}),
                                     allow_unicode=True, sort_keys=True), "utf-8")
    event_file = workdir / f"{run_id}-event.json"
    event_file.write_text(json.dumps(event, ensure_ascii=False, sort_keys=True), "utf-8")
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("KIRO_", "ANTHROPIC_", "AWS_", "JIRA_", "OPENAI_"))}
    env.update({"LOCAL_LLM_URL": model_url, "PYTHONPATH": str(SRC), "NO_COLOR": "1",
                "AGENTIC_BBTG_E2E": "1"})
    env.update(extra_env or {})
    cmd = run_command(repo=repo, remote=remote, trigger=trigger, event=event_file,
                      policy=policy, run_id=run_id, resume=resume)
    started = time.monotonic()
    if stop_when is None:
        proc = subprocess.run(cmd, cwd=repo, env=env, capture_output=True, text=True,
                              timeout=timeout)
        return RunResult(run_id, proc.returncode, proc.stdout, proc.stderr,
                         time.monotonic() - started, cmd)
    # Kill mid-run (resume tests): poll the condition, then SIGKILL, as a CI
    # runner that lost its machine would.
    with subprocess.Popen(cmd, cwd=repo, env=env, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, text=True) as popen:
        killed = False
        while popen.poll() is None:
            if time.monotonic() - started > timeout:
                popen.kill()
                break
            if stop_when():
                popen.kill()
                killed = True
                break
            time.sleep(0.05)
        out, err = popen.communicate()
        code = -9 if killed else popen.returncode
    return RunResult(run_id, code, out, err, time.monotonic() - started, cmd)
