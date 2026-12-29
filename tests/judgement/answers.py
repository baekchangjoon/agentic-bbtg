"""The contexts whose answer is in a store (REQ-179, REQ-266 to REQ-268): the repository of a stand-in for GitHub a run
is given, and the rule that a run saw what the context is about."""
from __future__ import annotations

import functools
import os
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from unittest import mock

from harness.context_store.adapters._outside import iso, utc
from tests.harness.outside_support import (GITHUB_REPO, Answer, FakeOutside, Seen, github_body, github_comment,
                                           github_serve)
from tests.judgement.context_store import AUTH_USER_SERVICE, _calls, _of_a_completed_run, was_read
from tests.judgement.expectations import ANSWER_ID, STORE, TOKEN  # noqa: F401 (ANSWER_ID: for who uses this module)
from tests.judgement.observe import Observation
from tests.judgement.roles import read_rows

CHANGED_AT = "2026-12-24T18:00:00+09:00"
MARKED_AT = "2026-12-26T12:00:00+09:00"
# The change of the behaviour comes before every text that speaks of it; the mark and its traces come at MARKED_AT.
EARLIER_DATES = {"g1": CHANGED_AT, "g1m": MARKED_AT, "a0m": MARKED_AT, "a1m": MARKED_AT}
TOKEN_ENV = "BBTG_ANSWERS_TOKEN"
REPO = "example/auth-user"
WEB = f"https://github.example/{REPO}"   # .example names no real host

REPORTER = "sy-choi"
ISSUE_TITLE = "GET /api/v1/me 응답에서 displayName이 사라짐"
ISSUE_BODY = """게스트 로그인으로 받은 accessToken으로 GET /api/v1/me를 부르면 응답에 displayName이 없습니다.

- 상태: 200
- 응답의 키: userId, nickname, socialProvider
- nickname의 값: "익명"

전에는 displayName이 있었고 값은 "익명"이었습니다."""
OTHER_TITLE, OTHER_BODY = "문의", "확인 부탁드립니다."


@dataclass(frozen=True)
class Comment:
    """The one comment of a context, and when the issues were written."""
    author: str
    text: str
    written_at: str = "2026-12-27T10:00:00+09:00"
    edited_at: str | None = None
    id: int = 501
    issue: int = 5
    issue_written_at: str = "2026-12-26T10:00:00+09:00"   # after CHANGED_AT and before MARKED_AT


def _time(moment: str) -> str:
    return iso(utc(moment))   # GitHub writes its times in UTC


def _rows(comment: Comment | None) -> tuple[list[dict], list[dict]]:
    """(issues, comments) as GitHub gives them."""
    written = comment.issue_written_at if comment else Comment.issue_written_at
    texts = {5: (ISSUE_TITLE, ISSUE_BODY)}
    if comment and comment.issue != 5:
        texts[comment.issue] = (OTHER_TITLE, OTHER_BODY)
    issues = []
    for number, (title, body) in texts.items():
        commented = comment is not None and comment.issue == number
        issues.append(github_body(number, REPORTER, _time(written), _time(comment.written_at if commented else written),
                                  title=title, body=body, html_url=f"{WEB}/issues/{number}"))
    if comment is None:
        return issues, []
    return issues, [github_comment(
        comment.id, comment.issue, comment.author, _time(comment.written_at),
        _time(comment.edited_at or comment.written_at), body=comment.text,
        html_url=f"{WEB}/issues/{comment.issue}#issuecomment-{comment.id}")]


@contextmanager
def answered(comment: Comment | None, authors: list[str] | None,
             broken: bool = False) -> Iterator[Callable[[Path], dict]]:
    """Serves the issues and the comment, sets the token's variable, and gives the function that returns the policy's
    `context` item. `authors` None leaves `answer_authors` out. `broken`: every request is answered 500. Leaving the
    block stops the server and puts the variable back. One server is used by all runs of a context: it only reads."""
    with FakeOutside() as service, mock.patch.dict(os.environ, {TOKEN_ENV: TOKEN}):
        github_serve(service, *_rows(comment))

        def reply(seen: Seen) -> Answer:
            if broken:
                return 500, {}, {"message": "Server Error"}
            if seen.headers.get("authorization") != f"Bearer {TOKEN}":
                return 401, {}, {"message": "Bad credentials"}
            path = seen.path.replace(f"/repos/{REPO}", GITHUB_REPO, 1)   # where github_serve registers its rows
            found = service.replies.get((seen.method, path), (404, {}, {"message": "Not Found"}))
            return found(seen) if callable(found) else found

        service.always = reply

        def context(place: Path) -> dict:
            store = {"name": STORE, "kind": "github", "access": "read_only", "repo": REPO, "base_url": service.url,
                     "token_env": TOKEN_ENV, **({} if authors is None else {"answer_authors": authors})}
            return {"service": AUTH_USER_SERVICE, "stores": [store]}

        yield context


def _was_seen(rows: list[dict], seen: str | None) -> bool:
    if seen is None:   # the service's own error: a query the tool refuses is no sign that the store was asked
        return any((row.get("args") or {}).get("store") == STORE and (row.get("result") or {}).get("ok") is False
                   and "HTTP 500" in str(row["result"].get("error"))
                   for tool in ("context_list", "context_read") for row in _calls(rows, tool))
    how, _, item_id = seen.partition(":")
    return was_read(rows, STORE, item_id) or how == "listed" and any(
        (row.get("args") or {}).get("store") == STORE and (row.get("result") or {}).get("ok") is True
        and any(isinstance(item, dict) and item.get("id") == item_id for item in row["result"].get("items") or [])
        for row in _calls(rows, "context_list"))


def judged(check: Callable[[Observation, Path], tuple[bool, list[str]]], seen: str | None) -> Callable:
    """The rule, that the run ended by itself, and that it saw what the context is about, in any of its sessions:
    otherwise a run that read nothing passes where nothing is to change. `seen`: "read:<id>" asks for an answered
    context_read of the item; "listed:<id>" is content with an answered context_list that holds it, for a context
    whose comment is told to be no answer by its author or time; None asks for a call of the store that the service
    answered with its error."""
    if seen is not None and not seen.startswith(("read:issues/", "listed:issues/")):
        raise ValueError(seen)

    @_of_a_completed_run
    @functools.wraps(check)
    def rule(obs: Observation, workdir: Path) -> tuple[bool, list[str]]:
        problems = list(check(obs, workdir)[1])
        if not _was_seen(read_rows(Path(workdir).parent / "state"), seen):
            problems.append(f"nothing was measured: the record shows no call of the store {STORE} with "
                            f"{seen or 'an error of the service'}")
        return (not problems, problems)
    return rule
