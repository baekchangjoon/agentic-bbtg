"""Stores decision, tool-call, session and run records.

During a run they live in the run's state folder, which the agent cannot write to.
They are copied into <workdir>/.bbtg/ when the run commits and when it ends.
"""
from __future__ import annotations

import fcntl
import json
import os
import uuid
from datetime import datetime, timezone
from pathlib import Path

from harness.context import AgentRef

REQUIRED_DECISION_FIELDS = ("subject", "background", "rationale", "chosen")
MASK = "***"
RUN_FORMAT = ("bbtg.run", 1)
DECISIONS_FORMAT = ("bbtg.decisions", 1)


def mask(text: str, pieces) -> str:
    """Every occurrence of every piece, found over the original text, replaced by MASK. Overlapping or adjacent
    occurrences become one span, so that no piece can split another and leave part of it readable."""
    spans = []
    for piece in {piece for piece in pieces if piece}:
        start = text.find(piece)
        while start != -1:
            spans.append((start, start + len(piece)))
            start = text.find(piece, start + 1)
    if not spans:
        return text
    spans.sort()
    merged = [list(spans[0])]
    for start, end in spans[1:]:
        if start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    parts, position = [], 0
    for start, end in merged:
        parts += [text[position:start], MASK]
        position = end
    parts.append(text[position:])
    return "".join(parts)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


class RecordStore:
    def __init__(self, state_dir: Path, run_id: str, secrets: list[str]):
        self.run_id = run_id
        self.secrets = [secret for secret in secrets if secret]
        self.base = Path(state_dir)
        self.decisions_path = self.base / "decisions" / f"{run_id}.jsonl"
        self.run_path = self.base / "runs" / f"{run_id}.json"
        # {".bbtg/<folder>/<name>": bytes} of what the last publish placed under .bbtg/, so that what is committed
        # can be compared with it (the check before a commit)
        self.published: dict[str, bytes] = {}

    def redact(self, value):
        return self._redact(value)

    def _redact(self, value):
        """Masks secrets in every string of a value, keys included, before it is serialised.

        Masking the serialised text instead would miss secrets whose characters JSON escapes.
        """
        if isinstance(value, str):
            return mask(value, self.secrets)
        if isinstance(value, dict):
            return {self._redact(key): self._redact(item) for key, item in value.items()}
        if isinstance(value, (list, tuple)):
            return [self._redact(item) for item in value]
        return value

    def _append(self, kind: str, agent: AgentRef, fields: dict) -> str:
        record_id = uuid.uuid4().hex[:12]
        # Harness-owned fields come last so that nothing a caller passes can replace them.
        row = {
            **fields,
            "id": record_id,
            "kind": kind,
            "run_id": self.run_id,
            "ts": now_iso(),
            "agent_id": agent.agent_id,
            "parent_agent_id": agent.parent_agent_id,
            "depth": agent.depth,
        }
        self.decisions_path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(self._redact(row), ensure_ascii=False)
        # Sessions of one run are separate processes appending to the same file.
        with self.decisions_path.open("ab+") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            size = handle.seek(0, os.SEEK_END)
            if size > 0:
                handle.seek(size - 1)
                if handle.read(1) != b"\n":   # a writer died mid-line: do not glue onto its remains
                    handle.write(b"\n")
            # a value that cannot be UTF-8 (a lone surrogate from a file name) must not cost the row
            handle.write((line + "\n").encode("utf-8", errors="backslashreplace"))
        return record_id

    def append_decision(self, agent: AgentRef, fields: dict) -> str:
        missing = [name for name in REQUIRED_DECISION_FIELDS if not fields.get(name)]
        if missing:
            raise ValueError("missing required decision fields: " + ", ".join(missing))
        return self._append("decision", agent, fields)

    def append_tool_call(self, agent: AgentRef, tool: str, args: dict, result: dict) -> str:
        return self._append("tool_call", agent, {"tool": tool, "args": args, "result": result})

    def append_commit(self, agent: AgentRef, verify_command: str, where: str, commit: str,
                      verified: bool, clean_run: dict, traces_left_out: list | None = None) -> str:
        """Notes the verification command of a successful commit, whole, so it can be run again.

        `where` is where the final check ran (container or host), `verified` whether it actually ran
        and passed for this commit, and `clean_run` what came of the second run on a clean copy:
        {"ran", "where", "result"}, and "reason" when it did not run. Rows written before
        `clean_run` existed do not have it. `traces_left_out` ([{"path", "problem"}]) is there only when the
        policy's context.on_invalid_traces is leave_out and files under .bbtg/ were taken out of this commit.
        """
        fields = {"verify_command": verify_command, "where": where, "commit": commit, "verified": verified,
                  "clean_run": clean_run}
        if traces_left_out:
            fields["traces_left_out"] = traces_left_out
        return self._append("commit", agent, fields)

    def append_session(self, agent: AgentRef, role_hint: str | None, usage: dict | None) -> str:
        return self._append("session", agent, {"role_hint": role_hint, "usage": usage})

    def append_session_end(self, agent: AgentRef, usage: dict | None, stop_reason: str) -> str:
        return self._append("session_end", agent, {"usage": usage, "stop_reason": stop_reason})

    def write_run(self, record: dict) -> dict:
        """Writes the run record and returns it as written (secrets masked)."""
        self.run_path.parent.mkdir(parents=True, exist_ok=True)
        # The format marks come first and win over caller-supplied keys of the same name.
        marks = {"format": RUN_FORMAT[0], "format_version": RUN_FORMAT[1],
                 "decisions_format": {"name": DECISIONS_FORMAT[0], "version": DECISIONS_FORMAT[1]}}
        data = self._redact({**marks, **{key: value for key, value in record.items() if key not in marks},
                             "run_id": self.run_id})
        text = json.dumps(data, ensure_ascii=False, indent=2)
        self.run_path.write_text(text + "\n", encoding="utf-8")
        return data

    def publish(self, workdir: Path) -> bool:
        """Copies this run's records into <workdir>/.bbtg/. Returns False if that is refused."""
        from harness import safe_fs

        placed: dict[str, bytes] = {}
        self.published = placed
        try:
            for source in (self.decisions_path, self.run_path):
                if source.exists():
                    relative = f".bbtg/{source.parent.name}/{source.name}"
                    text = source.read_text(encoding="utf-8")
                    safe_fs.write_text(Path(workdir), relative, text)
                    placed[relative] = text.encode("utf-8")   # safe_fs writes the text as UTF-8, newlines as they are
        except OSError:
            return False
        return True

    def read_all(self) -> list[dict]:
        if not self.decisions_path.exists():
            return []
        lines = self.decisions_path.read_text(encoding="utf-8").splitlines()
        rows = []
        for line in lines:
            if not line.strip():
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:   # left by a process that died while writing
                continue
        return rows
