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
runner is lost keeps every line up to its last upload.

Upload tracking: the buffer is append-only, and a sidecar file
(``<buffer_dir>/<run-id>/progress.uploaded``) holds how many of its lines are
settled (uploaded, or dropped as stale). ``flush_step`` appends the lines after that
count to the ref's lines and, once the upload succeeds, moves the count to the end
of the buffer. Lines are tracked by position, never by text, so an event identical
to an earlier one (a retry in the same second) is still uploaded. If a push lands
but the count is not saved (outcome unknown, crash), the same lines may be uploaded
again later; repeating a suffix in order never changes a ``(step, target)``'s latest
status. A last buffer line without its newline (the process was killed mid-write)
is dropped, and truncated away when the buffer is opened again.

Leftover lines: lines that an earlier process buffered but never uploaded. The
run's commit is the ``commit_sha`` last given to ``resume_point`` for this run, or
else that of the first line this instance appends. A leftover line is uploaded only
when its ``commit_sha`` equals the run's commit and the ref's latest progress line
(if any) is for that same commit; otherwise it is dropped for good, so stale-commit
lines are never pushed after newer ones. While the run's commit is unknown, leftover
lines wait. Lines appended by this instance are always uploaded.

``resume_point(run_id, commit_sha)`` trusts only the ref (what the last successful
upload put there), never the local buffer: a caller that wants to resume after a
failed upload must first get ``flush_step()`` to succeed. It returns the
``(step, target)`` pairs whose latest status is ``done``. It returns None, meaning
start over, when there is no progress, when the latest line is for another commit
(lines for older commits are ignored), or when any line is unreadable or outside
the schema (redoing work is safe; resuming from a corrupt record is not).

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
UPLOADED_FILE = "progress.uploaded"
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


def _ref_lines(data: bytes) -> list[bytes]:
    return [line for line in data.split(b"\n") if line]


def _commit_of(line: bytes) -> str | None:
    try:
        event = json.loads(line)
        return event["commit_sha"] if isinstance(event, dict) else None
    except (ValueError, KeyError):
        return None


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
        # lines an earlier process buffered; see "Leftover lines" in the module doc
        self._leftover = len(self._local_lines(self.run_id))
        self._run_commit: str | None = None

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

    def _sidecar(self) -> Path:
        return self.buffer_dir / self.run_id / UPLOADED_FILE

    def _read_settled(self, total: int) -> int:
        path = self._sidecar()
        try:
            if not path.exists():
                return 0
            text = path.read_text(encoding="ascii").strip()
        except (OSError, UnicodeDecodeError) as exc:
            raise ArtifactWriteError(f"progress upload count unreadable: {exc}") from exc
        if not text.isdigit() or int(text) > total:
            raise ArtifactWriteError(f"progress upload count corrupt: {text!r}")
        return int(text)

    def _write_settled(self, count: int) -> None:
        path = self._sidecar()
        tmp = path.with_name(UPLOADED_FILE + ".tmp")
        try:
            with tmp.open("w", encoding="ascii") as f:
                f.write(f"{count}\n")
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
        except OSError as exc:
            raise ArtifactWriteError(
                f"progress uploaded but upload count not saved: {exc}",
                maybe_written=True) from exc

    # ------------------------------------------------------------- progress
    def append_progress(self, event: dict) -> None:
        """Append one progress line to the local buffer (flush + fsync); no push.

        Raises ``SchemaError`` (a ``ValueError``) for an event outside the schema and
        ``ArtifactWriteError`` when the buffer cannot be written.
        """
        line = _encode_event(event)
        path = self._buffer(self.run_id)
        with self._lock:
            size = path.stat().st_size if path.exists() else 0
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open("ab") as f:
                    f.write(line + b"\n")
                    f.flush()
                    os.fsync(f.fileno())
            except OSError as exc:
                try:  # do not leave a fragment for the next line to join
                    if path.exists():
                        os.truncate(path, size)
                except OSError:
                    pass
                raise ArtifactWriteError(f"progress buffer not writable: {exc}") from exc

    def flush_step(self) -> int:
        """Upload buffered progress lines not yet settled; call at every step end.

        Returns the number of lines uploaded (stale leftover lines dropped are not
        counted). Raises ``ArtifactWriteError`` when the upload fails (the lines stay
        buffered); the step must not count as done.
        """
        path = self._ref_path(self.run_id, PROGRESS_FILE)
        with self._lock:
            local = self._local_lines(self.run_id)
            for line in local:
                try:
                    schemas.validate("progress-event", json.loads(line))
                except ValueError as exc:
                    raise ArtifactWriteError(f"progress buffer corrupt: {exc}") from exc
            settled = self._read_settled(len(local))
            if settled == len(local):
                return 0
            split = max(settled, self._leftover)
            leftover, fresh = local[settled:split], local[split:]
            commit = self._run_commit or (_commit_of(fresh[0]) if fresh else None)
            if commit is None:
                return 0  # only leftover lines, and the run's commit is not known yet
            uploaded = {"n": 0}

            def fn(snap):
                ref_lines = _ref_lines(snap.files.get(path, b""))
                ref_ok = not ref_lines or _commit_of(ref_lines[-1]) == commit
                kept = [l for l in leftover if _commit_of(l) == commit] if ref_ok else []
                new = kept + fresh
                uploaded["n"] = len(new)
                if not new:
                    return None
                return {path: b"".join(line + b"\n" for line in ref_lines + new)}

            _guarded(lambda: self.store.update(
                fn, retries=self.retries, message=f"progress {self.run_id}"))
            self._write_settled(len(local))
            return uploaded["n"]

    def resume_point(self, run_id: str, commit_sha: str) -> set[tuple[str, str]] | None:
        """``(step, target)`` pairs done for ``run_id`` on ``commit_sha``, or None.

        None means start over: no progress, the latest line is for another commit,
        or the progress is unreadable. Reads the ref only, never the local buffer.
        For this run's own id it also sets the run's commit (see "Leftover lines").
        """
        path = self._ref_path(run_id, PROGRESS_FILE)
        with self._lock:
            if check_run_id(run_id) == self.run_id:
                self._run_commit = commit_sha
            snap = self.store.read()
        try:
            events = [json.loads(line) for line in _ref_lines(snap.files.get(path, b""))]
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
