"""Pull requests and issues of one GitHub repository, with their comments and reviews, read over the REST API.

The id of a post is always made from what the service answered, never from what was asked for: a number that turns out
to be of something else (GitHub counts issues and pull requests together, and a comment is asked for without its issue)
then has another id than the one asked for, and is not given."""
from __future__ import annotations

import re
import time
from collections.abc import Callable, Iterator
from datetime import datetime, timedelta, timezone
from typing import ClassVar

from harness.context_store.adapter import StoreConfig, StoreRuntime
from harness.context_store.adapters._http import Budget, Http, Limits, OutsideError, check_base_url, link_next, segment
from harness.context_store.adapters._outside import (COMMON_PROPERTIES, Found, OutsideAdapter, Post, env_value, iso,
                                                     utc)

BASE_URL = "https://api.github.com"
INCLUDE = {"pulls": "pull_requests", "issues": "issues"}   # first word of an id -> its word in the policy
REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
ITEM_ID = re.compile(r"pulls/[0-9]+(/(comments|reviews|review_comments)/[0-9]+)?|issues/[0-9]+(/comments/[0-9]+)?")
ID_SHAPES = ("pulls/12, pulls/12/comments/345, pulls/12/reviews/9, pulls/12/review_comments/77, "
             "issues/7, issues/7/comments/88")
BEFORE_GITHUB = datetime(2000, 1, 1, tzinfo=timezone.utc)
NOT_UNDERSTOOD = "서비스의 답을 알아볼 수 없다. 이 저장소가 아는 GitHub REST API의 모양이 아니다."


class GithubAdapter(OutsideAdapter):
    kind: ClassVar[str] = "github"
    versions: ClassVar[tuple[str, ...]] = ("2022-11-28",)
    format_name: ClassVar[str] = "github.rest"
    item_kinds: ClassVar[list[str]] = ["pull_request", "issue", "comment", "review"]
    query_notes: ClassVar[str] = (f"id의 모양: {ID_SHAPES}. "
                                  "정책에 토큰이 없으면 GitHub는 한 시간에 요청을 60번까지만 받는다.")
    authors_ignore_case: ClassVar[bool] = True
    env_options: ClassVar[tuple[str, ...]] = ("token_env",)
    config_schema: ClassVar[dict] = {
        "type": "object", "additionalProperties": False, "required": ["repo"],
        "properties": {**COMMON_PROPERTIES, "repo": {"type": "string"}, "base_url": {"type": "string"},
                       "include": {"type": "array", "items": {"type": "string"}}, "token_env": {"type": "string"}}}

    def __init__(self, config: StoreConfig, runtime: StoreRuntime, *, limits: Limits = Limits(),
                 clock: Callable[[], float] = time.monotonic) -> None:
        super().__init__(config, runtime, limits=limits, clock=clock)
        self._http = Http(self._options.get("base_url", BASE_URL), self._headers)
        self._repo = "/repos/" + "/".join(map(segment, self._options["repo"].split("/")))
        self._include = self._options.get("include", list(INCLUDE.values()))

    @classmethod
    def check_config(cls, options: dict) -> None:
        """The messages name the option and the rule, never the value."""
        repo = options["repo"]
        if not REPO.fullmatch(repo) or {".", ".."} & set(repo.split("/")):
            raise ValueError("repo: must be <owner>/<name>, of ASCII letters, digits, '_', '.' and '-'")
        if "base_url" in options:
            try:
                check_base_url(options["base_url"])
            except ValueError as problem:
                raise ValueError(f"base_url: {problem}") from None
        include = options.get("include")
        if include is not None and (not include or len(set(include)) < len(include)
                                    or not set(include) <= set(INCLUDE.values())):
            raise ValueError(f"include: must hold one or more of {list(INCLUDE.values())}, each once")

    def _headers(self, budget: Budget) -> dict[str, str]:
        token = env_value(self._options, "token_env")
        return {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": self.versions[0],
                **({} if token is None else {"Authorization": f"Bearer {token}"})}

    # --- what OutsideAdapter asks for ---------------------------------------------------------------------------------

    def check_scope(self, item_id: str) -> None:
        if not ITEM_ID.fullmatch(item_id):
            raise ValueError(f"이 저장소의 id가 아니다. id의 모양: {ID_SHAPES}")
        if not self._is_on(item_id):
            raise ValueError("정책의 include에 없는 종류의 글이다. 읽지 않는다.")

    def collect_since(self, budget: Budget, since: datetime, found: Found) -> None:
        # GitHub documents its `since` as "updated after": a second earlier, so that the moment itself is in.
        changed = {"since": iso(max(since, BEFORE_GITHUB).replace(microsecond=0) - timedelta(seconds=1))}
        pulls = []
        for post in self._posts_at(budget, "/issues", _body, state="all", sort="updated", **changed):
            if self._is_on(post.id):
                found.add(post)
                if post.kind == "pull_request" and post.id not in pulls:   # it may move to a later page meanwhile
                    pulls.append(post.id)
        for post in self._posts_at(budget, "/issues/comments", _comment, **changed):
            if self._is_on(post.id):
                found.add(post)
        if "pull_requests" in self._include:
            for post in self._posts_at(budget, "/pulls/comments", _review_comment, **changed):
                found.add(post)
        for pull in pulls:
            for post in self._posts_at(budget, f"/{pull}/reviews", _review):
                found.add(post)

    def collect_inside(self, budget: Budget, item_id: str, found: Found) -> None:
        post = self.fetch(budget, item_id)
        found.add(post)
        if post.parent is not None:
            return
        number = item_id.split("/")[1]
        belonging = [(f"/issues/{number}/comments", _comment)]
        if post.kind == "pull_request":
            belonging += [(f"/pulls/{number}/comments", _review_comment), (f"/pulls/{number}/reviews", _review)]
        for path, make in belonging:
            for each in self._posts_at(budget, path, make):
                found.add(each)

    def fetch(self, budget: Budget, item_id: str) -> Post:
        _, number, word, own = (*item_id.split("/"), "", "")[:4]
        path, make = {"": (f"/issues/{number}", _body),
                      "comments": (f"/issues/comments/{own}", _comment),
                      "review_comments": (f"/pulls/comments/{own}", _review_comment),
                      "reviews": (f"/pulls/{number}/reviews/{own}", _review)}[word]
        post = _understood(make, self._http.get(budget, self._repo + path).data)
        if post is None or post.id != item_id:
            raise FileNotFoundError(f"{item_id}라는 항목이 없다")
        return post

    # --- shared -------------------------------------------------------------------------------------------------------

    def _is_on(self, item_id: str) -> bool:
        return INCLUDE[item_id.split("/")[0]] in self._include

    def _posts_at(self, budget: Budget, path: str, make: Callable[[dict], Post | None], **query: str) -> Iterator[Post]:
        """The posts of a listing. A page is asked for when the ones before it are used up."""
        reply = self._http.get(budget, self._repo + path, {**query, "per_page": "100"})
        while True:
            if not isinstance(reply.data, list):
                raise OutsideError(NOT_UNDERSTOOD)
            for row in reply.data:
                post = _understood(make, row)
                if post is not None:
                    yield post
            following = link_next(reply)
            if following is None:
                return
            reply = self._http.get_next(budget, following)


# --- GitHub's JSON as posts -------------------------------------------------------------------------------------------

def _understood(make: Callable[[dict], Post | None], row: object) -> Post | None:
    try:
        return make(row)
    except (AttributeError, KeyError, TypeError, ValueError):
        raise OutsideError(NOT_UNDERSTOOD) from None


def _body(row: dict) -> Post:
    pull = row.get("pull_request")
    merged = isinstance(pull, dict) and pull.get("merged_at")
    labels = row.get("labels")
    names = [label.get("name") for label in labels if isinstance(label, dict)] if isinstance(labels, list) else []
    return Post(id=f"{'issues' if pull is None else 'pulls'}/{_number(row['number'])}",
                kind="issue" if pull is None else "pull_request", written_at=utc(row["created_at"]),
                title=_text(row, "title"), state="merged" if merged else _text(row, "state"),
                labels=tuple(name for name in names if isinstance(name, str)), **_common(row))


def _comment(row: dict) -> Post:
    """A comment on the page of an issue or a pull request. Only its web address tells which of the two."""
    number = _last_number(row["issue_url"])
    page = re.search(rf"/(pull|issues)/{number}(#|$)", row["html_url"])
    return _below(f"{'pulls' if page[1] == 'pull' else 'issues'}/{number}", "comments", row)


def _review_comment(row: dict) -> Post:
    return _below(f"pulls/{_last_number(row['pull_request_url'])}", "review_comments", row)


def _below(parent: str, word: str, row: dict) -> Post:
    written_at, updated_at = utc(row["created_at"]), _moment(row, "updated_at")
    return Post(id=f"{parent}/{word}/{_number(row['id'])}", kind="comment", parent=parent, written_at=written_at,
                edited_at=None if updated_at == written_at else updated_at, **_common(row))


def _review(row: dict) -> Post | None:
    """None for a review that is not submitted yet: only its author sees it."""
    if row.get("submitted_at") is None:
        return None
    parent = f"pulls/{_last_number(row['pull_request_url'])}"
    return Post(id=f"{parent}/reviews/{_number(row['id'])}", kind="review", parent=parent,
                written_at=utc(row["submitted_at"]), state=_text(row, "state"), **_common(row))


def _common(row: dict) -> dict:
    user = row.get("user")   # null when the account was deleted
    user = user if isinstance(user, dict) else {}
    return {"author": _text(user, "login"), "writer": "bot" if user.get("type") == "Bot" else "person",
            "text": _text(row, "body") or "", "url": _text(row, "html_url"), "changed_at": _moment(row, "updated_at")}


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


def _last_number(url: str) -> str:
    return re.search(r"/([0-9]+)$", url)[1]
