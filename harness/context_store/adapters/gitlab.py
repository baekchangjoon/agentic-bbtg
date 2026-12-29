"""Merge requests and issues of one GitLab project, with their notes, read over the REST API (v4).

As with GitHub, the id of a post is made from what the service answered, never from what was asked for: an answer for
another number then has another id than the one asked for, and is not given."""
from __future__ import annotations

import re
import time
from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from functools import partial
from typing import ClassVar, TypeVar

from harness.context_store.adapter import StoreConfig, StoreRuntime
from harness.context_store.adapters._http import Budget, Http, Limits, OutsideError, check_base_url, segment
from harness.context_store.adapters._outside import (COMMON_PROPERTIES, Found, OutsideAdapter, Post, env_value, iso,
                                                     utc, utc_now)

Made = TypeVar("Made")
INCLUDE = {"merge_requests": "merge_requests", "issues": "issues"}   # first word of an id -> its word in the policy
NOTEABLE = {"MergeRequest": "merge_requests", "Issue": "issues"}   # what a note says it is of -> first word of an id
PROJECT = re.compile(r"[A-Za-z0-9_.-]+(/[A-Za-z0-9_.-]+)*")
ITEM_ID = re.compile(r"(merge_requests|issues)/[0-9]+(/notes/[0-9]+)?")
ID_SHAPES = "merge_requests/3, merge_requests/3/notes/55, issues/4, issues/4/notes/60"
BOT_NAME = re.compile(r"(project|group)_[0-9]+_bot(_.*)?")   # what GitLab names the bot of a project or a group
NEXT_PAGE = re.compile(r"[0-9]{1,12}")
BEFORE_GITLAB = datetime(2000, 1, 1, tzinfo=timezone.utc)
NOT_UNDERSTOOD = "서비스의 답을 알아볼 수 없다. 이 저장소가 아는 GitLab REST API v4의 모양이 아니다."
# GitLab moves the updated_at of a merge request or issue when a note is added at most once a minute (only when it is
# more than a minute old). A note written after `since` can sit on a body whose updated_at is up to a minute older, and
# that body would never be listed. Two minutes leave room for that; `Found` still filters by when a text was written.
UPDATED_LOOKBACK = timedelta(minutes=2)
NEWEST_FIRST = {"sort": "desc", "order_by": "created_at"}
NOT_SEEN = (401, 403, 404, 410)   # what the list of the issues a merge request closes may answer without failing the read


class GitlabAdapter(OutsideAdapter):
    kind: ClassVar[str] = "gitlab"
    versions: ClassVar[tuple[str, ...]] = ("v4",)
    format_name: ClassVar[str] = "gitlab.rest"
    item_kinds: ClassVar[list[str]] = ["merge_request", "issue", "comment", "system_note"]
    query_notes: ClassVar[str] = (f"id의 모양: {ID_SHAPES}. 숫자는 프로젝트 안의 번호(iid)다. "
                                  "system_note는 사람이 쓴 글이 아니라 GitLab이 스스로 적은 글이다(예: 커밋에서 언급됨). "
                                  "토론을 해결로 표시해도 GitLab이 updated_at을 옮기므로 edited_at에 보일 수 있다.")
    authors_ignore_case: ClassVar[bool] = True
    env_options: ClassVar[tuple[str, ...]] = ("token_env",)
    config_schema: ClassVar[dict] = {
        "type": "object", "additionalProperties": False, "required": ["base_url", "project", "token_env"],
        "properties": {**COMMON_PROPERTIES, "base_url": {"type": "string"}, "project": {"type": ["string", "integer"]},
                       "include": {"type": "array", "items": {"type": "string"}}, "token_env": {"type": "string"}}}

    def __init__(self, config: StoreConfig, runtime: StoreRuntime, *, limits: Limits = Limits(),
                 clock: Callable[[], float] = time.monotonic, now: Callable[[], datetime] = utc_now) -> None:
        super().__init__(config, runtime, limits=limits, clock=clock, now=now)
        self._http = Http(check_base_url(self._options["base_url"]) + "/api/v4", self._headers)
        self._project = "/projects/" + segment(str(self._options["project"]))   # one part: group%2Fname
        self._include = self._options.get("include", list(INCLUDE.values()))

    @classmethod
    def check_config(cls, options: dict) -> None:
        """The messages name the option and the rule, never the value."""
        project = options["project"]
        if isinstance(project, int):
            if isinstance(project, bool) or project < 1:
                raise ValueError("project: a number must be the positive number of the project")
        elif not PROJECT.fullmatch(project) or {".", ".."} & set(project.split("/")):
            raise ValueError("project: must be <namespace>/<name> of ASCII letters, digits, '_', '.' and '-' "
                             "(subgroups with more '/'), or the number of the project")
        try:
            check_base_url(options["base_url"])
        except ValueError as problem:
            raise ValueError(f"base_url: {problem}") from None
        include = options.get("include")
        if include is not None and (not include or len(set(include)) < len(include)
                                    or not set(include) <= set(INCLUDE.values())):
            raise ValueError(f"include: must hold one or more of {list(INCLUDE.values())}, each once")

    def _headers(self, budget: Budget) -> dict[str, str]:
        return {"PRIVATE-TOKEN": env_value(self._options, "token_env")}

    # --- what OutsideAdapter asks for ---------------------------------------------------------------------------------

    def check_scope(self, item_id: str) -> None:
        if not ITEM_ID.fullmatch(item_id):
            raise ValueError(f"이 저장소의 id가 아니다. id의 모양: {ID_SHAPES}")
        if not self._is_on(item_id):
            raise ValueError("정책의 include에 없는 종류의 글이다. 읽지 않는다.")

    def collect_since(self, budget: Budget, since: datetime, found: Found) -> None:
        # The service lists what was updated after a time, and a body's updated_at lags behind its notes.
        changed = {"scope": "all", "state": "all",
                   "updated_after": iso(max(since, BEFORE_GITLAB).replace(microsecond=0) - UPDATED_LOOKBACK)}
        for word in INCLUDE:
            if word in self._include:
                for row in self._rows(budget, f"/{word}", **changed):
                    body = _understood(partial(_body, word), row)
                    found.add(body)
                    self._notes_since(budget, body, since, found)

    def collect_inside(self, budget: Budget, item_id: str, found: Found) -> None:
        with self.single(item_id):
            post = self.fetch(budget, item_id)
        found.add(post)
        if post.parent is not None:
            return
        for row in self._rows(budget, f"/{item_id}/notes", **NEWEST_FIRST):
            found.add(_note_of(post, row))

    def fetch(self, budget: Budget, item_id: str) -> Post:
        word, number, *own = item_id.split("/")
        parent = f"{word}/{number}"
        row = self._http.get(budget, f"{self._project}/{item_id}").data
        if own:
            post = _understood(partial(_note, address=None), row)
            if post is not None and post.id == item_id and self._options.get("item_urls", True):
                # The answer for a note has no address. The one of the merge request or issue gives it.
                address = _understood(_web_url, self._http.get(budget, f"{self._project}/{parent}").data)
                post = replace(post, url=None if address is None else _note_url(address, post.id))
        else:
            post = _understood(partial(_body, word), row)
            if post.id == item_id and word == "merge_requests":
                post = replace(post, refers_to=self._closed_by(budget, post.id, row.get("project_id")))
        if post is None or post.id != item_id:
            raise FileNotFoundError(item_id)
        return post

    # --- shared -------------------------------------------------------------------------------------------------------

    def _is_on(self, item_id: str) -> bool:
        return INCLUDE[item_id.split("/")[0]] in self._include

    def _notes_since(self, budget: Budget, body: Post, since: datetime, found: Found) -> None:
        """The notes come newest first; the ones after the first page that is all older than `since` are older too."""
        for page in self._pages(budget, f"/{body.id}/notes", **NEWEST_FIRST):
            posts = [_note_of(body, row) for row in page]
            for post in posts:
                found.add(post)
            # An empty page is no sign: GitLab drops the notes a token may not see after it has paged.
            if posts and all(post.written_at < since for post in posts):
                return

    def _closed_by(self, budget: Budget, merge_request: str, project_id: object) -> tuple[str, ...]:
        """The issues of the same project that the merge request closes, as the service tells. None are asked for when
        the policy leaves the issues out: they could not be read."""
        if "issues" not in self._include:
            return ()
        try:
            rows = list(self._rows(budget, f"/{merge_request}/closes_issues"))
        except OutsideError as failure:
            if failure.status in NOT_SEEN:
                return ()
            raise
        return tuple(found for found in (_closed(row, project_id) for row in rows) if found is not None)

    def _rows(self, budget: Budget, path: str, **query: str) -> Iterator[object]:
        for page in self._pages(budget, path, **query):
            yield from page

    def _pages(self, budget: Budget, path: str, **query: str) -> Iterator[list]:
        """What a listing holds, a page at a time. A page is asked for when the one before it is used up."""
        number = 1
        reply = self._http.get(budget, self._project + path, {**query, "per_page": "100"})
        while True:
            if not isinstance(reply.data, list):
                raise OutsideError(NOT_UNDERSTOOD)
            yield reply.data
            following = reply.headers.get("x-next-page", "")
            if following == "":
                return
            # Only the number: an address that came with the answer is not used.
            if not NEXT_PAGE.fullmatch(following) or int(following) <= number:
                raise OutsideError(NOT_UNDERSTOOD)
            number = int(following)
            reply = self._http.get(budget, self._project + path, {**query, "per_page": "100", "page": following})


# --- GitLab's JSON as posts -------------------------------------------------------------------------------------------

def _understood(make: Callable[..., Made], row: object) -> Made:
    try:
        return make(row)
    except (AttributeError, KeyError, TypeError, ValueError):
        raise OutsideError(NOT_UNDERSTOOD) from None


def _body(word: str, row: dict) -> Post:
    labels = row.get("labels")
    return Post(id=f"{word}/{_number(row['iid'])}", kind="merge_request" if word == "merge_requests" else "issue",
                written_at=utc(row["created_at"]), title=_text(row, "title"), state=_text(row, "state"),
                labels=tuple(label for label in labels if isinstance(label, str)) if isinstance(labels, list) else (),
                url=_text(row, "web_url"), **_common(row, "description"))


def _note_of(body: Post, row: object) -> Post:
    """A note from the listing of the notes of `body`; one of something else does not belong there."""
    post = _understood(partial(_note, address=body.url), row)
    if post is None or post.parent != body.id:
        raise OutsideError(NOT_UNDERSTOOD)
    return post


def _note(row: dict, address: str | None) -> Post | None:
    """None for a note of what is no item here (a commit, a snippet). `address` is the web address of the merge
    request or issue it is on; the note's own answer does not have it."""
    kind = row["noteable_type"]
    if not isinstance(kind, str):
        raise TypeError
    if kind not in NOTEABLE:
        return None
    parent = f"{NOTEABLE[kind]}/{_number(row['noteable_iid'])}"
    written_at, updated_at, number = utc(row["created_at"]), _moment(row, "updated_at"), _number(row["id"])
    system = row.get("system", False)
    if type(system) is not bool:
        raise TypeError
    common = _common(row, "body")
    return Post(id=f"{parent}/notes/{number}", kind="system_note" if system else "comment", parent=parent,
                written_at=written_at, edited_at=updated_at if updated_at not in (None, written_at) else None,
                url=None if address is None else _note_url(address, f"{parent}/notes/{number}"),
                **{**common, "writer": "service" if system else common["writer"]})


def _note_url(address: str, note_id: str) -> str:
    return f"{address}#note_{note_id.rpartition('/')[2]}"


def _web_url(row: dict) -> str | None:
    return _text(row, "web_url")


def _closed(row: object, project_id: object) -> str | None:
    """The id of an issue of the project of the merge request; None for what is not one."""
    if type(project_id) is not int or not isinstance(row, dict) or row.get("project_id") != project_id:
        return None
    iid = row.get("iid")
    return f"issues/{iid}" if type(iid) is int and iid > 0 else None


def _common(row: dict, text: str) -> dict:
    user = row.get("author")   # null when the account was deleted
    user = user if isinstance(user, dict) else {}
    username = _text(user, "username")
    return {"author": username, "author_name": _text(user, "name"),
            "writer": "bot" if username is not None and BOT_NAME.fullmatch(username) else "person",
            "text": _text(row, text) or "", "changed_at": _moment(row, "updated_at")}


def _text(row: dict, key: str) -> str | None:
    value = row.get(key)
    return value if isinstance(value, str) else None


def _moment(row: dict, key: str) -> datetime | None:
    value = _text(row, key)
    return None if value is None else utc(value)


def _number(value: object) -> int:
    if type(value) is not int:   # True is an int as well
        raise TypeError
    return value
