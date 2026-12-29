"""The helpers of tests/live read a token from the environment: a failing test must never print it, not even with
--showlocals and --full-trace. Runs without the network (the address is a closed port on this computer)."""
import os
import subprocess
import sys
import textwrap

from tests.harness.conftest import REPO_ROOT

DUMMY = "dummy-live-token-0f3a9c1e"
FAILING = textwrap.dedent("""
    from tests.live import plain


    def test_a_request_that_fails():
        gitlab_get_all = plain.gitlab_get_all
        gitlab_get_all("http://127.0.0.1:9", "/projects/1")


    def test_a_failure_with_the_request_and_the_headers_in_its_locals():
        headers = plain._gitlab_headers()
        request = plain._request("http://127.0.0.1:9/x", headers)
        assert request is None, request


    def test_a_github_request_that_fails(monkeypatch):
        monkeypatch.setattr(plain, "_get", lambda url, headers: plain._request("http://127.0.0.1:9", headers) and 1 / 0)
        plain.github_get_all("/x")
""")


def test_the_token_is_in_no_output_of_a_failing_helper(tmp_path):
    (tmp_path / "test_failing.py").write_text(FAILING)
    run = subprocess.run(
        [sys.executable, "-m", "pytest", str(tmp_path / "test_failing.py"), "--showlocals", "--full-trace", "-p",
         "no:cacheprovider", "--rootdir", str(tmp_path)],
        cwd=REPO_ROOT, capture_output=True, text=True, timeout=120,
        env={**os.environ, "BBTG_GITLAB_TOKEN": DUMMY, "PYTHONPATH": str(REPO_ROOT)})
    output = run.stdout + run.stderr
    assert "3 failed" in output, "the failing tests must fail for this check to mean anything"
    assert DUMMY not in output
    assert "<secret>" in output


def test_a_live_file_named_on_the_command_line_is_not_collected_without_bbtg_live():
    """collect_ignore_glob does not apply to a path that is named: the hook in tests/live/conftest.py does."""
    environment = {key: value for key, value in os.environ.items() if key != "BBTG_LIVE"}
    run = subprocess.run(
        [sys.executable, "-m", "pytest", "tests/live/test_live_github.py", "tests/live/test_live_gitlab.py", "--co",
         "-q", "-p", "no:cacheprovider"],
        cwd=REPO_ROOT, capture_output=True, text=True, timeout=120, env=environment)
    assert "test_req27" not in run.stdout
    assert "no tests collected" in run.stdout + run.stderr or "deselected" in run.stdout
