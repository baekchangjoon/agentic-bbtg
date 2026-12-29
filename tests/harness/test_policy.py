import pytest
import yaml

from harness.policy import load_policy
from tests.harness.conftest import REPO_ROOT, write_policy


def test_default_policy_is_minimal(project_root):
    policy = load_policy(project_root / "policy/policy.yaml")
    assert policy.action_mode("delete") == "execute"
    assert policy.action_mode("anything-unlisted") == "execute"
    assert policy.final_check_enabled is True and policy.host_commands is False
    assert policy.limits.max_cost is None and policy.limits.max_sessions is None
    assert policy.limits.max_delegate_depth is None and policy.limits.max_wall_minutes is None
    assert policy.format_rules == []


def test_unlisted_action_follows_default(project_root):
    write_policy(project_root, actions={"default": "notify_only", "delete": "execute"})
    policy = load_policy(project_root / "policy/policy.yaml")
    assert policy.action_mode("quarantine") == "notify_only"
    assert policy.action_mode("delete") == "execute"


def test_summary_names_what_is_enforced(project_root):
    summary = load_policy(project_root / "policy/policy.yaml").summary()
    assert "final_check" in summary and "host_commands" in summary and "delete" in summary


def test_req076_evaluation_policy(project_root, make_ctx, fake_runtime):
    from harness.entry import run

    policy = load_policy(project_root / "policy/policy.yaml")
    assert policy.evaluation_before_commit == "full" and policy.evaluation_repeats == 2
    assert ("커밋 전 평가 (evaluation, 만들거나 고친 모든 테스트에 해당한다): "
            "before_commit=full, repeats=2") in policy.summary()

    write_policy(project_root, evaluation={"before_commit": "format", "repeats": 1})
    runtime = fake_runtime([lambda tools, message: "done"])
    run(make_ctx(), runtime)
    assert "before_commit=format, repeats=1" in runtime.messages[0]

    write_policy(project_root, evaluation={"before_commit": "partial", "repeats": 2})
    with pytest.raises(ValueError, match="before_commit"):
        load_policy(project_root / "policy/policy.yaml")
    write_policy(project_root, evaluation={"before_commit": "full", "repeats": 0})
    with pytest.raises(ValueError, match="repeats"):
        load_policy(project_root / "policy/policy.yaml")


def test_req098_no_extra_folder_is_attached_by_default(project_root):
    policy = load_policy(project_root / "policy/policy.yaml")
    assert policy.mounts == []
    assert "mounts" not in policy.summary()


def test_req098_mounts_are_read_and_named_in_the_summary(project_root, tmp_path):
    cache, seed = tmp_path / "cache", tmp_path / "seed"
    cache.mkdir()
    seed.mkdir()
    write_policy(project_root, mounts=[
        {"host": str(cache), "container": "/root/.m2"},
        {"host": str(seed), "container": "/seed/", "read_only": True},
    ])
    policy = load_policy(project_root / "policy/policy.yaml")
    assert [(m.host, m.container, m.read_only) for m in policy.mounts] == [
        (cache.resolve(), "/root/.m2", False), (seed.resolve(), "/seed", True)]
    summary = policy.summary()
    assert "/root/.m2 (쓰기 가능)" in summary and "/seed (읽기 전용)" in summary
    assert str(cache) not in summary and str(seed) not in summary


def test_req098_host_that_is_a_link_is_attached_as_the_folder_it_points_to(project_root, tmp_path):
    real, link = tmp_path / "real", tmp_path / "link"
    real.mkdir()
    link.symlink_to(real)
    write_policy(project_root, mounts=[{"host": str(link), "container": "/cache"}])
    assert load_policy(project_root / "policy/policy.yaml").mounts[0].host == real.resolve()


@pytest.mark.parametrize("entry, word", [
    ({"host": "relative/path", "container": "/cache"}, "absolute"),
    ({"host": "/no/such/folder/anywhere", "container": "/cache"}, "folder"),
    ({"host": "{cache}", "container": "cache"}, "absolute"),
    ({"host": "{cache}", "container": "/work"}, "/work"),
    ({"host": "{cache}", "container": "/work/target"}, "/work"),
    ({"host": "{cache}", "container": "/"}, "container"),
    ({"host": "{cache}", "container": "/root/../work"}, "/work"),
    ({"host": "{cache}", "container": "//work"}, "/work"),
    ({"host": "{cache}", "container": "//work/target"}, "/work"),
    ({"host": "{cache}", "container": "//run"}, "/run"),
    ({"host": "{cache}", "container": "/proc"}, "/proc"),
    ({"host": "{cache}", "container": "/a\"b"}, "quote"),
    ({"host": "{cache}", "container": "/work\nx"}, "control character"),
    ({"host": "{cache}", "container": "/seed\rx"}, "control character"),
    ({"host": "{cache}", "container": "/seed", "readonly": True}, "unknown keys"),
    ({"host": "{cache}", "container": "/seed", "ro": True}, "unknown keys"),
    ({"host": "{cache}", "container": "/run"}, "/run"),
    ({"host": "{cache}", "container": "/opt"}, "quality-skills"),
    ({"host": "{cache}", "container": "/opt/quality-skills/restassured-unslop"}, "quality-skills"),
    ({"host": "{cache}", "container": "/a,readonly"}, "comma"),
    ({"host": "{file}", "container": "/cache"}, "folder"),
    ({"host": "{cache}"}, "container"),
    ({"host": "{cache}", "container": "/cache", "read_only": "yes"}, "read_only"),
    ("{cache}:/cache", "host"),
])
def test_req098_wrong_mount_is_refused(project_root, tmp_path, entry, word):
    cache = tmp_path / "cache"
    cache.mkdir()
    (tmp_path / "file").write_text("x")
    fill = lambda value: (value.replace("{cache}", str(cache)).replace("{file}", str(tmp_path / "file"))
                          if isinstance(value, str) else value)
    entry = {key: fill(value) for key, value in entry.items()} if isinstance(entry, dict) else fill(entry)
    write_policy(project_root, mounts=[entry])
    with pytest.raises(ValueError, match=word):
        load_policy(project_root / "policy/policy.yaml")


def test_req098_two_mounts_at_overlapping_places_are_refused(project_root, tmp_path):
    cache = tmp_path / "cache"
    cache.mkdir()
    other = tmp_path / "other"
    other.mkdir()
    for second in ("/root/.m2", "/root/.m2/repository", "/root"):
        write_policy(project_root, mounts=[{"host": str(cache), "container": "/root/.m2"},
                                           {"host": str(other), "container": second}])
        with pytest.raises(ValueError, match="places overlap"):
            load_policy(project_root / "policy/policy.yaml")


def test_req098_two_mounts_of_overlapping_host_folders_are_refused(project_root, tmp_path):
    """A folder inside a writable mount is the agent's to replace with a link to anywhere."""
    cache = tmp_path / "cache"
    (cache / "inner").mkdir(parents=True)
    for second in (cache, cache / "inner", tmp_path):
        write_policy(project_root, mounts=[{"host": str(cache), "container": "/a"},
                                           {"host": str(second), "container": "/b"}])
        with pytest.raises(ValueError, match="host folders overlap"):
            load_policy(project_root / "policy/policy.yaml")


def test_req098_mounts_that_are_not_a_list_are_refused(project_root, tmp_path):
    write_policy(project_root, mounts={"host": str(tmp_path), "container": "/cache"})
    with pytest.raises(ValueError, match="must be a list"):
        load_policy(project_root / "policy/policy.yaml")


# --- REQ-297: tests.dir ------------------------------------------------------------------------

@pytest.mark.parametrize("tests", [None, {}])
def test_req297_default(project_root, tests):
    path = project_root / "policy/policy.yaml"
    write_policy(project_root, tests=tests)
    assert load_policy(path).tests_dir == "src/bbtg"

    data = yaml.safe_load(path.read_text())
    del data["tests"]
    path.write_text(yaml.safe_dump(data, allow_unicode=True))
    assert load_policy(path).tests_dir == "src/bbtg"


def test_req297_shipped_policy_names_the_default():
    assert yaml.safe_load((REPO_ROOT / "policy/policy.yaml").read_text())["tests"] == {"dir": "src/bbtg"}


@pytest.mark.parametrize("given, read", [("qa/blackbox/", "qa/blackbox"), (".github/tests", ".github/tests")])
def test_req297_accepts(project_root, given, read):
    write_policy(project_root, tests={"dir": given})
    assert load_policy(project_root / "policy/policy.yaml").tests_dir == read


REFUSED = [[], "", False, "src/bbtg", {"directory": "x"}, {"dir": None}, {"dir": ""}, {"dir": "  "}, {"dir": 3},
           *({"dir": value} for value in (
               "/abs", "a\\b", "a\nb", ".", "./a", "a/./b", "..", "a/../b", "a//b", "qa/blackbox//",
               ".git", "a/.GIT", ".git.", "GIT~1", ".g\u200cit", ".bbtg", "a/.BBTG", ".bbtg-eval",
               "src", "SRC", "src/main", "src/main/x", "qa/src/main", "SRC/Main",
               # names a file system may take for one of those above
               ".bbtg.", ".b\u200cbtg", "a/.bbtg-eval ", "src.", "s\u200drc", "src/main.", "qa/src /main",
               "a/.\u200c/b", "a/.. /b", "a/.../b", "a/ /b", "a/\u200c"))]


@pytest.mark.parametrize("tests", REFUSED)
def test_req297_refused_before_any_session(make_ctx, project_root, fake_runtime, tests):
    from harness.entry import run

    write_policy(project_root, tests=tests)
    ctx, runtime = make_ctx(), fake_runtime([])
    with pytest.raises(ValueError, match="tests"):
        run(ctx, runtime)
    assert runtime.specs == [] and not ctx.state_dir.exists()


def test_req297_cli_exits_with_2(workdir, project_root, capsys, monkeypatch):
    from harness import cli

    write_policy(project_root, tests={"dir": "src"})
    monkeypatch.setattr(cli, "make_runtime", lambda name, model, outermost: object())
    code = cli.main(["run", "--workdir", str(workdir), "--request", "r", "--project-root", str(project_root)])
    assert code == 2
    error = capsys.readouterr().err
    assert error.startswith("bbtg: ") and "tests.dir" in error
