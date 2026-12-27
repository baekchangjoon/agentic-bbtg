import os
import textwrap
from pathlib import Path

import pytest

from harness.policy import ContextPolicy, Policy, load_policy, refuse_unsafe_stores
from tests.harness.conftest import REPO_ROOT, write_policy
from tests.harness.context_support import fake_adapter_module


def use_adapters(monkeypatch, *folders: Path) -> None:
    monkeypatch.setenv("BBTG_CONTEXT_ADAPTER_PATHS", os.pathsep.join(str(folder) for folder in folders))


def load_with(project_root: Path, context: dict) -> Policy:
    write_policy(project_root, context=context)
    return load_policy(project_root / "policy/policy.yaml")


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
    policy = load_with(project_root, {"stores": [{"name": "docs", "kind": "fake_ro"}]})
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
        load_with(project_root, {"stores": [{"name": "docs", "kind": "fake_ro", "readonly": True}]})


def test_req192_two_stores_of_one_name_are_refused(project_root, tmp_path, monkeypatch):
    fakes(tmp_path, monkeypatch)
    with pytest.raises(ValueError, match="docs"):
        load_with(project_root, {"stores": [{"name": "docs", "kind": "fake_ro"}, {"name": "docs", "kind": "fake_ro"}]})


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
        load_with(project_root, {"stores": [{"name": "Docs", "kind": "fake_ro"}]})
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
    assert load_with(project_root, {"stores": [{"name": "w", "kind": "fake_rw"}]}).context.service is None


def test_req197_a_key_the_schema_of_the_kind_does_not_have_is_refused(project_root, tmp_path, monkeypatch):
    fakes(tmp_path, monkeypatch)
    policy = load_with(project_root, {"stores": [{"name": "docs", "kind": "fake_ro", "answer_authors": ["a"]}]})
    assert policy.context.store("docs").options == {"answer_authors": ["a"]}
    with pytest.raises(ValueError, match="answer_author"):
        load_with(project_root, {"stores": [{"name": "docs", "kind": "fake_ro", "answer_author": ["a"]}]})


def test_req197_a_version_the_kind_does_not_have_is_refused(project_root, tmp_path, monkeypatch):
    fakes(tmp_path, monkeypatch)
    assert load_with(project_root, {"stores": [{"name": "d", "kind": "fake_ro", "version": "2"}]}
                     ).context.store("d").version == "2"
    with pytest.raises(ValueError, match="version"):
        load_with(project_root, {"stores": [{"name": "d", "kind": "fake_ro", "version": "9"}]})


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
    ok = load_with(project_root, {"stores": [{"name": "c", "kind": "fake_checked", "location": "/x"}]})
    assert ok.context.store("c").options == {"location": "/x"}
    with pytest.raises(ValueError, match="transport") as raised:
        load_with(project_root, {"stores": [{"name": "c", "kind": "fake_checked", "location": "ext::sh -c x"}]})
    assert "c" in str(raised.value)


def test_req198_a_token_env_name_is_added_to_the_names_to_hide(project_root, tmp_path, monkeypatch):
    use_adapters(monkeypatch, fake_adapter_module(
        tmp_path, kind="fake_ro", config_schema={"type": "object", "additionalProperties": False,
                                                  "properties": {"token_env": {"type": "string"}}}))
    monkeypatch.setenv("FAKE_STORE_TOKEN", "s3cr3t-dummy")
    write_policy(project_root, secrets={"env_names": ["OTHER_NAME"]})
    policy = load_with(project_root, {"stores": [{"name": "d", "kind": "fake_ro", "token_env": "FAKE_STORE_TOKEN"}]})
    assert policy.secret_env_names == ["OTHER_NAME", "FAKE_STORE_TOKEN"]
    assert policy.secret_values() == ["s3cr3t-dummy"]


def test_req181_the_summary_names_stores_and_never_their_locations(project_root, tmp_path, monkeypatch):
    fakes(tmp_path, monkeypatch)
    policy = load_with(project_root, {"service": "svc", "stores": [
        {"name": "shared", "kind": "fake_shared", "access": "read_write",
         "location": "git@example.invalid:team/secret-place.git"},
        {"name": "docs", "kind": "fake_ro", "location": "/abs/private/docs"}]})
    summary = policy.summary()
    assert ("맥락 저장소 (context.stores): traces (repo_folder, 쓰기 가능), shared (fake_shared, 쓰기 가능), "
            "docs (fake_ro, 읽기 전용)") in summary
    assert "secret-place" not in summary and "/abs/private" not in summary


def test_req181_a_location_that_is_not_a_secret_option_is_not_in_the_summary_either(project_root):
    assert "맥락 저장소 (context.stores): traces (repo_folder, 쓰기 가능)" in load_policy(
        project_root / "policy/policy.yaml").summary()


def refused(project_root, make_ctx, store_context=None):
    policy = load_with(project_root, store_context) if store_context else load_policy(project_root / "policy/policy.yaml")
    refuse_unsafe_stores(policy, make_ctx())


def test_req243_a_default_policy_passes_the_check_of_the_places(project_root, make_ctx, monkeypatch):
    monkeypatch.delenv("BBTG_CONTEXT_ADAPTER_PATHS", raising=False)
    refused(project_root, make_ctx)


def test_req243_a_folder_outside_every_refused_place_is_taken(project_root, make_ctx, tmp_path, monkeypatch):
    fakes(tmp_path, monkeypatch)
    outside = tmp_path / "outside-docs"
    outside.mkdir()
    refused(project_root, make_ctx, {"stores": [{"name": "docs", "kind": "fake_ro", "location": str(outside)}]})


def test_req243_a_location_over_a_place_the_agent_could_reach_is_refused(project_root, make_ctx, workdir, tmp_path,
                                                                        monkeypatch):
    fakes(tmp_path, monkeypatch)
    inside = workdir / "docs"
    inside.mkdir()
    places = {"working folder": workdir, "inside the working folder": inside,
              "policy folder": project_root / "policy", "harness code": REPO_ROOT / "harness"}
    for label, place in places.items():
        with pytest.raises(ValueError, match="docs"):
            refused(project_root, make_ctx, {"stores": [{"name": "docs", "kind": "fake_ro", "location": str(place)}]})


def test_req243_a_location_that_holds_the_docker_socket_is_refused(project_root, make_ctx, tmp_path, monkeypatch):
    fakes(tmp_path, monkeypatch)
    socket_folder = tmp_path / "docker-run"
    socket_folder.mkdir()
    monkeypatch.setenv("DOCKER_HOST", f"unix://{socket_folder}/docker.sock")
    with pytest.raises(ValueError, match="Docker socket"):
        refused(project_root, make_ctx, {"stores": [{"name": "docs", "kind": "fake_ro", "location": str(tmp_path)}]})


def test_req243_an_option_that_is_not_a_secret_option_is_not_taken_for_a_place(project_root, make_ctx, workdir, tmp_path,
                                                                                monkeypatch):
    fakes(tmp_path, monkeypatch)
    refused(project_root, make_ctx, {"stores": [{"name": "docs", "kind": "fake_ro", "answer_authors": [str(workdir)]}]})


def test_req243_an_adapter_folder_inside_the_working_folder_is_refused(project_root, make_ctx, workdir, monkeypatch):
    use_adapters(monkeypatch, fake_adapter_module(workdir, kind="fake_ro"))
    with pytest.raises(ValueError, match="working folder"):
        refused(project_root, make_ctx)


def test_req243_an_adapter_folder_that_is_not_an_absolute_path_is_refused(project_root, make_ctx, monkeypatch):
    monkeypatch.setenv("BBTG_CONTEXT_ADAPTER_PATHS", "relative/adapters")
    with pytest.raises(ValueError, match="absolute"):
        refused(project_root, make_ctx)


def test_req243_an_adapter_folder_outside_every_refused_place_is_taken(project_root, make_ctx, tmp_path, monkeypatch):
    use_adapters(monkeypatch, fake_adapter_module(tmp_path, kind="fake_ro"))
    refused(project_root, make_ctx)
