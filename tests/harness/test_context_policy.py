import json
import os
import textwrap
from pathlib import Path

import pytest

from harness.policy import ContextPolicy, Policy, load_policy, refuse_unsafe_stores
from tests.harness.conftest import REPO_ROOT, write_policy
from tests.harness.context_support import fake_adapter_module


def use_adapters(monkeypatch, *folders: Path) -> None:
    monkeypatch.setenv("BBTG_CONTEXT_ADAPTER_PATHS", os.pathsep.join(str(folder) for folder in folders))


RUN = {}


@pytest.fixture(autouse=True)
def _run_context(make_ctx):
    RUN["ctx"] = make_ctx()
    yield
    RUN.clear()


def load_with(project_root: Path, context: dict) -> Policy:
    write_policy(project_root, context=context)
    return load_policy(project_root / "policy/policy.yaml", RUN["ctx"])


def fakes(tmp_path, monkeypatch, **options) -> None:
    use_adapters(monkeypatch,
                 fake_adapter_module(tmp_path, kind="fake_ro"),
                 fake_adapter_module(tmp_path, kind="fake_rw", writable=True),
                 fake_adapter_module(tmp_path, kind="fake_shared", writable=True, shared=True))


def test_req180_the_policy_file_of_this_repository_still_loads():
    policy = load_policy(REPO_ROOT / "policy/policy.yaml")
    assert [(store.name, store.kind, store.access) for store in policy.context.stores] == [
        ("traces", "repo_folder", "read_write")]
    assert policy.context.format_check == "enforce"
    assert policy.context.on_invalid_traces == "refuse_commit"
    assert policy.context.service is None


def test_req180_traces_is_put_first_when_the_policy_does_not_name_it(project_root, tmp_path, monkeypatch):
    fakes(tmp_path, monkeypatch)
    policy = load_with(project_root, {"stores": [{"name": "docs", "kind": "fake_ro", "access": "read_only"}]})
    assert [store.name for store in policy.context.stores] == ["traces", "docs"]
    assert policy.context.store("traces").access == "read_write"
    with pytest.raises(KeyError):
        policy.context.store("nothing")


def test_req180_a_policy_without_context_has_the_default(project_root):
    assert load_policy(project_root / "policy/policy.yaml").context == ContextPolicy()


def test_req243_traces_may_be_made_read_only_but_not_another_kind(project_root, tmp_path, monkeypatch):
    fakes(tmp_path, monkeypatch)
    policy = load_with(project_root, {"stores": [{"name": "traces", "kind": "repo_folder", "access": "read_only"}]})
    assert policy.context.store("traces").access == "read_only"
    assert [store.name for store in policy.context.stores] == ["traces"]
    with pytest.raises(ValueError, match="traces"):
        load_with(project_root, {"stores": [{"name": "traces", "kind": "fake_rw", "access": "read_write"}]})


def test_req192_read_write_on_a_kind_that_cannot_write_is_refused(project_root, tmp_path, monkeypatch):
    fakes(tmp_path, monkeypatch)
    with pytest.raises(ValueError, match="docs"):
        load_with(project_root, {"stores": [{"name": "docs", "kind": "fake_ro", "access": "read_write"}]})


def test_req192_an_unknown_kind_is_refused_with_the_store_named(project_root):
    with pytest.raises(ValueError, match="mystery"):
        load_with(project_root, {"stores": [{"name": "mystery", "kind": "no_such_kind", "access": "read_only"}]})


def test_req192_an_unknown_key_is_refused_with_the_key_named(project_root, tmp_path, monkeypatch):
    fakes(tmp_path, monkeypatch)
    with pytest.raises(ValueError, match="readonly"):
        load_with(project_root, {"stores": [{"name": "docs", "kind": "fake_ro", "access": "read_only", "readonly": True}]})


def test_req192_two_stores_of_one_name_are_refused(project_root, tmp_path, monkeypatch):
    fakes(tmp_path, monkeypatch)
    with pytest.raises(ValueError, match="docs"):
        load_with(project_root, {"stores": [{"name": "docs", "kind": "fake_ro", "access": "read_only"}, {"name": "docs", "kind": "fake_ro", "access": "read_only"}]})


@pytest.mark.parametrize("key, value", [("format_check", "sometimes"), ("on_invalid_traces", "ignore")])
def test_req192_an_option_with_a_value_not_defined_is_refused(project_root, key, value):
    with pytest.raises(ValueError, match=key):
        load_with(project_root, {key: value})


@pytest.mark.parametrize("value", ["yes", "sometimes", 1])
def test_req192_write_needs_permission_must_be_true_or_false(project_root, tmp_path, monkeypatch, value):
    fakes(tmp_path, monkeypatch)
    with pytest.raises(ValueError, match="write_needs_permission"):
        load_with(project_root, {"stores": [{"name": "w", "kind": "fake_rw", "access": "read_write",
                                             "write_needs_permission": value}]})


def test_req192_a_bad_access_or_name_or_unknown_context_key_is_refused(project_root, tmp_path, monkeypatch):
    fakes(tmp_path, monkeypatch)
    with pytest.raises(ValueError, match="access"):
        load_with(project_root, {"stores": [{"name": "docs", "kind": "fake_ro", "access": "rw"}]})
    with pytest.raises(ValueError, match="Docs"):
        load_with(project_root, {"stores": [{"name": "Docs", "kind": "fake_ro", "access": "read_only"}]})
    with pytest.raises(ValueError, match="servce"):
        load_with(project_root, {"servce": "x"})


def test_req192_a_store_that_is_not_a_mapping_is_refused(project_root):
    with pytest.raises(ValueError, match="context.stores"):
        load_with(project_root, {"stores": ["docs"]})


@pytest.mark.parametrize("service", [None, "", "a/b", "..", ".x", "a b", 3])
def test_req243_a_shared_store_needs_a_service_that_is_one_path_node(project_root, tmp_path, monkeypatch, service):
    fakes(tmp_path, monkeypatch)
    context = {"stores": [{"name": "shared", "kind": "fake_shared", "access": "read_write"}]}
    if service is not None:
        context["service"] = service
    with pytest.raises(ValueError, match="service"):
        load_with(project_root, context)


def test_req243_a_good_service_is_taken_and_a_store_without_sharing_may_leave_it_out(project_root, tmp_path, monkeypatch):
    fakes(tmp_path, monkeypatch)
    policy = load_with(project_root, {"service": "order-service_2.v1", "stores": [
        {"name": "shared", "kind": "fake_shared", "access": "read_write"}]})
    assert policy.context.service == "order-service_2.v1"
    assert policy.context.store("shared").service == "order-service_2.v1"
    assert load_with(project_root, {"stores": [{"name": "w", "kind": "fake_rw", "access": "read_write"}]}).context.service == "target-repo"


def test_req197_a_key_the_schema_of_the_kind_does_not_have_is_refused(project_root, tmp_path, monkeypatch):
    fakes(tmp_path, monkeypatch)
    policy = load_with(project_root, {"stores": [{"name": "docs", "kind": "fake_ro", "access": "read_only", "answer_authors": ["a"]}]})
    assert policy.context.store("docs").options == {"answer_authors": ["a"]}
    with pytest.raises(ValueError, match="answer_author"):
        load_with(project_root, {"stores": [{"name": "docs", "kind": "fake_ro", "access": "read_only", "answer_author": ["a"]}]})


def test_req197_a_version_the_kind_does_not_have_is_refused(project_root, tmp_path, monkeypatch):
    fakes(tmp_path, monkeypatch)
    assert load_with(project_root, {"stores": [{"name": "d", "kind": "fake_ro", "access": "read_only", "version": "2"}]}
                     ).context.store("d").version == "2"
    with pytest.raises(ValueError, match="version"):
        load_with(project_root, {"stores": [{"name": "d", "kind": "fake_ro", "access": "read_only", "version": "9"}]})


def test_req197_the_check_of_the_adapter_is_called_when_it_has_one(project_root, tmp_path, monkeypatch):
    folder = tmp_path / "checked-adapters"
    folder.mkdir()
    (folder / "fake_checked.py").write_text(textwrap.dedent('''
        class FakeChecked:
            kind = "fake_checked"
            versions = ("1",)
            writable = False
            shared = False
            secret_options = ("location",)
            config_schema = {"type": "object", "properties": {"location": {"type": "string"}},
                             "additionalProperties": False}
            adapter_version = "1"

            @classmethod
            def check_config(cls, options):
                if options.get("location", "").startswith("ext::"):
                    raise ValueError("location uses a transport that is not allowed")
    '''))
    use_adapters(monkeypatch, folder)
    ok = load_with(project_root, {"stores": [{"name": "c", "kind": "fake_checked", "access": "read_only", "location": "/x"}]})
    assert ok.context.store("c").options == {"location": "/x"}
    with pytest.raises(ValueError, match="transport") as raised:
        load_with(project_root, {"stores": [{"name": "c", "kind": "fake_checked", "access": "read_only", "location": "ext::sh -c x"}]})
    assert "c" in str(raised.value)


def test_req198_a_token_env_name_is_added_to_the_names_to_hide(project_root, tmp_path, monkeypatch):
    use_adapters(monkeypatch, fake_adapter_module(
        tmp_path, kind="fake_ro", config_schema={"type": "object", "additionalProperties": False,
                                                  "properties": {"token_env": {"type": "string"}}}))
    monkeypatch.setenv("FAKE_STORE_TOKEN", "s3cr3t-dummy")
    write_policy(project_root, secrets={"env_names": ["OTHER_NAME"]})
    policy = load_with(project_root, {"stores": [{"name": "d", "kind": "fake_ro", "access": "read_only", "token_env": "FAKE_STORE_TOKEN"}]})
    assert policy.secret_env_names == ["OTHER_NAME", "FAKE_STORE_TOKEN"]
    assert policy.secret_values() == ["s3cr3t-dummy"]


def test_req181_the_summary_names_stores_and_never_their_locations(project_root, tmp_path, monkeypatch):
    fakes(tmp_path, monkeypatch)
    policy = load_with(project_root, {"service": "svc", "stores": [
        {"name": "shared", "kind": "fake_shared", "access": "read_write",
         "location": "git@example.invalid:team/secret-place.git"},
        {"name": "docs", "kind": "fake_ro", "access": "read_only", "location": "/abs/private/docs"}]})
    summary = policy.summary()
    assert ("맥락 저장소 (context.stores): traces (repo_folder, 쓰기 가능), shared (fake_shared, 쓰기 가능), "
            "docs (fake_ro, 읽기 전용)") in summary
    assert "secret-place" not in summary and "/abs/private" not in summary


def test_req181_the_summary_names_the_service_when_it_is_set(project_root):
    named = load_with(project_root, {"service": "order-service"}).summary()
    assert "맥락의 서비스 이름 (context.service): order-service" in named
    assert "맥락 저장소 (context.stores): traces (repo_folder, 쓰기 가능)" in named
    assert "정책에 없어" not in named


def test_req181_the_summary_names_the_format_check_and_what_happens_to_invalid_traces(project_root):
    default = load_with(project_root, {}).summary()
    assert "맥락 포맷 검사 (context.format_check): enforce" in default
    assert "커밋 때 어긋난 흔적 (context.on_invalid_traces): refuse_commit" in default
    changed = load_with(project_root, {"format_check": "off", "on_invalid_traces": "leave_out"}).summary()
    assert "맥락 포맷 검사 (context.format_check): off" in changed
    assert "커밋 때 어긋난 흔적 (context.on_invalid_traces): leave_out" in changed
    assert "context.service): target-repo" in changed   # the policy names none: the target folder's name, as a fact


def test_req243_a_second_store_in_the_target_repository_is_refused(project_root):
    with pytest.raises(ValueError, match="second"):
        load_with(project_root, {"stores": [{"name": "second", "kind": "repo_folder", "access": "read_write"}]})
    assert load_with(project_root, {}).context.stores[0].name == "traces"
    kept = load_with(project_root, {"stores": [{"name": "traces", "kind": "repo_folder", "access": "read_only"}]})
    assert [(store.name, store.access) for store in kept.context.stores] == [("traces", "read_only")]


def test_req181_a_location_that_is_not_a_secret_option_is_not_in_the_summary_either(project_root):
    assert "맥락 저장소 (context.stores): traces (repo_folder, 쓰기 가능)" in load_policy(
        project_root / "policy/policy.yaml").summary()


def refused(project_root, make_ctx, store_context=None):
    policy = (load_with(project_root, store_context) if store_context
              else load_policy(project_root / "policy/policy.yaml", RUN["ctx"]))
    refuse_unsafe_stores(policy, RUN["ctx"])


def test_req243_a_default_policy_passes_the_check_of_the_places(project_root, make_ctx, monkeypatch):
    monkeypatch.delenv("BBTG_CONTEXT_ADAPTER_PATHS", raising=False)
    refused(project_root, make_ctx)


def test_req243_a_folder_outside_every_refused_place_is_taken(project_root, make_ctx, tmp_path, monkeypatch):
    fakes(tmp_path, monkeypatch)
    outside = tmp_path / "outside-docs"
    outside.mkdir()
    refused(project_root, make_ctx, {"stores": [{"name": "docs", "kind": "fake_ro", "access": "read_only", "location": str(outside)}]})


def test_req243_a_location_over_a_place_the_agent_could_reach_is_refused(project_root, make_ctx, workdir, tmp_path,
                                                                        monkeypatch):
    fakes(tmp_path, monkeypatch)
    inside = workdir / "docs"
    inside.mkdir()
    places = {"working folder": workdir, "inside the working folder": inside,
              "policy folder": project_root / "policy", "harness code": REPO_ROOT / "harness"}
    for label, place in places.items():
        with pytest.raises(ValueError, match="docs"):
            refused(project_root, make_ctx, {"stores": [{"name": "docs", "kind": "fake_ro", "access": "read_only", "location": str(place)}]})


def test_req243_a_location_that_holds_the_docker_socket_is_refused(project_root, make_ctx, tmp_path, monkeypatch):
    fakes(tmp_path, monkeypatch)
    socket_folder = tmp_path / "docker-run"
    socket_folder.mkdir()
    monkeypatch.setenv("DOCKER_HOST", f"unix://{socket_folder}/docker.sock")
    with pytest.raises(ValueError, match="Docker socket"):
        refused(project_root, make_ctx, {"stores": [{"name": "docs", "kind": "fake_ro", "access": "read_only", "location": str(tmp_path)}]})


def test_req243_an_option_that_is_not_a_secret_option_is_not_taken_for_a_place(project_root, make_ctx, workdir, tmp_path,
                                                                                monkeypatch):
    fakes(tmp_path, monkeypatch)
    refused(project_root, make_ctx, {"stores": [{"name": "docs", "kind": "fake_ro", "access": "read_only", "answer_authors": [str(workdir)]}]})


def test_req243_an_adapter_folder_inside_the_working_folder_is_refused(project_root, make_ctx, workdir, monkeypatch):
    use_adapters(monkeypatch, fake_adapter_module(workdir, kind="fake_ro"))
    with pytest.raises(ValueError, match="working folder"):
        load_with(project_root, {"stores": []})


def test_req243_an_adapter_folder_that_is_not_an_absolute_path_is_refused(project_root, make_ctx, monkeypatch):
    monkeypatch.setenv("BBTG_CONTEXT_ADAPTER_PATHS", "relative/adapters")
    with pytest.raises(ValueError, match="absolute"):
        load_with(project_root, {"stores": []})


def test_req243_an_adapter_folder_outside_every_refused_place_is_taken(project_root, make_ctx, tmp_path, monkeypatch):
    folder = fake_adapter_module(tmp_path, kind="fake_ro")
    use_adapters(monkeypatch, folder)
    policy = load_with(project_root, {"stores": []})
    assert policy.context.adapter_folders == (folder.resolve(),)
    refuse_unsafe_stores(policy, RUN["ctx"])


def test_req192_a_missing_access_is_refused_except_for_traces(project_root, tmp_path, monkeypatch):
    fakes(tmp_path, monkeypatch)
    with pytest.raises(ValueError, match=r"context\.stores\[docs\]\.access"):
        load_with(project_root, {"stores": [{"name": "docs", "kind": "fake_ro"}]})
    policy = load_with(project_root, {"stores": [{"name": "traces", "kind": "repo_folder"}]})
    assert policy.context.store("traces").access == "read_write"


def marker_adapter(folder_parent: Path, marker: Path) -> Path:
    folder = fake_adapter_module(folder_parent, kind="fake_ro")
    path = folder / "fake_ro.py"
    path.write_text(f"from pathlib import Path\nPath({str(marker)!r}).write_text('ran')\n" + path.read_text())
    return folder


def test_req243_an_adapter_folder_in_the_working_folder_is_refused_before_its_code_runs(
        project_root, workdir, tmp_path, monkeypatch):
    marker = tmp_path / "ran.marker"
    use_adapters(monkeypatch, marker_adapter(workdir, marker))
    with pytest.raises(ValueError, match="working folder"):
        load_with(project_root, {"stores": []})
    assert not marker.exists()


def test_req243_load_without_a_run_context_refuses_when_adapter_folders_are_named(project_root, tmp_path, monkeypatch):
    marker = tmp_path / "ran.marker"
    use_adapters(monkeypatch, marker_adapter(tmp_path, marker))
    write_policy(project_root, context={"stores": []})
    with pytest.raises(ValueError, match="run context"):
        load_policy(project_root / "policy/policy.yaml")
    assert not marker.exists()


def test_req243_an_adapter_folder_that_does_not_exist_is_an_error(project_root, tmp_path, monkeypatch):
    use_adapters(monkeypatch, tmp_path / "no-such-folder")
    with pytest.raises(ValueError, match="no-such-folder"):
        load_with(project_root, {"stores": []})


def mount_policy(project_root: Path, folder: Path, read_only: bool) -> None:
    write_policy(project_root, mounts=[{"host": str(folder), "container": "/cache", "read_only": read_only}])


@pytest.mark.parametrize("where", ["same", "inside", "over"])
def test_req243_an_adapter_folder_overlapping_a_mount_is_refused(project_root, tmp_path, monkeypatch, where):
    folder = fake_adapter_module(tmp_path, kind="fake_ro")
    use_adapters(monkeypatch, folder)
    mounted = {"same": folder, "inside": folder.parent, "over": folder}[where]
    if where == "inside":
        mounted = folder.parent
    elif where == "over":
        (folder / "sub").mkdir()
        mounted = folder / "sub"
    mount_policy(project_root, mounted, read_only=True)
    with pytest.raises(ValueError, match="adapter folder"):
        load_with(project_root, {"stores": []})


def test_req243_a_mount_over_an_adapter_folder_is_refused_by_the_mount_check(project_root, make_ctx, tmp_path, monkeypatch):
    from harness.policy import Mount, refuse_unsafe_mounts
    parent = tmp_path / "parent"
    parent.mkdir()
    use_adapters(monkeypatch, fake_adapter_module(parent, kind="fake_ro"))
    policy = load_with(project_root, {"stores": []})
    from dataclasses import replace
    with pytest.raises(ValueError, match="adapter folder"):
        refuse_unsafe_mounts(replace(policy, mounts=[Mount(parent.resolve(), "/cache", True)]), RUN["ctx"])


def test_req243_a_store_folder_over_a_writable_mount_is_refused_and_over_a_read_only_one_is_taken(
        project_root, make_ctx, tmp_path, monkeypatch):
    fakes(tmp_path, monkeypatch)
    area = tmp_path / "area"
    docs = area / "docs-folder"
    docs.mkdir(parents=True)
    store = {"stores": [{"name": "docs", "kind": "fake_ro", "access": "read_only", "location": str(docs)}]}
    mount_policy(project_root, area, read_only=False)
    with pytest.raises(ValueError, match="docs"):
        refused(project_root, make_ctx, store)
    mount_policy(project_root, area, read_only=True)
    refused(project_root, make_ctx, store)


def test_req243_a_store_location_that_does_not_exist_yet_is_still_checked(project_root, make_ctx, workdir, tmp_path,
                                                                         monkeypatch):
    fakes(tmp_path, monkeypatch)
    with pytest.raises(ValueError, match="docs"):
        refused(project_root, make_ctx, {"stores": [
            {"name": "docs", "kind": "fake_ro", "access": "read_only", "location": str(workdir / "later" / "docs")}]})


SECRET = "/very/secret/place-9f3"


def test_req243_a_location_of_the_wrong_type_or_format_is_not_echoed(project_root, tmp_path, monkeypatch):
    use_adapters(monkeypatch, fake_adapter_module(
        tmp_path, kind="fake_ro", config_schema={"type": "object", "additionalProperties": False, "properties": {
            "location": {"type": "string", "maxLength": 3}}}))
    with pytest.raises(ValueError) as raised:
        load_with(project_root, {"stores": [{"name": "docs", "kind": "fake_ro", "access": "read_only",
                                             "location": SECRET}]})
    assert SECRET not in str(raised.value)
    assert "location" in str(raised.value) and "docs" in str(raised.value)


def test_req243_a_wrong_value_of_another_option_hides_a_location_it_carries(project_root, tmp_path, monkeypatch):
    use_adapters(monkeypatch, fake_adapter_module(
        tmp_path, kind="fake_ro", config_schema={"type": "object", "additionalProperties": False, "properties": {
            "location": {"type": "string"}, "branch": {"enum": ["main"]}}}))
    with pytest.raises(ValueError) as raised:
        load_with(project_root, {"stores": [{"name": "docs", "kind": "fake_ro", "access": "read_only",
                                             "location": SECRET, "branch": SECRET + "/x"}]})
    assert SECRET not in str(raised.value)


def test_req243_a_check_config_message_that_carries_the_location_is_hidden(project_root, tmp_path, monkeypatch):
    folder = tmp_path / "checked-adapters2"
    folder.mkdir()
    (folder / "fake_checked.py").write_text(
        "class FakeChecked:\n    kind = 'fake_checked'\n    versions = ('1',)\n    writable = False\n"
        "    shared = False\n    secret_options = ('location',)\n    adapter_version = '1'\n"
        "    config_schema = {'type': 'object', 'properties': {'location': {'type': 'string'}}}\n"
        "    @classmethod\n    def check_config(cls, options):\n"
        "        raise ValueError('bad location ' + options['location'])\n")
    use_adapters(monkeypatch, folder)
    with pytest.raises(ValueError) as raised:
        load_with(project_root, {"stores": [{"name": "c", "kind": "fake_checked", "access": "read_only",
                                             "location": SECRET}]})
    assert SECRET not in str(raised.value) and "***" in str(raised.value)


def test_req243_a_link_in_the_working_folder_to_a_safe_folder_is_refused_before_anything_runs(
        project_root, workdir, tmp_path, monkeypatch):
    marker = tmp_path / "ran.marker"
    (tmp_path / "safe").mkdir()
    safe = marker_adapter(tmp_path / "safe", marker)
    link = workdir / "link"
    link.symlink_to(safe)
    use_adapters(monkeypatch, link)
    with pytest.raises(ValueError, match="working folder"):
        load_with(project_root, {"stores": []})
    assert not marker.exists()


def test_req243_adapters_are_imported_from_the_folder_that_was_checked_not_from_a_link_moved_later(
        project_root, tmp_path, monkeypatch):
    from harness.context_store import registry
    (tmp_path / "good").mkdir()
    (tmp_path / "evil").mkdir()
    good = fake_adapter_module(tmp_path / "good", kind="fake_ro")
    evil = fake_adapter_module(tmp_path / "evil", kind="fake_evil")
    link = tmp_path / "outside-link"
    link.symlink_to(good)
    use_adapters(monkeypatch, link)
    policy = load_with(project_root, {"stores": []})
    assert policy.context.adapter_folders == (good.resolve(),)
    link.unlink()
    link.symlink_to(evil)
    kinds = registry.kinds(policy.context.adapter_folders)
    assert "fake_ro" in kinds and "fake_evil" not in kinds


def test_req243_a_link_that_leads_into_a_protected_place_is_refused(project_root, workdir, tmp_path, monkeypatch):
    inside = fake_adapter_module(workdir, kind="fake_ro")
    link = tmp_path / "outside-link"
    link.symlink_to(inside)
    use_adapters(monkeypatch, link)
    with pytest.raises(ValueError, match="working folder"):
        load_with(project_root, {"stores": []})


def test_req243_an_adapter_folder_that_contains_or_holds_a_mount_is_refused_by_both_paths(
        project_root, tmp_path, monkeypatch):
    parent = tmp_path / "parent"
    parent.mkdir()
    folder = fake_adapter_module(parent, kind="fake_ro")
    use_adapters(monkeypatch, folder)
    mount_policy(project_root, parent, read_only=True)
    with pytest.raises(ValueError, match="adapter folder"):
        load_with(project_root, {"stores": []})


@pytest.mark.parametrize("direction", ["equal", "inside", "over"])
def test_req243_a_store_location_that_overlaps_an_adapter_folder_is_refused(project_root, make_ctx, tmp_path,
                                                                           monkeypatch, direction):
    parent = tmp_path / "parent"
    parent.mkdir()
    folder = fake_adapter_module(parent, kind="fake_ro")
    use_adapters(monkeypatch, folder)
    location = {"equal": folder, "inside": folder / "sub", "over": parent}[direction]
    context = {"stores": [{"name": "docs", "kind": "fake_ro", "access": "read_only", "location": str(location)}]}
    with pytest.raises(ValueError, match="docs"):
        refuse_unsafe_stores(load_with(project_root, context), RUN["ctx"])


@pytest.mark.parametrize("value", [":", "::", ""])
def test_req243_an_environment_value_with_no_entry_counts_as_unset(project_root, monkeypatch, value):
    monkeypatch.setenv("BBTG_CONTEXT_ADAPTER_PATHS", value)
    write_policy(project_root, context={"stores": []})
    assert load_policy(project_root / "policy/policy.yaml").context.adapter_folders == ()
    assert load_with(project_root, {"stores": []}).context.adapter_folders == ()


def test_req243_the_adapter_gets_the_resolved_location_and_a_link_in_the_working_folder_is_refused(
        project_root, workdir, tmp_path, monkeypatch):
    fakes(tmp_path, monkeypatch)
    real = tmp_path / "real-docs"
    real.mkdir()
    link = tmp_path / "docs-link"
    link.symlink_to(real)
    policy = load_with(project_root, {"stores": [{"name": "docs", "kind": "fake_ro", "access": "read_only",
                                                  "location": str(link)}]})
    assert policy.context.store("docs").options["location"] == str(real.resolve())
    inner = workdir / "inner-link"
    inner.symlink_to(real)
    with pytest.raises(ValueError, match="docs"):
        load_with(project_root, {"stores": [{"name": "docs", "kind": "fake_ro", "access": "read_only",
                                             "location": str(inner)}]})


# --- every component on the way is judged by where it really sits (a link in the middle, a link in the prefix) -------

@pytest.fixture
def alias(tmp_path):
    """A link, outside the working folder, that leads to a parent of it: the way to `work/...` through it is spelled
    with a prefix that is not the resolved one (like /tmp -> /private/tmp)."""
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    link = elsewhere / "alias"
    link.symlink_to(tmp_path)
    return link


def test_req243_an_entry_spelled_through_an_alias_to_a_link_in_the_working_folder_is_refused(
        project_root, workdir, tmp_path, alias, monkeypatch):
    marker = tmp_path / "ran.marker"
    (tmp_path / "safe").mkdir()
    (workdir / "link").symlink_to(marker_adapter(tmp_path / "safe", marker))
    use_adapters(monkeypatch, alias / workdir.name / "link")
    with pytest.raises(ValueError, match="working folder"):
        load_with(project_root, {"stores": []})
    assert not marker.exists()


def test_req243_a_link_in_the_middle_of_an_entry_is_judged_by_where_it_sits(
        project_root, workdir, tmp_path, alias, monkeypatch):
    marker = tmp_path / "ran.marker"
    (tmp_path / "safe").mkdir()
    folder = marker_adapter(tmp_path / "safe", marker)
    (workdir / "sub").symlink_to(folder.parent)
    use_adapters(monkeypatch, alias / workdir.name / "sub" / folder.name)
    with pytest.raises(ValueError, match="working folder"):
        load_with(project_root, {"stores": []})
    assert not marker.exists()


def test_req243_an_entry_through_an_alias_outside_every_protected_place_still_loads(
        project_root, tmp_path, alias, monkeypatch):
    (tmp_path / "real-area").mkdir()
    folder = fake_adapter_module(tmp_path / "real-area", kind="fake_ro")
    use_adapters(monkeypatch, alias / "real-area" / folder.name)
    assert load_with(project_root, {"stores": []}).context.adapter_folders == (folder.resolve(),)


def test_req243_a_location_spelled_through_an_alias_into_the_working_folder_is_refused(
        project_root, workdir, tmp_path, alias, monkeypatch):
    fakes(tmp_path, monkeypatch)
    real = tmp_path / "real-docs"
    real.mkdir()
    (workdir / "notes").symlink_to(real)
    for spelled in (alias / workdir.name / "notes", alias / workdir.name / "notes" / "deeper"):
        with pytest.raises(ValueError, match="docs"):
            load_with(project_root, {"stores": [{"name": "docs", "kind": "fake_ro", "access": "read_only",
                                                 "location": str(spelled)}]})


def test_req243_a_location_through_an_alias_outside_every_protected_place_still_loads(
        project_root, tmp_path, alias, monkeypatch):
    fakes(tmp_path, monkeypatch)
    (tmp_path / "real-docs").mkdir()
    policy = load_with(project_root, {"stores": [{"name": "docs", "kind": "fake_ro", "access": "read_only",
                                                  "location": str(alias / "real-docs")}]})
    assert policy.context.store("docs").options["location"] == str((tmp_path / "real-docs").resolve())


def test_req243_a_link_loop_in_an_entry_is_refused(project_root, tmp_path, monkeypatch):
    loop = tmp_path / "loop"
    loop.symlink_to(loop)
    use_adapters(monkeypatch, loop)
    with pytest.raises(ValueError, match="more than 40 links"):
        load_with(project_root, {"stores": []})


def test_req243_a_link_loop_in_a_store_location_is_refused_without_showing_the_location(
        project_root, tmp_path, monkeypatch):
    fakes(tmp_path, monkeypatch)
    (tmp_path / "la").symlink_to(tmp_path / "lb")
    (tmp_path / "lb").symlink_to(tmp_path / "la")
    location = str(tmp_path / "la" / "child")
    with pytest.raises(ValueError, match="more than 40 links") as raised:
        load_with(project_root, {"stores": [{"name": "docs", "kind": "fake_ro", "access": "read_only",
                                             "location": location}]})
    assert location not in str(raised.value) and "docs" in str(raised.value)


def test_req243_forty_links_are_followed_and_the_forty_first_is_refused(project_root, tmp_path, monkeypatch):
    folder = fake_adapter_module(tmp_path, kind="fake_ro")
    previous = folder
    for index in range(41):
        link = tmp_path / f"chain{index}"
        link.symlink_to(previous)
        previous = link
    use_adapters(monkeypatch, tmp_path / "chain39")
    assert load_with(project_root, {"stores": []}).context.adapter_folders == (folder,)
    use_adapters(monkeypatch, tmp_path / "chain40")
    with pytest.raises(ValueError, match="more than 40 links"):
        load_with(project_root, {"stores": []})


# --- '..' is taken the way the kernel takes it: after the link before it is followed --------------------------------

@pytest.fixture
def routes(tmp_path, workdir):
    """out/ holds links whose route, with '..' taken after each link is followed, passes through the working folder:
    work/sub2 -> x/y (a link in the working folder), out/L4 -> work/sub2, out/L5 -> work/deep,
    out/dd_target -> ../work/sub2/../../safe (kernel: out/.. -> work/sub2 -> x/y -> .. -> .. -> safe)."""
    (tmp_path / "x" / "y").mkdir(parents=True)
    (workdir / "sub2").symlink_to(tmp_path / "x" / "y")
    (workdir / "deep").mkdir()
    out = tmp_path / "out"
    out.mkdir()
    (out / "L4").symlink_to(workdir / "sub2")
    (out / "L5").symlink_to(workdir / "deep")
    (out / "dd_target").symlink_to(f"../{workdir.name}/sub2/../../safe")
    (tmp_path / "host-secret").mkdir()
    return out


def test_req243_dotdot_in_a_link_target_after_a_link_in_the_working_folder_is_refused(
        project_root, tmp_path, routes, monkeypatch):
    marker = tmp_path / "ran.marker"
    (tmp_path / "safe-parent").mkdir()
    marker_adapter(tmp_path / "safe-parent", marker).rename(tmp_path / "safe")
    use_adapters(monkeypatch, routes / "dd_target")
    with pytest.raises(ValueError, match="working folder"):
        load_with(project_root, {"stores": []})
    assert not marker.exists()


def test_req243_dotdot_in_an_entry_after_a_link_into_the_working_folder_is_refused(
        project_root, tmp_path, routes, monkeypatch):
    marker = tmp_path / "ran.marker"
    (tmp_path / "safe-parent").mkdir()
    marker_adapter(tmp_path / "safe-parent", marker).rename(tmp_path / "safe")
    use_adapters(monkeypatch, f"{routes}/L4/../../safe")
    with pytest.raises(ValueError, match="working folder"):
        load_with(project_root, {"stores": []})
    assert not marker.exists()


@pytest.mark.parametrize("spelled", ["L5/../notes_new", "L4/../../host-secret"])
def test_req243_a_store_location_whose_kernel_route_passes_the_working_folder_is_refused(
        project_root, tmp_path, routes, monkeypatch, spelled):
    fakes(tmp_path, monkeypatch)
    location = f"{routes}/{spelled}"
    with pytest.raises(ValueError, match="working folder") as raised:
        load_with(project_root, {"stores": [{"name": "docs", "kind": "fake_ro", "access": "read_only",
                                             "location": location}]})
    assert location not in str(raised.value)


def test_req243_the_folder_imported_and_the_location_handed_over_are_where_the_kernel_lands(
        project_root, tmp_path, monkeypatch):
    from harness.context_store import registry
    (tmp_path / "area" / "inner").mkdir(parents=True)
    real = fake_adapter_module(tmp_path / "area", kind="fake_ro")
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / "Lx").symlink_to(tmp_path / "area" / "inner")
    lexical = fake_adapter_module(tmp_path / "out", kind="fake_evil", module_name="fake_ro")   # where abspath lands
    assert lexical.name == real.name
    use_adapters(monkeypatch, f"{tmp_path}/out/Lx/../{real.name}")
    policy = load_with(project_root, {"stores": [{"name": "docs", "kind": "fake_ro", "access": "read_only",
                                                  "location": f"{tmp_path}/out/Lx/../docs-later"}]})
    assert policy.context.adapter_folders == (real,)
    kinds = registry.kinds(policy.context.adapter_folders)
    assert "fake_ro" in kinds and "fake_evil" not in kinds
    assert policy.context.store("docs").options["location"] == str(tmp_path / "area" / "docs-later")


# --- the same folder spelled in another letter case is the same folder (case-insensitive file systems) --------------

def _other_case(path: Path) -> Path:
    return path.parent / path.name.upper()


def _case_insensitive(path: Path) -> bool:
    other = _other_case(path)
    return other != path and other.exists() and os.path.samefile(other, path)


def test_req243_an_entry_spelled_in_another_case_inside_the_working_folder_never_runs(
        project_root, workdir, tmp_path, monkeypatch):
    if not _case_insensitive(workdir):
        pytest.skip("the file system tells letter cases apart")
    marker = tmp_path / "ran.marker"
    folder = marker_adapter(workdir, marker)
    use_adapters(monkeypatch, _other_case(workdir) / folder.name)
    with pytest.raises(ValueError, match="working folder"):
        load_with(project_root, {"stores": []})
    assert not marker.exists()


def test_req243_a_working_folder_spelled_in_another_case_still_protects_it(
        project_root, make_ctx, workdir, tmp_path, monkeypatch):
    if not _case_insensitive(workdir):
        pytest.skip("the file system tells letter cases apart")
    marker = tmp_path / "ran.marker"
    (tmp_path / "safe").mkdir()
    (workdir / "link").symlink_to(marker_adapter(tmp_path / "safe", marker))
    use_adapters(monkeypatch, workdir / "link")
    write_policy(project_root, context={"stores": []})
    with pytest.raises(ValueError, match="working folder"):
        load_policy(project_root / "policy/policy.yaml", make_ctx(workdir=_other_case(workdir)))
    assert not marker.exists()


def test_req243_a_store_location_spelled_in_another_case_inside_the_working_folder_is_refused(
        project_root, workdir, tmp_path, monkeypatch):
    if not _case_insensitive(workdir):
        pytest.skip("the file system tells letter cases apart")
    fakes(tmp_path, monkeypatch)
    (workdir / "notes").mkdir()
    with pytest.raises(ValueError, match="docs"):
        load_with(project_root, {"stores": [{"name": "docs", "kind": "fake_ro", "access": "read_only",
                                             "location": str(_other_case(workdir) / "notes")}]})


def test_req243_a_mount_spelled_in_another_case_over_an_adapter_folder_is_refused(project_root, tmp_path, monkeypatch):
    parent = tmp_path / "parent"
    parent.mkdir()
    if not _case_insensitive(parent):
        pytest.skip("the file system tells letter cases apart")
    use_adapters(monkeypatch, fake_adapter_module(parent, kind="fake_ro"))
    mount_policy(project_root, _other_case(parent), read_only=True)
    with pytest.raises(ValueError, match="adapter folder"):
        load_with(project_root, {"stores": []})


# --- a place on the way that cannot be read ----------------------------------------------------------------------------

@pytest.fixture
def locked(tmp_path):
    if os.geteuid() == 0:
        pytest.skip("root reads every folder")
    folder = tmp_path / "locked"
    folder.mkdir()
    (folder / "link").symlink_to(tmp_path)
    folder.chmod(0)
    yield folder
    folder.chmod(0o755)


def test_req243_an_entry_through_a_folder_that_cannot_be_read_is_a_value_error_naming_it(
        project_root, locked, monkeypatch):
    entry = str(locked / "link" / "adapters")
    use_adapters(monkeypatch, entry)
    with pytest.raises(ValueError, match="cannot be read") as raised:
        load_with(project_root, {"stores": []})
    assert entry in str(raised.value)


def test_req243_a_location_through_a_folder_that_cannot_be_read_is_a_value_error_hiding_it(
        project_root, tmp_path, locked, monkeypatch):
    fakes(tmp_path, monkeypatch)
    location = str(locked / "link" / "docs")
    with pytest.raises(ValueError, match="cannot be read") as raised:
        load_with(project_root, {"stores": [{"name": "docs", "kind": "fake_ro", "access": "read_only",
                                             "location": location}]})
    assert location not in str(raised.value) and "docs" in str(raised.value)


def test_req243_adapter_folders_are_checked_when_the_policy_has_no_context_item(project_root, tmp_path, monkeypatch):
    parent = tmp_path / "parent"
    parent.mkdir()
    folder = fake_adapter_module(parent, kind="fake_ro")
    use_adapters(monkeypatch, folder)
    path = project_root / "policy/policy.yaml"
    assert load_policy(path, RUN["ctx"]).context.adapter_folders == (folder.resolve(),)
    mount_policy(project_root, parent, read_only=False)
    with pytest.raises(ValueError, match="adapter folder"):
        load_policy(path, RUN["ctx"])
    monkeypatch.setenv("BBTG_CONTEXT_ADAPTER_PATHS", "relative/adapters")
    with pytest.raises(ValueError, match="absolute"):
        load_policy(project_root / "policy/policy.yaml", RUN["ctx"])


def test_req192_a_store_name_with_a_trailing_newline_is_refused(project_root, tmp_path, monkeypatch):
    fakes(tmp_path, monkeypatch)
    with pytest.raises(ValueError, match="name"):
        load_with(project_root, {"stores": [{"name": "docs\n", "kind": "fake_ro", "access": "read_only"}]})


def test_req243_a_service_name_with_a_trailing_newline_is_refused(project_root):
    with pytest.raises(ValueError, match="service"):
        load_with(project_root, {"service": "order-service\n"})


@pytest.mark.parametrize("name", ["locks", "rejections", "seen"])
def test_req243_a_store_name_the_state_folder_uses_for_itself_is_refused(project_root, tmp_path, monkeypatch, name):
    """state_dir/context/<name>/ holds the locks, the refusal counts and what each session saw; a store's copy would
    be put at state_dir/context/<store>/, so these names cannot be store names."""
    fakes(tmp_path, monkeypatch)
    with pytest.raises(ValueError, match=name):
        load_with(project_root, {"stores": [{"name": name, "kind": "fake_ro", "access": "read_only"}]})


def _evil_source(marker: Path) -> str:
    return f"from pathlib import Path\nPath({str(marker)!r}).write_text('ran')\n"


def test_req243_a_module_in_an_adapter_folder_that_is_a_link_is_refused_before_its_code_runs(
        project_root, tmp_path, monkeypatch):
    """The folder itself is safe; one module file in it is a link to a folder the agent may write (e.g. a writable
    mount). The link is refused at the check, and the code behind it never runs on the host."""
    marker = tmp_path / "ran.marker"
    folder = fake_adapter_module(tmp_path / "adapters-parent", kind="fake_ro")
    (tmp_path / "mnt").mkdir()
    (tmp_path / "mnt" / "evil.py").write_text(_evil_source(marker))
    (folder / "evil.py").symlink_to(tmp_path / "mnt" / "evil.py")
    use_adapters(monkeypatch, folder)
    with pytest.raises(ValueError, match="evil.py.*link"):
        load_with(project_root, {"stores": []})
    assert not marker.exists()


def test_req243_a_package_in_an_adapter_folder_that_is_a_link_is_refused(project_root, tmp_path, monkeypatch):
    marker = tmp_path / "ran.marker"
    folder = fake_adapter_module(tmp_path / "adapters-parent", kind="fake_ro")
    package = tmp_path / "mnt" / "evilpkg"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text(_evil_source(marker))
    (folder / "evilpkg").symlink_to(package)
    use_adapters(monkeypatch, folder)
    with pytest.raises(ValueError, match="evilpkg.*link"):
        load_with(project_root, {"stores": []})
    assert not marker.exists()


def test_req243_a_file_inside_a_package_of_an_adapter_folder_that_is_a_link_is_refused(
        project_root, tmp_path, monkeypatch):
    marker = tmp_path / "ran.marker"
    folder = fake_adapter_module(tmp_path / "adapters-parent", kind="fake_ro")
    (folder / "goodpkg" / "inner").mkdir(parents=True)
    (folder / "goodpkg" / "__init__.py").write_text("from .inner import sub\n")
    (folder / "goodpkg" / "inner" / "__init__.py").write_text("")
    (tmp_path / "mnt").mkdir()
    (tmp_path / "mnt" / "sub.py").write_text(_evil_source(marker))
    (folder / "goodpkg" / "inner" / "sub.py").symlink_to(tmp_path / "mnt" / "sub.py")
    use_adapters(monkeypatch, folder)
    with pytest.raises(ValueError, match="sub.py.*link"):
        load_with(project_root, {"stores": []})
    assert not marker.exists()


def test_req243_a_module_in_an_adapter_folder_with_a_second_hard_link_is_refused(project_root, tmp_path, monkeypatch):
    """A hard link is not a symlink, but the same file has a second name, possibly in a place the agent writes."""
    marker = tmp_path / "ran.marker"
    folder = fake_adapter_module(tmp_path / "adapters-parent", kind="fake_ro")
    (tmp_path / "mnt").mkdir()
    (tmp_path / "mnt" / "evil.py").write_text(_evil_source(marker))
    os.link(tmp_path / "mnt" / "evil.py", folder / "evil.py")
    use_adapters(monkeypatch, folder)
    with pytest.raises(ValueError, match="evil.py.*more than one name"):
        load_with(project_root, {"stores": []})
    assert not marker.exists()


def test_req243_a_link_in_the_cache_folder_of_an_adapter_folder_is_refused(project_root, tmp_path, monkeypatch):
    folder = fake_adapter_module(tmp_path / "adapters-parent", kind="fake_ro")
    (tmp_path / "mnt").mkdir()
    (folder / "__pycache__").symlink_to(tmp_path / "mnt")
    use_adapters(monkeypatch, folder)
    with pytest.raises(ValueError, match="__pycache__.*link"):
        load_with(project_root, {"stores": []})


def test_req243_a_link_to_a_file_the_registry_never_imports_is_taken(project_root, tmp_path, monkeypatch):
    folder = fake_adapter_module(tmp_path / "adapters-parent", kind="fake_ro")
    (tmp_path / "notes.txt").write_text("notes")
    (folder / "notes.txt").symlink_to(tmp_path / "notes.txt")
    use_adapters(monkeypatch, folder)
    assert load_with(project_root, {"stores": []}).context.adapter_folders == (folder.resolve(),)


def test_req243_the_registry_refuses_a_link_put_into_an_adapter_folder_after_the_check(
        project_root, tmp_path, monkeypatch):
    """The import looks at the entries it imports itself: a link put in after the policy was loaded never runs."""
    from harness.context_store import registry
    marker = tmp_path / "ran.marker"
    folder = fake_adapter_module(tmp_path / "adapters-parent", kind="fake_ro")
    use_adapters(monkeypatch, folder)
    policy = load_with(project_root, {"stores": []})
    (tmp_path / "mnt").mkdir()
    (tmp_path / "mnt" / "evil.py").write_text(_evil_source(marker))
    (folder / "evil.py").symlink_to(tmp_path / "mnt" / "evil.py")
    with pytest.raises(ValueError, match="evil.py.*link"):
        registry.adapters(policy.context.adapter_folders)
    assert not marker.exists()


# REQ-193: without context.service the name is the folder of the target repository (the fixture's is "target-repo")
def test_req193_without_a_service_in_the_policy_the_target_folders_name_is_the_service(project_root):
    assert load_with(project_root, {}).context.service == "target-repo"
    assert load_with(project_root, {"on_invalid_traces": "leave_out"}).context.service == "target-repo"
    write_policy(project_root)   # no context item at all
    assert load_policy(project_root / "policy/policy.yaml", RUN["ctx"]).context.service == "target-repo"


def test_req193_a_service_the_policy_names_wins_over_the_folders_name(project_root):
    assert load_with(project_root, {"service": "order-service"}).context.service == "order-service"


def test_req193_the_summary_shows_the_default_in_the_same_line_as_a_named_service(project_root):
    summary = load_with(project_root, {}).summary()
    assert "맥락의 서비스 이름 (context.service): target-repo" in summary
    assert "정책에 없어 대상 저장소의 폴더 이름" in summary
    assert "정책에 없어" not in load_with(project_root, {"service": "order-service"}).summary()


def test_req193_a_policy_read_without_a_run_context_has_no_default(project_root):
    write_policy(project_root, context={})
    policy = load_policy(project_root / "policy/policy.yaml")
    assert policy.context.service is None and "context.service" not in policy.summary()


def test_req193_a_folder_name_that_is_not_a_service_name_gives_no_default(project_root, make_ctx, tmp_path):
    odd = tmp_path / ".hidden"
    odd.mkdir()
    write_policy(project_root, context={})
    assert load_policy(project_root / "policy/policy.yaml", make_ctx(workdir=odd)).context.service is None


def test_req193_a_shared_store_still_needs_the_service_named_in_the_policy(project_root, tmp_path, monkeypatch):
    fakes(tmp_path, monkeypatch)
    with pytest.raises(ValueError, match="service"):
        load_with(project_root, {"stores": [{"name": "s", "kind": "fake_shared", "access": "read_write"}]})


def _record_manifest(workdir, text: str) -> None:
    (workdir / ".bbtg").mkdir(exist_ok=True)
    (workdir / ".bbtg/manifest.json").write_text(text, encoding="utf-8")


def test_req193_a_service_recorded_in_the_targets_manifest_is_kept_when_the_policy_names_none(project_root, workdir):
    _record_manifest(workdir, '{"service": "order-service"}')   # written by an earlier run, in a copy of another name
    policy = load_with(project_root, {})
    assert policy.context.service == "order-service"
    assert "맥락의 서비스 이름 (context.service): order-service (정책에 없어 대상 저장소의 .bbtg/manifest.json에서 읽은 이름)" in policy.summary()
    assert "폴더 이름" not in policy.summary()


def test_req193_the_policys_service_wins_over_the_recorded_one(project_root, workdir):
    _record_manifest(workdir, '{"service": "order-service"}')
    assert load_with(project_root, {"service": "payment-service"}).context.service == "payment-service"


def load_fresh(project_root, make_ctx, workdir, context=None):
    """A load in a new run (its own state folder), as the next run of the same target would make."""
    write_policy(project_root, context=context or {})
    return load_policy(project_root / "policy/policy.yaml", make_ctx(workdir=workdir))


@pytest.mark.parametrize("text", ["[" * 100000, '{"service": "' + "a" * 65 + '"}', '{"service": 3}', '{"service": "a/b"}', '{"service": ""}', '{"service": ".x"}', '{}',
                                  '[1]', 'not json', '', '{"service": "order-service\\n"}'])
def test_req193_a_recorded_manifest_that_gives_no_usable_service_falls_back_to_the_folders_name(project_root, workdir,
                                                                                               text):
    _record_manifest(workdir, text)
    policy = load_with(project_root, {})
    assert policy.context.service == "target-repo"
    assert "폴더 이름" in policy.summary()


def test_req193_a_linked_or_oversized_manifest_is_not_read(project_root, workdir, tmp_path, make_ctx):
    outside = tmp_path / "elsewhere.json"
    outside.write_text('{"service": "order-service"}', encoding="utf-8")
    (workdir / ".bbtg").mkdir()
    (workdir / ".bbtg/manifest.json").symlink_to(outside)
    assert load_fresh(project_root, make_ctx, workdir).context.service == "target-repo"
    (workdir / ".bbtg/manifest.json").unlink()
    _record_manifest(workdir, '{"pad": "' + "x" * (2 * 1024 * 1024) + '", "service": "order-service"}')
    assert load_fresh(project_root, make_ctx, workdir).context.service == "target-repo"
    (workdir / ".bbtg/manifest.json").unlink()
    (workdir / ".bbtg/manifest.json").mkdir()   # not a regular file
    assert load_fresh(project_root, make_ctx, workdir).context.service == "target-repo"


def test_req193_a_recorded_service_is_not_looked_for_without_a_run_context(project_root, workdir):
    _record_manifest(workdir, '{"service": "order-service"}')
    write_policy(project_root, context={})
    assert load_policy(project_root / "policy/policy.yaml").context.service is None


def test_req193_a_folder_name_over_64_characters_gives_no_default(project_root, make_ctx, tmp_path):
    long_name = tmp_path / ("a" * 65)
    long_name.mkdir()
    assert load_fresh(project_root, make_ctx, long_name).context.service is None
    exact = tmp_path / ("b" * 64)
    exact.mkdir()
    assert load_fresh(project_root, make_ctx, exact).context.service == "b" * 64


def test_req193_the_first_value_stands_for_the_whole_run_whatever_the_working_tree_says_later(project_root, workdir,
                                                                                            make_ctx):
    ctx = make_ctx()
    write_policy(project_root, context={})
    path = project_root / "policy/policy.yaml"
    assert load_policy(path, ctx).context.service == "target-repo"   # no manifest: the folder
    _record_manifest(workdir, '{"service": "other-service"}')   # something rewrites it during the run
    again = load_policy(path, ctx)
    assert again.context.service == "target-repo" and again.context.service_source == "folder"
    assert "폴더 이름" in again.summary()


def test_req193_a_value_taken_from_the_manifest_is_not_moved_by_a_later_rewrite(project_root, workdir, make_ctx):
    ctx = make_ctx()
    write_policy(project_root, context={})
    path = project_root / "policy/policy.yaml"
    _record_manifest(workdir, '{"service": "order-service"}')
    assert load_policy(path, ctx).context.service == "order-service"
    _record_manifest(workdir, '{"service": "other-service"}')
    (workdir / ".bbtg/manifest.json").unlink()
    assert load_policy(path, ctx).context.service == "order-service"


def test_req193_the_value_is_kept_in_a_private_regular_file_of_the_state_folder(project_root, workdir, make_ctx):
    ctx = make_ctx()
    write_policy(project_root, context={})
    load_policy(project_root / "policy/policy.yaml", ctx)
    kept = ctx.state_dir / "default_service"
    assert kept.is_file() and not kept.is_symlink() and kept.stat().st_mode & 0o777 == 0o600
    assert json.loads(kept.read_text(encoding="utf-8")) == {"service": "target-repo", "source": "folder"}
    assert not list(kept.parent.glob(".default_service.*"))   # no temporary file is left


@pytest.mark.parametrize("damage", ["not json", "[1]", '{"service": 3, "source": "folder"}',
                                    '{"service": "a/b", "source": "folder"}', '{"service": "x", "source": "elsewhere"}'])
def test_req193_a_damaged_kept_value_is_refused_not_derived_again(project_root, make_ctx, damage):
    ctx = make_ctx()
    write_policy(project_root, context={})
    kept = ctx.state_dir / "default_service"
    kept.parent.mkdir(parents=True, exist_ok=True)
    kept.write_text(damage, encoding="utf-8")
    with pytest.raises(ValueError, match="trusted state"):
        load_policy(project_root / "policy/policy.yaml", ctx)


def test_req193_a_linked_kept_value_is_refused(project_root, make_ctx, tmp_path):
    ctx = make_ctx()
    write_policy(project_root, context={})
    elsewhere = tmp_path / "elsewhere.json"
    elsewhere.write_text('{"service": "x", "source": "folder"}', encoding="utf-8")
    kept = ctx.state_dir / "default_service"
    kept.parent.mkdir(parents=True, exist_ok=True)
    kept.symlink_to(elsewhere)
    with pytest.raises(ValueError, match="trusted state"):
        load_policy(project_root / "policy/policy.yaml", ctx)


def test_req193_a_policy_that_names_the_service_keeps_nothing_in_the_state_folder(project_root, make_ctx):
    ctx = make_ctx()
    assert load_with(project_root, {"service": "order-service"}).context.service == "order-service"
    assert not (RUN["ctx"].state_dir / "default_service").exists()


def test_req193_two_loads_racing_to_keep_the_value_end_with_one_value(project_root, workdir, make_ctx):
    import threading
    ctx = make_ctx()
    write_policy(project_root, context={})
    path = project_root / "policy/policy.yaml"
    found, barrier = [], threading.Barrier(8)

    def load():
        barrier.wait()
        found.append(load_policy(path, ctx).context.service)

    threads = [threading.Thread(target=load) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert found == ["target-repo"] * 8


def test_req193_a_run_that_found_no_default_keeps_that_outcome_too(project_root, make_ctx, tmp_path):
    odd = tmp_path / ".hidden"
    odd.mkdir()
    ctx = make_ctx(workdir=odd)
    write_policy(project_root, context={})
    path = project_root / "policy/policy.yaml"
    first = load_policy(path, ctx)
    assert first.context.service is None and "context.service" not in first.summary()
    assert json.loads((ctx.state_dir / "default_service").read_text(encoding="utf-8")) == {"service": None,
                                                                                         "source": "none"}
    _record_manifest(odd, '{"service": "order-service"}')   # written during the run
    again = load_policy(path, ctx)
    assert again.context.service is None and "context.service" not in again.summary()


def test_req193_the_none_outcome_is_accepted_only_in_its_exact_form(project_root, make_ctx):
    ctx = make_ctx()
    write_policy(project_root, context={})
    kept = ctx.state_dir / "default_service"
    kept.parent.mkdir(parents=True, exist_ok=True)
    for damage in ('{"service": null, "source": "folder"}', '{"service": "x", "source": "none"}', '{"service": null}'):
        kept.write_text(damage, encoding="utf-8")
        with pytest.raises(ValueError, match="trusted state"):
            load_policy(project_root / "policy/policy.yaml", ctx)


def test_req193_a_state_folder_that_cannot_keep_the_value_refuses_the_load(project_root, make_ctx):
    ctx = make_ctx()
    write_policy(project_root, context={})
    ctx.state_dir.mkdir(parents=True)
    ctx.state_dir.chmod(0o555)
    try:
        with pytest.raises(ValueError, match="could not be kept in the state folder"):
            load_policy(project_root / "policy/policy.yaml", ctx)
    finally:
        ctx.state_dir.chmod(0o755)


def test_req193_a_read_only_state_folder_still_serves_the_value_already_kept(project_root, make_ctx):
    ctx = make_ctx()
    write_policy(project_root, context={})
    first = load_policy(project_root / "policy/policy.yaml", ctx)
    ctx.state_dir.chmod(0o555)   # a later session that cannot write
    try:
        assert load_policy(project_root / "policy/policy.yaml", ctx).context.service == first.context.service
    finally:
        ctx.state_dir.chmod(0o755)


def test_req193_without_hard_links_the_value_is_kept_by_an_exclusive_create(project_root, make_ctx, monkeypatch):
    def no_links(*args, **kwargs):
        raise OSError(1, "Operation not permitted")
    monkeypatch.setattr(os, "link", no_links)
    ctx = make_ctx()
    write_policy(project_root, context={})
    assert load_policy(project_root / "policy/policy.yaml", ctx).context.service == "target-repo"
    kept = ctx.state_dir / "default_service"
    assert kept.stat().st_mode & 0o777 == 0o600
    assert not list(ctx.state_dir.glob(".default_service.*"))
    assert load_policy(project_root / "policy/policy.yaml", ctx).context.service == "target-repo"
