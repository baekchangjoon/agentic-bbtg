"""The helpers of tests/live read a token from the environment: a failing test must never print it, not even with
--showlocals and --full-trace. Runs without the network (the address is a closed port on this computer)."""
import base64
import os
import subprocess
import sys
import textwrap

from tests.harness.conftest import REPO_ROOT
from tests.live import plain

DUMMY = "dummy-live-token-0f3a9c1e"
DUMMY_USER = "dummy.live.user@example.invalid"
DUMMY_OTHER = "dummy-other-token-77c2e0aa"
DUMMY_BASIC = base64.b64encode(f"{DUMMY_USER}:{DUMMY}".encode()).decode()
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


FAILING_JIRA = textwrap.dedent("""
    from tests.live import plain


    def test_a_request_that_fails():
        plain.jira_get("http://127.0.0.1:9", "/rest/api/3/project/X")


    def test_a_failure_with_the_request_and_the_headers_in_its_locals():
        headers = plain._jira_headers()
        request = plain._request("http://127.0.0.1:9/x", headers)
        assert request is None, request
""")


def test_neither_the_account_nor_the_token_of_jira_is_in_an_output_of_a_failing_helper(tmp_path):
    (tmp_path / "test_failing.py").write_text(FAILING_JIRA)
    run = subprocess.run(
        [sys.executable, "-m", "pytest", str(tmp_path / "test_failing.py"), "--showlocals", "--full-trace", "-p",
         "no:cacheprovider", "--rootdir", str(tmp_path)],
        cwd=REPO_ROOT, capture_output=True, text=True, timeout=120,
        env={**os.environ, "BBTG_JIRA_USER": DUMMY_USER, "BBTG_JIRA_TOKEN": DUMMY, "PYTHONPATH": str(REPO_ROOT)})
    output = run.stdout + run.stderr
    assert "2 failed" in output, "the failing tests must fail for this check to mean anything"
    for secret in (DUMMY, DUMMY_USER, DUMMY_BASIC):
        assert secret not in output
    assert "<secret>" in output


def test_a_live_file_named_on_the_command_line_is_not_collected_without_bbtg_live():
    """collect_ignore_glob does not apply to a path that is named: the hook in tests/live/conftest.py does."""
    environment = {key: value for key, value in os.environ.items() if key != "BBTG_LIVE"}
    run = subprocess.run(
        [sys.executable, "-m", "pytest", "tests/live/test_live_github.py", "tests/live/test_live_gitlab.py",
         "tests/live/test_live_jira.py", "--co", "-q", "-p", "no:cacheprovider"],
        cwd=REPO_ROOT, capture_output=True, text=True, timeout=120, env=environment)
    assert run.returncode == 5   # nothing collected
    assert "test_req27" not in run.stdout
    assert "test_req310" not in run.stdout
    assert "no tests collected" in run.stdout + run.stderr or "deselected" in run.stdout


def test_the_report_of_a_live_test_hides_the_values_of_the_token_variables(tmp_path):
    """The second barrier (the hook of tests/live/conftest.py) on a plain local, a message and captured output."""
    (tmp_path / "conftest.py").write_text("from tests.live.conftest import pytest_runtest_makereport  # noqa: F401\n")
    (tmp_path / "test_leaks.py").write_text(textwrap.dedent("""
        import os


        def test_a_plain_local_is_shown():
            value = os.environ["BBTG_GITLAB_TOKEN"]
            print("captured", value)
            assert value == "no", value
    """))
    run = subprocess.run(
        [sys.executable, "-m", "pytest", str(tmp_path / "test_leaks.py"), "--showlocals", "-p", "no:cacheprovider",
         "--rootdir", str(tmp_path), "-q", "--color=no"],
        cwd=REPO_ROOT, capture_output=True, text=True, timeout=120,
        env={**os.environ, "PYTHONPATH": str(REPO_ROOT), "BBTG_GITLAB_TOKEN": DUMMY})
    output = run.stdout + run.stderr
    assert "1 failed" in output
    assert DUMMY not in output
    assert "<secret>" in output


def test_the_address_of_the_instance_may_end_with_a_slash(outside, monkeypatch):
    monkeypatch.setenv("BBTG_GITLAB_TOKEN", DUMMY)
    outside.on("GET", "/gitlab/api/v4/projects/1", (200, {}, {"id": 1}))
    assert plain.gitlab_get_all(outside.url + "/gitlab/", "/projects/1") == {"id": 1}


def test_the_report_of_a_live_test_hides_the_jira_account_and_the_base64_of_account_and_token(tmp_path):
    """The account is no token variable, and the header of Basic is neither: the hook knows both."""
    (tmp_path / "conftest.py").write_text("from tests.live.conftest import pytest_runtest_makereport  # noqa: F401\n")
    (tmp_path / "test_leaks.py").write_text(textwrap.dedent("""
        import base64
        import os


        def test_plain_locals_are_shown():
            user = os.environ["BBTG_JIRA_USER"]
            basic = base64.b64encode(f"{user}:{os.environ['BBTG_JIRA_TOKEN']}".encode()).decode()
            print("captured", user, basic)
            assert user == "no", (user, basic)
    """))
    run = subprocess.run(
        [sys.executable, "-m", "pytest", str(tmp_path / "test_leaks.py"), "--showlocals", "-p", "no:cacheprovider",
         "--rootdir", str(tmp_path), "-q", "--color=no"],
        cwd=REPO_ROOT, capture_output=True, text=True, timeout=120,
        env={**os.environ, "PYTHONPATH": str(REPO_ROOT), "BBTG_JIRA_USER": DUMMY_USER, "BBTG_JIRA_TOKEN": DUMMY})
    output = run.stdout + run.stderr
    assert "1 failed" in output
    for secret in (DUMMY, DUMMY_USER, DUMMY_BASIC):
        assert secret not in output
    assert "<secret>" in output


def test_the_jira_email_addresses_of_an_answer_do_not_reach_the_caller(outside, monkeypatch):
    monkeypatch.setenv("BBTG_JIRA_USER", DUMMY_USER)
    monkeypatch.setenv("BBTG_JIRA_TOKEN", DUMMY)
    outside.on("GET", "/rest/api/3/x", (200, {}, {
        "author": {"accountId": "a1", "emailAddress": "someone@example.invalid"},
        "comments": [{"id": "1", "updateAuthor": {"accountId": "a2", "emailAddress": "other@example.invalid"}}],
        "emailAddress": "top@example.invalid"}))
    answer = plain.jira_get(outside.url, "/rest/api/3/x")
    assert "emailAddress" not in str(answer)
    assert answer["author"] == {"accountId": "a1"}
    assert answer["comments"][0]["updateAuthor"] == {"accountId": "a2"}


def test_the_report_hides_the_basic_header_of_every_token_variable(tmp_path):
    """The wrong token of a test is a token variable too: with the account it makes a Basic header of its own."""
    (tmp_path / "conftest.py").write_text("from tests.live.conftest import pytest_runtest_makereport  # noqa: F401\n")
    (tmp_path / "test_leaks.py").write_text(textwrap.dedent("""
        import base64
        import os


        def test_plain_locals_are_shown():
            other = base64.b64encode(f"{os.environ['BBTG_JIRA_USER']}:{os.environ['BBTG_JIRA_WRONG_TOKEN']}".encode())
            assert other == b"no", other.decode()
    """))
    run = subprocess.run(
        [sys.executable, "-m", "pytest", str(tmp_path / "test_leaks.py"), "--showlocals", "-p", "no:cacheprovider",
         "--rootdir", str(tmp_path), "-q", "--color=no"],
        cwd=REPO_ROOT, capture_output=True, text=True, timeout=120,
        env={**os.environ, "PYTHONPATH": str(REPO_ROOT), "BBTG_JIRA_USER": DUMMY_USER, "BBTG_JIRA_TOKEN": DUMMY,
             "BBTG_JIRA_WRONG_TOKEN": DUMMY_OTHER})
    output = run.stdout + run.stderr
    assert "1 failed" in output
    assert base64.b64encode(f"{DUMMY_USER}:{DUMMY_OTHER}".encode()).decode() not in output
    assert "<secret>" in output


UNREADABLE = textwrap.dedent("""
    import os

    from tests.harness.outside_support import FakeOutside
    from tests.live.test_live_jira import make_store


    def test_a_row_the_adapter_cannot_understand(tmp_path):
        with FakeOutside() as service:
            service.on("GET", "/rest/api/3/project/ORD", (200, {}, {"key": "ORD"}))
            service.on("GET", "/rest/api/3/issue/ORD-1",
                       (200, {}, {"key": 5, "who": {"emailAddress": "@".join(["dummy.person", "example.invalid"])}}))
            os.environ.update(BBTG_JIRA_URL=service.url, BBTG_JIRA_PROJECT="ORD", BBTG_JIRA_USER="account-user",
                              BBTG_JIRA_TOKEN="dummy-token")
            make_store(tmp_path).read("issues/ORD-1")
""")


def test_an_email_address_of_the_adapters_own_answer_is_not_in_a_report(tmp_path):
    """The adapter's answers are not made by plain.py; pytest prints the row that `understood` could not read."""
    (tmp_path / "test_unreadable.py").write_text(UNREADABLE)
    run = subprocess.run(
        [sys.executable, "-m", "pytest", str(tmp_path / "test_unreadable.py"), "--showlocals", "--full-trace", "-p",
         "no:cacheprovider", "--rootdir", str(tmp_path)],
        cwd=REPO_ROOT, capture_output=True, text=True, timeout=120, env={**os.environ, "PYTHONPATH": str(REPO_ROOT)})
    output = run.stdout + run.stderr
    assert "1 failed" in output
    assert "OutsideError" in output, "the failure must be the one of a row that is not understood"
    assert "dummy.person@example.invalid" not in output   # the source in the report writes it in two parts
