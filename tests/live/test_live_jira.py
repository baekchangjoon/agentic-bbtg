"""REQ-310: the `jira` store reads a real Jira Cloud site, whose project holds fixtures made for this (read only).

Where to read comes from the environment: BBTG_JIRA_URL (the address of the site), BBTG_JIRA_PROJECT (the key of the
project), BBTG_JIRA_USER (the e-mail of the account) and BBTG_JIRA_TOKEN (its API token, which may read the project).
The project must hold at least: two tickets with a comment each (of a person), and one ticket with no comment at all;
one ticket without a description; the texts written at different times (some minutes apart, so that the middle one
splits them); an author with some of the texts and another with the rest, or the one account only (the test of the
listed authors then has nothing to leave out and says so); and a comment written more than 24 hours after its ticket
was created and after every other text of that ticket (the adapter searches from 24 hours before `since:`, so that
only such a comment shows whether the search finds a ticket by what a comment did to its `updated`).

Every item is compared, field by field, with what a plain GET of the same service gives (tests/live/plain.py): the
titles, the names of the authors and the numbers of the comments are read from those answers, not written here."""
from __future__ import annotations

import os
import dataclasses
from datetime import timedelta, timezone
from pathlib import Path

import pytest

from harness.context_store.adapter import StoreConfig, StoreRuntime
from harness.context_store.adapters._http import OutsideError
from harness.context_store.adapters.jira import JiraCloudAdapter
from tests.live.plain import jira_get, moment, without_addresses

API = "/rest/api/3"
FIELDS = "summary,description,creator,created,updated,status,labels,attachment"
NAMES = ("BBTG_JIRA_URL", "BBTG_JIRA_PROJECT", "BBTG_JIRA_USER", "BBTG_JIRA_TOKEN")


def where() -> tuple[str, str]:
    """The address and the project, from the environment. A message names the variable, never the value."""
    for name in NAMES:
        if not os.environ.get(name, "").strip():
            pytest.fail(f"{name} is not set: these tests read a real Jira Cloud site and need to be told where and "
                        "with which account (BBTG_LIVE=1 asks for them)")
    return os.environ["BBTG_JIRA_URL"].strip().rstrip("/"), os.environ["BBTG_JIRA_PROJECT"].strip()


@pytest.fixture(autouse=True)
def _the_place_and_the_account_are_given():
    where()   # fails with the name of what is missing


def make_store(tmp_path: Path, token_env: str = "BBTG_JIRA_TOKEN", **options) -> JiraCloudAdapter:
    base_url, project = where()
    config = StoreConfig(name="live-jira", kind="jira", version="cloud-3", access="read_only", service=None,
                         options={"base_url": base_url, "project": project, "user_env": "BBTG_JIRA_USER",
                                  "token_env": token_env, **options})
    store = JiraCloudAdapter(config, StoreRuntime(workdir=tmp_path, state_dir=tmp_path, run_id="live"))
    get = store._http.get

    def get_without_addresses(*args, **more):
        """pytest prints the row that the adapter could not understand: no address of a person may be in it."""
        reply = get(*args, **more)
        return dataclasses.replace(reply, data=without_addresses(reply.data))

    store._http.get = get_without_addresses
    return store


def plain(path: str, **query: str) -> dict:
    return jira_get(where()[0], path, **query)


def plain_tickets() -> dict[str, dict]:
    """The tickets of the project by item id, as the service gives them."""
    _, project = where()
    found, query = {}, {"jql": f'project = "{project}" ORDER BY created ASC', "fields": FIELDS, "maxResults": "100"}
    while True:
        data = plain(f"{API}/search/jql", **query)
        found.update({f"issues/{row['key']}": row for row in data["issues"]})
        if data.get("isLast", True) or not data.get("nextPageToken"):
            return found
        query = {**query, "nextPageToken": data["nextPageToken"]}


def plain_comments(item_id: str) -> dict[str, dict]:
    found, start = {}, 0
    while True:
        data = plain(f"{API}/issue/{item_id.removeprefix('issues/')}/comment",
                     startAt=str(start), maxResults="100", orderBy="created")
        found.update({f"{item_id}/comments/{row['id']}": row for row in data["comments"]})
        start += len(data["comments"])
        if not data["comments"] or start >= data["total"]:
            return found


def plain_everything() -> dict[str, dict]:
    found = {}
    for item_id, row in plain_tickets().items():
        found[item_id] = row
        found.update(plain_comments(item_id))
    return found


def written(row: dict):
    return moment(row["fields"]["created"] if "fields" in row else row["created"])


def text_nodes(node) -> list[str]:
    """The `text` of every text node of an ADF document, in the order of the document."""
    if isinstance(node, list):
        return [text for each in node for text in text_nodes(each)]
    if not isinstance(node, dict):
        return []
    own = [node["text"]] if node.get("type") == "text" and isinstance(node.get("text"), str) else []
    return own + text_nodes(node.get("content"))


def squeezed(text: str) -> str:
    """Whitespace of any kind and length is one space: the adapter sets blocks on lines, the document does not."""
    return " ".join(text.split())


def check_item(item, item_id: str, row: dict) -> None:
    """The item the store gives, against the row of the plain answer."""
    base_url, _ = where()
    is_comment = "/comments/" in item_id
    fields = row if is_comment else row["fields"]
    person = row["author"] if is_comment else fields["creator"]
    assert item.id == item_id
    assert item.kind == ("comment" if is_comment else "ticket")
    assert item.author == person["accountId"]
    assert item.attributes["author_name"] == person["displayName"]
    assert moment(item.written_at) == moment(fields["created"])
    assert moment(item.revision) == moment(fields["updated"])
    document = row["body"] if is_comment else fields["description"]
    raw, position = squeezed(item.raw), 0
    for text in filter(None, map(squeezed, text_nodes(document))):
        position = raw.find(text, position)
        assert position >= 0, "a text of the document is not in raw, in order"
        position += len(text)
    if not document or not document.get("content"):
        assert item.raw == ""
    if is_comment:
        assert item.title is None
        assert item.links == [{"rel": "parent", "id": item_id.split("/comments/")[0]}]
        edited = moment(fields["updated"]) != moment(fields["created"])
        assert (item.attributes["edited_at"] is not None) == edited
        if edited:
            assert moment(item.attributes["edited_at"]) == moment(fields["updated"])
        assert item.attributes["url"] == f"{base_url}/browse/{item_id.split('/')[1]}?focusedCommentId={row['id']}"
    else:
        assert item.title == fields["summary"]
        assert item.links == []
        assert item.attributes["edited_at"] is None
        assert item.attributes["state"] == fields["status"]["name"]
        assert item.attributes.get("labels", []) == fields["labels"]
        assert item.attributes["url"] == f"{base_url}/browse/{row['key']}"


def test_req310_the_jira_fixtures_are_read(tmp_path):
    store = make_store(tmp_path)
    tickets = plain_tickets()
    assert len(tickets) >= 2
    before = plain_everything()
    assert any(not text_nodes(row["fields"]["description"]) for row in tickets.values()), \
        "the project needs a ticket without a description"
    commented = 0
    for item_id in tickets:
        comments = plain_comments(item_id)
        commented += bool(comments)
        listed = store.list(f"in:{item_id}")
        assert sorted(each.id for each in listed) == sorted([item_id, *comments])
        for summary in listed:
            row = before[summary.id]
            assert summary.kind == ("comment" if "/comments/" in summary.id else "ticket")
            person = row["author"] if "/comments/" in summary.id else row["fields"]["creator"]
            assert summary.author == person["accountId"]
            assert moment(summary.written_at) == written(row)
            check_item(store.read(summary.id), summary.id, row)
    without = [item_id for item_id in tickets if not plain_comments(item_id)]
    assert commented >= 2, "the project needs two tickets with a comment"
    assert without, "the project needs a ticket without a comment"
    for item_id in without:
        assert [each.id for each in store.list(f"in:{item_id}")] == [item_id]


def test_req310_since_lists_every_ticket_and_comment_from_that_moment(tmp_path):
    store = make_store(tmp_path)
    everything = plain_everything()
    oldest = min(written(row) for row in everything.values())
    everyone = store.list(f"since:{(oldest - timedelta(minutes=1)).astimezone(timezone.utc).isoformat()}")
    assert sorted(each.id for each in everyone) == sorted(everything)

    comments = sorted((key for key in everything if "/comments/" in key), key=lambda key: written(everything[key]))
    chosen = comments[len(comments) // 2]
    start = written(everything[chosen])
    expected = {key for key, row in everything.items() if written(row) >= start}
    later = {each.id for each in store.list(f"since:{start.astimezone(timezone.utc).isoformat()}")}
    assert chosen in later
    assert later == expected
    assert later != set(everything), "texts written before the middle one are left out"


def test_req310_a_comment_that_moved_its_ticket_is_found_by_since(tmp_path):
    everything = plain_everything()
    late = None
    for item_id, ticket in plain_tickets().items():
        comments = {key: row for key, row in everything.items() if key.startswith(f"{item_id}/comments/")}
        for key, row in comments.items():
            assert moment(ticket["fields"]["updated"]) >= written(row) - timedelta(seconds=1), \
                f"{item_id.split('/')[1]} is older than its comment {key.rpartition('/')[2]}: `updated` did not move"
            others = [written(ticket), *(written(other) for name, other in comments.items() if name != key)]
            if written(row) > max(others) and written(row) - written(ticket) > timedelta(hours=24):
                late = key
    assert late is not None, ("the project needs a comment written more than 24 hours after its ticket was created "
                              "and after every other text of that ticket")
    since = (written(everything[late]) - timedelta(seconds=1)).astimezone(timezone.utc).isoformat()
    assert late in {each.id for each in make_store(tmp_path).list(f"since:{since}")}


def unedited(item_id: str, row: dict) -> bool:
    """A ticket has no edit of its text that the store knows; a comment is unedited when it was never updated."""
    return "/comments/" not in item_id or moment(row["updated"]) == moment(row["created"])


def author_of(item_id: str, row: dict) -> dict:
    return row["author"] if "/comments/" in item_id else row["fields"]["creator"]


def test_req310_the_author_is_listed_when_the_policy_names_the_account(tmp_path):
    everything = plain_everything()
    authors = sorted({author_of(key, row)["accountId"] for key, row in everything.items()})
    named = next(author for author in authors if any(
        author_of(key, row)["accountId"] == author and author_of(key, row).get("accountType") != "app"
        and unedited(key, row) for key, row in everything.items()))
    store = make_store(tmp_path, answer_authors=[named])
    listed = {}
    for item_id in plain_tickets():
        listed.update({each.id: each.author_listed for each in store.list(f"in:{item_id}")})
    assert set(listed) == set(everything)
    judged = {True: 0, False: 0}
    for item_id, answer in listed.items():
        row, person = everything[item_id], author_of(item_id, everything[item_id])
        if person.get("accountType") == "app" or not unedited(item_id, row):
            continue   # what an app, or a person's edit of a text, makes of it is the adapter's rule, not judged here
        assert answer is (person["accountId"] == named), item_id
        judged[answer] += 1
    assert judged[True], "an unedited text of the named person is marked"
    if len(authors) > 1:
        assert judged[False], "an unedited text of another person is not marked"

    nobody = make_store(tmp_path, answer_authors=["no-such-account-0000000000"])
    marks = [each.author_listed for item_id in plain_tickets() for each in nobody.list(f"in:{item_id}")]
    assert marks
    assert not any(marks)


def test_req310_a_wrong_token_is_an_error_never_an_empty_listing_or_no_such_item(tmp_path, monkeypatch):
    monkeypatch.setenv("BBTG_JIRA_WRONG_TOKEN", "dummy-wrong-jira-token-5b1d7e")
    store = make_store(tmp_path, token_env="BBTG_JIRA_WRONG_TOKEN")
    key = next(iter(plain_tickets()))
    for ask in (lambda: store.list("since:2000-01-01T00:00:00Z"), lambda: store.list(f"in:{key}"),
                lambda: store.read(key)):
        with pytest.raises(OutsideError):   # NoSuchItem is no OutsideError: "no such item" would fail this
            ask()


def test_req310_a_missing_ticket_is_no_such_item_and_a_key_of_another_project_is_not_asked(tmp_path, monkeypatch):
    _, project = where()
    store = make_store(tmp_path)
    missing = f"issues/{project}-999999999"
    for ask in (lambda: store.read(missing), lambda: store.list(f"in:{missing}")):
        with pytest.raises(FileNotFoundError, match="라는 항목이 없다"):
            ask()

    asked = []
    original = store._http.request
    monkeypatch.setattr(store._http, "request", lambda *args, **more: asked.append(args) or original(*args, **more))
    other = "QQQQ" if project != "QQQQ" else "QQQR"
    for ask in (lambda: store.read(f"issues/{other}-1"), lambda: store.list(f"in:issues/{other}-1"),
                lambda: store.read(f"issues/{other}-1/comments/1")):
        with pytest.raises(ValueError):
            ask()
    assert asked == []


def test_req310_reading_changed_nothing_at_the_site(tmp_path):
    store = make_store(tmp_path)
    before = plain_everything()
    for summary in store.list("since:2000-01-01T00:00:00Z"):
        store.read(summary.id)
    assert plain_everything() == before
