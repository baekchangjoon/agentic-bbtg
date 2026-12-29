"""What a store adapter promises, and the plain values that cross that line.

An adapter hands over the stored text (`raw`) only. Reading the format and building the envelope is the common
layer's work, as are the order of a listing and its pages.
"""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import ClassVar, Protocol


class StoreBusy(Exception):
    """An outside service asks to wait (rate limit, maintenance). `retry_after_s` is how long, if it said."""

    def __init__(self, message: str, retry_after_s: float | None = None) -> None:
        super().__init__(message)
        self.retry_after_s = retry_after_s


class NoSuchItem(FileNotFoundError):
    """No item of that id, in words for the agent: they are given as they are."""


@dataclass(frozen=True)
class StoreConfig:
    name: str
    kind: str
    version: str | None
    access: str                      # "read_only" | "read_write"
    options: dict
    service: str | None
    write_needs_permission: bool = False


@dataclass(frozen=True)
class StoreDescription:
    item_kinds: list[str]
    query_help: str
    write_formats: list[dict]


@dataclass(frozen=True)
class ItemSummary:
    id: str
    kind: str
    title: str | None
    author: str | None
    written_at: str | None
    # Only for stores whose items people write in an outside service (`outside = True`): whether the author is on the
    # list of answer authors (None if unknown), and whether `author` is a display name rather than a login.
    author_listed: bool | None = None
    author_is_name: bool = False


@dataclass(frozen=True)
class ItemPage:
    items: list[ItemSummary]
    next_cursor: str | None


class Listing(list):
    """The ItemSummary's of an outside store, and when their collecting began (UTC). What was written after that may be
    missing."""

    def __init__(self, items: Iterable[ItemSummary], listed_at: str) -> None:
        super().__init__(items)
        self.listed_at = listed_at


@dataclass(frozen=True)
class Item:
    id: str
    kind: str
    title: str | None
    author: str | None
    written_at: str | None
    revision: str | None
    raw: str
    links: list[dict] = field(default_factory=list)
    # The outer format of text that is not of a promised kind (e.g. the API version of an issue tracker). None if unknown.
    format_name: str | None = None
    format_version: str | None = None
    author_listed: bool | None = None
    author_is_name: bool = False
    # Of an outside store: edited_at, edited_by, author_kind, url, author_name, state, labels, attachments (the common
    # layer keeps these only).
    attributes: dict | None = None


@dataclass(frozen=True)
class WriteResult:
    written: bool
    id: str | None = None
    revision: str | None = None
    conflict: bool = False
    current: Item | None = None
    error: str | None = None
    # Seconds after which writing again may succeed (nothing was written): the agent's answer then carries it.
    retry_after_s: float | None = None


@dataclass(frozen=True)
class StoreRuntime:
    """What an adapter may know of the run."""
    workdir: Path
    state_dir: Path
    run_id: str
    # The environment variables that hold the tokens and accounts of all the stores of the policy: an adapter that
    # starts a program keeps them out of its environment, but for those of its own store.
    secret_env_names: tuple[str, ...] = ()


class StoreAdapter(Protocol):
    """One adapter per (kind, version) it lists in `versions`.

    A big outside store may have `list_page(query, cursor) -> ItemPage` in addition to `list`; the common layer uses it
    when it is there. An adapter that has it must give the most recently written items first.
    """
    kind: ClassVar[str]
    versions: ClassVar[tuple[str, ...]]
    writable: ClassVar[bool]
    shared: ClassVar[bool]                      # kept by several services and people together (git_repo: True)
    secret_options: ClassVar[tuple[str, ...]]   # option keys to hide in error texts and summaries, usually ("location",)
    config_schema: ClassVar[dict]
    adapter_version: ClassVar[str]
    # Optional class values: `outside` (items are written by people in an outside service; absent means False),
    # `env_options` (option keys that name environment variables, whose values are masked; absent means `token_env`
    # alone), `default_version`.
    outside: ClassVar[bool]
    env_options: ClassVar[tuple[str, ...]]
    default_version: ClassVar[str]

    def __init__(self, config: StoreConfig, runtime: StoreRuntime) -> None: ...

    @classmethod
    def detect(cls, config: StoreConfig, runtime: StoreRuntime) -> bool: ...

    def describe(self) -> StoreDescription: ...

    def list(self, query: str | None) -> list[ItemSummary]:
        """All of them. Order and pages are made by the common layer."""
        ...

    def read(self, item_id: str) -> Item:
        """Raises FileNotFoundError if there is no such item."""
        ...

    def write(self, item_id: str, text: str, based_on: str | None) -> WriteResult:
        """`based_on` "absent" means the item must not exist yet."""
        ...

    def baseline(self, item_id: str) -> str | None:
        """The revision of the item when this run first saw the store; "absent" if it was not there; None if unknown."""
        ...
