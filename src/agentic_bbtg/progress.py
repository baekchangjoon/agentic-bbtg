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
(``<buffer_dir>/<run-id>/progress.uploaded``, JSON) records how many of its lines
are settled (uploaded, or dropped as stale) together with the byte length and the
sha256 of that settled prefix of the buffer. ``flush_step`` checks the sidecar
against the buffer first: if the buffer is missing, shorter than the settled prefix,
or its prefix hash differs (the buffer was lost, truncated or rewritten while the
sidecar stayed), it raises ``ArtifactWriteError`` instead of guessing, because a
count that no longer matches the buffer would silently skip new lines. An operator
who has inspected the buffer calls ``reset_buffer()`` to discard buffer and sidecar
together. Lines are tracked by position, never by text, so an event identical to an
earlier one (a retry in the same second) is still uploaded. If a push lands but the
sidecar is not saved (outcome unknown, crash), the same lines may be uploaded again
later; since resume orders lines by ``at`` (below), a repeated suffix never changes
a ``(step, target)``'s latest status. A last buffer line without its newline (the
process was killed mid-write) is dropped, and truncated away when the buffer is
opened again.

Leftover lines: lines that an earlier process buffered but never uploaded. The
run's commit is the ``commit_sha`` last given to ``resume_point`` for this run, or
else that of the first line this instance appends. A leftover line is uploaded only
when its ``commit_sha`` equals the run's commit and the ref's latest progress line
(if any) is for that same commit; otherwise it is dropped for good, so stale-commit
lines are never pushed after newer ones. While the run's commit is unknown, leftover
lines wait.

Superseded lines: before an upload, every pending buffered line (leftover or
appended by this instance) is dropped for good when the ref's latest line for the
same ``(commit_sha, step, target)`` has an ``at`` later than or equal to the
buffered line's and is not one of this buffer's own lines (compared byte for byte).
That means another process progressed that step after our line was written, so our
line is stale. Ties go to the line already on the ref.

``resume_point(run_id, commit_sha)`` trusts only the ref (what the last successful
upload put there), never the local buffer: a caller that wants to resume after a
failed upload must first get ``flush_step()`` to succeed. It returns the
``(step, target)`` pairs whose latest status is ``done``, where "latest" is the line
with the greatest ``at`` (compared as instants, so offsets are honoured); lines with
equal ``at`` are ordered by their position on the ref. Only the latest attempt on
the commit counts: lines before the last line for another commit are ignored
(history A, B, A resumes from the second A attempt only, because the B run may have
overwritten ``runs/<run-id>/*.json``). It returns None, meaning start over, when there
is no progress, when the latest line is for another commit, or when any line is
unreadable or outside the schema (redoing work is safe; resuming from a corrupt
record is not).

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
from datetime import datetime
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
    try:  # a real date, not only the schema's pattern
        _instant(event["at"])
    except ValueError as exc:
        raise schemas.SchemaError("progress-event", "/at", str(exc)) from exc
    return text.encode("utf-8")


def _complete_lines(data: bytes) -> list[bytes]:
    """Lines that end in a newline; a trailing fragment without one is dropped."""
    if not data:
        return []
    return data.split(b"\n")[:-1]


def _ref_lines(data: bytes) -> list[bytes]:
    return [line for line in data.split(b"\n") if line]


_AT = re.compile(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d+))?(Z|[+-]\d{2}:\d{2})$")


def _instant(at: str) -> tuple[datetime, int]:
    """``at`` as a comparable (UTC instant to the second, fraction as nanoseconds)."""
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


def _commit_of(line: bytes) -> str | None:
    try:
        event = json.loads(line)
        return event["commit_sha"] if isinstance(event, dict) else None
    except (ValueError, KeyError):
        return None


def _key_and_time(event: dict) -> tuple[tuple[str, str, str], tuple[datetime, int]]:
    return ((event["commit_sha"], event["step"], event["target"]), _instant(event["at"]))


def _latest_by_key(ref_lines: list[bytes]) -> dict[tuple[str, str, str],
                                                   tuple[tuple[datetime, int], bytes]]:
    """Per ``(commit, step, target)``: the ref line with the greatest ``at``; ties go
    to the later line. Unreadable ref lines are skipped (resume treats them as
    corrupt and starts over; they do not block an upload)."""
    latest: dict[tuple[str, str, str], tuple[tuple[datetime, int], bytes]] = {}
    for line in ref_lines:
        try:
            key, when = _key_and_time(json.loads(line))
        except (ValueError, KeyError, TypeError):
            continue
        if key not in latest or when >= latest[key][0]:
            latest[key] = (when, line)
    return latest


def _superseded(line: bytes, latest: dict, own: set[bytes]) -> bool:
    """True when another writer's ref line for this target is as new or newer."""
    key, when = _key_and_time(json.loads(line))
    if key not in latest:
        return False
    ref_when, ref_line = latest[key]
    return ref_when >= when and ref_line not in own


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

    def _read_settled(self, local: list[bytes]) -> int:
        """Settled line count, checked against the buffer (fail-closed on mismatch)."""
        path = self._sidecar()
        try:
            if not path.exists():
                return 0
            text = path.read_text(encoding="ascii")
        except (OSError, UnicodeDecodeError) as exc:
            raise ArtifactWriteError(f"progress upload count unreadable: {exc}") from exc
        try:
            rec = json.loads(text)
            count, size, digest = rec["count"], rec["bytes"], rec["sha256"]
            if not (type(count) is int and type(size) is int and count >= 0
                    and size >= 0 and isinstance(digest, str)):
                raise ValueError("bad field types")
        except (ValueError, KeyError, TypeError) as exc:
            raise ArtifactWriteError(
                f"progress upload count corrupt ({exc}): {text[:80]!r}; "
                "inspect the buffer and call reset_buffer()") from exc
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
        text = json.dumps({"count": count, "bytes": size, "sha256": digest})
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with tmp.open("w", encoding="ascii") as f:
                f.write(text + "\n")
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
        except OSError as exc:
            raise ArtifactWriteError(
                f"progress uploaded but upload count not saved: {exc}",
                maybe_written=True) from exc

    def reset_buffer(self) -> None:
        """Discard this run's local buffer and its upload sidecar, for an operator.

        Use only after inspecting the buffer (for example when ``flush_step`` refuses
        a sidecar that no longer matches it): every line not yet on the ref is lost.
        Raises ``ArtifactWriteError`` when the files cannot be removed.
        """
        with self._lock:
            sidecar = self._sidecar()
            try:
                for p in (sidecar, sidecar.with_name(UPLOADED_FILE + ".tmp"),
                          self._buffer(self.run_id)):
                    p.unlink(missing_ok=True)
            except OSError as exc:
                raise ArtifactWriteError(f"progress buffer not reset: {exc}") from exc
            self._leftover = 0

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
                    _instant(json.loads(line)["at"])
                except ValueError as exc:
                    raise ArtifactWriteError(f"progress buffer corrupt: {exc}") from exc
            settled = self._read_settled(local)
            if settled == len(local):
                return 0
            split = max(settled, self._leftover)
            leftover, fresh = local[settled:split], local[split:]
            commit = self._run_commit or (_commit_of(fresh[0]) if fresh else None)
            if commit is None:
                return 0  # only leftover lines, and the run's commit is not known yet
            uploaded = {"n": 0}

            own = set(local)

            def fn(snap):
                ref_lines = _ref_lines(snap.files.get(path, b""))
                ref_ok = not ref_lines or _commit_of(ref_lines[-1]) == commit
                kept = [l for l in leftover if _commit_of(l) == commit] if ref_ok else []
                latest = _latest_by_key(ref_lines)
                new = [l for l in kept + fresh if not _superseded(l, latest, own)]
                uploaded["n"] = len(new)
                if not new:
                    return None
                return {path: b"".join(line + b"\n" for line in ref_lines + new)}

            _guarded(lambda: self.store.update(
                fn, retries=self.retries, message=f"progress {self.run_id}"))
            self._write_settled(local, len(local))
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
                _instant(event["at"])
        except ValueError:
            return None
        if not events or events[-1]["commit_sha"] != commit_sha:
            return None
        start = 0  # the latest attempt: lines after the last one for another commit
        for i, event in enumerate(events):
            if event["commit_sha"] != commit_sha:
                start = i + 1
        latest: dict[tuple[str, str, str], tuple[tuple[datetime, int], str]] = {}
        for event in events[start:]:
            key, when = _key_and_time(event)
            if key not in latest or when >= latest[key][0]:  # ties: later ref line
                latest[key] = (when, event["status"])
        return {(step, target) for (_, step, target), (_, status) in latest.items()
                if status == "done"}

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
