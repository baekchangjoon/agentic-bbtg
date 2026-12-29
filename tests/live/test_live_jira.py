"""REQ-310: the `jira` store reads a real Jira Cloud site, whose project holds fixtures made for this (read only).

Where to read comes from the environment: BBTG_JIRA_URL (the address of the site), BBTG_JIRA_PROJECT (the key of the
project), BBTG_JIRA_USER (the e-mail of the account) and BBTG_JIRA_TOKEN (its API token, which may read the project).
The project must hold at least: two tickets, each with at least one comment of a person; one ticket without a
description; the texts written at different times (some minutes apart, so that the middle one splits them); and an
author with some of the texts and another with the rest, or the one account only (the test of the listed authors then
has nothing to leave out and says so).

Every item is compared, field by field, with what a plain GET of the same service gives (tests/live/plain.py): the
titles, the names of the authors and the numbers of the comments are read from those answers, not written here."""
from __future__ import annotations

import os
from datetime import timedelta, timezone
from pathlib import Path

import pytest

from harness.context_store.adapter import StoreConfig, StoreRuntime
from harness.context_store.adapters._http import OutsideError
from harness.context_store.adapters.jira import JiraCloudAdapter
from tests.live.plain import jira_get, moment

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
    return JiraCloudAdapter(config, StoreRuntime(workdir=tmp_path, state_dir=tmp_path, run_id="live"))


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
        data = plain(f"{API}/issue/{item_id.removeprefix('issues/')}/comment", startAt=str(start), maxResults="100", orderBy="created")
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
    position = 0
    for text in text_nodes(document):
        position = item.raw.find(text, position)
        assert position >= 0, "a text of the document is not in raw, in order"
        position += len(text)
    assert bool(text_nodes(document)) or item.raw == ""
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
    for item_id in tickets:
        comments = plain_comments(item_id)
        assert comments, f"the ticket {item_id.split('/')[1]} needs a comment"
        listed = store.list(f"in:{item_id}")
        assert sorted(each.id for each in listed) == sorted([item_id, *comments])
        for summary in listed:
            row = before[summary.id]
            assert summary.kind == ("comment" if "/comments/" in summary.id else "ticket")
            person = row["author"] if "/comments/" in summary.id else row["fields"]["creator"]
            assert summary.author == person["accountId"]
            assert moment(summary.written_at) == written(row)
            check_item(store.read(summary.id), summary.id, row)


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


def listed_expectation(item_id: str, row: dict, named: str) -> bool:
    """Whether the policy that lists `named` calls the text an answer author's: the author, and whoever edited it last
    when that is another, must be listed, and an app is never."""
    person = row["author"] if "/comments/" in item_id else row["fields"]["creator"]
    if person.get("accountType") == "app" or person["accountId"] != named:
        return False
    if "/comments/" not in item_id:
        return True
    editor = row.get("updateAuthor")
    if isinstance(editor, dict) and editor.get("accountId"):
        return editor["accountId"] == named and editor.get("accountType") != "app"
    return written(row) == moment(row["updated"])   # an edited comment without a known editor is not listed


def test_req310_the_author_is_listed_when_the_policy_names_the_account(tmp_path):
    everything = plain_everything()
    authors = sorted({(row["author"] if "/comments/" in key else row["fields"]["creator"])["accountId"]
                      for key, row in everything.items()})
    named = authors[0]
    store = make_store(tmp_path, answer_authors=[named])
    listed = {}
    for item_id in plain_tickets():
        listed.update({each.id: each.author_listed for each in store.list(f"in:{item_id}")})
    assert set(listed) == set(everything)
    for item_id, answer in listed.items():
        assert answer is listed_expectation(item_id, everything[item_id], named), item_id
    assert any(listed.values())
    if len(authors) > 1:
        assert not all(listed.values()), "the texts of the other authors are not marked"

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
