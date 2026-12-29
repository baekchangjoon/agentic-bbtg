"""Stand-ins for the outside services the store adapters read: a small HTTP server on this computer that answers what a
test registered and keeps what it was asked, and `CASES`, the table of the kinds of stores that the tests of what they
all promise run over."""
from __future__ import annotations

import json
import re
import socket
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler
from socketserver import ThreadingTCPServer
from urllib.parse import parse_qsl, quote, urlencode
from zoneinfo import ZoneInfo

import pytest

from harness.context import AgentRef
from harness.context_store.adapter import StoreConfig, StoreRuntime
from harness.context_store.adapters._http import Limits
from harness.context_store.adapters._outside import OutsideAdapter, utc
from harness.context_store.adapters.github import GithubAdapter
from harness.context_store.adapters.gitlab import GitlabAdapter
from harness.context_store.adapters.jira import JiraCloudAdapter
from harness.context_store.adapters.slack import SlackAdapter
from harness.context_store.adapters.teams import TeamsGraphAdapter
from harness.runtime.fake import FakeRuntime
from harness.tools.executor import ToolExecutor, build_executor

THREAD_PREFIX = "bbtg-fake-"


@dataclass(frozen=True)
class Seen:
    method: str
    path: str                  # as it was sent, percent signs and all, without the query
    query: dict[str, str]
    headers: dict[str, str]    # names in lower case
    body: bytes


@dataclass(frozen=True)
class Drip:
    """A reply written to the connection as it is: `at_once`, then `slowly` byte by byte."""
    at_once: bytes
    slowly: bytes
    every_s: float = 0.05


class FakeClock:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


Answer = tuple[int, dict, object] | Drip   # status, headers, and a body: bytes as they are, anything else as JSON


class _Server(ThreadingTCPServer):
    allow_reuse_address = True

    def __init__(self, fake: "FakeOutside", host: str) -> None:
        self.fake = fake
        self.workers: list[threading.Thread] = []
        self.address_family = socket.AF_INET6 if ":" in host else socket.AF_INET
        super().__init__((host, 0), _Handler)

    def process_request(self, request, client_address) -> None:
        worker = threading.Thread(target=self.process_request_thread, args=(request, client_address),
                                  name=f"{THREAD_PREFIX}request")
        self.workers.append(worker)
        worker.start()


class _Handler(BaseHTTPRequestHandler):
    timeout = 5   # a client that connects and says nothing does not keep the thread

    def _answer(self) -> None:
        path, _, query = self.path.partition("?")
        seen = Seen(self.command, path, dict(parse_qsl(query, keep_blank_values=True)),
                    {name.lower(): value for name, value in self.headers.items()},
                    self.rfile.read(int(self.headers.get("Content-Length") or 0)))
        fake = self.server.fake
        fake.requests.append(seen)
        reply = fake.always or fake.replies.get((seen.method, seen.path), (404, {}, {"message": "not registered"}))
        if callable(reply):
            reply = reply(seen)
        try:
            self._send(reply, fake.stopping)
        except (BrokenPipeError, ConnectionResetError):   # the client had enough
            pass

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_CONNECT = _answer

    def _send(self, reply: Answer, stopping: threading.Event) -> None:
        if isinstance(reply, Drip):
            self.wfile.write(reply.at_once)
            for index in range(len(reply.slowly)):
                if stopping.wait(reply.every_s):
                    return
                self.wfile.write(reply.slowly[index:index + 1])
            return
        status, headers, body = reply
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(status)
        for name, value in {"Content-Type": "application/json", "Content-Length": str(len(data)), **headers}.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args) -> None:
        pass


class FakeOutside:
    """`with FakeOutside() as service:`. A path nobody registered is answered 404. With `always` set, that is the answer
    to everything. Leaving the block stops the threads and closes the port, also after a failure."""

    def __init__(self, host: str = "127.0.0.1") -> None:
        self.host = host
        self.requests: list[Seen] = []
        self.replies: dict[tuple[str, str], Answer | Callable[[Seen], Answer]] = {}
        self.always: Answer | None = None
        self.stopping = threading.Event()

    def on(self, method: str, path: str, reply: Answer | Callable[[Seen], Answer]) -> None:
        """`path` without the query, percent-encoded as it will be sent."""
        self.replies[(method, path)] = reply

    def __enter__(self) -> "FakeOutside":
        self._server = _Server(self, self.host)
        shown = f"[{self.host}]" if ":" in self.host else self.host
        self.url = f"http://{shown}:{self._server.server_address[1]}"
        self._thread = threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.02},
                                        name=f"{THREAD_PREFIX}server")
        self._thread.start()
        return self

    def __exit__(self, *_) -> None:
        self.stopping.set()
        self._server.shutdown()
        self._server.server_close()
        for thread in (self._thread, *self._server.workers):
            thread.join()


@pytest.fixture
def outside():
    with FakeOutside() as service:
        yield service


@pytest.fixture
def unused_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


# --- the kinds of stores ----------------------------------------------------------------------------------------------

SINCE = "2026-12-26T09:00:00Z"
NOW = "2026-12-31T00:00:00Z"   # what the adapters of the tests take for the time now, whatever today is
STORE = "ext"
SECOND_STORE = "other"


@dataclass
class Fakes:
    """What stands behind one store."""
    outside: FakeOutside
    login: FakeOutside | None = None   # where a store gets its token, when that is another service
    tab: object | None = None          # a browser's tab, for a store that is read without HTTP; it has a calls() as well

    def calls(self) -> int:
        """Everything that was asked of them together. "Nothing was sent" means that this is 0."""
        return (len(self.outside.requests) + (len(self.login.requests) if self.login else 0)
                + (self.tab.calls() if self.tab else 0))

    def start_login(self) -> FakeOutside:
        """For the `fill` of a case that needs it; the fixture that made these fakes stops it."""
        if self.login is None:
            self.login = FakeOutside().__enter__()
        return self.login


def no_such_item(item_id: str) -> dict:
    """The answer to a read or in: of what is not there, the same of every kind."""
    return {"ok": False, "error": f"the store {STORE!r}: {item_id}라는 항목이 없다. 지워졌거나, 처음부터 없거나, "
                                  "이 저장소의 토큰에게 보이지 않는 것이다."}


@contextmanager
def _fakes() -> Iterator[Fakes]:
    with FakeOutside() as service:
        found = Fakes(service)
        try:
            yield found
        finally:
            if found.login is not None:
                found.login.__exit__()


@pytest.fixture
def fakes():
    with _fakes() as found:
        yield found


@pytest.fixture
def second_fakes():
    with _fakes() as found:
        yield found


@dataclass(frozen=True, kw_only=True)
class Case:
    """One kind of store. The posts `fill` registers:

    - `main_id`, a body by `listed_author`, written before SINCE and never told to be edited. To it belong at least
      `at_since_id`, `old_edited_id` and a post by somebody else than `listed_author`;
    - posts that do not belong to it; more than three posts were written at SINCE or later, and the fourth of them is not
      in the last answer to a since: query;
    - `second_page_id`, written after SINCE, which a since: query meets only on the second page of a listing of the
      service."""
    kind: str
    entry: Callable[[Fakes], dict]        # the store in the policy, without its name and access
    env: dict[str, str]                   # tokens and the like: made-up values that are easy to recognise
    fill: Callable[[Fakes], None]
    build: Callable[[StoreConfig, StoreRuntime, Fakes, Limits, Callable[[], float]], OutsideAdapter]
    required: tuple[str, ...]             # the keys without which the policy refuses the store
    over_http: bool = True
    main_id: str
    listed_author: str
    at_since_id: str                      # written exactly at SINCE, never edited
    old_edited_id: str                    # written before SINCE and edited after it
    second_page_id: str
    outside_ids: tuple[str, ...]          # out of the scope or not of the grammar
    reads_of_a_missing_item: int = 1      # requests of a read that is answered 404: Jira asks for the project as well


@pytest.fixture
def open_run(make_ctx, project_root, monkeypatch):
    """open_run(case, fakes, **changes of the policy's entry) -> the ToolExecutor of a run whose store STORE is of that
    case, with its variables set and its posts registered. `without`: keys left out of the entry. `second`: the fakes of
    another store of the same case, SECOND_STORE."""
    from tests.harness.conftest import write_policy   # conftest imports this module

    def factory(case: Case, fakes: Fakes, *, second: Fakes | None = None, without: tuple[str, ...] = (),
                limits: Limits = Limits(), clock: Callable[[], float] = time.monotonic, **changes) -> ToolExecutor:
        for name, value in case.env.items():
            monkeypatch.setenv(name, value)
        behind = {STORE: fakes} if second is None else {STORE: fakes, SECOND_STORE: second}
        entries = []
        for name, each in behind.items():
            case.fill(each)
            entry = {"name": name, "kind": case.kind, "access": "read_only", **case.entry(each), **changes}
            entries.append({key: value for key, value in entry.items() if key not in without})
        write_policy(project_root, context={"stores": entries})
        executor = build_executor(make_ctx(), AgentRef("main", None, 0), FakeRuntime([]))
        for config in executor.policy.context.stores:   # not the ones that are switched off
            if config.name in behind:
                executor.context._adapters[config.name] = case.build(config, executor.context._runtime,
                                                                     behind[config.name], limits, clock)
        return executor

    return factory


@pytest.fixture
def open_store(open_run):
    """As open_run, but the ContextService of that run."""
    return lambda case, fakes, **more: open_run(case, fakes, **more).context


@pytest.fixture
def all_stores(make_ctx, project_root, monkeypatch):
    """all_stores(prepare=None) -> the ToolExecutor of a run whose one policy has the five kinds, each store named
    after its kind and with fakes of its own. `prepare(name, fakes)` is called before the entry is written, to make a
    store fail. The executor has the fakes as `.fakes` (by name). The fakes are stopped when the test ends."""
    from tests.harness.conftest import write_policy   # conftest imports this module

    with ExitStack() as stack:
        def factory(prepare: Callable[[str, Fakes], None] | None = None) -> ToolExecutor:
            behind = {case.kind: (case, stack.enter_context(_fakes())) for case in CASES.values()}
            entries = []
            for name, (case, fakes) in behind.items():
                for key, value in case.env.items():
                    monkeypatch.setenv(key, value)
                case.fill(fakes)
                if prepare is not None:
                    prepare(name, fakes)
                entries.append({"name": name, "kind": case.kind, "access": "read_only", **case.entry(fakes)})
            write_policy(project_root, context={"stores": entries})
            executor = build_executor(make_ctx(), AgentRef("main", None, 0), FakeRuntime([]))
            for config in executor.policy.context.stores:
                if config.name in behind:
                    case, fakes = behind[config.name]
                    executor.context._adapters[config.name] = case.build(
                        config, executor.context._runtime, fakes, Limits(), time.monotonic)
            executor.fakes = {name: fakes for name, (_, fakes) in behind.items()}
            return executor

        yield factory


# --- GitHub -----------------------------------------------------------------------------------------------------------

GITHUB_REPO = "/repos/octo/shop"
GITHUB_WEB = "https://github.test/octo/shop"


def github_user(login: str, type: str = "User") -> dict:
    return {"login": login, "type": type}


def github_body(number: int, login: str, created: str, updated: str | None = None, *, pull: bool = False,
                merged_at: str | None = None, **more) -> dict:
    row = {"number": number, "title": f"제목 {number}", "body": f"본문 **{number}**", "user": github_user(login),
           "state": "open", "labels": [], "created_at": created, "updated_at": updated or created,
           "html_url": f"{GITHUB_WEB}/{'pull' if pull else 'issues'}/{number}", "performed_via_github_app": None}
    return {**row, **({"pull_request": {"merged_at": merged_at}} if pull else {}), **more}


def github_comment(id: int, number: int, login: str, created: str, updated: str | None = None, *, pull: bool = False,
                   **more) -> dict:
    return {"id": id, "body": f"댓글 _{id}_", "user": github_user(login), "created_at": created,
            "updated_at": updated or created, "issue_url": f"https://api.github.test{GITHUB_REPO}/issues/{number}",
            "html_url": f"{GITHUB_WEB}/{'pull' if pull else 'issues'}/{number}#issuecomment-{id}",
            "performed_via_github_app": None, **more}


def github_review_comment(id: int, number: int, login: str, created: str, updated: str | None = None, *,
                          review: int | None = None, **more) -> dict:
    """`created` is when it was drafted. GitHub sets `updated_at` when the review `review` is submitted. Neither this
    nor a review has the key `performed_via_github_app`, which issues, pull requests and their comments have."""
    return {"id": id, "body": f"줄 댓글 {id}", "user": github_user(login), "created_at": created,
            "updated_at": updated or created, "pull_request_review_id": review,
            "pull_request_url": f"https://api.github.test{GITHUB_REPO}/pulls/{number}",
            "html_url": f"{GITHUB_WEB}/pull/{number}#discussion_r{id}", **more}


def github_review(id: int, number: int, login: str, submitted: str | None, **more) -> dict:
    row = {"id": id, "body": "", "user": github_user(login), "state": "APPROVED",
           "pull_request_url": f"https://api.github.test{GITHUB_REPO}/pulls/{number}",
           "html_url": f"{GITHUB_WEB}/pull/{number}#pullrequestreview-{id}", **more}
    return row if submitted is None else {**row, "submitted_at": submitted}


def github_serve(service: FakeOutside, bodies: list[dict], comments: list[dict] = (), review_comments: list[dict] = (),
                 reviews: list[dict] = ()) -> None:
    """Registers these rows at every address that gives them, and nothing else. The listings of what changed come in
    pages of two."""
    def changed(rows: list[dict]) -> Callable[[Seen], Answer]:
        def reply(seen: Seen) -> Answer:
            # As GitHub documents it: "updated after the given time".
            found = [row for row in rows if utc(row["updated_at"]) > utc(seen.query["since"])]
            page = int(seen.query.get("page", 1))
            following = urlencode({**seen.query, "page": page + 1})
            link = {"Link": f'<{service.url}{seen.path}?{following}>; rel="next"'} if len(found) > 2 * page else {}
            return 200, link, found[2 * page - 2:2 * page]
        return reply

    def under(rows: list[dict], key: str, number: int) -> list[dict]:
        return [row for row in rows if row[key].endswith(f"/{number}")]

    def give(path: str, reply) -> None:
        service.on("GET", GITHUB_REPO + path, reply if callable(reply) else (200, {}, reply))

    give("/issues", changed(bodies))
    give("/issues/comments", changed(comments))
    give("/pulls/comments", changed(review_comments))
    for row in bodies:
        number = row["number"]
        give(f"/issues/{number}", row)
        give(f"/issues/{number}/comments", under(comments, "issue_url", number))
        if "pull_request" in row:
            give(f"/pulls/{number}/comments", under(review_comments, "pull_request_url", number))
            give(f"/pulls/{number}/reviews", under(reviews, "pull_request_url", number))
    for row in comments:
        give(f"/issues/comments/{row['id']}", row)
    for row in review_comments:
        give(f"/pulls/comments/{row['id']}", row)
    for row in reviews:
        give(f"/pulls/{row['pull_request_url'].rpartition('/')[2]}/reviews/{row['id']}", row)


def _fill_github(fakes: Fakes) -> None:
    github_serve(
        fakes.outside,
        bodies=[github_body(12, "dev-listed", "2026-12-24T09:00:00Z", "2026-12-26T12:00:00Z", pull=True, state="closed",
                            merged_at="2026-12-26T12:00:00Z", labels=[{"name": "api-change"}]),
                github_body(7, "guest", "2026-12-26T13:00:00Z", "2026-12-26T14:00:00Z"),
                github_body(8, "guest", "2026-12-01T09:00:00Z")],
        comments=[github_comment(340, 12, "dev-listed", "2026-12-25T09:00:00Z", "2026-12-26T10:00:00Z", pull=True),
                  github_comment(345, 12, "guest", SINCE, pull=True),
                  github_comment(88, 7, "dev-listed", "2026-12-26T14:00:00Z"),
                  github_comment(80, 8, "guest", "2026-12-01T10:00:00Z")],
        review_comments=[github_review_comment(77, 12, "dev-listed", "2026-12-26T08:00:00Z", "2026-12-26T11:00:00Z",
                                               review=9)],
        reviews=[github_review(9, 12, "dev-listed", "2026-12-26T11:00:00Z"),
                 github_review(10, 12, "guest", None, state="PENDING")])


# --- GitLab -----------------------------------------------------------------------------------------------------------

GITLAB_API = "/api/v4/projects/group%2Fname"
GITLAB_WEB = "https://gitlab.test/group/name"


def gitlab_user(username: str) -> dict:
    return {"id": 1, "username": username, "name": f"이름 {username}"}


def gitlab_merge_request(iid: int, username: str, created: str, updated: str | None = None, **more) -> dict:
    return {"id": 1000 + iid, "iid": iid, "project_id": 7, "title": f"제목 {iid}", "description": f"본문 **{iid}**",
            "state": "opened", "labels": [], "author": gitlab_user(username), "created_at": created,
            "updated_at": updated or created, "web_url": f"{GITLAB_WEB}/-/merge_requests/{iid}", **more}


def gitlab_issue(iid: int, username: str, created: str, updated: str | None = None, **more) -> dict:
    return {**gitlab_merge_request(iid, username, created, updated), "id": 2000 + iid,
            "web_url": f"{GITLAB_WEB}/-/issues/{iid}", **more}


def gitlab_note(id: int, iid: int, username: str, created: str, updated: str | None = None, *,
                merge_request: bool = False, system: bool = False, **more) -> dict:
    return {"id": id, "body": f"댓글 _{id}_", "author": gitlab_user(username), "created_at": created,
            "updated_at": updated or created, "system": system, "noteable_iid": iid,
            "noteable_type": "MergeRequest" if merge_request else "Issue", **more}


def gitlab_serve(service: FakeOutside, merge_requests: list[dict] = (), issues: list[dict] = (),
                 notes: list[dict] = (), closes: dict[int, list[dict]] | None = None, api: str = GITLAB_API) -> None:
    """Registers these rows at every address that gives them, and nothing else. Every listing comes in pages of two, as
    GitLab does with the number of the next page in a header ("" on the last)."""
    def page(rows: list[dict], seen: Seen) -> Answer:
        number = int(seen.query.get("page", 1))
        return 200, {"X-Next-Page": str(number + 1) if len(rows) > 2 * number else ""}, rows[2 * number - 2:2 * number]

    def changed(rows: list[dict]) -> Callable[[Seen], Answer]:
        def reply(seen: Seen) -> Answer:
            found = [row for row in rows if utc(row["updated_at"]) >= utc(seen.query["updated_after"])]
            return page(sorted(found, key=lambda row: utc(row["created_at"]), reverse=True), seen)
        return reply

    def under(kind: str, iid: int) -> Callable[[Seen], Answer]:
        def reply(seen: Seen) -> Answer:
            rows = [row for row in notes if (row["noteable_type"], row["noteable_iid"]) == (kind, iid)]
            return page(sorted(rows, key=lambda row: utc(row["created_at"]),
                               reverse=seen.query.get("sort", "desc") == "desc"), seen)
        return reply

    def give(path: str, reply) -> None:
        service.on("GET", api + path, reply if callable(reply) else (200, {}, reply))

    give("/merge_requests", changed(merge_requests))
    give("/issues", changed(issues))
    for word, kind, rows in (("merge_requests", "MergeRequest", merge_requests), ("issues", "Issue", issues)):
        for row in rows:
            give(f"/{word}/{row['iid']}", row)
            give(f"/{word}/{row['iid']}/notes", under(kind, row["iid"]))
            for note in notes:
                if (note["noteable_type"], note["noteable_iid"]) == (kind, row["iid"]):
                    give(f"/{word}/{row['iid']}/notes/{note['id']}", note)
    for row in merge_requests:
        give(f"/merge_requests/{row['iid']}/closes_issues", (closes or {}).get(row["iid"], []))


def _fill_gitlab(fakes: Fakes) -> None:
    gitlab_serve(
        fakes.outside,
        merge_requests=[gitlab_merge_request(3, "dev-listed", "2026-12-24T09:00:00.000Z", "2026-12-26T12:00:00.000Z",
                                             state="merged", labels=["api-change"]),
                        gitlab_merge_request(5, "guest", "2026-12-26T13:00:00.000Z", "2026-12-26T14:00:00.000Z"),
                        gitlab_merge_request(6, "guest", "2026-12-26T15:00:00.000Z"),
                        gitlab_merge_request(2, "guest", "2026-12-01T09:00:00.000Z")],
        issues=[gitlab_issue(4, "guest", "2026-12-26T13:30:00.000Z", "2026-12-26T14:30:00.000Z"),
                gitlab_issue(1, "guest", "2026-12-01T09:00:00.000Z")],
        notes=[gitlab_note(50, 3, "dev-listed", "2026-12-25T09:00:00.000Z", "2026-12-26T10:00:00.000Z",
                           merge_request=True),
               gitlab_note(55, 3, "guest", "2026-12-26T09:00:00.000Z", merge_request=True),
               gitlab_note(58, 3, "guest", "2026-12-26T12:00:00.000Z", merge_request=True),
               gitlab_note(54, 3, "guest", "2026-12-26T11:00:00.000Z", merge_request=True, system=True,
                           body="mentioned in commit abc"),
               gitlab_note(70, 5, "guest", "2026-12-26T13:30:00.000Z", merge_request=True),
               gitlab_note(60, 4, "dev-listed", "2026-12-26T14:00:00.000Z"),
               gitlab_note(61, 1, "guest", "2026-12-01T10:00:00.000Z")],
        closes={3: [gitlab_issue(4, "guest", "2026-12-26T13:30:00.000Z")]})

# --- Jira -------------------------------------------------------------------------------------------------------------

JIRA_API = "/rest/api/3"
JIRA_ZONE = "America/Los_Angeles"   # the time zone of the account: Jira reads a time of a search in it


def jira_time(moment: str, zone: str = JIRA_ZONE) -> str:
    """`moment` as Jira writes it: in the zone of the account, with milliseconds and an offset without a colon."""
    return utc(moment).astimezone(ZoneInfo(zone)).strftime("%Y-%m-%dT%H:%M:%S.000%z")


def jira_adf(text: str) -> dict:
    paragraph = {"type": "paragraph", "content": [{"type": "text", "text": text}]}
    return {"type": "doc", "version": 1, "content": [paragraph]}


def jira_person(account: str, type: str = "atlassian") -> dict:
    return {"accountId": account, "displayName": f"이름 {account}", "accountType": type, "active": True}


def jira_ticket(key: str, account: str, created: str, updated: str | None = None, **fields) -> dict:
    return {"id": str(10000 + int(key.rpartition("-")[2])), "key": key,
            "fields": {"summary": f"제목 {key}", "description": jira_adf(f"본문 {key}"), "creator": jira_person(account),
                       "created": jira_time(created), "updated": jira_time(updated or created),
                       "status": {"name": "To Do"}, "labels": [], "attachment": [], **fields}}


def jira_comment(id: int, account: str, created: str, updated: str | None = None, **more) -> dict:
    """What Jira answers for a comment: it has no key of the ticket."""
    return {"id": str(id), "author": jira_person(account), "body": jira_adf(f"댓글 {id}"),
            "created": jira_time(created), "updated": jira_time(updated or created),
            "updateAuthor": jira_person(account), **more}


def jira_serve(service: FakeOutside, tickets: list[dict], comments: dict[str, list[dict]] | None = None,
               zone: str = JIRA_ZONE, project: str = "ORD") -> None:
    """Registers these rows at every address that gives them, and nothing else. The search reads the time of the query
    by the minute, in `zone`, and answers two tickets at a time with a token for the next; the comments of a ticket come
    two at a time as well, with the page size that was used in the answer."""
    comments = comments or {}

    def search(seen: Seen) -> Answer:
        match = re.fullmatch(r'project = "([A-Z][A-Z0-9_]+)" AND updated >= "([0-9-]+ [0-9:]+)" ORDER BY updated ASC',
                             seen.query["jql"])
        if match is None:
            return 400, {}, {"errorMessages": ["odd jql"]}
        since = datetime.strptime(match[2], "%Y-%m-%d %H:%M").replace(tzinfo=ZoneInfo(zone))
        found = sorted((row for row in tickets if row["key"].startswith(match[1] + "-")
                        and utc(row["fields"]["updated"]) >= since),
                       key=lambda row: utc(row["fields"]["updated"]), reverse=False)
        start = int(seen.query.get("nextPageToken", "token-0").removeprefix("token-"))
        page = found[start:start + 2]
        return 200, {}, {"issues": page, **({"nextPageToken": f"token-{start + 2}"} if len(found) > start + 2
                                            else {"isLast": True})}

    def under(key: str) -> Callable[[Seen], Answer]:
        def reply(seen: Seen) -> Answer:
            rows = sorted(comments.get(key, []), key=lambda row: utc(row["created"]),
                          reverse=seen.query.get("orderBy") == "-created")
            start = int(seen.query.get("startAt", 0))
            return 200, {}, {"startAt": start, "maxResults": 2, "total": len(rows), "comments": rows[start:start + 2]}
        return reply

    service.on("GET", f"{JIRA_API}/search/jql", search)
    service.on("GET", f"{JIRA_API}/project/{project}", (200, {}, {"key": project, "name": "Orders"}))
    for row in tickets:
        key = row["key"]
        service.on("GET", f"{JIRA_API}/issue/{key}", (200, {}, row))
        service.on("GET", f"{JIRA_API}/issue/{key}/comment", under(key))
        for comment in comments.get(key, []):
            service.on("GET", f"{JIRA_API}/issue/{key}/comment/{comment['id']}", (200, {}, comment))


def _fill_jira(fakes: Fakes) -> None:
    jira_serve(
        fakes.outside,
        tickets=[jira_ticket("ORD-12", "acc-dev-listed", "2026-12-24T09:00:00Z", "2026-12-26T12:00:00Z",
                             status={"name": "Done"}, labels=["api-change"], attachment=[{"filename": "log.txt"}]),
                 jira_ticket("ORD-15", "acc-guest", "2026-12-26T13:00:00Z", "2026-12-26T14:00:00Z"),
                 jira_ticket("ORD-16", "acc-guest", "2026-12-26T15:00:00Z"),
                 jira_ticket("ORD-9", "acc-guest", "2026-12-01T09:00:00Z")],
        comments={"ORD-12": [jira_comment(10001, "acc-dev-listed", "2026-12-25T09:00:00Z", "2026-12-26T10:00:00Z"),
                             jira_comment(10002, "acc-guest", SINCE),
                             jira_comment(10003, "acc-guest", "2026-12-26T11:00:00Z"),
                             jira_comment(10004, "acc-guest", "2026-12-26T11:30:00Z"),
                             jira_comment(10005, "acc-guest", "2026-12-26T12:00:00Z")],
                  "ORD-15": [jira_comment(10020, "acc-dev-listed", "2026-12-26T14:00:00Z")],
                  "ORD-16": [jira_comment(10040, "acc-guest", "2026-12-26T15:00:00Z")],
                  "ORD-9": [jira_comment(10030, "acc-guest", "2026-12-01T10:00:00Z")]})


# --- Slack ------------------------------------------------------------------------------------------------------------

SLACK_API = "/api"
SLACK_TOKEN = "fake-slack-token-0001"
SLACK_HOST = "https://acme.slack.com/"
SLACK_CHANNEL = "C0123ABCD"


def slack_ts(moment: str, micro: int = 0) -> str:
    return f"{int(utc(moment).timestamp())}.{micro:06d}"


def _slack_key(ts: str) -> tuple[int, int]:
    seconds, _, micro = ts.partition(".")
    return int(seconds), int(micro or 0)


def slack_message(moment: str, user: str = "U0GUEST", **more) -> dict:
    ts = slack_ts(moment)
    return {"type": "message", "user": user, "text": f"글 {ts}", "ts": ts, **more}


def slack_parent(moment: str, user: str, replies: list[dict], **more) -> dict:
    """A message that has replies, as the channel lists it."""
    row = slack_message(moment, user, **more)
    return {**row, "thread_ts": row["ts"], "reply_count": len(replies),
            "latest_reply": max((each["ts"] for each in replies), key=_slack_key, default=row["ts"])}


def slack_reply(thread_ts: str, moment: str, user: str = "U0GUEST", **more) -> dict:
    return slack_message(moment, user, thread_ts=thread_ts, **more)


def slack_serve(service: FakeOutside, history: dict[str, list[dict]] | None = None,
                threads: dict[tuple[str, str], list[dict]] | None = None, users: dict[str, dict] | None = None,
                workspace: str = SLACK_HOST) -> None:
    """What Slack answers, in the shape of its Web API: always 200, `ok` says whether it worked, the channel's list
    newest first and a thread's oldest first with the first message of the thread at the head of every page (it can
    come so), two messages to a page, the next page by a cursor. `threads` has the first message of a thread first."""
    history, threads, users = history or {}, threads or {}, users or {}

    def guarded(method: str, make: Callable[[Seen], dict]) -> None:
        def reply(seen: Seen) -> Answer:
            if seen.headers.get("authorization") != f"Bearer {SLACK_TOKEN}":
                return 200, {}, {"ok": False, "error": "invalid_auth"}
            return 200, {}, make(seen)
        service.on("GET", f"{SLACK_API}/{method}", reply)

    def in_range(rows: list[dict], seen: Seen) -> list[dict]:
        inclusive = seen.query.get("inclusive") == "true"
        oldest = _slack_key(seen.query["oldest"]) if "oldest" in seen.query else (0, 0)
        latest = _slack_key(seen.query["latest"]) if "latest" in seen.query else (10 ** 12, 0)
        return [row for row in rows
                if oldest < _slack_key(row["ts"]) < latest or inclusive and _slack_key(row["ts"]) in (oldest, latest)]

    def page(rows: list[dict], seen: Seen, head: list[dict] = ()) -> dict:
        start = int(seen.query.get("cursor", "cursor-0").removeprefix("cursor-"))
        size = min(int(seen.query.get("limit", "2")), 2)
        more = start + size < len(rows)
        return {"ok": True, "messages": [*head, *rows[start:start + size]], "has_more": more,
                "response_metadata": {"next_cursor": f"cursor-{start + size}" if more else ""}}

    def channel_history(seen: Seen) -> dict:
        if seen.query.get("channel") not in history:
            return {"ok": False, "error": "channel_not_found"}
        rows = in_range(history[seen.query["channel"]], seen)
        return page(sorted(rows, key=lambda row: _slack_key(row["ts"]), reverse=True), seen)

    def thread_replies(seen: Seen) -> dict:
        rows = threads.get((seen.query.get("channel"), seen.query.get("ts")))
        if rows is None:
            return {"ok": False, "error": "thread_not_found"}
        later = in_range(rows[1:], seen)
        return page(sorted(later, key=lambda row: _slack_key(row["ts"])), seen, head=[rows[0]])

    def user_info(seen: Seen) -> dict:
        found = users.get(seen.query.get("user"))
        return {"ok": True, "user": found} if found else {"ok": False, "error": "user_not_found"}

    guarded("conversations.history", channel_history)
    guarded("conversations.replies", thread_replies)
    guarded("users.info", user_info)
    guarded("auth.test", lambda seen: {"ok": True, "url": workspace, "team": "Acme", "user_id": "U0APP"})


SLACK_USERS = {"U0LISTED": {"id": "U0LISTED", "name": "dev.listed", "real_name": "이름 U0LISTED"},
               "U0GUEST": {"id": "U0GUEST", "name": "guest", "real_name": "이름 U0GUEST"}}
SLACK_MAIN = slack_ts("2026-12-24T09:00:00Z")


def _fill_slack(fakes: Fakes) -> None:
    replies = [slack_reply(SLACK_MAIN, "2026-12-25T09:00:00Z", "U0LISTED",
                           edited={"user": "U0LISTED", "ts": slack_ts("2026-12-26T10:00:00Z")}),
               slack_reply(SLACK_MAIN, SINCE),
               slack_reply(SLACK_MAIN, "2026-12-26T11:00:00Z"),
               slack_reply(SLACK_MAIN, "2026-12-26T11:30:00Z"),
               slack_reply(SLACK_MAIN, "2026-12-26T12:00:00Z")]
    main = slack_parent("2026-12-24T09:00:00Z", "U0LISTED", replies)
    slack_serve(
        fakes.outside,
        history={SLACK_CHANNEL: [main, slack_message("2026-12-26T11:00:00Z"), slack_message("2026-12-26T13:00:00Z"),
                                 slack_message("2026-12-26T15:00:00Z"), slack_message("2026-12-01T09:00:00Z")]},
        threads={(SLACK_CHANNEL, SLACK_MAIN): [main, *replies]}, users=SLACK_USERS)


# --- Teams (Graph) ----------------------------------------------------------------------------------------------------

TEAMS_TENANT = "11111111-1111-4111-8111-111111111111"
TEAMS_CLIENT = "22222222-2222-4222-8222-222222222222"
TEAMS_TEAM = "33333333-3333-4333-8333-333333333333"
TEAMS_CHANNEL = "19:fakechannel0001@thread.tacv2"
TEAMS_CHAT = "19:fakechat0001@thread.v2"
TEAMS_SECRET = "fake-teams-secret-0001"
TEAMS_ACCESS = "fake-teams-access-0001"
TEAMS_TOKEN_PATH = f"/{TEAMS_TENANT}/oauth2/v2.0/token"
TEAMS_LISTED = "aaaaaaaa-0000-4000-8000-00000000000a"
TEAMS_GUEST = "bbbbbbbb-0000-4000-8000-00000000000b"
TEAMS_PLACES = {"channels": f"/teams/{TEAMS_TEAM}/channels", "chats": "/chats"}


def teams_mid(moment: str) -> str:
    """The id of a message is the time it was written, in milliseconds."""
    return str((utc(moment) - utc("1970-01-01T00:00:00Z")) // timedelta(milliseconds=1))


def teams_message(moment: str, user: str | None = TEAMS_GUEST, **more) -> dict:
    """A message of a chat, or the first one of a thread without replies. `more` replaces any of its fields."""
    sender = user and {"application": None, "device": None,
                       "user": {"id": user, "displayName": f"이름 {user}", "userIdentityType": "aadUser"}}
    number = teams_mid(moment)
    return {"id": number, "replyToId": None, "messageType": "message", "createdDateTime": moment,
            "lastModifiedDateTime": moment, "lastEditedDateTime": None, "deletedDateTime": None, "subject": None,
            "from": sender, "body": {"contentType": "html", "content": f"<p>글 {number}</p>"}, "attachments": [],
            "webUrl": f"https://teams.microsoft.com/l/message/x/{number}", **more}


def teams_thread(first: dict, *replies: dict) -> dict:
    return {**first, "replies": [{**row, "replyToId": first["id"]} for row in replies]}


def _teams_changed(row: dict) -> datetime:
    return max(utc(each["lastModifiedDateTime"] or each["createdDateTime"]) for each in (row, *row.get("replies", ())))


def teams_serve(fakes: Fakes, channels: dict[str, list[dict]] | None = None,
                chats: dict[str, list[dict]] | None = None, expires_in: int = 3599) -> None:
    """What Graph and the token server answer. As documented, a channel is sorted by the last change of a whole thread,
    a chat by the time a message was written. Everything comes two at a time, the replies of a thread as well, and the
    next page at the address that is given."""
    def signed(make: Callable[[Seen], object]) -> Callable[[Seen], Answer]:
        def reply(seen: Seen) -> Answer:
            if seen.headers.get("authorization") != f"Bearer {TEAMS_ACCESS}":
                return 401, {}, {"error": {"code": "InvalidAuthenticationToken"}}
            return 200, {}, make(seen)
        return reply

    def paged(path: str, rows: list[dict], key: str = "@odata.nextLink", value: str = "value", start: int = 0) -> dict:
        query = urlencode({"$skiptoken": start + 2})
        more = {key: f"{fakes.outside.url}{path}?{query}"} if len(rows) > start + 2 else {}
        return {value: rows[start:start + 2], **more}

    def shown(path: str, row: dict) -> dict:
        """The row with its replies as $expand gives them."""
        return {**row, **paged(f"{path}/{row['id']}/replies", row.get("replies", []), "replies@odata.nextLink",
                               "replies")}

    def give(base: str, place: str, rest: str, make: Callable[[Seen], object]) -> None:
        for written in (quote(place, safe=""), place):   # as it is sent, and as Graph writes it in a next address
            fakes.outside.on("GET", f"{base}/{written}/messages{rest}", signed(make))

    def plain(row: dict) -> dict:
        return {key: value for key, value in row.items() if key != "replies"}

    def start_of(seen: Seen) -> int:
        return int(seen.query.get("$skiptoken", 0))

    for kind, places in (("channels", channels or {}), ("chats", chats or {})):
        base = TEAMS_PLACES[kind]
        for place, rows in places.items():
            path = f"{base}/{place}/messages"
            order = _teams_changed if kind == "channels" else lambda row: utc(row["createdDateTime"])
            rows = sorted(rows, key=order, reverse=True)
            if kind == "channels":
                rows = [shown(path, row) for row in rows]
            give(base, place, "", lambda seen, path=path, rows=rows: paged(path, rows, start=start_of(seen)))
            for row in places[place]:
                replies = row.get("replies", [])
                give(base, place, f"/{row['id']}", lambda seen, row=row: plain(row))
                if kind == "channels":
                    under = f"{path}/{row['id']}/replies"
                    give(base, place, f"/{row['id']}/replies", lambda seen, under=under, replies=replies: paged(
                        under, replies, start=start_of(seen)))
                for reply in replies:
                    give(base, place, f"/{row['id']}/replies/{reply['id']}", lambda seen, reply=reply: reply)
    fakes.start_login().on("POST", TEAMS_TOKEN_PATH, (200, {}, {
        "token_type": "Bearer", "expires_in": expires_in, "access_token": TEAMS_ACCESS}))


TEAMS_MAIN = teams_mid("2026-12-24T09:00:00Z")


def _fill_teams(fakes: Fakes) -> None:
    teams_serve(
        fakes,
        channels={TEAMS_CHANNEL: [
            teams_thread(teams_message("2026-12-24T09:00:00Z", TEAMS_LISTED),
                         teams_message("2026-12-25T09:00:00Z", TEAMS_LISTED, lastEditedDateTime="2026-12-26T10:00:00Z",
                                       lastModifiedDateTime="2026-12-26T10:00:00Z"),
                         teams_message(SINCE), teams_message("2026-12-26T12:00:00Z")),
            teams_message("2026-12-26T11:00:00Z"), teams_message("2026-12-26T13:00:00Z"),
            teams_message("2026-12-26T15:00:00Z"), teams_message("2026-12-01T09:00:00Z")]},
        chats={TEAMS_CHAT: [teams_message("2026-12-26T14:00:00Z", TEAMS_LISTED),
                            teams_message("2026-12-20T14:00:00Z")]})


CASES: dict[str, Case] = {
    "github": Case(
        kind="github",
        entry=lambda fakes: {"base_url": fakes.outside.url, "repo": "octo/shop", "token_env": "FAKE_GITHUB_TOKEN"},
        env={"FAKE_GITHUB_TOKEN": "fake-github-token-0001"},
        fill=_fill_github,
        build=lambda config, runtime, fakes, limits, clock: GithubAdapter(config, runtime, limits=limits, clock=clock,
                                                                           now=lambda: utc(NOW)),
        required=("repo",),
        main_id="pulls/12", listed_author="dev-listed", at_since_id="pulls/12/comments/345",
        old_edited_id="pulls/12/comments/340", second_page_id="issues/7/comments/88",
        outside_ids=("pulls", "pulls/x", "pulls/１２", "pulls/12/comments", "pulls/12/notes/1", "pulls/12/comments/345/1",
                     "issues/7/reviews/9", "issues/7/review_comments/77", "octo/other/issues/7")),
    "gitlab": Case(
        kind="gitlab",
        entry=lambda fakes: {"base_url": fakes.outside.url, "project": "group/name", "token_env": "FAKE_GITLAB_TOKEN"},
        env={"FAKE_GITLAB_TOKEN": "fake-gitlab-token-0001"},
        fill=_fill_gitlab,
        build=lambda config, runtime, fakes, limits, clock: GitlabAdapter(config, runtime, limits=limits, clock=clock,
                                                                           now=lambda: utc(NOW)),
        required=("base_url", "project", "token_env"),
        main_id="merge_requests/3", listed_author="dev-listed", at_since_id="merge_requests/3/notes/55",
        old_edited_id="merge_requests/3/notes/50", second_page_id="merge_requests/3/notes/58",
        outside_ids=("merge_requests", "merge_requests/x", "merge_requests/３", "merge_requests/3/comments/55",
                     "merge_requests/3/notes", "merge_requests/3/notes/55/1", "merge_requests/3/closes_issues",
                     "issues/4/comments/60", "issues/4/notes/x", "issues/04x", "pulls/3", "group/name/issues/4")),
    "jira": Case(
        kind="jira",
        entry=lambda fakes: {"base_url": fakes.outside.url, "project": "ORD", "user_env": "FAKE_JIRA_USER",
                             "token_env": "FAKE_JIRA_TOKEN"},
        env={"FAKE_JIRA_USER": "fake-user@example.test", "FAKE_JIRA_TOKEN": "fake-jira-token-0001"},
        fill=_fill_jira,
        build=lambda config, runtime, fakes, limits, clock: JiraCloudAdapter(config, runtime, limits=limits,
                                                                              clock=clock, now=lambda: utc(NOW)),
        required=("base_url", "project", "user_env", "token_env"),
        main_id="issues/ORD-12", listed_author="acc-dev-listed", at_since_id="issues/ORD-12/comments/10002",
        old_edited_id="issues/ORD-12/comments/10001", second_page_id="issues/ORD-16/comments/10040",
        outside_ids=("issues", "issues/ORD", "issues/ORD-", "issues/ORD-x", "issues/ORD-１２", "issues/ORD-012",
                     "issues/ORD-0", "issues/OTHER-5", "issues/ORD-12/comments", "issues/ORD-12/comment/10001",
                     "issues/ORD-12/comments/x", "issues/ORD-12/comments/010001", "issues/ORD-12/comments/10002/1",
                     "issues/ord-12", "issues/ORDER-12", "ORD-12", "browse/ORD-12", "comments/10001"),
        reads_of_a_missing_item=2),
    "slack": Case(
        kind="slack",
        entry=lambda fakes: {"channels": [SLACK_CHANNEL], "token_env": "FAKE_SLACK_TOKEN"},
        env={"FAKE_SLACK_TOKEN": SLACK_TOKEN},
        fill=_fill_slack,
        build=lambda config, runtime, fakes, limits, clock: SlackAdapter(
            config, runtime, api_base=fakes.outside.url + SLACK_API, limits=limits, clock=clock,
            now=lambda: utc(NOW)),
        required=("channels", "token_env"),
        main_id=f"channels/{SLACK_CHANNEL}/messages/{SLACK_MAIN}", listed_author="U0LISTED",
        at_since_id=f"channels/{SLACK_CHANNEL}/messages/{SLACK_MAIN}/replies/{slack_ts(SINCE)}",
        old_edited_id=f"channels/{SLACK_CHANNEL}/messages/{SLACK_MAIN}/replies/{slack_ts('2026-12-25T09:00:00Z')}",
        second_page_id=f"channels/{SLACK_CHANNEL}/messages/{slack_ts('2026-12-26T11:00:00Z')}",
        outside_ids=("channels", f"channels/{SLACK_CHANNEL}", f"channels/{SLACK_CHANNEL}/messages",
                     f"channels/{SLACK_CHANNEL}/messages/1766800000", f"channels/{SLACK_CHANNEL}/messages/x",
                     f"channels/{SLACK_CHANNEL}/messages/{SLACK_MAIN}/replies",
                     f"channels/{SLACK_CHANNEL}/messages/{SLACK_MAIN}/replies/1766800000",
                     f"channels/{SLACK_CHANNEL}/messages/{SLACK_MAIN}/replies/{SLACK_MAIN}/1",
                     f"channels/{SLACK_CHANNEL}/threads/{SLACK_MAIN}", f"messages/{SLACK_MAIN}",
                     f"channels/C0OTHER999/messages/{SLACK_MAIN}", f"channels/c0123abcd/messages/{SLACK_MAIN}",
                     f"channels/{SLACK_CHANNEL}/messages/{SLACK_MAIN.replace('.', '')}",
                     f"channels/{SLACK_CHANNEL}/messages/{SLACK_MAIN}x")),
    "teams-graph": Case(
        kind="teams",
        entry=lambda fakes: {"version": "graph-v1.0", "tenant_id": TEAMS_TENANT, "client_id": TEAMS_CLIENT,
                             "team_id": TEAMS_TEAM, "channels": [TEAMS_CHANNEL], "chats": [TEAMS_CHAT],
                             "token_env": "FAKE_TEAMS_SECRET"},
        env={"FAKE_TEAMS_SECRET": TEAMS_SECRET},
        fill=_fill_teams,
        build=lambda config, runtime, fakes, limits, clock: TeamsGraphAdapter(
            config, runtime, api_base=fakes.outside.url, login_base=fakes.start_login().url, limits=limits, clock=clock,
            now=lambda: utc(NOW)),
        required=("tenant_id", "client_id", "token_env"),
        main_id=f"channels/{TEAMS_CHANNEL}/messages/{TEAMS_MAIN}", listed_author=TEAMS_LISTED,
        at_since_id=f"channels/{TEAMS_CHANNEL}/messages/{TEAMS_MAIN}/replies/{teams_mid(SINCE)}",
        old_edited_id=f"channels/{TEAMS_CHANNEL}/messages/{TEAMS_MAIN}/replies/{teams_mid('2026-12-25T09:00:00Z')}",
        second_page_id=f"channels/{TEAMS_CHANNEL}/messages/{teams_mid('2026-12-26T11:00:00Z')}",
        outside_ids=("channels", f"channels/{TEAMS_CHANNEL}", f"channels/{TEAMS_CHANNEL}/messages",
                     f"channels/{TEAMS_CHANNEL}/messages/x", f"channels/{TEAMS_CHANNEL}/messages/１２",
                     f"channels/{TEAMS_CHANNEL}/messages/1/replies", f"channels/{TEAMS_CHANNEL}/messages/1/replies/x",
                     f"channels/{TEAMS_CHANNEL}/messages/1/replies/2/3", f"channels/{TEAMS_CHAT}/messages/1",
                     f"channels/{TEAMS_CHANNEL.upper()}/messages/1", "channels/19:other@thread.tacv2/messages/1",
                     f"chats/{TEAMS_CHANNEL}/messages/1", f"chats/{TEAMS_CHAT}/messages/1/replies/2",
                     "chats/19:other@thread.v2/messages/1", "chats/19:a_b@unq.gbl.spaces/messages/1",
                     f"teams/{TEAMS_TEAM}/channels/{TEAMS_CHANNEL}/messages/1", "messages/1")),
}


def http_cases() -> list[Case]:
    return [case for case in CASES.values() if case.over_http]


each_case = pytest.mark.parametrize("case", CASES.values(), ids=CASES.keys())
each_http_case = pytest.mark.parametrize("case", http_cases(),
                                         ids=[name for name, case in CASES.items() if case.over_http])
