"""Run artifacts and resumable progress on the records ref.

Spec '중간 산출물과 시각화': every run keeps its artifacts on the records ref
(``agentic-bbtg/records``, ``records.refs.records``) under ``runs/<run-id>/``:

- ``progress.jsonl``: one line (schema ``progress-event``) per finished step and
  target, each with ``commit_sha``. A run cut off by a cap, a timeout or an error
  keeps what it did; the next run resumes after it only on the same commit and
  starts over when the commit changed.
- ``context.json``, ``plan.json``, ``input-matrix.json``, ``gates.json``,
  ``cost.json`` (``ARTIFACTS``), each checked against its schema before writing.
- ``writer``: the token of the instance that writes this run (see "One writer").

Safe direction: when in doubt a step re-runs; it is never skipped. Losing a
``done`` line only costs a re-run, while a lost or reordered ``failed`` line could
skip a step, so ordering never depends on clocks.

Progress lines are not pushed one by one. ``append_progress`` appends the line to a
local buffer file (``<buffer_dir>/<run-id>/progress.jsonl``, flush + fsync per line);
``flush_step`` uploads the buffered lines at the end of each step, in append order,
after the lines already on the ref. A run whose runner is lost keeps every line up
to its last upload.

Leftover lines: lines that an earlier process buffered but never uploaded are never
uploaded. When a ``RunArtifacts`` starts, an existing buffer that is not fully
uploaded (by its sidecar, below) is moved aside to
``<buffer_dir>/<run-id>/progress.leftover.<UTC timestamp>.jsonl`` (kept for
inspection, never pushed); a fully uploaded buffer is deleted. The instance then
starts with an empty buffer and a fresh sidecar. A step whose ``done`` line was lost
this way simply re-runs.

Upload tracking: the buffer is append-only, and a sidecar file
(``<buffer_dir>/<run-id>/progress.uploaded``, JSON) records the instance that owns
the buffer and how many of its lines are uploaded, with the byte length and sha256
of that prefix. ``flush_step`` checks the sidecar against the buffer first: if the
sidecar belongs to another instance, or the buffer is missing, shorter than the
uploaded prefix, or its prefix hash differs (lost, truncated or rewritten), it raises
``ArtifactWriteError`` instead of guessing, because a count that no longer matches
the buffer would silently skip new lines. An operator who has inspected the buffer
calls ``reset_buffer()`` to discard buffer and sidecar together. Lines are tracked by
position, never by text, so an event identical to an earlier one (a retry in the
same second) is still uploaded. If a push lands but the sidecar is not saved
(outcome unknown), the next flush of this instance uploads the same lines again, in
the same order and before any newer line, so a ``(step, target)``'s latest status
does not change. A last buffer line without its newline is never uploaded.

``resume_point(run_id, commit_sha)`` trusts only the ref (what the last successful
upload put there), never the local buffer: a caller that wants to resume after a
failed upload must first get ``flush_step()`` to succeed. Order is ref order (append
order), never ``at``; ``at`` is a recorded field only (still validated). Only the
latest attempt on the commit counts: lines before the last line for another commit
are ignored (history A, B, A resumes from the second A attempt only, because the B
run may have overwritten ``runs/<run-id>/*.json``). Within it, the last line per
``(step, target)`` decides, and the pairs whose last line is ``done`` are returned.
It returns None, meaning start over, when there is no progress, when the latest line
is for another commit, or when any line is unreadable or outside the schema (redoing
work is safe; resuming from a corrupt record is not).

One writer: a run id has one writer at a time; the pipeline holds the run. As a
guard, each instance has a random token. Its first successful upload (progress or
artifact) writes the token to ``runs/<run-id>/writer``, taking the run over from any
earlier writer (a restart after a crash resumes this way). After that, every upload
checks the token on the ref inside the compare-and-swap update and raises
``WriterConflictError`` (an ``ArtifactWriteError``) when another instance has taken
the run over, so an older writer that is still alive is fenced out at its next write.

Uploads go through ``RefStore.update``, so writes by other runs to the shared
records ref (their progress, artifacts, decision records) are never clobbered.
Writes are fail-closed: a failed upload raises ``ArtifactWriteError`` and the
caller must not report the step as done; the lines stay buffered for the next try.
Reads of the ref that fail raise ``GitStoreError``.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from agentic_bbtg import schemas
from agentic_bbtg.gitstore import GitStoreError, GitStoreOutcomeUnknown, RefStore
from agentic_bbtg.records import check_run_id

RUNS_DIR = "runs"
PROGRESS_FILE = "progress.jsonl"
UPLOADED_FILE = "progress.uploaded"
LEFTOVER_PREFIX = "progress.leftover."
WRITER_FILE = "writer"
ARTIFACTS: tuple[str, ...] = ("context", "plan", "input-matrix", "gates", "cost")
"""Artifact names; each is both the schema name and ``runs/<run-id>/<name>.json``."""
DECLARATIVE_ARTIFACTS: tuple[str, ...] = ("guard-calls",)
"""Artifacts only a ``run-declarative`` run writes; named and stored like ``ARTIFACTS``."""
_ARTIFACT_NAMES = frozenset(ARTIFACTS + DECLARATIVE_ARTIFACTS)


class ArtifactWriteError(RuntimeError):
    """A run artifact or progress upload failed; the caller must stop (fail-closed).

    ``maybe_written`` is True when a push failed and whether it landed is unknown.
    """

    def __init__(self, message: str, maybe_written: bool = False):
        super().__init__(message)
        self.maybe_written = maybe_written


class WriterConflictError(ArtifactWriteError):
    """Another instance has taken this run over on the ref (see "One writer")."""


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
    _check_event(json.loads(text))
    return text.encode("utf-8")


def _check_event(event: Any) -> None:
    schemas.validate("progress-event", event)
    try:  # a real date, not only the schema's pattern
        _instant(event["at"])
    except ValueError as exc:
        raise schemas.SchemaError("progress-event", "/at", str(exc)) from exc


def _complete_lines(data: bytes) -> list[bytes]:
    """Lines that end in a newline; a trailing fragment without one is dropped."""
    if not data:
        return []
    return data.split(b"\n")[:-1]


def _ref_lines(data: bytes) -> list[bytes]:
    return [line for line in data.split(b"\n") if line]


_AT = re.compile(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d+))?(Z|[+-]\d{2}:\d{2})$")


def _instant(at: str) -> tuple[datetime, int]:
    """``at`` as a real instant; used to validate the field, never to order lines."""
    match = _AT.match(at)
    if match is None:
        raise ValueError(f"bad progress time: {at!r}")
    base, frac, zone = match.groups()
    whole = datetime.fromisoformat(base + ("+00:00" if zone == "Z" else zone))
    return whole, int((frac or "0")[:9].ljust(9, "0"))


def _prefix_digest(lines: list[bytes]) -> tuple[int, str]:
    """Byte length and sha256 of the buffer prefix made of ``lines``."""
    data = b"".join(line + b"\n" for line in lines)
    return len(data), hashlib.sha256(data).hexdigest()


def _parse_sidecar(text: str) -> tuple[str, int, int, str]:
    """``(writer, count, bytes, sha256)``; ValueError when the sidecar is corrupt."""
    try:
        rec = json.loads(text)
        writer, count, size, digest = rec["writer"], rec["count"], rec["bytes"], rec["sha256"]
    except (ValueError, KeyError, TypeError) as exc:
        raise ValueError(str(exc)) from exc
    if not (isinstance(writer, str) and type(count) is int and type(size) is int
            and count >= 0 and size >= 0 and isinstance(digest, str)):
        raise ValueError("bad field types")
    return writer, count, size, digest


class RunArtifacts:
    """One run's artifacts under ``runs/<run-id>/`` on the records ref.

    Starting an instance sets leftover buffer lines aside (see "Leftover lines");
    raises ``ArtifactWriteError`` when the buffer directory cannot be prepared.
    """

    def __init__(self, store: RefStore, run_id: str, *, buffer_dir: Path,
                 retries: int = 20):
        self.store = store
        self.run_id = check_run_id(run_id)
        self.buffer_dir = Path(buffer_dir)
        self.retries = retries
        self._lock = threading.Lock()
        self._token = uuid.uuid4().hex
        self._claimed = False  # our token is on the ref (see "One writer")
        self._start_buffer()

    # ---------------------------------------------------------------- paths
    def _buffer(self, run_id: str) -> Path:
        return self.buffer_dir / check_run_id(run_id) / PROGRESS_FILE

    @staticmethod
    def _ref_path(run_id: str, name: str) -> str:
        return f"{RUNS_DIR}/{check_run_id(run_id)}/{name}"

    def _sidecar(self) -> Path:
        return self.buffer_dir / self.run_id / UPLOADED_FILE

    def _local_lines(self) -> list[bytes]:
        path = self._buffer(self.run_id)
        return _complete_lines(path.read_bytes()) if path.exists() else []

    # --------------------------------------------------------------- buffer
    def _fully_uploaded(self, data: bytes) -> bool:
        """True when the sidecar says every line of ``data`` was uploaded."""
        if data and not data.endswith(b"\n"):
            return False
        try:
            _, count, size, digest = _parse_sidecar(
                self._sidecar().read_text(encoding="ascii"))
        except (OSError, UnicodeDecodeError, ValueError):
            return False
        lines = _complete_lines(data)
        return count == len(lines) and _prefix_digest(lines) == (size, digest)

    def _start_buffer(self) -> None:
        """Set an earlier process's buffer aside and start empty with a fresh sidecar."""
        buf = self._buffer(self.run_id)
        try:
            buf.parent.mkdir(parents=True, exist_ok=True)
            if buf.exists():
                data = buf.read_bytes()
                if not data or self._fully_uploaded(data):
                    buf.unlink()
                else:
                    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
                    aside = buf.with_name(f"{LEFTOVER_PREFIX}{stamp}.jsonl")
                    n = 0
                    while aside.exists():
                        n += 1
                        aside = buf.with_name(f"{LEFTOVER_PREFIX}{stamp}-{n}.jsonl")
                    os.replace(buf, aside)
        except OSError as exc:
            raise ArtifactWriteError(f"progress buffer not set aside: {exc}") from exc
        self._write_settled([], 0)

    def _read_settled(self, local: list[bytes]) -> int:
        """Uploaded line count, checked against the buffer (fail-closed on mismatch)."""
        path = self._sidecar()
        try:
            text = path.read_text(encoding="ascii")
        except FileNotFoundError as exc:
            raise ArtifactWriteError(
                "progress upload count missing; inspect and call reset_buffer()") from exc
        except (OSError, UnicodeDecodeError) as exc:
            raise ArtifactWriteError(f"progress upload count unreadable: {exc}") from exc
        try:
            writer, count, size, digest = _parse_sidecar(text)
        except ValueError as exc:
            raise ArtifactWriteError(
                f"progress upload count corrupt ({exc}): {text[:80]!r}; "
                "inspect the buffer and call reset_buffer()") from exc
        if writer != self._token:
            raise ArtifactWriteError(
                "progress buffer was taken over by another instance of this run; "
                "one run has one writer at a time")
        if count == 0:
            return 0
        if not self._buffer(self.run_id).exists():
            raise ArtifactWriteError(
                f"progress buffer missing but {count} line(s) recorded as uploaded; "
                "inspect and call reset_buffer()")
        if len(local) < count:
            raise ArtifactWriteError(
                f"progress buffer shorter ({len(local)} lines) than the {count} "
                "recorded as uploaded; inspect and call reset_buffer()")
        if _prefix_digest(local[:count]) != (size, digest):
            raise ArtifactWriteError(
                "progress buffer does not match the uploaded prefix recorded for it "
                "(lost or rewritten); inspect and call reset_buffer()")
        return count

    def _write_settled(self, local: list[bytes], count: int) -> None:
        path = self._sidecar()
        tmp = path.with_name(UPLOADED_FILE + ".tmp")
        size, digest = _prefix_digest(local[:count])
        text = json.dumps({"writer": self._token, "count": count, "bytes": size,
                           "sha256": digest})
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with tmp.open("w", encoding="ascii") as f:
                f.write(text + "\n")
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
        except OSError as exc:
            raise ArtifactWriteError(
                f"progress upload count not saved: {exc}", maybe_written=count > 0) from exc

    def reset_buffer(self) -> None:
        """Discard this run's local buffer and its upload sidecar, for an operator.

        Use only after inspecting the buffer (for example when ``flush_step`` refuses
        a sidecar that no longer matches it): every line not yet on the ref is lost.
        A fresh sidecar for this instance is written. Raises ``ArtifactWriteError``
        when the files cannot be removed.
        """
        with self._lock:
            sidecar = self._sidecar()
            try:
                for p in (sidecar, sidecar.with_name(UPLOADED_FILE + ".tmp"),
                          self._buffer(self.run_id)):
                    p.unlink(missing_ok=True)
            except OSError as exc:
                raise ArtifactWriteError(f"progress buffer not reset: {exc}") from exc
            self._write_settled([], 0)

    # --------------------------------------------------------------- writer
    def _writer_changes(self, snap) -> dict[str, bytes]:
        """The writer token to write with an upload; raises when the run was taken over."""
        path = self._ref_path(self.run_id, WRITER_FILE)
        mine = (self._token + "\n").encode("ascii")
        current = snap.files.get(path)
        if current == mine:
            return {}
        if self._claimed:
            raise WriterConflictError(
                f"run {self.run_id} was taken over by another writer; "
                "one run has one writer at a time")
        return {path: mine}

    def _update(self, fn: Callable[[Any], dict | None], message: str) -> None:
        # The run counts as claimed only once a commit carrying (or already
        # holding) our writer token went through. An update that writes
        # nothing (an identical artifact) leaves the token alone, so it must
        # not claim: a later takeover check would otherwise fence us out.
        claimed = [False]

        def wrapped(snap):
            changes = fn(snap)
            if not changes:
                claimed[0] = False
                return None
            writer = self._writer_changes(snap)
            claimed[0] = True
            return {**changes, **writer}

        _guarded(lambda: self.store.update(wrapped, retries=self.retries, message=message))
        if claimed[0]:
            self._claimed = True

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
        """Upload buffered progress lines not yet uploaded; call at every step end.

        Lines go after the ref's lines in append order. Returns the number of lines
        uploaded. Raises ``ArtifactWriteError`` when the upload fails (the lines stay
        buffered) and ``WriterConflictError`` when another instance took the run
        over; the step must not count as done.
        """
        path = self._ref_path(self.run_id, PROGRESS_FILE)
        with self._lock:
            local = self._local_lines()
            for line in local:
                try:
                    _check_event(json.loads(line))
                except ValueError as exc:
                    raise ArtifactWriteError(f"progress buffer corrupt: {exc}") from exc
            settled = self._read_settled(local)
            new = local[settled:]
            if not new:
                return 0

            def fn(snap):
                ref_lines = _ref_lines(snap.files.get(path, b""))
                return {path: b"".join(line + b"\n" for line in ref_lines + new)}

            self._update(fn, f"progress {self.run_id}")
            self._write_settled(local, len(local))
            return len(new)

    def resume_point(self, run_id: str, commit_sha: str) -> set[tuple[str, str]] | None:
        """``(step, target)`` pairs done for ``run_id`` on ``commit_sha``, or None.

        None means start over: no progress, the latest line is for another commit,
        or the progress is unreadable. Reads the ref only, never the local buffer,
        and orders lines by their position on the ref, never by ``at``.
        """
        path = self._ref_path(run_id, PROGRESS_FILE)
        with self._lock:
            snap = self.store.read()
        try:
            events = [json.loads(line) for line in _ref_lines(snap.files.get(path, b""))]
            for event in events:
                _check_event(event)
        except ValueError:
            return None
        if not events or events[-1]["commit_sha"] != commit_sha:
            return None
        start = 0  # the latest attempt: lines after the last one for another commit
        for i, event in enumerate(events):
            if event["commit_sha"] != commit_sha:
                start = i + 1
        latest: dict[tuple[str, str], str] = {}
        for event in events[start:]:  # ref order: a later line wins
            latest[(event["step"], event["target"])] = event["status"]
        return {key for key, status in latest.items() if status == "done"}

    # ------------------------------------------------------------ artifacts
    def write_json(self, name: str, obj: dict) -> str:
        """Write ``runs/<run-id>/<name>.json`` after checking it against schema ``name``.

        ``name`` must be one of ``ARTIFACTS`` or ``DECLARATIVE_ARTIFACTS`` and
        ``obj["run_id"]`` this run's id.
        Returns the path written. Raises ``ValueError`` (``SchemaError`` included)
        before any write, and ``ArtifactWriteError`` when the write fails
        (``WriterConflictError`` when another instance took the run over).
        """
        if not isinstance(name, str) or name not in _ARTIFACT_NAMES:
            raise ValueError(f"unknown run artifact: {name!r}")
        text = _dumps(obj, indent=2) + "\n"
        schemas.validate(name, json.loads(text))
        if obj.get("run_id") != self.run_id:
            raise ValueError(f"{name}: run_id {obj.get('run_id')!r} is not this run's")
        path = self._ref_path(self.run_id, f"{name}.json")
        data = text.encode("utf-8")
        with self._lock:
            self._update(lambda snap: None if snap.files.get(path) == data else {path: data},
                         f"artifact {self.run_id} {name}")
        return path

    def read_json(self, name: str) -> dict | None:
        """``runs/<run-id>/<name>.json`` as on the records ref, checked against
        schema ``name``; None when this run has not written it.

        Raises ``ValueError`` for an unknown name or stored text that is not
        JSON, ``SchemaError`` when it does not match the schema, and
        ``GitStoreError`` when the ref cannot be read.
        """
        if not isinstance(name, str) or name not in _ARTIFACT_NAMES:
            raise ValueError(f"unknown run artifact: {name!r}")
        raw = self.store.read().files.get(self._ref_path(self.run_id, f"{name}.json"))
        if raw is None:
            return None
        try:
            obj = json.loads(raw)
        except ValueError as exc:  # JSON or UTF-8
            raise ValueError(f"{name}: stored artifact is not JSON: {exc}") from exc
        schemas.validate(name, obj)
        return obj
