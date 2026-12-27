"""A read-only folder of documents on the host. Every file is opened through safe_fs (no link is followed, none is
listed); names starting with a dot are not listed. The adapter hands over raw text only: cutting it to size is the
common layer's work. Nothing is written back, so an item has no revision."""
from __future__ import annotations

import os
from pathlib import Path
from typing import ClassVar

from harness import safe_fs
from harness.context_store.adapter import Item, ItemSummary, StoreConfig, StoreDescription, StoreRuntime, WriteResult
from harness.context_store.adapters._files import check_query, glob_matches, walk_ids
from harness.context_store.limits import READ_LIMIT
from harness.context_store.paths import check_item_id

_READ_BYTES = (READ_LIMIT + 1) * 4   # safe_fs counts bytes; a Korean character takes 3


class FolderAdapter:
    kind: ClassVar[str] = "folder"
    versions: ClassVar[tuple[str, ...]] = ("-",)
    writable: ClassVar[bool] = False
    shared: ClassVar[bool] = False
    secret_options: ClassVar[tuple[str, ...]] = ("location",)
    config_schema: ClassVar[dict] = {"type": "object", "properties": {"location": {"type": "string"}},
                                     "required": ["location"], "additionalProperties": False}
    adapter_version: ClassVar[str] = "1"

    def __init__(self, config: StoreConfig, runtime: StoreRuntime) -> None:
        self._root = Path(config.options["location"])

    @classmethod
    def check_config(cls, options: dict) -> None:
        """The messages name the option and never its value (a load error is shown to the agent)."""
        location = options.get("location")
        if not isinstance(location, str) or not os.path.isabs(location):
            raise ValueError("location: must be an absolute path (no ~, no URL, no relative path)")
        if not os.path.isdir(location):
            raise ValueError("location: must be an existing folder")

    @classmethod
    def detect(cls, config: StoreConfig, runtime: StoreRuntime) -> bool:
        return True

    def describe(self) -> StoreDescription:
        return StoreDescription(
            item_kinds=["document"],
            query_help="질의는 폴더 기준 상대 경로에 거는 glob이다 (예: **/*.md). *는 한 폴더 안에서만 맞고, **는 폴더를 넘어 맞는다. 비우면 모두.",
            write_formats=[])

    def _ids(self) -> list[str]:
        base = safe_fs._open_dir(self._root, [], create=False)
        try:
            return sorted(walk_ids(base, "", skip_hidden=True))
        finally:
            os.close(base)

    def list(self, query: str | None) -> list[ItemSummary]:
        if query:
            check_query(query)
        return [ItemSummary(id=item_id, kind="document", title=item_id.rsplit("/", 1)[-1], author=None,
                            written_at=None)
                for item_id in self._ids() if not query or glob_matches(query, item_id)]

    def read(self, item_id: str) -> Item:
        nodes = check_item_id(item_id)
        if any(node.startswith(".") for node in nodes):
            raise ValueError("the id has a hidden node (names starting with a dot are not part of the store)")
        raw = safe_fs.read_text(self._root, item_id, _READ_BYTES)
        return Item(id=item_id, kind="document", title=item_id.rsplit("/", 1)[-1], author=None, written_at=None,
                    revision=None, raw=raw)

    def write(self, item_id: str, text: str, based_on: str | None) -> WriteResult:
        return WriteResult(written=False, id=item_id, error="a folder store is read-only")

    def baseline(self, item_id: str) -> str | None:
        return None
