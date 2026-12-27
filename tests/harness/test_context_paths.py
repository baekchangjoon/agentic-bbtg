import pytest

from harness import safe_fs
from harness.context_store import paths


@pytest.mark.parametrize("bad", ["/etc/passwd", "../x", "a//b", "a/./b", ".git/config", "a/.GIT/x", ".git./config",
                                 ".git /config", ".g\u200cit/config", "a\x00b", "", "a/"])
def test_req195_an_item_id_that_leaves_the_store_is_refused(bad):
    with pytest.raises(ValueError):
        paths.check_item_id(bad)


@pytest.mark.parametrize("bad", ["a/../b", "a/..", ".", "a\\b", "..\u200c/x", "a/git~1/x", "a\nb"])
def test_req195_more_ways_out_of_the_store_are_refused(bad):
    with pytest.raises(ValueError):
        paths.check_item_id(bad)


def test_req195_a_plain_item_id_gives_its_nodes():
    assert paths.check_item_id("notes/a.json") == ["notes", "a.json"]
    assert paths.check_item_id("manifest.json") == ["manifest.json"]
    assert paths.check_item_id("svc/.gitignore") == ["svc", ".gitignore"]


@pytest.mark.parametrize("name", [".git", ".GIT", ".git.", ".g\u200cit"])
def test_req195_the_id_is_folded_the_way_safe_fs_folds_git(name):
    assert safe_fs.names_git_folder(name)
    with pytest.raises(ValueError):
        paths.check_item_id(f"x/{name}/y")


@pytest.mark.parametrize("path", [".bbtg/x", ".BBTG/x", ".bbtg./x", ".bbtg /x", ".bb\u200ctg/x", ".bbtg"])
def test_req188_names_of_the_traces_folder_are_told(path):
    assert paths.names_traces_folder(path)


@pytest.mark.parametrize("path", ["x/.bbtg/y", "bbtg/x", ".bbtgx/y", "", "notes/a.json"])
def test_req188_other_paths_do_not_name_the_traces_folder(path):
    assert not paths.names_traces_folder(path)


def test_req195_manifest_has_its_place_alone_or_under_the_service():
    assert paths.slot("manifest", None, False, None) == "manifest.json"
    assert paths.slot("manifest", "svc", False, "manifest.json") == "manifest.json"
    assert paths.slot("manifest", "svc", True, None) == "svc/manifest.json"
    assert paths.slot("manifest", "svc", True, "svc/manifest.json") == "svc/manifest.json"


@pytest.mark.parametrize("service, shared, item_id", [
    ("svc", True, "other/manifest.json"), ("svc", True, "manifest.json"), (None, True, None),
    ("svc", False, "svc/manifest.json"), ("svc", False, "notes/a.json")])
def test_req195_a_manifest_anywhere_else_is_refused(service, shared, item_id):
    with pytest.raises(ValueError):
        paths.slot("manifest", service, shared, item_id)


def test_req195_a_note_is_kept_under_notes():
    assert paths.slot("note", None, False, "notes/a.json") == "notes/a.json"
    assert paths.slot("note", "svc", True, "notes/a.json") == "notes/a.json"


@pytest.mark.parametrize("item_id", [None, "a.json", "notes/a.txt", "notes/.json", "notes/x/a.json", "notes/../a.json",
                                     "other/a.json"])
def test_req195_a_note_anywhere_else_is_refused(item_id):
    with pytest.raises(ValueError):
        paths.slot("note", None, False, item_id)


def test_req195_a_kind_without_a_fixed_place_is_refused():
    with pytest.raises(ValueError):
        paths.slot("issue", None, False, "x")


@pytest.mark.parametrize("path", ["./.bbtg/x", "././.bbtg/x", ".//.bbtg/x", "x/../.bbtg/y", "../.bbtg/y",
                                  "./.BBTG/x", ".bbtg", "./.bbtg", ".bbtg/..\\x", ".bbtg/notes/..\\..\\x.json",
                                  "x\\y/../.bbtg/z", ".\\.bbtg\\x", "x/../src/y"])
def test_req188_a_path_reaching_the_traces_folder_through_dot_or_dotdot_is_told(path):
    assert paths.names_traces_folder(path)


@pytest.mark.parametrize("path", ["src/.bbtg/x", "bbtg/x", ".bbtgx/y", "./src/a.java", "", "src\\a.java"])
def test_req188_a_path_with_dots_that_lands_elsewhere_is_not_told(path):
    assert not paths.names_traces_folder(path)
