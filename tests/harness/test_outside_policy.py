"""The policy side of the stores that read answers from outside services (Task 3 of the answers plan): a store that is
switched off, a default version, and the environment variables an adapter names as secret. Fake adapters stand in for
the real kinds, which are asked at the end."""
from __future__ import annotations

import os
from types import SimpleNamespace

import pytest
import yaml

from harness.context import MAIN_AGENT
from harness.context_store import registry
from harness.context_store.service import ContextService
from harness.policy import load_policy
from harness.records import RecordStore
from tests.harness.conftest import REPO_ROOT, write_policy
from tests.harness.context_support import fake_adapter_module
from tests.harness.outside_support import CASES, SINCE, STORE, Fakes, each_case

OUTSIDE_KINDS = {"github", "gitlab", "jira", "slack", "teams"}
FAKE_TOKEN = "fake-token-value-0001"
FAKE_USER = "fake-user-value-0002"


def token_schema(*keys: str) -> dict:
    return {"type": "object", "additionalProperties": False,
            "properties": {key: {"type": "string"} for key in ("location", *keys)}}


def notify_never(kind: str, text: str) -> tuple[bool, str]:
    raise AssertionError("reading and listing never notify")


@pytest.fixture
def load(make_ctx, project_root, monkeypatch, tmp_path):
    """load(entries, adapters=[options of fake_adapter_module, ...], ctx=None) -> Policy. With no adapters there is
    one, kind fake_out with the versions 1 and 2."""

    def factory(entries: list[dict], adapters: list[dict] | None = None, ctx=None, named_service: str | None = "svc"):
        adapters = adapters if adapters is not None else [{}]
        folders = [fake_adapter_module(tmp_path, **{"kind": "fake_out", "versions": ("1", "2"), **options})
                   for options in adapters]
        monkeypatch.setenv("BBTG_CONTEXT_ADAPTER_PATHS", os.pathsep.join(str(folder) for folder in folders))
        context = {"service": named_service, "stores": entries} if named_service else {"stores": entries}
        write_policy(project_root, context=context)
        return load_policy(project_root / "policy/policy.yaml", ctx or make_ctx())

    return factory


@pytest.fixture
def service(make_ctx, load):
    def factory(entries: list[dict], adapters: list[dict] | None = None) -> ContextService:
        ctx = make_ctx()
        policy = load(entries, adapters, ctx)
        return ContextService(ctx, MAIN_AGENT, policy,
                              RecordStore(ctx.state_dir, ctx.run_id, policy.secret_values()), notify_never)

    return factory


def entry(name: str = "ext", **more) -> dict:
    return {"name": name, "kind": "fake_out", "access": "read_only", **more}


def test_req160_a_store_that_is_off_is_in_neither_the_summary_nor_the_stores(load, service):
    policy = load([entry("ext", enabled=False), entry("other")])
    assert "ext" not in [store.name for store in policy.context.stores]
    assert "ext (" not in policy.summary() and "other (" in policy.summary()
    with pytest.raises(KeyError):
        policy.context.store("ext")
    listed = service([entry("ext", enabled=False), entry("other")]).stores()
    assert [found["name"] for found in listed["stores"]] == ["traces", "other"]


def test_req160_calling_a_store_that_is_off_says_there_is_no_such_store(service):
    called = service([entry("ext", enabled=False)], [{"items": [{"id": "a"}]}])
    for answer in (called.list("ext", None, None), called.read("ext", "a")):
        assert answer["ok"] is False and "there is no store 'ext'" in answer["error"]
    assert "ext" not in called._adapters   # nothing was picked, so nothing could have asked the outside service


def test_req160_enabled_is_true_when_left_out(load, service):
    assert load([entry("ext")]).context.store("ext").name == "ext"
    assert load([entry("ext", enabled=True)]).context.store("ext").options == {}
    assert "ext" in [found["name"] for found in service([entry("ext")]).stores()["stores"]]


@pytest.mark.parametrize("off_entry, problem", [
    (entry(enabled=False, surprise="x"), "'surprise' was unexpected"),
    ({"name": "ext", "kind": "fake_out", "access": "read_only", "enabled": False, "location": 5}, r"\.location"),
    ({"name": "ext", "kind": "fake_out", "enabled": False}, r"\.access must be written"),
    ({"name": "ext", "kind": "nowhere", "access": "read_only", "enabled": False}, r"\.kind 'nowhere'"),
    (entry(enabled=False, version="9"), r"\.version '9'"),
], ids=["unknown key", "wrong type", "no access", "unknown kind", "unknown version"])
def test_req160_a_store_that_is_off_is_checked_like_the_others(load, off_entry, problem):
    with pytest.raises(ValueError, match=problem):
        load([off_entry])


def test_req160_a_store_that_is_off_needs_the_keys_its_schema_requires(load):
    schema = {**token_schema("token_env"), "required": ["token_env"]}
    with pytest.raises(ValueError, match="'token_env' is a required property"):
        load([entry(enabled=False)], [{"config_schema": schema}])


def test_req160_a_store_that_is_off_may_not_lie_in_the_working_folder(load, workdir):
    with pytest.raises(ValueError, match="the location lies in the working folder"):
        load([entry(enabled=False, location=str(workdir / "answers"))])


def test_req160_a_store_that_is_off_still_counts_for_the_name_and_the_shared_check(load):
    with pytest.raises(ValueError, match="twice"):
        load([entry("ext", enabled=False), entry("ext")])
    shared = [{"kind": "fake_shared", "writable": True, "shared": True}]
    off = entry("ext", kind="fake_shared", enabled=False)
    with pytest.raises(ValueError, match="context.service"):
        load([off], shared, named_service=None)
    assert [store.name for store in load([off], shared).context.stores] == ["traces"]


@pytest.mark.parametrize("value", ["yes", 1, None, "false", []])
def test_req160_enabled_must_be_true_or_false(load, value):
    with pytest.raises(ValueError, match=r"enabled must be true or false"):
        load([entry("ext", enabled=value)])


@pytest.mark.parametrize("value", [True, False, None, "x"])
def test_req160_traces_cannot_be_switched_off(load, value):
    with pytest.raises(ValueError, match="cannot be switched off"):
        load([{"name": "traces", "kind": "repo_folder", "enabled": value}])


def test_req160_the_shipped_policy_turns_on_no_outside_store():
    policy = load_policy(REPO_ROOT / "policy/policy.yaml")
    assert not OUTSIDE_KINDS & {store.kind for store in policy.context.stores}
    raw = yaml.safe_load((REPO_ROOT / "policy/policy.yaml").read_text())
    assert not OUTSIDE_KINDS & {found.get("kind") for found in (raw.get("context") or {}).get("stores") or []}


TWO_VERSIONS = [
    {"kind": "fake_out", "versions": ("a",), "module_name": "fake_out_a", "default_version": "b",
     "config_schema": {"type": "object", "additionalProperties": False, "required": ["only_a"],
                       "properties": {"only_a": {"type": "string"}}}},
    {"kind": "fake_out", "versions": ("b",), "module_name": "fake_out_b", "default_version": "b",
     "config_schema": {"type": "object", "additionalProperties": False, "required": ["only_b"],
                       "properties": {"only_b": {"type": "string"}}}},
]


def test_req169_the_default_version_is_taken_and_only_its_schema_applies(load):
    policy = load([entry(only_b="x")], TWO_VERSIONS)
    assert policy.context.store("ext").version == "b"
    with pytest.raises(ValueError, match="only_a"):
        load([entry(only_a="x")], TWO_VERSIONS)
    with pytest.raises(ValueError, match="only_b"):
        load([entry()], TWO_VERSIONS)


def test_req169_a_version_that_is_written_is_not_replaced_by_the_default(load):
    assert load([entry(version="a", only_a="x")], TWO_VERSIONS).context.store("ext").version == "a"


def test_req169_a_kind_without_a_default_leaves_the_version_open(load):
    assert load([entry()]).context.store("ext").version is None


def test_req169_a_default_version_nobody_has_is_refused_with_the_versions_there_are(load):
    with pytest.raises(ValueError, match=r"supported versions: \['1', '2'\]"):
        load([entry()], [{"default_version": "3"}])


def test_req169_a_default_that_is_not_there_is_not_looked_at_when_the_version_is_written(load):
    assert load([entry(version="1")], [{"default_version": "3"}]).context.store("ext").version == "1"


def test_req169_two_classes_of_a_kind_with_different_defaults_are_refused(load):
    adapters = [{**TWO_VERSIONS[0], "default_version": "a"}, TWO_VERSIONS[1]]
    with pytest.raises(ValueError, match="default"):
        load([entry(only_b="x")], adapters)


def test_req169_a_default_that_only_one_class_of_the_kind_declares_is_taken(load):
    silent = {key: value for key, value in TWO_VERSIONS[0].items() if key != "default_version"}
    assert load([entry(only_b="x")], [silent, TWO_VERSIONS[1]]).context.store("ext").version == "b"


def load_with_written_version(project_root, make_ctx, monkeypatch, tmp_path, written: str):
    """The policy text has `version: <written>` as it stands, without quotes."""
    folder = fake_adapter_module(tmp_path, kind="fake_out", versions=("2022-11-28",))
    monkeypatch.setenv("BBTG_CONTEXT_ADAPTER_PATHS", str(folder))
    write_policy(project_root, context={"service": "svc", "stores": [entry(version="PLACEHOLDER")]})
    path = project_root / "policy/policy.yaml"
    text = path.read_text()
    assert text.count("version: PLACEHOLDER\n") == 1
    path.write_text(text.replace("version: PLACEHOLDER\n", f"version: {written}\n"))
    return load_policy(path, make_ctx())


def test_a_version_yaml_reads_as_a_date_is_that_version(project_root, make_ctx, monkeypatch, tmp_path):
    policy = load_with_written_version(project_root, make_ctx, monkeypatch, tmp_path, "2022-11-28")
    assert policy.context.store("ext").version == "2022-11-28"


def test_a_version_that_is_a_date_with_a_time_is_refused(project_root, make_ctx, monkeypatch, tmp_path):
    with pytest.raises(ValueError, match="is not one the kind"):
        load_with_written_version(project_root, make_ctx, monkeypatch, tmp_path, "2022-11-28 10:00:00")


def test_req274_every_env_option_is_a_secret_and_token_env_still_is(load, monkeypatch):
    monkeypatch.setenv("FAKE_TOKEN", FAKE_TOKEN)
    monkeypatch.setenv("FAKE_USER", FAKE_USER)
    monkeypatch.setenv("OLD_TOKEN", "fake-token-value-0003")
    with_env_options = {"kind": "fake_env", "versions": ("1",), "env_options": ("token_env", "user_env"),
                        "config_schema": token_schema("token_env", "user_env")}
    without = {"kind": "fake_old", "versions": ("1",), "config_schema": token_schema("token_env")}
    policy = load([entry("one", kind="fake_env", token_env="FAKE_TOKEN", user_env="FAKE_USER"),
                   entry("two", kind="fake_old", token_env="OLD_TOKEN")], [with_env_options, without])
    assert set(policy.secret_values()) == {FAKE_TOKEN, FAKE_USER, "fake-token-value-0003"}
    assert set(policy.secret_env_names) == {"FAKE_TOKEN", "FAKE_USER", "OLD_TOKEN"}


def test_req274_an_option_that_is_not_a_variable_name_is_not_registered(load, monkeypatch):
    monkeypatch.setenv("FAKE_TOKEN", FAKE_TOKEN)
    adapter = {"kind": "fake_env", "versions": ("1",), "env_options": ("token_env", "user_env"),
               "config_schema": {"type": "object", "properties": {"token_env": {}, "user_env": {}, "location": {}}}}
    policy = load([entry("one", kind="fake_env", token_env="FAKE_TOKEN", user_env="")], [adapter])
    assert policy.secret_env_names == ["FAKE_TOKEN"]
    assert load([entry("one", kind="fake_env", token_env="FAKE_TOKEN", user_env=5)], [adapter]).secret_env_names \
        == ["FAKE_TOKEN"]


@pytest.mark.parametrize("env_options", ["token_env", ["token_env"], ("token_env", 5)],
                         ids=["a string", "a list", "not all strings"])
def test_req274_an_adapter_that_names_its_secret_variables_wrongly_is_refused(load, env_options):
    adapter = {"kind": "fake_env", "versions": ("1",), "env_options": env_options,
               "config_schema": token_schema("token_env")}
    with pytest.raises(ValueError, match="env_options must be a tuple of strings"):
        load([entry("one", kind="fake_env", token_env="FAKE_TOKEN")], [adapter])


def test_req274_a_store_that_is_off_still_has_its_variables_hidden(load, monkeypatch):
    monkeypatch.setenv("FAKE_TOKEN", FAKE_TOKEN)
    adapter = {"kind": "fake_env", "versions": ("1",), "env_options": ("token_env",),
               "config_schema": token_schema("token_env")}
    policy = load([entry("one", kind="fake_env", token_env="FAKE_TOKEN", enabled=False)], [adapter])
    assert [store.name for store in policy.context.stores] == ["traces"]
    assert policy.secret_values() == [FAKE_TOKEN]


def test_req274_the_value_of_such_a_variable_in_an_error_text_is_masked_in_the_answer(service, monkeypatch):
    monkeypatch.setenv("FAKE_USER", FAKE_USER)
    adapter = {"kind": "fake_env", "versions": ("1",), "env_options": ("user_env",), "config_schema": token_schema("user_env"),
               "raises": {"list": ("RuntimeError", f"the account {FAKE_USER} was refused")}}
    answer = service([entry("one", kind="fake_env", user_env="FAKE_USER")], [adapter]).list("one", None, None)
    assert answer["ok"] is False
    assert FAKE_USER not in str(answer) and "refused" in answer["error"]


# --- the kinds of stores ----------------------------------------------------------------------------------------------

@each_case
def test_req161_the_store_is_shown(open_store, fakes, case):
    store = open_store(case, fakes)
    [shown] = [found for found in store.stores()["stores"] if found["name"] == STORE]
    assert (shown["kind"], shown["read_only"], shown["write_formats"]) == (case.kind, True, [])
    assert shown["item_kinds"] and "error" not in shown
    assert "since:" in shown["query_help"] and "in:" in shown["query_help"]
    picked = registry.pick(store.policy.context.store(STORE), store._runtime)   # what a real run would take
    assert type(picked) is type(store._adapters[STORE])
    assert fakes.calls() == 0


@each_case
def test_req161_the_summary_has_no_address(open_run, fakes, case):
    summary = open_run(case, fakes, answer_authors=[case.listed_author]).policy.summary()
    assert f"{STORE} ({case.kind}" in summary
    options = [option if isinstance(option, list) else [option] for option in case.entry(fakes).values()]
    values = [value for option in options for value in option]
    assert not [value for value in (*values, case.listed_author) if str(value) in summary]


@each_case
def test_req162_read_write_is_refused(open_run, fakes, case):
    with pytest.raises(ValueError, match="cannot be read_write"):
        open_run(case, fakes, access="read_write")


@each_case
def test_req274_what_must_be_there(open_run, fakes, case):
    open_run(case, fakes)
    for key in case.required:
        with pytest.raises(ValueError, match=key):
            open_run(case, fakes, without=(key,))


@each_case
def test_req160_a_store_that_is_off_is_never_called(open_store, fakes, case):
    store = open_store(case, fakes, enabled=False)
    assert STORE not in [found["name"] for found in store.stores()["stores"]]
    for answer in (store.list(STORE, f"since:{SINCE}", None), store.read(STORE, case.main_id)):
        assert answer["ok"] is False and f"there is no store '{STORE}'" in answer["error"]
    assert fakes.calls() == 0


FIVE = ["github", "gitlab", "jira", "slack", "teams"]


def test_req161_five_stores_side_by_side(all_stores):
    run = all_stores()
    shown = {found["name"]: found for found in run.context.stores()["stores"] if found["name"] != "traces"}
    assert list(shown) == FIVE
    for name, found in shown.items():
        assert (found["kind"], found["read_only"]) == (name, True) and "error" not in found
        assert found["item_kinds"] and "since:" in found["query_help"] and "in:" in found["query_help"]
    for name in ("slack", "teams"):
        assert "thread_lookback_days" in shown[name]["query_help"]
    assert "분" in shown["jira"]["query_help"]
    assert shown["teams"]["kind"] == "teams" and run.policy.context.store("teams").version == "graph-v1.0"
    summary = run.policy.summary()
    assert all(f"{name} ({name}, 읽기 전용)" in summary for name in FIVE)
    secrets = [value for case in CASES.values() for value in case.env.values()]
    addresses = [run.fakes[name].outside.url for name in FIVE]
    assert not [text for text in (*secrets, *addresses, "octo/shop", "group/name", "ORD", "C0123ABCD") if text in summary]
    assert sum(fakes.calls() for fakes in run.fakes.values()) == 0   # showing them asks nobody


MAINS = {case.kind: case.main_id for case in CASES.values()}
FAILURES = [401, 403, 404, "unreachable", 429]
BODY = "본문에 실려 온 긴 글 " * 50


@pytest.mark.parametrize("read", FIVE)
def test_req273_four_out_of_reach_and_the_fifth_is_read(all_stores, unused_port, read):
    failing = {name: failure for name, failure in zip([name for name in FIVE if name != read], FAILURES)}

    def prepare(name: str, fakes: Fakes) -> None:
        failure = failing.get(name)
        if failure == "unreachable":
            fakes.outside.url = f"http://127.0.0.1:{unused_port}"
        elif failure is not None:
            fakes.outside.always = (failure, {"Retry-After": "30"} if failure == 429 else {}, {"message": BODY})

    run = all_stores(prepare)
    asked = {name: [] for name in FIVE}
    for name in FIVE:
        for answer in (run.context.list(name, f"since:{SINCE}", None),
                       run.context.read(name, MAINS[name])):
            asked[name].append(answer)
    for name, answers in asked.items():
        for answer in answers:
            if name == read:
                assert answer["ok"] is True, answer
            else:
                assert answer["ok"] is False and answer["error"] and BODY[:10] not in str(answer)
                assert answer.get("retry_after_s") == (30 if failing[name] == 429 else None)
    for name, failure in failing.items():   # nobody waits and asks again: one request for an answer
        reads = 1 if failure != 404 else {case.kind: case.reads_of_a_missing_item for case in CASES.values()}[name]
        expected = 0 if failure == "unreachable" else 1 + reads
        assert len(run.fakes[name].outside.requests) == expected


def test_every_outside_kind_has_a_case():
    outside = {key for key, adapter in registry.adapters().items() if getattr(adapter, "outside", False)}
    assert {kind for kind, _ in outside} == OUTSIDE_KINDS

    def version_of(case) -> str:
        given = case.entry(Fakes(SimpleNamespace(url="http://example.test"))).get("version")
        if given:
            return given
        versions = sorted(version for kind, version in outside if kind == case.kind)
        default = getattr(registry.adapters()[(case.kind, versions[0])], "default_version", None)
        assert default or len(versions) == 1, "a kind with several versions names its default"
        return default or versions[0]

    assert {(case.kind, version_of(case)) for case in CASES.values()} == outside
