"""Read what a run left behind, with plain git, from the bare remote.

Nothing here imports Agentic BBTG: the tests check its output the way a reviewer
would, so a bug in the product's own readers cannot hide a bug in its writers.
"""

from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

LEDGER_REF = "refs/heads/agentic-bbtg/ledger"
RECORDS_REF = "refs/heads/agentic-bbtg/records"
CONTEXT_REF = "refs/heads/agentic-bbtg/context"
LEDGER_RUNS = "refs/heads/agentic-bbtg/ledger-runs/"
SECTIONS = ["배경", "맥락", "근거", "판단 결과", "기각한 대안과 이유"]
_FRONT = re.compile(r"\A---\n(.*?)\n---\n(.*)\Z", re.S)


def _git(remote: Path, *args: str, check: bool = True) -> str:
    proc = subprocess.run(["git", "--git-dir", str(remote), *args],
                          capture_output=True, text=True, check=False)
    if check and proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {proc.stderr.strip()}")
    return proc.stdout


def _is_record_ref(ref: str) -> bool:
    return ref in (LEDGER_REF, RECORDS_REF, CONTEXT_REF) or ref.startswith(LEDGER_RUNS)


@dataclass
class Decision:
    path: str
    front: dict[str, Any]
    sections: dict[str, str]
    raw: str

    @property
    def kind(self) -> str:
        return str(self.front.get("kind", ""))

    @property
    def result(self) -> str:
        return str(self.front.get("result", ""))


def parse_decision(path: str, text: str) -> Decision:
    m = _FRONT.match(text)
    if not m:
        raise ValueError(f"{path}: no YAML front matter")
    front = yaml.safe_load(m.group(1)) or {}
    sections: dict[str, str] = {}
    current = None
    for line in m.group(2).splitlines():
        if line.startswith("## "):
            current = line[3:].strip()
            sections[current] = ""
        elif current is not None:
            sections[current] += line + "\n"
    return Decision(path, front, {k: v.strip() for k, v in sections.items()}, text)


@dataclass
class Outcome:
    remote: Path
    run_id: str
    refs: dict[str, str] = field(default_factory=dict)   # full ref -> sha
    before: dict[str, str] = field(default_factory=dict)  # refs before the run

    @staticmethod
    def snapshot(remote: Path) -> dict[str, str]:
        refs = {}
        for line in _git(remote, "for-each-ref", "--format=%(refname) %(objectname)").splitlines():
            name, sha = line.split(" ", 1)
            refs[name] = sha
        return refs

    @classmethod
    def read(cls, remote: Path, run_id: str, before: dict[str, str] | None = None) -> "Outcome":
        return cls(remote, run_id, cls.snapshot(remote), dict(before or {}))

    def moved_branches(self) -> list[str]:
        """Branches that existed before the run (main, the PR branch ...) and changed."""
        return sorted(ref for ref, sha in self.before.items()
                      if ref.startswith("refs/heads/") and not _is_record_ref(ref)
                      and self.refs.get(ref) != sha)

    # -- generic ------------------------------------------------------------

    def files(self, ref: str, prefix: str = "") -> list[str]:
        if ref not in self.refs:
            return []
        out = _git(self.remote, "ls-tree", "-r", "--name-only", ref, "--", prefix or ".")
        return [p for p in out.splitlines() if p]

    def text(self, ref: str, path: str) -> str | None:
        if ref not in self.refs:
            return None
        proc = subprocess.run(["git", "--git-dir", str(self.remote), "show", f"{ref}:{path}"],
                              capture_output=True, text=True)
        return proc.stdout if proc.returncode == 0 else None

    def json(self, ref: str, path: str) -> Any:
        raw = self.text(ref, path)
        return None if raw is None else json.loads(raw)

    def branch_sha(self, branch: str) -> str | None:
        return self.refs.get(f"refs/heads/{branch}")

    def work_branches(self) -> list[str]:
        """Branches the run created for its changes (not its record refs, and not
        branches that existed before the run, such as the PR branch)."""
        out = []
        for ref in self.refs:
            if not ref.startswith("refs/heads/") or ref in self.before or _is_record_ref(ref):
                continue
            out.append(ref[len("refs/heads/"):])
        return sorted(out)

    def fork_point(self, branch: str) -> str | None:
        """The pre-run branch tip the work branch grew from: the nearest one that is
        its ancestor (a PR run branches from the PR head, a schedule run from main)."""
        best: tuple[int, str] | None = None
        for ref, sha in self.before.items():
            if not ref.startswith("refs/heads/") or _is_record_ref(ref):
                continue
            try:
                _git(self.remote, "merge-base", "--is-ancestor", sha, f"refs/heads/{branch}")
            except Exception:
                continue
            n = len(_git(self.remote, "rev-list", f"{sha}..refs/heads/{branch}").split())
            if best is None or n < best[0]:
                best = (n, sha)
        return best[1] if best else None

    def changed_paths(self, base: str, branch: str) -> list[str]:
        out = _git(self.remote, "diff", "--name-only", f"{base}...refs/heads/{branch}")
        return [p for p in out.splitlines() if p]

    def commits_on(self, branch: str, base: str) -> list[str]:
        out = _git(self.remote, "rev-list", f"{base}..refs/heads/{branch}")
        return out.split()

    def all_blobs_text(self, refs: list[str]) -> str:
        """Every file on ``refs`` concatenated, for the secret sweep."""
        chunks = []
        for ref in refs:
            for path in self.files(ref):
                chunks.append(self.text(ref, path) or "")
        return "\n".join(chunks)

    def commit_messages(self, refs: list[str]) -> str:
        ok = [r for r in refs if r in self.refs or ".." in r]
        return _git(self.remote, "log", "--format=%B", *ok) if ok else ""

    # -- records ------------------------------------------------------------

    def decisions(self, run_id: str | None = None) -> list[Decision]:
        run_id = run_id or self.run_id
        out = []
        for path in self.files(RECORDS_REF, "decisions"):
            if not path.endswith(".md"):
                continue
            name = path.rsplit("/", 1)[-1]
            if run_id and not name.startswith(f"{run_id}-"):
                continue
            out.append(parse_decision(path, self.text(RECORDS_REF, path) or ""))
        return sorted(out, key=lambda d: d.path)

    def decision_index(self) -> Any:
        return self.json(RECORDS_REF, "decisions/index.json")

    def run_artifact(self, name: str, run_id: str | None = None) -> Any:
        return self.json(RECORDS_REF, f"runs/{run_id or self.run_id}/{name}.json")

    def progress(self, run_id: str | None = None) -> list[dict]:
        raw = self.text(RECORDS_REF, f"runs/{run_id or self.run_id}/progress.jsonl") or ""
        return [json.loads(line) for line in raw.splitlines() if line.strip()]

    def backlog(self) -> list[dict]:
        return self.json(RECORDS_REF, "backlog.json") or []

    # -- ledger -------------------------------------------------------------

    def ledger(self, run_id: str | None = None) -> Any:
        ref = LEDGER_RUNS + (run_id or self.run_id)
        return self.json(ref, "ledger.json")

    def ledger_refs(self) -> list[str]:
        return sorted(r for r in self.refs if r.startswith(LEDGER_RUNS))
