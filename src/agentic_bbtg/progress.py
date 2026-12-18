"""Run artifacts and resumable progress on the records ref.

Spec '중간 산출물과 시각화': every run keeps its artifacts on the records ref
(``agentic-bbtg/records``, ``records.refs.records``) under ``runs/<run-id>/``:

- ``progress.jsonl``: one line (schema ``progress-event``) per finished step and
  target, each with ``commit_sha``. A run cut off by a cap, a timeout or an error
  keeps what it did; the next run resumes after it only on the same commit and
  starts over when the commit changed.
- ``context.json``, ``plan.json``, ``input-matrix.json``, ``gates.json``,
  ``cost.json`` (``ARTIFACTS``), each checked against its schema before writing.

Progress lines are not pushed one by one. ``append_progress`` appends the line to a
local buffer file (``<buffer_dir>/<run-id>/progress.jsonl``, flush + fsync per line);
``flush_step`` uploads the buffered lines at the end of each step. A run whose
runner is lost keeps every line up to its last upload; a run restarted with the
same buffer directory also gets back the lines it buffered but never uploaded.

Merge rule (upload and resume): the ref's lines come first, in their order, then
the buffer's complete lines that are not already on the ref, in buffer order. Lines
are serialized deterministically, so a line uploaded once is recognized and never
written twice. A last buffer line without its newline (the process was killed
mid-write) is dropped, and truncated away when the buffer is opened again.

``resume_point(run_id, commit_sha)`` merges the ref and the local buffer for that run
and returns the ``(step, target)`` pairs whose latest status is ``done``. It returns
None, meaning start over, when there is no progress, when the latest line is for
another commit (lines for older commits are ignored), or when any line is
unreadable or outside the schema (redoing work is safe; resuming from a corrupt
record is not).

Uploads go through ``RefStore.update``, so writes by other runs to the shared
records ref (their progress, artifacts, decision records) are never clobbered.
Writes are fail-closed: a failed upload raises ``ArtifactWriteError`` and the
caller must not report the step as done; the lines stay buffered for the next try.
Reads of the ref that fail raise ``GitStoreError``.
"""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Any, Callable

from agentic_bbtg import schemas
from agentic_bbtg.gitstore import GitStoreError, GitStoreOutcomeUnknown, RefStore
from agentic_bbtg.records import check_run_id

RUNS_DIR = "runs"
PROGRESS_FILE = "progress.jsonl"
ARTIFACTS: tuple[str, ...] = ("context", "plan", "input-matrix", "gates", "cost")
"""Artifact names; each is both the schema name and ``runs/<run-id>/<name>.json``."""


class ArtifactWriteError(RuntimeError):
    """A run artifact or progress upload failed; the caller must stop (fail-closed).

    ``maybe_written`` is True when a push failed and whether it landed is unknown.
    """

    def __init__(self, message: str, maybe_written: bool = False):
        super().__init__(message)
        self.maybe_written = maybe_written


def _guarded(call: Callable[[], Any]) -> Any:
    try:
        return call()
    except GitStoreOutcomeUnknown as exc:
        raise ArtifactWriteError(f"records ref write outcome unknown: {exc}",
                                 maybe_written=True) from exc
    except GitStoreError as exc:
        raise ArtifactWriteError(f"records ref unavailable: {exc}") from exc


def _dumps(obj: Any, **kw: Any) -> str:
    try:
        return json.dumps(obj, ensure_ascii=False, allow_nan=False, **kw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"not JSON-serializable: {exc}") from exc


def _encode_event(event: Any) -> bytes:
    """One progress line (without newline), checked against the schema as written."""
    text = _dumps(event, sort_keys=True, separators=(",", ":"))
    schemas.validate("progress-event", json.loads(text))
    return text.encode("utf-8")


def _complete_lines(data: bytes) -> list[bytes]:
    """Lines that end in a newline; a trailing fragment without one is dropped."""
    if not data:
        return []
    return data.split(b"\n")[:-1]


def _merge(ref_data: bytes, local: list[bytes]) -> tuple[list[bytes], list[bytes]]:
    """(merged lines, local lines not yet on the ref)."""
    ref_lines = [line for line in ref_data.split(b"\n") if line]
    have = set(ref_lines)
    new = [line for line in local if line and line not in have]
    return ref_lines + new, new


class RunArtifacts:
    """One run's artifacts under ``runs/<run-id>/`` on the records ref."""

    def __init__(self, store: RefStore, run_id: str, *, buffer_dir: Path,
                 retries: int = 20):
        self.store = store
        self.run_id = check_run_id(run_id)
        self.buffer_dir = Path(buffer_dir)
        self.retries = retries
        self._lock = threading.Lock()
        self._drop_partial_tail(self._buffer(self.run_id))

    # ---------------------------------------------------------------- paths
    def _buffer(self, run_id: str) -> Path:
        return self.buffer_dir / check_run_id(run_id) / PROGRESS_FILE

    @staticmethod
    def _ref_path(run_id: str, name: str) -> str:
        return f"{RUNS_DIR}/{check_run_id(run_id)}/{name}"

    @staticmethod
    def _drop_partial_tail(path: Path) -> None:
        if not path.exists():
            return
        with path.open("r+b") as f:
            data = f.read()
            if data and not data.endswith(b"\n"):
                f.truncate(data.rfind(b"\n") + 1)
                f.flush()
                os.fsync(f.fileno())

    def _local_lines(self, run_id: str) -> list[bytes]:
        path = self._buffer(run_id)
        return _complete_lines(path.read_bytes()) if path.exists() else []

    # ------------------------------------------------------------- progress
    def append_progress(self, event: dict) -> None:
        """Append one progress line to the local buffer (flush + fsync); no push.

        Raises ``SchemaError`` (a ``ValueError``) for an event outside the schema and
        ``ArtifactWriteError`` when the buffer cannot be written.
        """
        line = _encode_event(event)
        path = self._buffer(self.run_id)
        with self._lock:
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open("ab") as f:
                    f.write(line + b"\n")
                    f.flush()
                    os.fsync(f.fileno())
            except OSError as exc:
                raise ArtifactWriteError(f"progress buffer not writable: {exc}") from exc

    def flush_step(self) -> int:
        """Upload buffered progress lines not yet on the ref; call at every step end.

        Returns the number of lines uploaded. Raises ``ArtifactWriteError`` when the
        upload fails (the lines stay buffered); the step must not count as done.
        """
        path = self._ref_path(self.run_id, PROGRESS_FILE)
        with self._lock:
            local = self._local_lines(self.run_id)
            for line in local:
                try:
                    schemas.validate("progress-event", json.loads(line))
                except ValueError as exc:
                    raise ArtifactWriteError(f"progress buffer corrupt: {exc}") from exc
            if not local:
                return 0
            uploaded = {"n": 0}

            def fn(snap):
                merged, new = _merge(snap.files.get(path, b""), local)
                uploaded["n"] = len(new)
                if not new:
                    return None
                return {path: b"".join(line + b"\n" for line in merged)}

            _guarded(lambda: self.store.update(
                fn, retries=self.retries, message=f"progress {self.run_id}"))
            return uploaded["n"]

    def resume_point(self, run_id: str, commit_sha: str) -> set[tuple[str, str]] | None:
        """``(step, target)`` pairs done for ``run_id`` on ``commit_sha``, or None.

        None means start over: no progress, the latest line is for another commit,
        or the progress is unreadable. Reads the ref and the local buffer of ``run_id``.
        """
        path = self._ref_path(run_id, PROGRESS_FILE)
        snap = self.store.read()
        merged, _ = _merge(snap.files.get(path, b""), self._local_lines(run_id))
        try:
            events = [json.loads(line) for line in merged]
            for event in events:
                schemas.validate("progress-event", event)
        except ValueError:
            return None
        if not events or events[-1]["commit_sha"] != commit_sha:
            return None
        latest: dict[tuple[str, str], str] = {}
        for event in events:
            if event["commit_sha"] == commit_sha:
                latest[(event["step"], event["target"])] = event["status"]
        return {key for key, status in latest.items() if status == "done"}

    # ------------------------------------------------------------ artifacts
    def write_json(self, name: str, obj: dict) -> str:
        """Write ``runs/<run-id>/<name>.json`` after checking it against schema ``name``.

        ``name`` must be one of ``ARTIFACTS`` and ``obj["run_id"]`` this run's id.
        Returns the path written. Raises ``ValueError`` (``SchemaError`` included)
        before any write, and ``ArtifactWriteError`` when the write fails.
        """
        if not isinstance(name, str) or name not in ARTIFACTS:
            raise ValueError(f"unknown run artifact: {name!r}")
        text = _dumps(obj, indent=2) + "\n"
        schemas.validate(name, json.loads(text))
        if obj.get("run_id") != self.run_id:
            raise ValueError(f"{name}: run_id {obj.get('run_id')!r} is not this run's")
        path = self._ref_path(self.run_id, f"{name}.json")
        data = text.encode("utf-8")
        _guarded(lambda: self.store.update(
            lambda snap: None if snap.files.get(path) == data else {path: data},
            retries=self.retries, message=f"artifact {self.run_id} {name}"))
        return path
