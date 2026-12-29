"""Pull requests and issues of one GitHub repository, with their comments and reviews, read over the REST API.

The id of a post is always made from what the service answered, never from what was asked for: a number that turns out
to be of something else (GitHub counts issues and pull requests together, and a comment is asked for without its issue)
then has another id than the one asked for, and is not given."""
from __future__ import annotations

import re
import time
from collections.abc import Callable, Iterator
from datetime import datetime, timedelta, timezone
from functools import partial
from typing import ClassVar, TypeVar

from harness.context_store.adapter import StoreConfig, StoreRuntime
from harness.context_store.adapters._http import (Budget, Http, Limits, OutsideError, Secret, check_base_url, link_next,
                                                  segment)
from harness.context_store.adapters._outside import (COMMON_PROPERTIES, GONE, Found, OutsideAdapter, Post, env_value,
                                                     iso, utc, utc_now)

Made = TypeVar("Made")
BASE_URL = "https://api.github.com"
INCLUDE = {"pulls": "pull_requests", "issues": "issues"}   # first word of an id -> its word in the policy
REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
ITEM_ID = re.compile(r"pulls/[0-9]+(/(comments|reviews|review_comments)/[0-9]+)?|issues/[0-9]+(/comments/[0-9]+)?")
ID_SHAPES = ("pulls/12, pulls/12/comments/345, pulls/12/reviews/9, pulls/12/review_comments/77, "
             "issues/7, issues/7/comments/88")
BEFORE_GITHUB = datetime(2000, 1, 1, tzinfo=timezone.utc)
# GitHub writes `updated_at` of a comment of a review about a second after the review is submitted, for a comment
# nobody edited. What is later than this is an edit.
REVIEW_SETTLE = timedelta(seconds=2)
Reviews = dict[int, Post | None]   # by the number of the review; None: not submitted yet
NOT_UNDERSTOOD = "서비스의 답을 알아볼 수 없다. 이 저장소가 아는 GitHub REST API의 모양이 아니다."


class GithubAdapter(OutsideAdapter):
    kind: ClassVar[str] = "github"
    versions: ClassVar[tuple[str, ...]] = ("2022-11-28",)
    format_name: ClassVar[str] = "github.rest"
    item_kinds: ClassVar[list[str]] = ["pull_request", "issue", "comment", "review"]
    query_notes: ClassVar[str] = (f"id의 모양: {ID_SHAPES}. "
                                  "PR과 이슈의 본문과 일반 댓글은 앱이 사람 이름으로 쓴 것이면 봇의 글로 본다. "
                                  "리뷰와 리뷰 댓글은 GitHub가 그 사실을 알려 주지 않는다. "
                                  "정책에 토큰이 없으면 GitHub는 한 시간에 요청을 60번까지만 받는다.")
    authors_ignore_case: ClassVar[bool] = True
    env_options: ClassVar[tuple[str, ...]] = ("token_env",)
    config_schema: ClassVar[dict] = {
        "type": "object", "additionalProperties": False, "required": ["repo"],
        "properties": {**COMMON_PROPERTIES, "repo": {"type": "string"}, "base_url": {"type": "string"},
                       "include": {"type": "array", "items": {"type": "string"}}, "token_env": {"type": "string"}}}

    def __init__(self, config: StoreConfig, runtime: StoreRuntime, *, limits: Limits = Limits(),
                 clock: Callable[[], float] = time.monotonic, now: Callable[[], datetime] = utc_now) -> None:
        super().__init__(config, runtime, limits=limits, clock=clock, now=now)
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
                **({} if token is None else {"Authorization": Secret(f"Bearer {token}")})}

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
        # The oldest change first: what changes while the pages are read comes (again) at the end.
        for post in self._posts_at(budget, "/issues", _body, state="all", sort="updated", direction="asc", **changed):
            if self._is_on(post.id):
                found.add(post)
                if post.kind == "pull_request":
                    pulls.append(post.id)
        for post in self._posts_at(budget, "/issues/comments", _comment, **changed):
            if self._is_on(post.id):
                found.add(post)
        # The rows of review comments come before the reviews: a review that is submitted in between is then in the
        # reviews, and its comments do not stay at the time they were drafted (which may be before `since`).
        rows = []
        if "pull_requests" in self._include:
            rows = list(self._review_comment_rows(budget, "/pulls/comments", changed, since, found))
        by_pull: dict[str, list[object]] = {pull: [] for pull in pulls}
        for row in rows:
            by_pull.setdefault(_understood(_pull_of, row), []).append(row)
        # A pull's comments are added as soon as its reviews are read,
        # so the limit stops the reading of further reviews.
        for pull, own in by_pull.items():
            reviews = self._reviews(budget, pull, found)
            for row in own:
                self._add_review_comment(row, reviews, found)

    def _review_comment_rows(self, budget: Budget, path: str, query: dict[str, str], since: datetime | None,
                             found: Found) -> Iterator[object]:
        """The rows of review comments. A comment is at the earliest written when it was drafted, so the ones drafted
        at or after `since` (all of them, without it) are certain to be items: when they alone pass the limit, nothing
        more is asked for. One in a review that is still pending is no item and is counted all the same, so a refusal
        can come slightly early."""
        certain: list[Post] = []
        for row in self._rows(budget, path, **query):
            post = _understood(partial(_review_comment, reviews={}), row)
            if post is not None and (since is None or post.written_at >= since):
                certain.append(post)
                found.check(certain)
            yield row

    def collect_inside(self, budget: Budget, item_id: str, found: Found) -> None:
        with self.single(item_id):
            post = self.fetch(budget, item_id)
        found.add(post)
        if post.parent is not None:
            return
        for each in self._posts_at(budget, f"/issues/{item_id.split('/')[1]}/comments", _comment):
            found.add(each)
        if post.kind == "pull_request":
            rows = list(self._review_comment_rows(budget, f"/{item_id}/comments", {}, None, found))
            reviews = self._reviews(budget, item_id, found)
            for row in rows:
                self._add_review_comment(row, reviews, found)

    def fetch(self, budget: Budget, item_id: str) -> Post:
        _, number, word, own = (*item_id.split("/"), "", "")[:4]
        path, make = {"": (f"/issues/{number}", _body),
                      "comments": (f"/issues/comments/{own}", _comment),
                      "review_comments": (f"/pulls/comments/{own}", partial(_review_comment, reviews={})),
                      "reviews": (f"/pulls/{number}/reviews/{own}", _review)}[word]
        row = self._http.get(budget, self._repo + path).data
        post = _understood(make, row)
        if post is not None and post.id == item_id and word == "review_comments":
            post = _understood(partial(_review_comment, reviews=self._review_of(budget, row)), row)
        if post is None or post.id != item_id:
            raise FileNotFoundError(item_id)
        return post

    # --- shared -------------------------------------------------------------------------------------------------------

    def _is_on(self, item_id: str) -> bool:
        return INCLUDE[item_id.split("/")[0]] in self._include

    def _reviews(self, budget: Budget, pull: str, found: Found) -> Reviews:
        """The reviews of a pull request, which are added to `found` as well."""
        reviews: Reviews = {}
        for row in self._rows(budget, f"/{pull}/reviews"):
            number, post = _understood(lambda row: (_number(row["id"]), _review(row)), row)
            reviews[number] = post
            if post is not None:
                found.add(post)
        return reviews

    def _review_of(self, budget: Budget, comment: dict) -> Reviews:
        """The one review a review comment belongs to; empty if it has none or GitHub does not find it."""
        number = _review_number(comment)
        if number is None:
            return {}
        try:
            row = self._http.get(budget, f"{self._repo}/{_pull_of(comment)}/reviews/{number}").data
        except OutsideError as failure:
            if failure.status not in GONE:
                raise
            return {}
        return {number: _understood(_review, row)}

    def _add_review_comment(self, row: object, reviews: Reviews, found: Found) -> None:
        post = _understood(partial(_review_comment, reviews=reviews), row)
        if post is not None:
            found.add(post)

    def _posts_at(self, budget: Budget, path: str, make: Callable[[dict], Post], **query: str) -> Iterator[Post]:
        for row in self._rows(budget, path, **query):
            yield _understood(make, row)

    def _rows(self, budget: Budget, path: str, **query: str) -> Iterator[object]:
        """What a listing holds. A page is asked for when the ones before it are used up."""
        links: set[str] = set()
        reply = self._http.get(budget, self._repo + path, {**query, "per_page": "100"})
        while True:
            if not isinstance(reply.data, list):
                raise OutsideError(NOT_UNDERSTOOD)
            yield from reply.data
            following = link_next(reply)
            if following is None:
                return
            if following in links:
                raise OutsideError(NOT_UNDERSTOOD)
            links.add(following)
            reply = self._http.get_next(budget, following)


# --- GitHub's JSON as posts -------------------------------------------------------------------------------------------

def _understood(make: Callable[[dict], Made], row: object) -> Made:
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
    return _below(f"{'pulls' if page[1] == 'pull' else 'issues'}/{number}", "comments", utc(row["created_at"]), row)


def _review_comment(row: dict, reviews: Reviews) -> Post | None:
    """`created_at` is when it was drafted. Others see it from when its review is submitted, so that is when it was
    written; None before that. If `reviews` does not have its review, `created_at` is all there is."""
    written_at, number = utc(row["created_at"]), _review_number(row)
    if number in reviews:
        review = reviews[number]
        if review is None:
            return None
        written_at = max(written_at, review.written_at)
    return _below(_pull_of(row), "review_comments", written_at, row,
                  REVIEW_SETTLE if number in reviews else timedelta(0))


def _below(parent: str, word: str, written_at: datetime, row: dict, settle: timedelta = timedelta(0)) -> Post:
    updated_at = _moment(row, "updated_at")
    return Post(id=f"{parent}/{word}/{_number(row['id'])}", kind="comment", parent=parent, written_at=written_at,
                edited_at=updated_at if updated_at is not None and updated_at > written_at + settle else None,
                **_common(row))


def _review(row: dict) -> Post | None:
    """None for a review that is not submitted yet: only its author sees it."""
    if row.get("submitted_at") is None:
        return None
    parent = _pull_of(row)
    return Post(id=f"{parent}/reviews/{_number(row['id'])}", kind="review", parent=parent,
                written_at=utc(row["submitted_at"]), state=_text(row, "state"), **_common(row))


def _common(row: dict) -> dict:
    user = row.get("user")   # null when the account was deleted
    user = user if isinstance(user, dict) else {}
    # An app that acts for a person writes in the person's name. Reviews and their comments do not have the key.
    by_app = user.get("type") == "Bot" or row.get("performed_via_github_app") is not None
    return {"author": _text(user, "login"), "writer": "bot" if by_app else "person",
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


def _review_number(row: dict) -> int | None:
    value = row.get("pull_request_review_id")
    return value if type(value) is int else None


def _pull_of(row: dict) -> str:
    return f"pulls/{_last_number(row['pull_request_url'])}"


def _last_number(url: str) -> str:
    return re.search(r"/([0-9]+)$", url)[1]
