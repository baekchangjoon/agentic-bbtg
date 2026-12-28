"""The files a run started with, and which new files lie outside the configured test folder."""
import json
import time

import pytest

from evaluator.procgroup import Terminated
from harness.placement import BUILD_FILES, NoStartRecord, misplaced, read_start, record_start
from harness.policy import load_policy
from harness.sandbox import CommandResult, ListingError, Sandbox
from tests.harness.conftest import git

START = frozenset({"pom.xml", "svc/build.gradle", "src/order/pom.xml", "docs/a.md", "src/main/java/com/A.java"})
RECORD = "start-files.json"


# --- which new files are out of place -----------------------------------------------------------------------------

@pytest.mark.parametrize("path", ["src/bbtg/A.java", "svc/src/bbtg/x/A.java", "src/order/src/bbtg/A.java",
                                  ".bbtg/runs/1.json", ".gitignore", "docs/.gitignore"])
def test_req300_allowed(path):
    assert misplaced([path], START, "src/bbtg") == []


@pytest.mark.parametrize("path", ["A.java", "src/test/A.java", "docs/src/bbtg/A.java", "new/src/bbtg/A.java",
                                  "src/bbtg", "src/bbtg2/A.java", ".bbtg2/x", "foo.gitignore", "svc/pom.xml"])
def test_req300_refused(path):
    assert misplaced([path], START, "src/bbtg") == [path]


@pytest.mark.parametrize("name", sorted(BUILD_FILES))
def test_req300_each_build_file_marks_a_module(name):
    assert misplaced(["m/src/bbtg/A.java"], frozenset({f"m/{name}"}), "src/bbtg") == []
    # only the folder right above the build file is the module, and only that exact name marks one
    assert misplaced(["m/src/bbtg/A.java"], frozenset({f"m/sub/{name}"}), "src/bbtg") == ["m/src/bbtg/A.java"]
    assert misplaced(["m/src/bbtg/A.java"], frozenset({f"m/x{name}"}), "src/bbtg") == ["m/src/bbtg/A.java"]


def test_req300_a_build_file_of_the_run_marks_no_module():
    new = ["new/src/bbtg/A.java", "new/pom.xml"]
    assert misplaced(new, START, "src/bbtg") == sorted(new)


def test_req300_the_answer_is_sorted():
    assert misplaced(["z.txt", "src/bbtg/A.java", "a.txt"], START, "src/bbtg") == ["a.txt", "z.txt"]


def test_req302_what_was_there_is_not_out_of_place():
    assert misplaced(["docs/a.md", "docs/b.md"], START, "src/bbtg") == ["docs/b.md"]


def test_req301_follows_the_given_folder():
    new = ["qa/blackbox/A.java", "svc/qa/blackbox/A.java", "src/bbtg/A.java"]
    assert misplaced(new, START, "qa/blackbox") == ["src/bbtg/A.java"]
    inside_a_package = "src/main/java/com/bbtg/A.java"
    assert misplaced([inside_a_package, "bbtg/A.java", "svc/bbtg/A.java"], START, "bbtg") == [inside_a_package]


# --- the record ---------------------------------------------------------------------------------------------------

class FakeSandbox:
    """Answers as the git container would; `listed` is the paths, or what listing them raises."""

    def __init__(self, listed, looked=CommandResult(0, "true\n", False, False)):
        self.listed, self.looked = listed, looked

    def exec(self, command, timeout_s=600):
        return _answer(self.looked)

    def paths(self, command, timeout_s=300):
        return _answer(self.listed)


def _answer(value):
    if isinstance(value, BaseException):
        raise value
    return value


def test_req303_start_round_trip(tmp_path):
    state = tmp_path / "not" / "there yet"
    odd = b"caf\xff.txt".decode("utf-8", "surrogateescape")
    record_start(state, FakeSandbox(["문서/한글 이름.md", "a b.txt", odd, "line\nbreak", "old/", "a b.txt"]))
    assert read_start(state) == {"문서/한글 이름.md", "a b.txt", odd, "line\nbreak", "old"}
    assert [path.name for path in state.iterdir()] == [RECORD]


def test_req303_an_empty_repository_has_an_empty_start(tmp_path):
    record_start(tmp_path, FakeSandbox([]))
    assert read_start(tmp_path) == frozenset()


@pytest.mark.parametrize("sandbox, reason", [
    (FakeSandbox(ListingError("the listing broke")), "the listing broke"),
    (FakeSandbox([], looked=CommandResult(128, "fatal: not a git repository\n", False, False)),
     "fatal: not a git repository"),
    (FakeSandbox([], looked=CommandResult(None, "", True, False)), "git did not answer"),
    (FakeSandbox([], looked=FileNotFoundError("no docker here")), "no docker here"),
    (FakeSandbox([], looked=RuntimeError("could not start container")), "could not start container"),
])
def test_req303_a_failed_listing_leaves_its_reason(tmp_path, sandbox, reason):
    record_start(tmp_path, sandbox)
    with pytest.raises(NoStartRecord, match=reason):
        read_start(tmp_path)


@pytest.mark.parametrize("stop", [KeyboardInterrupt(), Terminated("SIGTERM")])
def test_req303_a_stop_passes_and_leaves_no_record(tmp_path, stop):
    with pytest.raises(type(stop)):
        record_start(tmp_path, FakeSandbox(stop))
    assert list(tmp_path.iterdir()) == []


def test_req303_a_record_that_cannot_be_written_raises_nothing(tmp_path):
    blocked = tmp_path / "file"
    blocked.write_text("")
    record_start(blocked, FakeSandbox(["a"]))   # the state folder cannot be made
    with pytest.raises(NoStartRecord):
        read_start(blocked)


def test_req303_an_earlier_record_does_not_outlive_a_failed_write(tmp_path, monkeypatch):
    record_start(tmp_path, FakeSandbox(["before.txt"]))
    monkeypatch.setattr("harness.placement.os.replace", lambda *args: _answer(OSError("disk full")))
    record_start(tmp_path, FakeSandbox(["after.txt"]))
    with pytest.raises(NoStartRecord):
        read_start(tmp_path)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("content", [None, '{"files": ["a", "b', "", "[]", "{}", '{"files": "abc"}',
                                     '{"files": ["a", 1]}', '{"files": ["a"], "error": "cut short"}'])
def test_req303_missing_or_broken_record(tmp_path, content):
    if content is not None:
        (tmp_path / RECORD).write_text(content)
    before = sorted(path.name for path in tmp_path.iterdir())
    with pytest.raises(NoStartRecord) as refused:
        read_start(tmp_path)
    assert str(refused.value)
    assert sorted(path.name for path in tmp_path.iterdir()) == before


# --- Sandbox.paths, without a container ---------------------------------------------------------------------------

def _streaming(monkeypatch, output: bytes, answer):
    def exec_stream(self, argv, *, stdin, out, limit, timeout, env=None):
        out.write(output)
        return answer

    monkeypatch.setattr(Sandbox, "exec_stream", exec_stream)


def test_req303_paths_are_split_at_nul_and_kept_as_they_are(tmp_path, monkeypatch):
    box = Sandbox("run-1234abcd", tmp_path, "image", kind="git")
    _streaming(monkeypatch, "한 글\n.md".encode() + b"\0caf\xff\0", (0, False))
    assert box.paths("list") == ["한 글\n.md", "caf\udcff"]
    _streaming(monkeypatch, b"", (0, False))
    assert box.paths("list") == []


@pytest.mark.parametrize("output, answer", [(b"a\0", (1, False)), (b"a\0", (None, False)), (b"a\0", (None, True)),
                                            (b"a\0b", (0, False))])
def test_req303_a_partial_listing_is_no_listing(tmp_path, monkeypatch, output, answer):
    _streaming(monkeypatch, output, answer)
    with pytest.raises(ListingError):
        Sandbox("run-1234abcd", tmp_path, "image", kind="git").paths("list")


# --- in a real container ------------------------------------------------------------------------------------------

@pytest.fixture
def git_box(make_ctx):
    """The state folder and the git container of one run."""
    def factory():
        ctx = make_ctx()
        image = load_policy(ctx.policy_path, ctx).image
        return ctx.state_dir, Sandbox(ctx.run_id, ctx.workdir, image, kind="git")

    return factory


@pytest.mark.docker
def test_req303_paths_has_no_output_limit(git_box, workdir):
    many = workdir / "many"
    many.mkdir()
    for number in range(30_000):
        (many / f"file-{number:05}.txt").touch()
    state, box = git_box()
    started = time.monotonic()
    record_start(state, box)
    assert time.monotonic() - started < 60
    start = read_start(state)
    assert len(start) == 30_001   # and README.md
    assert {"README.md", "many/file-00000.txt", "many/file-29999.txt"} <= start


@pytest.mark.docker
def test_req303_paths_raises(git_box):
    _, box = git_box()
    with pytest.raises(ListingError):
        box.paths("printf 'a\\0'; exit 3")
    with pytest.raises(ListingError):
        box.paths("printf 'a\\0'; sleep 30", timeout_s=1)
    assert box.paths("printf 'a\\0b c\\0'") == ["a", "b c"]


@pytest.mark.docker
def test_req303_a_folder_without_git_leaves_the_reason(make_ctx, tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()
    ctx = make_ctx(workdir=plain)
    record_start(ctx.state_dir, Sandbox(ctx.run_id, plain, load_policy(ctx.policy_path, ctx).image, kind="git"))
    with pytest.raises(NoStartRecord, match="not a git repository"):
        read_start(ctx.state_dir)


def _leave_files(repo):
    (repo / ".gitignore").write_text("*.log\n")
    (repo / "run.log").write_text("ignored\n")
    (repo / "한글 이름.md").write_text("untracked\n")
    (repo / "staged.txt").write_text("staged\n")
    git(repo, "add", "staged.txt")
    nested = repo / "old"
    nested.mkdir()
    git(nested, "init", "-q")
    (nested / "inner.txt").write_text("inner\n")
    git(nested, "add", "-A")
    git(nested, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "-m", "inner")


LEFT = {".gitignore", "한글 이름.md", "staged.txt", "old"}


@pytest.mark.docker
@pytest.mark.parametrize("kind", ["committed", "no_commit", "submodule"])
def test_req302_start_holds_what_was_there(git_box, workdir, tmp_path, kind):
    expected = LEFT | {"README.md"}
    if kind == "no_commit":
        git(workdir, "update-ref", "-d", "HEAD")
        git(workdir, "rm", "-q", "--cached", "README.md")
    elif kind == "committed":
        (workdir / "taken-out.txt").write_text("in the commit, not in the index\n")
        git(workdir, "add", "-A")
        git(workdir, "commit", "-q", "-m", "more")
        git(workdir, "rm", "-q", "taken-out.txt")
        expected |= {"taken-out.txt"}
    else:
        source = tmp_path / "source"
        source.mkdir()
        git(source, "init", "-q")
        (source / "inner.txt").write_text("inner\n")
        git(source, "add", "-A")
        git(source, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "-m", "inner")
        git(workdir, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(source), "sub")
        git(workdir, "commit", "-q", "-m", "submodule")
        expected |= {".gitmodules", "sub"}   # the submodule itself, nothing inside it
    _leave_files(workdir)
    index = (workdir / ".git/index").read_bytes()
    state, box = git_box()
    record_start(state, box)
    assert read_start(state) == expected
    assert (workdir / ".git/index").read_bytes() == index
    assert "files" in json.loads((state / RECORD).read_text(encoding="ascii"))
