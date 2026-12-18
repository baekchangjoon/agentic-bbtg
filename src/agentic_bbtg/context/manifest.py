"""Context manifest and refresh rules (spec '맥락 manifest', '실행할 때의 규칙').

One ``context-manifest.json`` per repository describes the saved items. Each
save of an item writes its files into a fresh save folder
``<item>/<save-id>/`` next to the manifest (``save-id``: 32 hex characters),
and the entry's ``path`` names the main file inside it (e.g.
``batch-map/<save-id>/index.json``; the spec example's ``batch-map/index.json``
plus the folder). Callers never see the folder: ``save`` takes files as
``<item>/<name>`` and a hit returns them under the same names. The manifest
write is the commit point: until it lands, the old entry keeps pointing to the
old, complete folder (a crash between the item files and the manifest in the
path store leaves only an unreferenced folder, removed by the next save of the
item). A manifest whose entry does not follow this layout is invalid.

``resolve`` decides, per item, whether a run reuses the saved item:

- ``miss``: nothing usable is saved (no manifest, an invalid one, no entry, or
  the entry's main file is gone). The caller derives the item and saves it.
- ``refresh`` with ``context.refresh: changed_only`` (default): the producer
  (``<tool>@<version>``) changed, the input globs changed, the inputs digest at
  ``rev`` differs from the saved one, or, for items given ``max_age_days``
  (test-environment items), the item is older than that.
  ``always`` refreshes every saved item.
- ``hit``: the saved files are used; they come back in ``Resolution.files``,
  read in the same store snapshot the decision was made on. ``never`` uses any
  saved item without looking at inputs or age (spec: '있으면 무조건 씀'), except a
  producer change, which refreshes under ``never`` too (see ``resolve``).

An invalid manifest (unparsable, not matching the schema, another repository,
unsafe item names, paths or globs) is treated as absent: every item is a miss
and the next ``save`` starts a fresh manifest. Context is data that can be
derived again, and a bad manifest must not steer a run.

``save`` writes one item: its files into a new save folder, then the manifest
entry, then the removal of the item's older folders (git: all in one commit;
path: in that order, removal best-effort). The inputs digest of the entry is
computed by ``save`` itself at ``base_commit``, the commit the files were derived
from, never taken from the caller: an entry whose digest belongs to another
commit would hit forever on stale files. The new manifest is computed inside
the store's update function, so after a lost git race it is recomputed from the
re-read snapshot and other writers' items are kept. ``base_commit`` at the top
of the manifest is the commit of the last save.
"""

from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from agentic_bbtg import schemas
from agentic_bbtg.context.digest import check_glob, inputs_digest
from agentic_bbtg.context.store import MANIFEST, Files, check_rel_path
from agentic_bbtg.records import check_run_id
from agentic_bbtg.schemas import SchemaError

__all__ = ["MANIFEST", "HIT", "MISS", "REFRESH", "REFRESH_MODES", "Resolution",
           "ContextManifest"]

HIT, MISS, REFRESH = "hit", "miss", "refresh"
REFRESH_MODES = ("changed_only", "never", "always")

_ITEM = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,99}$")
_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
_COMMIT = re.compile(r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")
_SAVE_ID = re.compile(r"[0-9a-f]{32}")


@dataclass(frozen=True)
class Resolution:
    """What to do with one item.

    ``reason``: no-manifest, invalid-manifest, absent, file-missing (miss);
    refresh-always, producer-changed, inputs-changed, max-age (refresh);
    refresh-never, unchanged (hit). ``digest`` is the inputs digest at ``rev``
    (None for a ``never`` hit, which does not compute it); ``save`` computes its own.
    ``entry`` is the saved manifest entry, ``files`` the saved files on a hit, keyed
    ``<item>/<name>`` as they were saved (without the save folder).
    """

    status: str
    reason: str
    digest: str | None
    entry: dict | None = None
    files: Files = field(default_factory=dict)


def check_item(item: str) -> str:
    if not isinstance(item, str) or not _ITEM.fullmatch(item):
        raise ValueError(f"invalid context item name: {item!r}")
    return item


def _check_inputs(inputs: Sequence[str]) -> list[str]:
    if isinstance(inputs, (str, bytes)) or not isinstance(inputs, Sequence):
        raise TypeError("inputs must be a list of globs")
    return [check_glob(g) for g in inputs]


def _check_producer(producer: str) -> str:
    if (not isinstance(producer, str) or not producer
            or any(ord(c) < 0x20 or ord(c) == 0x7f for c in producer)):
        raise ValueError(f"invalid producer: {producer!r}")
    return producer


def _aware(now: datetime) -> datetime:
    if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
        raise ValueError(f"time must be timezone-aware: {now!r}")
    return now


def _item_files(files: Mapping[str, bytes], item: str) -> Files:
    """Every stored file of ``item``, in all its save folders."""
    prefix = f"{item}/"
    return {p: c for p, c in files.items() if p.startswith(prefix)}


def _save_folder(path: str) -> str:
    """``<item>/<save-id>/`` of an entry's ``path`` (checked by ``_entry_ok``)."""
    item, save_id, _ = path.split("/", 2)
    return f"{item}/{save_id}/"


def _saved_files(files: Mapping[str, bytes], item: str, entry: Mapping[str, Any]) -> Files:
    """The files of the entry's save folder, keyed ``<item>/<name>`` as saved."""
    folder = _save_folder(entry["path"])
    return {f"{item}/{p[len(folder):]}": c for p, c in files.items() if p.startswith(folder)}


def _entry_ok(item: str, entry: Mapping[str, Any]) -> bool:
    try:
        check_item(item)
        path = check_rel_path(entry["path"])
        _check_inputs(entry["inputs"])
        _check_producer(entry["producer"])
        datetime.fromisoformat(entry["created_at"].replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return False
    parts = path.split("/", 2)
    return (len(parts) == 3 and parts[0] == item and bool(_SAVE_ID.fullmatch(parts[1]))
            and bool(_DIGEST.fullmatch(entry["inputs_digest"])))


def _load(files: Mapping[str, bytes], repo: str) -> tuple[dict | None, str]:
    """(manifest, "") or (None, reason) with reason no-manifest | invalid-manifest."""
    raw = files.get(MANIFEST)
    if raw is None:
        return None, "no-manifest"
    try:
        doc = json.loads(raw)
        schemas.validate("context-manifest", doc)
    except (ValueError, SchemaError):  # UnicodeDecodeError and JSONDecodeError included
        return None, "invalid-manifest"
    if doc["repo"] != repo or not all(_entry_ok(k, v) for k, v in doc["items"].items()):
        return None, "invalid-manifest"
    return doc, ""


def _dump(doc: dict) -> bytes:
    return (json.dumps(doc, indent=2, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")


class ContextManifest:
    """Saved context of one repository, in ``store`` (git or path).

    ``repo_dir`` is a local clone of the target repository (for the inputs digest),
    ``repo`` its ``<owner>/<name>``. ``clock`` returns the current time,
    timezone-aware; it stamps ``created_at`` and is the default ``now``.
    """

    def __init__(self, store, repo_dir: Path | str, repo: str, *,
                 clock: Callable[[], datetime] | None = None):
        self.store = store
        self.repo_dir = Path(repo_dir)
        self.repo = repo
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    def read(self) -> Files:
        """One store snapshot; pass it as ``snapshot`` to resolve several items on one read."""
        return self.store.read()

    def resolve(self, item: str, producer: str, inputs: Sequence[str], rev: str,
                refresh: str, max_age_days: int | None, now: datetime | None = None, *,
                snapshot: Mapping[str, bytes] | None = None) -> Resolution:
        """Decide hit | miss | refresh for ``item`` at commit ``rev`` (rules above).

        ``max_age_days`` is given for test-environment items only (``context.max_age_days``)
        and None for the rest.
        """
        check_item(item)
        _check_producer(producer)
        inputs = _check_inputs(inputs)
        if refresh not in REFRESH_MODES:
            raise ValueError(f"unknown context.refresh: {refresh!r}")
        if max_age_days is not None and (
                isinstance(max_age_days, bool) or not isinstance(max_age_days, int)
                or max_age_days < 0):
            raise ValueError(f"max_age_days must be a non-negative integer: {max_age_days!r}")
        now = _aware(now if now is not None else self.clock())

        files = self.store.read() if snapshot is None else snapshot
        doc, why = _load(files, self.repo)
        entry = doc["items"].get(item) if doc else None

        def current() -> str:
            return inputs_digest(self.repo_dir, rev, inputs)

        if entry is None:
            return Resolution(MISS, why or "absent", current())
        if entry["path"] not in files:
            return Resolution(MISS, "file-missing", current(), entry)
        saved = _saved_files(files, item, entry)
        if refresh == "never":
            # Controller ruling (Task 8 review): a producer (tool version) change
            # overrides `never`, because the new producer may read or write another
            # file format (spec rule 2's reason for producer refresh). The spec text
            # for `never` ("있으면 무조건 씀") is being clarified with the spec owner;
            # until then `never` waives inputs and age only.
            if entry["producer"] != producer:
                return Resolution(REFRESH, "producer-changed", current(), entry)
            return Resolution(HIT, "refresh-never", None, entry, saved)
        digest = current()
        if refresh == "always":
            return Resolution(REFRESH, "refresh-always", digest, entry)
        if entry["producer"] != producer:
            return Resolution(REFRESH, "producer-changed", digest, entry)
        if sorted(set(entry["inputs"])) != sorted(set(inputs)) or entry["inputs_digest"] != digest:
            return Resolution(REFRESH, "inputs-changed", digest, entry)
        if max_age_days is not None:
            created = datetime.fromisoformat(entry["created_at"].replace("Z", "+00:00"))
            if now - created > timedelta(days=max_age_days):
                return Resolution(REFRESH, "max-age", digest, entry)
        return Resolution(HIT, "unchanged", digest, entry, saved)

    def save(self, item: str, files: Mapping[str, bytes], producer: str,
             inputs: Sequence[str], *, run_id: str, base_commit: str, path: str,
             digest: str | None = None) -> dict:
        """Save ``item``: ``files`` (named ``<item>/<name>``) go into a new save folder
        that replaces the item's saved files; then its manifest entry.

        ``path`` is the item's main file and must be one of ``files``. ``base_commit``
        is the commit the files were derived from; the entry's inputs digest is
        computed here at that commit. ``digest`` is deprecated: if given, it must equal
        the computed one (else ValueError, nothing written). Returns the entry written
        (its ``path`` inside the save folder). Raises ValueError/TypeError before any
        write for bad arguments, and ContextStoreError when the store write fails.
        """
        check_item(item)
        _check_producer(producer)
        inputs = _check_inputs(inputs)
        check_run_id(run_id)
        if digest is not None and (not isinstance(digest, str) or not _DIGEST.fullmatch(digest)):
            raise ValueError(f"invalid inputs digest: {digest!r}")
        if not isinstance(base_commit, str) or not _COMMIT.fullmatch(base_commit):
            raise ValueError(f"base_commit must be a full commit sha: {base_commit!r}")
        if not isinstance(files, Mapping) or not files:
            raise ValueError(f"{item}: no files to save")
        for rel, content in files.items():
            check_rel_path(rel)
            if not rel.startswith(f"{item}/"):
                raise ValueError(f"{item}: file {rel!r} is outside the item's directory")
            if not isinstance(content, bytes):
                raise TypeError(f"{rel}: content must be bytes, got {type(content).__name__}")
        if path not in files:
            raise ValueError(f"{item}: main file {path!r} is not among the files saved")
        computed = inputs_digest(self.repo_dir, base_commit, inputs)
        if digest is not None and digest != computed:
            raise ValueError(f"{item}: inputs digest {digest} does not match the digest of "
                             f"the inputs at base_commit {base_commit} ({computed})")

        folder = f"{item}/{uuid.uuid4().hex}/"
        stored = {folder + rel[len(item) + 1:]: content for rel, content in files.items()}
        entry = {
            "producer": producer,
            "path": folder + path[len(item) + 1:],
            "inputs": list(inputs),
            "inputs_digest": computed,
            "created_at": _aware(self.clock()).isoformat(timespec="seconds"),
            "run_id": run_id,
        }
        def compute(current: Files) -> dict:
            # Recomputed from each snapshot the store hands in (again after a lost race).
            doc, _ = _load(current, self.repo)
            if doc is None:
                doc = {"schema_version": 1, "repo": self.repo, "items": {}}
            doc = {**doc, "base_commit": base_commit, "items": {**doc["items"], item: entry}}
            schemas.validate("context-manifest", doc)
            # Older save folders (and any orphan of a crashed save) go; the path store
            # removes them after the manifest, the git store in the same commit.
            stale = {p: None for p in _item_files(current, item) if p not in stored}
            return {**stored, MANIFEST: _dump(doc), **stale}

        self.store.update(compute, message=f"context {self.repo} {item} {run_id}")
        return entry
