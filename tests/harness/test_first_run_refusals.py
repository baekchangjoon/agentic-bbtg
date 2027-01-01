"""What a first user gets wrong before the first run is refused before a session is paid for: exit code 2, one line."""
import subprocess

import pytest

from harness import cli
from harness.sandbox import require_image
from tests.harness.conftest import write_policy


def _main(workdir, project_root, *more):
    return cli.main(["run", "--workdir", str(workdir), "--request", "r", "--project-root", str(project_root), *more])


@pytest.fixture
def no_session(monkeypatch, fake_runtime):
    """The runtime of the run; the test's end shows that no session was started on it."""
    runtime = fake_runtime([])
    monkeypatch.setattr(cli, "make_runtime", lambda name, model, outermost: runtime)
    yield runtime
    assert runtime.specs == []


def _refusal(capsys) -> str:
    err = capsys.readouterr().err
    assert err.startswith("bbtg: ") and len(err.splitlines()) == 1, err
    return err


@pytest.mark.parametrize("kind", ["missing", "file"])
def test_req138_a_working_folder_that_is_not_a_folder_is_refused(kind, tmp_path, project_root, no_session, capsys):
    target = tmp_path / "nope"
    if kind == "file":
        target.write_text("x")
    assert _main(target, project_root) == 2
    err = _refusal(capsys)
    assert str(target) in err and "--workdir" in err
    assert not (project_root / ".run-state").exists()


@pytest.mark.parametrize("kind", ["no repository", "linked worktree"])
def test_req138_a_folder_whose_commands_could_never_run_is_refused(kind, tmp_path, project_root, no_session, capsys):
    """With main_role judge_only the working container refuses to start without a .git folder (Sandbox.ensure)."""
    write_policy(project_root, agent={"main_role": "judge_only"})
    target = tmp_path / "plain"
    target.mkdir()
    if kind == "linked worktree":
        (target / ".git").write_text("gitdir: /elsewhere\n")
    assert _main(target, project_root) == 2
    err = _refusal(capsys)
    assert str(target) in err and "git clone" in err


def test_req138_judge_and_work_still_takes_a_folder_without_a_repository(tmp_path, project_root, make_ctx, monkeypatch):
    write_policy(project_root, agent={"main_role": "judge_and_work"})
    target = tmp_path / "plain"
    target.mkdir()
    reached = []
    monkeypatch.setattr("harness.entry.require_image", reached.append)

    class Ended(ValueError):
        pass

    def stop(project):
        raise Ended

    monkeypatch.setattr("harness.entry.check_goal", stop)
    assert _main(target, project_root) == 2 and reached == []


def test_req138_a_run_without_its_image_is_refused(workdir, project_root, no_session, monkeypatch, capsys):
    def missing(image):
        raise ValueError(f"no image {image}")

    monkeypatch.setattr("harness.entry.require_image", missing)
    assert _main(workdir, project_root) == 2
    assert "no image bbtg-sandbox:" in _refusal(capsys)
    assert not (project_root / ".run-state").exists()


def test_req138_an_unknown_runtime_is_refused_with_the_names_there_are(workdir, project_root, capsys):
    assert _main(workdir, project_root, "--runtime", "kiroo") == 2
    err = _refusal(capsys)
    assert "kiroo" in err and "claude" in err and "kiro" in err.replace("kiroo", "")


# --- harness.sandbox.require_image ---

def _docker(monkeypatch, **results):
    calls = []

    def answer(*args, timeout=None):
        calls.append(args)
        code, err = results["inspect" if args[:2] == ("image", "inspect") else args[0]]
        return subprocess.CompletedProcess(args, code, "", err)

    monkeypatch.setattr("harness.sandbox._docker", answer)
    return calls


def test_an_image_that_is_there_is_not_pulled(monkeypatch):
    calls = _docker(monkeypatch, inspect=(0, ""))
    require_image("bbtg-sandbox:local")
    assert calls == [("image", "inspect", "bbtg-sandbox:local")]


def test_an_image_of_a_registry_is_pulled(monkeypatch, capsys):
    calls = _docker(monkeypatch, inspect=(1, "No such image"), pull=(0, ""))
    require_image("registry.example/bbtg:1")
    assert calls[-1] == ("pull", "registry.example/bbtg:1")
    assert "registry.example/bbtg:1" in capsys.readouterr().err   # a pull can take minutes


def test_a_missing_image_names_the_command_that_builds_it(monkeypatch):
    _docker(monkeypatch, inspect=(1, "No such image"), pull=(1, "pull access denied\nmore"))
    with pytest.raises(ValueError) as refused:
        require_image("bbtg-sandbox:typo")
    said = str(refused.value)
    assert "pull access denied" in said and "execution.image" in said and "\n" not in said
    assert "docker build -f sandbox/Dockerfile -t bbtg-sandbox:typo ." in said


def test_without_docker_the_refusal_says_so(monkeypatch):
    def absent(*args, timeout=None):
        raise FileNotFoundError("docker")

    monkeypatch.setattr("harness.sandbox._docker", absent)
    with pytest.raises(ValueError, match="Docker"):
        require_image("bbtg-sandbox:local")
