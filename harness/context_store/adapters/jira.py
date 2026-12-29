"""Tickets of one Jira Cloud project, with their comments, read over the REST API (v3).

As with GitHub and GitLab, the id of a post is made from what the service answered, never from what was asked for. A
comment's answer has no key of its ticket, so the ticket is read first and its key must be the one that was asked for:
a ticket moved to another project is answered under its old key with the new one, and is not given."""
from __future__ import annotations

import base64
import re
import time
from collections.abc import Callable, Iterator
from datetime import datetime, timedelta, timezone
from functools import partial
from typing import ClassVar, TypeVar
from urllib.parse import urlsplit

from harness.context_store.adapter import StoreConfig, StoreRuntime
from harness.context_store.adapters._http import (Budget, Http, Limits, OutsideError, Reply, Secret, check_base_url,
                                                  segment)
from harness.context_store.adapters._outside import (COMMON_PROPERTIES, GONE, UNKNOWN_EDITOR, Found, OutsideAdapter,
                                                     Post, env_value, utc, utc_now)
from harness.context_store.adapters._text import adf_to_text

Made = TypeVar("Made")
PROJECT = re.compile(r"[A-Z][A-Z0-9_]+")
NUMBER = r"[1-9][0-9]*"
ID_SHAPES = "issues/ORD-12, issues/ORD-12/comments/10001"
BEFORE_JIRA = datetime(2000, 1, 1, tzinfo=timezone.utc)
NOT_UNDERSTOOD = "서비스의 답을 알아볼 수 없다. 이 저장소가 아는 Jira Cloud REST API v3의 모양이 아니다."
FIELDS = "summary,description,creator,created,updated,status,labels,attachment"
API = "/rest/api/3"
# The search reads the time of a query by the minute and in the time zone of the account, which may be anywhere from
# -12:00 to +14:00. A day before since is earlier than since in all of them; `Found` filters by when a text was written.
SEARCH_LOOKBACK = timedelta(hours=24)


class JiraCloudAdapter(OutsideAdapter):
    kind: ClassVar[str] = "jira"
    versions: ClassVar[tuple[str, ...]] = ("cloud-3",)
    format_name: ClassVar[str] = "jira.cloud"
    item_kinds: ClassVar[list[str]] = ["ticket", "comment"]
    query_notes: ClassVar[str] = (f"id의 모양: {ID_SHAPES}. ORD는 정책의 프로젝트 키로 바뀌고, 다른 프로젝트의 키는 읽지 않는다. "
                                  "since:는 Jira의 검색이 분 단위(\"분\")이고 계정의 시간대로 읽어서 하루 앞서 넓게 읽은 뒤 "
                                  "글이 쓰인 때로 다시 거르므로, 보이는 것보다 많이 읽는다. "
                                  "Jira의 검색은 방금 쓴 코멘트를 조금 늦게 찾을 수 있다. "
                                  "티켓의 본문은 작성자가 아닌 사람이 고쳤을 수 있고, 여기서는 Jira가 그것을 알려 주지 않는다. "
                                  "코멘트는 마지막으로 편집한 사람만 알 수 있다.")
    env_options: ClassVar[tuple[str, ...]] = ("token_env", "user_env")
    config_schema: ClassVar[dict] = {
        "type": "object", "additionalProperties": False, "required": ["base_url", "project", "user_env", "token_env"],
        "properties": {**COMMON_PROPERTIES, "base_url": {"type": "string"}, "project": {"type": "string"},
                       "user_env": {"type": "string"}, "token_env": {"type": "string"}}}

    def __init__(self, config: StoreConfig, runtime: StoreRuntime, *, limits: Limits = Limits(),
                 clock: Callable[[], float] = time.monotonic, now: Callable[[], datetime] = utc_now) -> None:
        super().__init__(config, runtime, limits=limits, clock=clock, now=now)
        self._base_url = check_base_url(self._options["base_url"])
        self._http = Http(self._base_url, self._headers)
        project = re.escape(self._options["project"])
        self._key = re.compile(f"{project}-{NUMBER}")
        self._item_id = re.compile(f"issues/({project}-{NUMBER})(?:/comments/({NUMBER}))?")

    @classmethod
    def check_config(cls, options: dict) -> None:
        """The messages name the option and the rule, never the value."""
        if not PROJECT.fullmatch(options["project"]):
            raise ValueError("project: must be the key of a Jira project: capital letters, digits and '_', "
                             "beginning with a letter, two characters or more")
        try:
            address = check_base_url(options["base_url"])
        except ValueError as problem:
            raise ValueError(f"base_url: {problem}") from None
        if urlsplit(address).path:
            raise ValueError("base_url: the address of a Jira Cloud site has no path")

    def _headers(self, budget: Budget) -> dict[str, str]:
        account = Secret(f"{env_value(self._options, 'user_env')}:{env_value(self._options, 'token_env')}")
        return {"Authorization": Secret("Basic " + base64.b64encode(account.encode()).decode()),
                "Accept": "application/json"}

    # --- what OutsideAdapter asks for ---------------------------------------------------------------------------------

    def check_scope(self, item_id: str) -> None:
        if not self._item_id.fullmatch(item_id):
            raise ValueError(f"이 저장소의 id가 아니다. id의 모양: {ID_SHAPES}. 키는 정책의 프로젝트의 것이어야 한다.")

    def collect_since(self, budget: Budget, since: datetime, found: Found) -> None:
        earlier = max(since, BEFORE_JIRA) - SEARCH_LOOKBACK
        project = self._options["project"]
        jql = f'project = "{project}" AND updated >= "{earlier:%Y-%m-%d %H:%M}" ORDER BY updated ASC'
        self._check_project(budget)
        dropped = False
        for row in self._search(budget, jql):
            key = _understood(_key_of, row)
            if not self._key.fullmatch(key):   # a ticket that was moved to another project since it was indexed
                continue
            body = _understood(partial(_ticket, address=self._base_url), row)
            found.check([body])
            try:
                posts = [body, *self._comments_since(budget, key, since, found, body)]
            except OutsideError as failure:
                # Deleted, or moved where the account cannot see it, since it was indexed. A ticket that is still there
                # under its key is not that: the 404 is something else, and is told.
                if failure.status != 404 or self._is_still(budget, key):
                    raise
                dropped = True
                continue
            # The search can lag behind a move, and then the comments are those of what the ticket is now. Asked for
            # after the comments, so that what was read is known to belong to the key; not at all without anything new.
            if any(post.written_at >= since for post in posts):
                if self._is_still(budget, key):
                    for post in posts:
                        found.add(post)
                else:   # whatever made it say no: a move, or a token lost on the way (404 as well)
                    dropped = True
        if dropped:   # a token lost on the way answers 404 everywhere, and must not end as a listing without them
            self._check_project(budget)

    def collect_inside(self, budget: Budget, item_id: str, found: Found) -> None:
        with self.single(item_id):
            post = self.fetch(budget, item_id)
        found.add(post)
        if post.parent is not None:
            return
        key = post.id.removeprefix("issues/")
        for page in self._comment_pages(budget, key, "created"):
            for row in page:
                found.add(_understood(partial(_comment, key=key, address=self._base_url), row))

    def fetch(self, budget: Budget, item_id: str) -> Post:
        key, number = self._item_id.fullmatch(item_id).groups()
        try:
            row = self._get(budget, f"{API}/issue/{segment(key)}",
                            {"fields": FIELDS if number is None else "summary"}).data
        except OutsideError as failure:
            if failure.status in GONE:
                self._check_project(budget)   # a wrong token is told as such, not as "no such item"
            raise
        if _understood(_key_of, row) != key:   # moved to another project, or not what was asked for
            raise FileNotFoundError(item_id)
        if number is None:
            post = _understood(partial(_ticket, address=self._base_url), row)
        else:
            reply = self._get(budget, f"{API}/issue/{segment(key)}/comment/{segment(number)}").data
            post = _understood(partial(_comment, key=key, address=self._base_url), reply)
        if post.id != item_id:
            raise FileNotFoundError(item_id)
        return post

    # --- shared -------------------------------------------------------------------------------------------------------

    def _get(self, budget: Budget, path: str, query: dict[str, str] | None = None) -> Reply:
        reply = self._http.get(budget, path, query)
        if "AUTHENTICATED_FAILED" in reply.headers.get("x-seraph-loginreason", ""):
            raise OutsideError("서비스가 인증을 받아들이지 않았다. 계정의 이메일이나 토큰이 틀렸거나 만료됐다.", status=401)
        return reply

    def _check_project(self, budget: Budget) -> None:
        """Jira answers a search of an account it does not know as it does one of an empty project (200, no tickets),
        and so it does one of a project whose key has changed; a single read of it is answered "not found". Neither is
        an answer; the project itself says."""
        project = self._options["project"]
        try:
            data = self._get(budget, f"{API}/project/{segment(project)}").data
        except OutsideError as failure:
            if failure.status not in GONE:
                raise
            data = None
        else:
            if not isinstance(data, dict) or not isinstance(data.get("key"), str):
                raise OutsideError(NOT_UNDERSTOOD)
        if data is None or data["key"] != project:
            raise OutsideError("정책의 프로젝트를 볼 수 없다. 토큰이 틀렸거나, 이 계정에 그 프로젝트를 볼 권한이 없거나, "
                               "프로젝트의 키가 바뀌었을 수 있다. Jira는 이럴 때 검색에는 빈 목록으로, 읽기에는 없는 항목이라고 답하므로 "
                               "그 답을 믿지 않았다.")

    def _is_still(self, budget: Budget, key: str) -> bool:
        try:
            row = self._get(budget, f"{API}/issue/{segment(key)}", {"fields": "summary"}).data
        except OutsideError as failure:
            if failure.status == 404:
                return False
            raise
        return _understood(_key_of, row) == key

    def _search(self, budget: Budget, jql: str) -> Iterator[object]:
        """The tickets the search gives, a page at a time. It pages by a token: no token, or `isLast`, is the end."""
        query = {"jql": jql, "fields": FIELDS, "maxResults": "100"}
        tokens: set[str] = set()
        while True:
            data = self._get(budget, f"{API}/search/jql", query).data
            if not isinstance(data, dict) or not isinstance(data.get("issues"), list):
                raise OutsideError(NOT_UNDERSTOOD)
            if data.get("warningMessages") or data.get("warnings"):
                raise OutsideError("서비스가 검색 결과가 불완전하다고 알렸다. 읽지 않았다.")
            yield from data["issues"]
            token = data.get("nextPageToken")
            if token is None or token == "":
                if data.get("isLast") is False:   # more is said to come, and nothing says where
                    raise OutsideError(NOT_UNDERSTOOD)
                return
            if data.get("isLast") is True:
                return
            if not isinstance(token, str) or token in tokens:
                raise OutsideError(NOT_UNDERSTOOD)
            tokens.add(token)
            query = {**query, "nextPageToken": token}

    def _comments_since(self, budget: Budget, key: str, since: datetime, found: Found, body: Post) -> list[Post]:
        """The comments come newest first; the ones after the first page that is all older than `since` are too. They
        are held back until the ticket is known to be where its key says, but the limit is kept as they come."""
        comments: list[Post] = []
        for page in self._comment_pages(budget, key, "-created"):
            posts = [_understood(partial(_comment, key=key, address=self._base_url), row) for row in page]
            comments += posts
            found.check([body, *comments])
            # An empty page is no sign: Jira drops the comments an account may not see after it has paged.
            if posts and all(post.written_at < since for post in posts):
                break
        return comments

    def _comment_pages(self, budget: Budget, key: str, order: str) -> Iterator[list]:
        """The comments of a ticket, a page at a time. The service says what page size it used: the next page begins
        after the comments that came, and the end is where startAt and what came reach the total."""
        start = 0
        while True:
            data = self._get(budget, f"{API}/issue/{segment(key)}/comment",
                                  {"startAt": str(start), "maxResults": "100", "orderBy": order}).data
            comments, total, size = _understood(_comments_page, data)
            yield comments
            if start + len(comments) >= total:
                return
            if not comments and size < 1:   # nothing came and nothing says how far to go: this would never end
                raise OutsideError(NOT_UNDERSTOOD)
            start += len(comments) or size


# --- Jira's JSON as posts ---------------------------------------------------------------------------------------------

def _understood(make: Callable[..., Made], row: object) -> Made:
    try:
        return make(row)
    except (AttributeError, KeyError, TypeError, ValueError):
        raise OutsideError(NOT_UNDERSTOOD) from None


def _key_of(row: dict) -> str:
    key = row["key"]
    if not isinstance(key, str):
        raise TypeError
    return key


def _comments_page(data: dict) -> tuple[list, int, int]:
    comments, total, size = data["comments"], data["total"], data.get("maxResults", 0)
    if not isinstance(comments, list) or any(type(number) is not int for number in (total, size)) or total < 0:
        raise TypeError
    return comments, total, size


def _ticket(row: dict, address: str) -> Post:
    key, fields = _key_of(row), row["fields"]
    status, labels, attachments = fields.get("status"), fields.get("labels"), fields.get("attachment")
    names = (each.get("filename") for each in attachments) if isinstance(attachments, list) else ()
    return Post(id=f"issues/{key}", kind="ticket", written_at=utc(fields["created"]),
                changed_at=_moment(fields, "updated"), title=_text(fields, "summary"),
                text=adf_to_text(fields.get("description")),
                state=_text(status, "name") if isinstance(status, dict) else None,
                labels=tuple(label for label in labels if isinstance(label, str)) if isinstance(labels, list) else (),
                attachments=tuple(name for name in names if isinstance(name, str)),
                url=f"{address}/browse/{key}", **_person(fields.get("creator")))


def _comment(row: dict, key: str, address: str) -> Post:
    number = row["id"]
    if not isinstance(number, str) or not re.fullmatch(NUMBER, number):
        raise TypeError
    written_at, updated_at = utc(row["created"]), _moment(row, "updated")
    person = _person(row.get("author"))
    edited = updated_at not in (None, written_at)
    editor = _editor(row.get("updateAuthor"), edited, person["author"])
    return Post(id=f"issues/{key}/comments/{number}", kind="comment", parent=f"issues/{key}", written_at=written_at,
                edited_at=updated_at if edited else None, changed_at=updated_at,
                edited_by=editor if editor != person["author"] or editor == UNKNOWN_EDITOR else None,
                text=adf_to_text(row.get("body")), url=f"{address}/browse/{key}?focusedCommentId={number}",
                **person)


def _editor(user: object, edited: bool, author: str | None) -> str | None:
    """The last editor of a comment. The person that is named is the editor, whatever the times say. For an edited
    comment one who is not known, or is an app, stands as UNKNOWN_EDITOR: what an app or nobody known made of somebody's
    words is not the person's. So does an app that is not the author, whatever the times say. An unedited comment
    without an editor is the author's own."""
    person = _person(user)
    if person["author"] is not None and person["writer"] == "person":
        return person["author"]
    if edited or person["writer"] == "bot" and person["author"] != author:
        return UNKNOWN_EDITOR
    return None


def _person(user: object) -> dict:
    """The author of a text; a deleted or unknown account has none."""
    user = user if isinstance(user, dict) else {}
    return {"author": _text(user, "accountId"), "author_name": _text(user, "displayName"),
            "writer": "bot" if user.get("accountType") == "app" else "person"}


def _text(row: dict, key: str) -> str | None:
    value = row.get(key)
    return value if isinstance(value, str) else None


def _moment(row: dict, key: str) -> datetime | None:
    value = _text(row, key)
    return None if value is None else utc(value)
