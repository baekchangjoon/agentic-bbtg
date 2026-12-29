"""REQ-270: the `gitlab` store reads a real GitLab 16.11.10, whose project holds fixtures made for this (read only).

Every item is compared, field by field, with what a plain GET of the same service gives (tests/live/plain.py)."""
from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest

from harness.context_store.adapter import StoreConfig, StoreRuntime
from harness.context_store.adapters.gitlab import GitlabAdapter
from tests.live.plain import gitlab_get_all, gitlab_token_is_set, moment

BASE_URL = "https://gitlab.example.com"
PROJECT = "example/fixtures"
API = "/projects/example%2Ffixtures"
WORDS = {"merge_requests": "merge_request", "issues": "issue"}


@pytest.fixture(autouse=True)
def _the_token_is_given():
    if not gitlab_token_is_set():
        pytest.fail("BBTG_GITLAB_TOKEN is not set: these tests read a real GitLab and cannot run without its token "
                    "(BBTG_LIVE=1 asks for them)")


def make_store(tmp_path: Path, **options) -> GitlabAdapter:
    config = StoreConfig(name="live-gitlab", kind="gitlab", version="v4", access="read_only", service=None,
                         options={"base_url": BASE_URL, "project": PROJECT, "token_env": "BBTG_GITLAB_TOKEN",
                                  **options})
    return GitlabAdapter(config, StoreRuntime(workdir=tmp_path, state_dir=tmp_path, run_id="live"))


def plain(path: str, **query: str):
    return gitlab_get_all(BASE_URL, API + path, **query)


def plain_bodies() -> dict[str, dict]:
    """The merge requests and issues of the project, by id, as the service gives them."""
    return {f"{word}/{row['iid']}": row for word in WORDS for row in plain(f"/{word}", state="all", scope="all")}


def plain_notes(body_id: str) -> dict[str, dict]:
    rows = plain(f"/{body_id}/notes", sort="asc", order_by="created_at")
    return {f"{body_id}/notes/{row['id']}": row for row in rows}


def plain_everything() -> dict[str, dict]:
    found = {}
    for body_id, row in plain_bodies().items():
        found[body_id] = row
        found.update(plain_notes(body_id))
    return found


def kind_of(item_id: str, row: dict) -> str:
    if "/notes/" in item_id:
        return "system_note" if row["system"] else "comment"
    return WORDS[item_id.split("/")[0]]


def check_item(item, item_id: str, row: dict) -> None:
    """The item the store gives, against the row of the plain answer."""
    is_note = "/notes/" in item_id
    assert item.id == item_id
    assert item.kind == kind_of(item_id, row)
    assert item.author == row["author"]["username"]
    assert moment(item.written_at) == moment(row["created_at"])
    assert item.raw == (row["body"] if is_note else row["description"] or "")
    assert moment(item.revision) == moment(row["updated_at"])
    if is_note:
        assert item.links == [{"rel": "parent", "id": item_id.split("/notes/")[0]}]
        edited = moment(row["updated_at"]) != moment(row["created_at"])
        assert (item.attributes["edited_at"] is not None) == edited
    else:
        assert item.title == row["title"]
        assert item.attributes["state"] == row["state"]
        assert item.attributes.get("labels", []) == row["labels"]
        assert item.attributes["url"] == row["web_url"]
    assert item.attributes["author_name"] == row["author"]["name"]


def test_req270_the_gitlab_fixtures_are_read(tmp_path):
    store = make_store(tmp_path)
    everything = plain_everything()
    updated_before = {key: row["updated_at"] for key, row in plain_bodies().items()}
    assert {"issues/1", "issues/2", "merge_requests/1", "merge_requests/2"} <= set(everything)

    for body_id, notes_count in (("issues/1", 4), ("merge_requests/1", 5)):
        listed = store.list(f"in:{body_id}")
        assert sorted(each.id for each in listed) == sorted([body_id, *plain_notes(body_id)])
        assert len(listed) == 1 + notes_count
        for summary in listed:
            row = everything[summary.id]
            assert summary.kind == kind_of(summary.id, row)
            assert summary.author == row["author"]["username"]
            assert moment(summary.written_at) == moment(row["created_at"])
            check_item(store.read(summary.id), summary.id, row)

    kinds = {each.kind for each in store.list("in:merge_requests/1") + store.list("in:issues/1")}
    assert "system_note" in kinds
    assert "comment" in kinds

    assert {key: row["updated_at"] for key, row in plain_bodies().items()} == updated_before


def test_req270_since_lists_every_body_and_note_from_that_moment(tmp_path):
    store = make_store(tmp_path)
    everything = plain_everything()
    oldest = min(moment(row["created_at"]) for row in everything.values())
    everyone = store.list(f"since:{(oldest - timedelta(minutes=1)).isoformat()}")
    assert sorted(each.id for each in everyone) == sorted(everything)

    notes = sorted((key for key in everything if "/notes/" in key),
                   key=lambda key: moment(everything[key]["created_at"]))
    chosen = notes[len(notes) // 2]
    start = moment(everything[chosen]["created_at"])
    expected = {key for key, row in everything.items() if moment(row["created_at"]) >= start}
    later = {each.id for each in store.list(f"since:{start.isoformat()}")}
    assert chosen in later
    assert later == expected
    assert later != set(everything)   # older ones are left out


def test_req270_a_merge_request_refers_to_the_issue_it_closes(tmp_path):
    store = make_store(tmp_path)
    project_id = plain("")["id"]
    closed = {f"issues/{row['iid']}" for row in plain("/merge_requests/1/closes_issues")
              if row["project_id"] == project_id}
    assert "issues/1" in closed
    links = store.read("merge_requests/1").links
    assert {link["id"] for link in links if link["rel"] == "refers_to"} == closed
    assert not [link for link in store.read("issues/1").links if link["rel"] == "refers_to"]


def test_req270_the_addresses_follow_item_urls(tmp_path):
    everything = plain_everything()
    with_urls = make_store(tmp_path)
    for item_id in ("issues/1", "merge_requests/1"):
        row = everything[item_id]
        assert with_urls.read(item_id).attributes["url"] == row["web_url"]
        for note_id in plain_notes(item_id):
            note = with_urls.read(note_id)
            assert note.attributes["url"] == f"{row['web_url']}#note_{note_id.rpartition('/')[2]}"
    without = make_store(tmp_path, item_urls=False)
    assert "url" not in without.read("issues/1").attributes
    assert "url" not in without.read(next(iter(plain_notes("issues/1")))).attributes


def test_req270_the_author_is_listed_when_the_policy_names_it(tmp_path):
    everything = plain_everything()
    people = sorted({row["author"]["username"] for row in everything.values() if not row.get("system")})
    named = people[0]
    store = make_store(tmp_path, answer_authors=[named])
    listed = {each.id: each.author_listed for each in store.list("in:merge_requests/1") + store.list("in:issues/1")}
    assert listed
    for item_id, answer in listed.items():
        row = everything[item_id]
        expected = (not row.get("system", False)) and row["author"]["username"] == named
        assert answer is expected, item_id
    assert any(listed.values())
    assert any(not answer for item_id, answer in listed.items() if everything[item_id].get("system"))
    assert store.read("merge_requests/1").author_listed is listed["merge_requests/1"]


@pytest.mark.parametrize("item_id", ["merge_requests/1/comments/1", "issues/1/notes", "pulls/1", "merge_requests/x",
                                     "merge_requests/1/closes_issues", "group/name/issues/1"])
def test_req270_an_id_outside_the_grammar_is_refused(tmp_path, item_id):
    with pytest.raises(ValueError):
        make_store(tmp_path).read(item_id)
