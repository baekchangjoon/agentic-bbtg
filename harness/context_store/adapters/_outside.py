"""What the read-only stores of outside services share: the words of a query, the check of the scope, who is listed as
an answer author, the limit of a listing and the listing that is kept. An adapter turns the service's responses into
`Post`s; the items are made of them here. Whether a text is an answer is not decided here: that is the agent's."""
from __future__ import annotations

import os
import re
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import ClassVar, TypeVar

from harness.context_store.adapter import (Item, ItemSummary, Listing, NoSuchItem, StoreConfig, StoreDescription,
                                           StoreRuntime, WriteResult)
from harness.context_store.adapters._http import Budget, Limits, OutsideError, Secret
from harness.context_store.paths import check_item_id

WORDS = ("질의는 빈칸으로 나눈 since:<시각>과 in:<id>이고, 둘 가운데 하나는 반드시 있어야 한다. "
         "since:는 그 시각이거나 그 뒤에 처음 쓰인 글(시간대가 있는 ISO 8601, 예: since:2026-12-26T09:00:00Z), "
         "in:은 그 항목과 거기에 딸린 글이다(예: in:<목록이 준 id>).")
GONE = (404, 410)   # of one item: not there, or not any more
CLOCK_SLACK = timedelta(minutes=5)   # a since: later than now by up to this is taken for a clock that differs
DEFAULT_LOOK_BACK_DAYS = 14   # of thread_lookback_days, for the services whose threads have to be looked through
MAX_LOOK_BACK_DAYS = 3650
FORWARDED = "[전달한 글: 내용은 싣지 않음]"
UNKNOWN_EDITOR = "?"   # an `edited_by` that stands for an editor who is not known or not a person: never a listed name
COMMON_PROPERTIES: dict = {"answer_authors": {"type": "array", "items": {"type": "string"}},
                           "item_urls": {"type": "boolean"}}

Made = TypeVar("Made")


@dataclass(frozen=True)
class Query:
    since: datetime | None   # UTC
    inside: str | None


@dataclass(frozen=True)
class Post:
    """A text of an outside service, in the one shape every adapter makes.

    The times need an offset: without one they would be read as this computer's local time. The ids (`id`, `parent`,
    `refers_to`) must be ASCII: unlike the texts they are not cleaned of broken characters, as a changed id would name
    another item or none, so an adapter encodes what is not ASCII in a way it can undo."""
    id: str
    kind: str
    author: str | None
    written_at: datetime
    text: str
    title: str | None = None
    author_name: str | None = None
    edited_at: datetime | None = None
    parent: str | None = None
    refers_to: tuple[str, ...] = ()
    url: str | None = None
    state: str | None = None
    labels: tuple[str, ...] = ()
    attachments: tuple[str, ...] = ()
    changed_at: datetime | None = None   # None: written_at is the revision
    writer: str = "person"               # "person" | "bot" | "service" (the service itself wrote it)
    author_is_name: bool = False         # `author` is a display name, which anyone may take
    edited_by: str | None = None         # who last edited the text, when the service says so and it is not the author

    def __post_init__(self) -> None:
        for name in ("written_at", "edited_at", "changed_at"):
            moment = getattr(self, name)
            if moment is not None and moment.utcoffset() is None:
                raise ValueError(f"{name} of a post has no offset")
        if not all(each.isascii() for each in (self.id, self.parent or "", *self.refers_to)):
            raise ValueError("an id of a post is not ASCII")


def utc(text: str) -> datetime:
    try:
        moment = datetime.fromisoformat(text)
        if moment.tzinfo is not None:
            return moment.astimezone(timezone.utc)
    except (ValueError, OverflowError):   # 0001-01-01T00:00:00+14:00 has no UTC time
        pass
    raise ValueError("시간대가 있는 ISO 8601 시각이 아니다")


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def parse_query(text: str | None) -> Query:
    found: dict[str, str] = {}
    # Only at blanks: a line break stays in its word, which is then refused.
    for word in filter(None, (text or "").split(" ")):
        name, colon, value = word.partition(":")
        if not colon or name not in ("since", "in"):
            raise ValueError(f"모르는 낱말이다: {word!r}. {WORDS}")
        if name in found:
            raise ValueError(f"{name}:가 두 번 있다. {WORDS}")
        found[name] = value
    if not found:
        raise ValueError(f"질의가 비었다. {WORDS}")
    try:
        since = utc(found["since"]) if "since" in found else None
        if "in" in found:
            check_item_id(found["in"])
    except ValueError as problem:
        raise ValueError(f"질의를 읽을 수 없다({problem}). {WORDS}") from None
    return Query(since, found.get("in"))


def env_value(options: dict, key: str) -> Secret | None:
    """The value of the environment variable that the option `key` names, read now. None without the option."""
    if key not in options:
        return None
    value = os.environ.get(options[key], "")
    if not value.strip():   # the variable is not named: a token may have been written in place of its name
        raise OutsideError(f"정책의 {key}가 가리키는 환경 변수가 비어 있다. 요청을 보내지 않았다.")
    return Secret(value)


def understood(problem: str, make: Callable[..., Made], row: object) -> Made:
    """What `make` makes of a row of the service's answer. A row of another shape is the OutsideError `problem`, which
    does not quote it. An adapter gives its own `problem` once: `_understood = partial(understood, NOT_UNDERSTOOD)`."""
    try:
        return make(row)
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
        raise OutsideError(problem) from None


def text_of(row: dict, key: str, *, strict: bool = False) -> str | None:
    """The text under the key, None without one. What is there and is no text is None too, or, when `strict`, a
    TypeError."""
    value = row.get(key)
    if strict and value is not None and not isinstance(value, str):
        raise TypeError
    return value if isinstance(value, str) else None


def time_of(row: dict, key: str, *, strict: bool = False) -> datetime | None:
    value = text_of(row, key, strict=strict)
    return None if value is None else utc(value)


def check_look_back(options: dict) -> None:
    """The message names the option and the rule, never the value."""
    days = options.get("thread_lookback_days", DEFAULT_LOOK_BACK_DAYS)
    if type(days) is not int or not 0 <= days <= MAX_LOOK_BACK_DAYS:
        raise ValueError(f"thread_lookback_days: must be a whole number of days, 0 to {MAX_LOOK_BACK_DAYS}")


def look_back(options: dict) -> timedelta:
    return timedelta(days=options.get("thread_lookback_days", DEFAULT_LOOK_BACK_DAYS))


class Found:
    """Gathers the posts of one listing. What is older than `since` and what is there already is dropped."""

    def __init__(self, query: Query, limit: int) -> None:
        self._since = query.since
        self._limit = limit
        self._posts: dict[str, Post] = {}

    @property
    def posts(self) -> list[Post]:
        return list(self._posts.values())

    def add(self, post: Post) -> None:
        if self._since is not None and post.written_at < self._since or post.id in self._posts:
            return
        if len(self._posts) >= self._limit:
            self._refuse()
        self._posts[post.id] = post

    def check(self, posts: list[Post]) -> None:
        """Refuses at once when these posts, added to what is held, would pass the limit. For an adapter that holds
        the posts of one ticket back before it adds them: it need not read on to find that out."""
        new = {post.id for post in posts if post.id not in self._posts
               and (self._since is None or post.written_at >= self._since)}
        if len(self._posts) + len(new) > self._limit:
            self._refuse()

    def _refuse(self) -> None:
        raise ValueError(f"조건에 맞는 글이 {self._limit}개를 넘어 목록을 주지 않는다. "
                         "since:의 시각을 늦추거나 in:<id>로 좁혀야 한다.")


def _clean(text: str | None) -> str | None:
    """Without halves of a surrogate pair (a broken emoji), which cannot be written as UTF-8."""
    return text and re.sub("[\ud800-\udfff]", "\ufffd", text)


class OutsideAdapter:
    """An adapter names its kind, versions and schema and fills check_scope, collect_since, collect_inside and fetch."""
    outside: ClassVar[bool] = True
    writable: ClassVar[bool] = False
    shared: ClassVar[bool] = False
    secret_options: ClassVar[tuple[str, ...]] = ()
    adapter_version: ClassVar[str] = "1"
    versions: ClassVar[tuple[str, ...]]
    format_name: ClassVar[str]
    item_kinds: ClassVar[list[str]]
    query_notes: ClassVar[str] = ""
    authors_ignore_case: ClassVar[bool] = False   # whether the service takes Alice and alice for one account

    def __init__(self, config: StoreConfig, runtime: StoreRuntime, *, limits: Limits = Limits(),
                 clock: Callable[[], float] = time.monotonic, now: Callable[[], datetime] = utc_now) -> None:
        self._options = config.options
        self._limits = limits
        self._clock = clock
        self._now = now
        self._listings: dict[Query, tuple[float, datetime, list[Post]]] = {}   # oldest first
        # Calls overlap in threads. Held for work on _listings only, never while collecting: a call that waits for
        # another's requests would do so outside its own time limit.
        self._listings_lock = threading.Lock()

    # --- what an adapter fills ----------------------------------------------------------------------------------------

    def check_scope(self, item_id: str) -> None:
        """Raises ValueError for an id that is not of the store's grammar or not in the scope the policy gives."""
        raise NotImplementedError

    def collect_since(self, budget: Budget, since: datetime, found: Found) -> None:
        raise NotImplementedError

    def collect_inside(self, budget: Budget, item_id: str, found: Found) -> None:
        """The item and what belongs to it; for the id of a comment or reply, that one. The item itself is read
        `with self.single(item_id)`."""
        raise NotImplementedError

    def fetch(self, budget: Budget, item_id: str) -> Post:
        """Raises FileNotFoundError if there is no such item."""
        raise NotImplementedError

    # --- the contract of a store adapter ------------------------------------------------------------------------------

    @classmethod
    def detect(cls, config: StoreConfig, runtime: StoreRuntime) -> bool:
        return True

    def describe(self) -> StoreDescription:
        limit = f"고쳐 쓴 때는 보지 않는다. 한 번의 목록은 {self._limits.items}개까지이고, 넘으면 거절한다."
        return StoreDescription(item_kinds=list(self.item_kinds),
                                query_help=" ".join(filter(None, (WORDS, limit, self.query_notes))), write_formats=[])

    def list(self, query: str | None) -> Listing:
        words = parse_query(query)
        now = self._now().replace(microsecond=0)
        if words.since is not None and words.since > now + CLOCK_SLACK:   # its empty listing would look like no answer
            raise ValueError(f"since:의 시각이 지금보다 뒤다. 지금은 UTC로 {iso(now)}이다. "
                             "시각의 시간대가 맞는지 보아야 한다. 요청을 보내지 않았다.")
        begun, posts = self._collected(words, now)
        return Listing([self._summary(post) for post in posts], iso(begun))

    def read(self, item_id: str) -> Item:
        self.check_scope(item_id)
        with self.single(item_id):
            return self._item(self.fetch(self._budget(), item_id))

    def write(self, item_id: str, text: str, based_on: str | None) -> WriteResult:
        return WriteResult(written=False, id=item_id, error="a store of an outside service is read-only")

    def baseline(self, item_id: str) -> str | None:
        return None

    # --- shared -------------------------------------------------------------------------------------------------------

    @contextmanager
    def single(self, item_id: str) -> Iterator[None]:
        """Around the reading of the one item that was asked for: that it is not there is told in the same words by
        all the kinds."""
        try:
            yield
            return
        except FileNotFoundError:
            pass
        except OutsideError as failure:
            if failure.status not in GONE:
                raise
        raise NoSuchItem(f"{item_id}라는 항목이 없다. 지워졌거나, 처음부터 없거나, 이 저장소의 토큰에게 보이지 않는 것이다.")

    def kept(self, item_id: str) -> Post | None:
        """The post as the newest listing that is still kept has it."""
        with self._listings_lock:
            self._forget_old()
            listings = [posts for _, _, posts in self._listings.values()]
        for posts in reversed(listings):
            for post in posts:
                if post.id == item_id:
                    return post
        return None

    def _budget(self) -> Budget:
        return Budget(self._limits, self._clock)

    def _forget_old(self) -> None:
        """Called with the lock held."""
        now = self._clock()
        self._listings = {query: kept for query, kept in self._listings.items()
                          if now - kept[0] <= self._limits.cache_s}

    def _collected(self, query: Query, now: datetime) -> tuple[datetime, list[Post]]:
        """The posts, and when their collecting began: `now`, or earlier for a listing that was kept."""
        if query.inside is not None:
            self.check_scope(query.inside)
        with self._listings_lock:
            self._forget_old()
            if query in self._listings:
                return self._listings[query][1:]
        found = Found(query, self._limits.items)
        if query.inside is not None:
            self.collect_inside(self._budget(), query.inside, found)
        else:
            self.collect_since(self._budget(), query.since, found)
        posts = found.posts
        with self._listings_lock:
            self._listings.pop(query, None)   # an overlapping call may have kept it: the newest goes last
            self._listings[query] = (self._clock(), now, posts)
        return now, posts

    def _author_listed(self, post: Post) -> bool | None:
        # The order is that of the plan's table, which wins over "a display name is always None": a service's text is
        # False with or without a list, and a bot's is False when there is one, also when only a name is known.
        if post.writer == "service":
            return False
        listed = self._options.get("answer_authors")
        if not listed:
            return None
        if post.writer == "bot":
            return False
        if post.author_is_name:
            return None
        # A text that another person edited says what that person made of it: both must be listed.
        return all(self._is_listed(name, listed) for name in (post.author, post.edited_by) if name is not None) \
            and post.author is not None

    def _is_listed(self, name: str, listed: list[str]) -> bool:
        if name == UNKNOWN_EDITOR:   # also when the policy lists it
            return False
        if self.authors_ignore_case:
            return name.casefold() in [each.casefold() for each in listed]
        return name in listed

    def _summary(self, post: Post) -> ItemSummary:
        return ItemSummary(id=post.id, kind=post.kind, title=_clean(post.title), author=_clean(post.author),
                           written_at=iso(post.written_at), author_listed=self._author_listed(post),
                           author_is_name=post.author_is_name)

    def _item(self, post: Post) -> Item:
        attributes: dict = {"edited_at": post.edited_at and iso(post.edited_at)}
        url = post.url if self._options.get("item_urls", True) else None
        for key, text in (("edited_by", "unknown" if post.edited_by == UNKNOWN_EDITOR else post.edited_by),
                          ("author_kind", None if post.writer == "person" else post.writer),
                          ("url", url), ("author_name", post.author_name), ("state", post.state)):
            if text is not None:
                attributes[key] = _clean(text)
        for key, texts in (("labels", post.labels), ("attachments", post.attachments)):
            if texts:
                attributes[key] = [_clean(text) for text in texts]
        parent = [{"rel": "parent", "id": post.parent}] if post.parent is not None else []
        summary = self._summary(post)
        return Item(id=post.id, kind=post.kind, title=summary.title, author=summary.author,
                    written_at=summary.written_at, revision=iso(post.changed_at or post.written_at),
                    raw=_clean(post.text), links=parent + [{"rel": "refers_to", "id": each} for each in post.refers_to],
                    format_name=self.format_name, format_version=self.versions[0],
                    author_listed=summary.author_listed, author_is_name=post.author_is_name, attributes=attributes)
