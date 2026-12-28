"""The `folder` store: a read-only folder of documents on the host."""
import json
import os

import pytest

from harness.context import AgentRef
from harness.policy import load_policy, refuse_unsafe_stores
from harness.runtime.fake import FakeRuntime
from harness.tools.executor import build_executor
from tests.harness.conftest import REPO_ROOT, write_policy

MAIN = AgentRef("main", None, 0)


@pytest.fixture
def docs(tmp_path):
    folder = tmp_path / "docs"
    folder.mkdir()
    return folder


def folder_store(docs, name="docs", **extra):
    return {"name": name, "kind": "folder", "location": str(docs), "access": "read_only", **extra}


@pytest.fixture
def make_executor(make_ctx, project_root):
    def factory(docs, **extra):
        write_policy(project_root, context={"stores": [folder_store(docs, **extra)]})
        return build_executor(make_ctx(), MAIN, FakeRuntime([]))
    return factory


def load(project_root, make_ctx, store):
    write_policy(project_root, context={"stores": [store]})
    return load_policy(project_root / "policy/policy.yaml", make_ctx())


# --- REQ-192 (second criterion, folder) / config ------------------------------------------------------------------

def test_req192_read_write_on_a_folder_store_is_refused_at_load(project_root, make_ctx, docs):
    with pytest.raises(ValueError, match="docs"):
        load(project_root, make_ctx, folder_store(docs, access="read_write"))


@pytest.mark.parametrize("location", ["relative/docs", "~/docs", "file:///tmp/docs", ""])
def test_req192_a_location_that_is_not_an_absolute_path_is_refused_without_being_shown(project_root, make_ctx,
                                                                                      location):
    with pytest.raises(ValueError, match="location") as refused:
        load(project_root, make_ctx, {"name": "docs", "kind": "folder", "location": location, "access": "read_only"})
    if location:
        assert location not in str(refused.value)


def test_req192_a_location_that_is_not_an_existing_folder_is_refused_without_being_shown(project_root, make_ctx,
                                                                                         tmp_path):
    missing = tmp_path / "no-such-folder-xyz"
    with pytest.raises(ValueError, match="location") as refused:
        load(project_root, make_ctx, folder_store(missing))
    assert str(missing) not in str(refused.value)
    afile = tmp_path / "a-file"
    afile.write_text("x")
    with pytest.raises(ValueError, match="location") as refused:
        load(project_root, make_ctx, folder_store(afile))
    assert str(afile) not in str(refused.value)


def test_req192_a_folder_store_needs_a_location_and_takes_no_other_key(project_root, make_ctx, docs):
    with pytest.raises(ValueError, match="location"):
        load(project_root, make_ctx, {"name": "docs", "kind": "folder", "access": "read_only"})
    with pytest.raises(ValueError, match="mode"):
        load(project_root, make_ctx, folder_store(docs, mode="x"))


def test_req192_context_write_to_a_folder_store_is_refused_and_changes_nothing(make_executor, docs):
    (docs / "a.md").write_text("one")
    executor = make_executor(docs)
    answer = executor.call("context_write", {"store": "docs", "kind": "note", "data": {}})
    assert answer["ok"] is False
    assert sorted(path.name for path in docs.iterdir()) == ["a.md"] and (docs / "a.md").read_text() == "one"


# --- REQ-243 (fourth criterion, folder) -----------------------------------------------------------------------------

def test_req243_a_folder_over_the_working_folder_the_policy_folder_or_harness_code_is_refused(
        project_root, make_ctx, workdir):
    inside = workdir / "docs"
    inside.mkdir()
    for place in (workdir, inside, project_root / "policy", REPO_ROOT / "harness"):
        write_policy(project_root, context={"stores": [folder_store(place)]})
        ctx = make_ctx()
        with pytest.raises(ValueError, match="docs"):
            refuse_unsafe_stores(load_policy(project_root / "policy/policy.yaml", ctx), ctx)


def test_req243_a_folder_that_holds_the_docker_socket_is_refused(project_root, make_ctx, tmp_path, docs, monkeypatch):
    socket_folder = tmp_path / "docker-run"
    socket_folder.mkdir()
    monkeypatch.setenv("DOCKER_HOST", f"unix://{socket_folder}/docker.sock")
    write_policy(project_root, context={"stores": [folder_store(tmp_path)]})
    ctx = make_ctx()
    with pytest.raises(ValueError, match="Docker socket"):
        refuse_unsafe_stores(load_policy(project_root / "policy/policy.yaml", ctx), ctx)


# --- REQ-244 / REQ-245 -----------------------------------------------------------------------------------------------

def test_req244_the_main_agent_lists_and_reads_a_document(make_executor, docs):
    (docs / "design.md").write_text("POST /orders answers 201.", encoding="utf-8")
    executor = make_executor(docs)

    listed = executor.call("context_list", {"store": "docs"})
    read = executor.call("context_read", {"store": "docs", "id": "design.md"})

    assert listed["ok"] is True
    assert [(item["id"], item["kind"], item["title"]) for item in listed["items"]] == [
        ("design.md", "document", "design.md")]
    assert read["ok"] is True and read["text"] == "POST /orders answers 201." and "data" not in read


def test_req244_stores_describes_the_folder_store_without_its_location(make_executor, docs):
    executor = make_executor(docs)
    answer = executor.call("context_stores", {})
    [store] = [found for found in answer["stores"] if found["name"] == "docs"]
    assert store["item_kinds"] == ["document"] and store["write_formats"] == []
    assert "glob" in store["query_help"]
    assert str(docs) not in json.dumps(answer, ensure_ascii=False)


def test_req245_a_glob_picks_the_documents_and_star_does_not_cross_a_folder(make_executor, docs):
    (docs / "a.md").write_text("a")
    (docs / "b.txt").write_text("b")
    (docs / "sub").mkdir()
    (docs / "sub" / "c.md").write_text("c")
    (docs / "sub" / "deep").mkdir()
    (docs / "sub" / "deep" / "d.md").write_text("d")
    executor = make_executor(docs)

    def ids(query):
        answer = executor.call("context_list", {"store": "docs", "query": query})
        assert answer["ok"] is True, answer
        return sorted(item["id"] for item in answer["items"])

    assert ids("**/*.md") == ["a.md", "sub/c.md", "sub/deep/d.md"]
    assert ids("*.md") == ["a.md"]
    assert ids("sub/*") == ["sub/c.md"]
    assert ids("**/*") == ["a.md", "b.txt", "sub/c.md", "sub/deep/d.md"]
    answer = executor.call("context_list", {"store": "docs"})
    assert len(answer["items"]) == 4   # the default is everything


def test_req245_a_too_long_query_is_refused(make_executor, docs):
    executor = make_executor(docs)
    answer = executor.call("context_list", {"store": "docs", "query": "a/" * 100})
    assert answer["ok"] is False


def test_req245_a_folder_of_250_documents_comes_in_pages_of_at_most_100(make_executor, docs):
    for number in range(250):
        (docs / f"doc-{number:03}.md").write_text(str(number))
    executor = make_executor(docs)
    seen, cursor = [], None
    for _ in range(5):
        args = {"store": "docs"} if cursor is None else {"store": "docs", "cursor": cursor}
        page = executor.call("context_list", args)
        assert page["ok"] is True and len(page["items"]) <= 100
        seen += [item["id"] for item in page["items"]]
        cursor = page.get("next_cursor")
        if cursor is None:
            break
    assert len(seen) == 250 and len(set(seen)) == 250


def _nest(docs, depth):
    folder = docs
    for _ in range(depth):
        folder = folder / "d"
    folder.mkdir(parents=True)
    (folder / "leaf.md").write_text("x")


def test_req245_a_folder_nested_deeper_than_the_limit_is_an_error_not_a_partial_listing(make_executor, docs):
    _nest(docs, 40)
    answer = make_executor(docs).call("context_list", {"store": "docs"})
    assert answer["ok"] is False and "deeper than 32" in answer["error"]
    assert str(docs) not in answer["error"]


def test_req245_a_folder_nested_exactly_at_the_limit_still_lists(make_executor, docs):
    _nest(docs, 32)
    answer = make_executor(docs).call("context_list", {"store": "docs"})
    assert answer["ok"] is True and len(answer["items"]) == 1


def test_req245_a_folder_of_more_than_10000_files_is_an_error_not_a_partial_listing(make_executor, docs):
    for number in range(10_001):
        (docs / f"f{number}").write_bytes(b"")
    answer = make_executor(docs).call("context_list", {"store": "docs"})
    assert answer["ok"] is False and "more than 10000 files" in answer["error"]


def test_req245_a_folder_of_exactly_10000_files_still_lists(make_executor, docs):
    for number in range(10_000):
        (docs / f"f{number}").write_bytes(b"")
    answer = make_executor(docs).call("context_list", {"store": "docs"})
    assert answer["ok"] is True and len(answer["items"]) == 100 and answer["next_cursor"]


def test_req245_a_subfolder_that_cannot_be_opened_is_an_error_not_a_missing_subtree(make_executor, docs):
    (docs / "ok.md").write_text("x")
    locked = docs / "locked"
    locked.mkdir()
    (locked / "hidden.md").write_text("x")
    locked.chmod(0)
    try:
        if os.access(locked, os.R_OK):
            pytest.skip("permissions are not enforced here")
        answer = make_executor(docs).call("context_list", {"store": "docs"})
    finally:
        locked.chmod(0o755)
    assert answer["ok"] is False


# --- REQ-195 ------------------------------------------------------------------------------------------------------------

def test_req195_a_link_is_neither_listed_nor_read_and_a_folder_link_is_not_walked(make_executor, docs, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.md").write_text("OUTSIDE-SECRET")
    (docs / "real.md").write_text("real")
    os.symlink(outside / "secret.md", docs / "link.md")
    os.symlink(outside, docs / "linked-folder")
    executor = make_executor(docs)

    listed = executor.call("context_list", {"store": "docs"})
    assert [item["id"] for item in listed["items"]] == ["real.md"]
    for item_id in ("link.md", "linked-folder/secret.md"):
        answer = executor.call("context_read", {"store": "docs", "id": item_id})
        assert answer["ok"] is False and "OUTSIDE-SECRET" not in json.dumps(answer, ensure_ascii=False)


@pytest.mark.parametrize("item_id", ["../x", "/etc/passwd", "a//b", ".git/config", ".git./config", ".GIT/config",
                                     "a\x00b", "a\nb"])
def test_req195_ids_that_leave_the_folder_or_name_git_are_refused(make_executor, docs, tmp_path, item_id):
    (tmp_path / "x").write_text("OUTSIDE")
    (docs / ".git").mkdir()
    (docs / ".git" / "config").write_text("GITCONFIG")
    executor = make_executor(docs)
    answer = executor.call("context_read", {"store": "docs", "id": item_id})
    assert answer["ok"] is False
    assert "OUTSIDE" not in json.dumps(answer) and "GITCONFIG" not in json.dumps(answer)


def test_req195_hidden_names_and_git_folders_are_not_listed(make_executor, docs):
    (docs / "a.md").write_text("a")
    (docs / ".DS_Store").write_text("x")
    (docs / ".hidden").mkdir()
    (docs / ".hidden" / "b.md").write_text("b")
    (docs / ".git").mkdir()
    (docs / ".git" / "config").write_text("c")
    (docs / "sub").mkdir()
    (docs / "sub" / ".secret.md").write_text("s")
    executor = make_executor(docs)
    listed = executor.call("context_list", {"store": "docs"})
    assert [item["id"] for item in listed["items"]] == ["a.md"]
    for hidden in (".DS_Store", ".hidden/b.md", "sub/.secret.md"):   # not listed, so not read either
        assert executor.call("context_read", {"store": "docs", "id": hidden})["ok"] is False


def test_req195_the_location_itself_walked_through_a_link_is_the_place_the_link_ended_at(
        project_root, make_ctx, tmp_path, docs):
    (docs / "a.md").write_text("a")
    link = tmp_path / "docs-link"
    os.symlink(docs, link)
    policy = load(project_root, make_ctx, folder_store(link))
    assert policy.context.store("docs").options["location"] == str(docs.resolve())


# --- REQ-196 ------------------------------------------------------------------------------------------------------------

def test_req196_a_document_comes_with_no_author_and_no_time_and_its_text_as_it_is(make_executor, docs):
    body = "# 설계\n\nPOST /orders"
    (docs / "design.md").write_text(body, encoding="utf-8")
    executor = make_executor(docs)

    read = executor.call("context_read", {"store": "docs", "id": "design.md"})

    assert read["ok"] is True
    assert read["author"] is None and read["written_at"] is None
    assert read["kind"] == "document" and read["title"] == "design.md"
    assert read["text"] == body and "data" not in read
    assert read["trust"] == "data" and read["truncated"] is False
    assert read["source"]["adapter"] == "folder" and read["source"]["revision"] is None
    assert read["store"] == "docs" and read["id"] == "design.md"


def test_req196_a_file_that_is_not_utf8_is_listed_and_read_with_replacement_characters(make_executor, docs):
    (docs / "blob.bin").write_bytes(b"ab\xff\xfecd")
    executor = make_executor(docs)
    assert [item["id"] for item in executor.call("context_list", {"store": "docs"})["items"]] == ["blob.bin"]
    read = executor.call("context_read", {"store": "docs", "id": "blob.bin"})
    assert read["ok"] is True and read["text"] == "ab\ufffd\ufffdcd"


def test_req196_a_missing_document_is_an_error_not_a_crash(make_executor, docs):
    executor = make_executor(docs)
    assert executor.call("context_read", {"store": "docs", "id": "nothing.md"})["ok"] is False
    (docs / "sub").mkdir()
    assert executor.call("context_read", {"store": "docs", "id": "sub"})["ok"] is False


# --- REQ-246 ------------------------------------------------------------------------------------------------------------

def test_req246_a_korean_document_of_300000_characters_comes_back_as_200000_and_truncated(make_executor, docs):
    (docs / "big.md").write_text("가" * 300_000, encoding="utf-8")
    (docs / "small.md").write_text("나" * 10_000, encoding="utf-8")
    executor = make_executor(docs)

    big = executor.call("context_read", {"store": "docs", "id": "big.md"})
    small = executor.call("context_read", {"store": "docs", "id": "small.md"})

    assert big["ok"] is True and big["truncated"] is True and big["text"] == "가" * 200_000
    assert small["truncated"] is False and small["text"] == "나" * 10_000
