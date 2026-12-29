"""A request of an adapter that fails must not print a token in what pytest shows of the failure: not in the default
output (it shows the arguments of the frames), and not with --showlocals --full-trace. Each of the five HTTP adapters
fails in six ways: a 401, a 401 of the API after a good token answer (api_401), a token answer that is not understood
(bad_token) or over the limit of a response (big_token), a malformed status line and a closed port. A token request by
itself fails at each of the two limits of size. The dummy secrets, and their base64, are looked for in the whole output.
No network: the service is a small server on this computer, run by the child process."""
import base64
import os
import subprocess
import sys
import textwrap

import pytest

from tests.harness.conftest import REPO_ROOT

TOKEN = "dummy-token-7b1e0c5a"
USER = "dummy-user@example.test"
CLIENT_SECRET = "dummy-client-secret-4d2f81"
ACCESS_TOKEN = "dummy-access-token-9a63be"
SECRETS = (TOKEN, USER, CLIENT_SECRET, ACCESS_TOKEN)
ENCODED = (base64.b64encode(f"{USER}:{TOKEN}".encode()).decode(),
           *(base64.b64encode(each.encode()).decode() for each in SECRETS))

CHILD = textwrap.dedent('''
    import os
    import socket
    import socketserver
    import threading

    import pytest

    from harness.context_store.adapter import StoreConfig, StoreRuntime
    from harness.context_store.adapters.github import GithubAdapter
    from harness.context_store.adapters.gitlab import GitlabAdapter
    from harness.context_store.adapters.jira import JiraCloudAdapter
    from harness.context_store.adapters.slack import SlackAdapter
    from harness.context_store.adapters.teams import TeamsGraphAdapter
    from harness.context_store.adapter import StoreBusy
    from harness.context_store.adapters._http import Budget, Http, Limits, OutsideError
    from tests.harness.outside_support import (SLACK_CHANNEL, SLACK_MAIN, TEAMS_CHANNEL, TEAMS_CLIENT, TEAMS_MAIN,
                                               TEAMS_TEAM, TEAMS_TENANT)

    TOKEN, USER, CLIENT_SECRET, ACCESS_TOKEN = {secrets!r}
    BAD_ANSWER = b'{{"token_type": "Bearer", "access_token": "' + ACCESS_TOKEN.encode() + b'", "expires_in": "soon"}}'
    TOKEN_ANSWER = b'{{"token_type": "Bearer", "access_token": "' + ACCESS_TOKEN.encode() + b'", "expires_in": 3600}}'
    BIG_ANSWER = b'{{"access_token": "' + ACCESS_TOKEN.encode() * 250_000 + b'"}}'   # any piece of it shows the token
    ANSWERS = {{"api_401": TOKEN_ANSWER, "bad_token": BAD_ANSWER, "big_token": BIG_ANSWER}}
    assert len(BIG_ANSWER) > Limits().response_bytes


    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            line = self.rfile.readline()
            length = 0
            while (header := self.rfile.readline()) not in (b"\\r\\n", b"\\n", b""):
                if header.lower().startswith(b"content-length:"):
                    length = int(header.split(b":")[1])
            self.rfile.read(length)
            mode = self.server.mode
            if mode == "malformed":
                self.wfile.write(b"this is not http\\r\\n\\r\\n")
            elif mode in ANSWERS and line.split()[1].endswith(b"/token"):
                answer = ANSWERS[mode]
                self.wfile.write(b"HTTP/1.1 200 OK\\r\\nContent-Type: application/json\\r\\nContent-Length: "
                                 + str(len(answer)).encode() + b"\\r\\nConnection: close\\r\\n\\r\\n" + answer)
            else:
                self.wfile.write(b"HTTP/1.1 401 Unauthorized\\r\\nContent-Length: 0\\r\\nConnection: close\\r\\n\\r\\n")


    @pytest.fixture(params=["401", "api_401", "bad_token", "big_token", "malformed", "closed"])
    def address(request):
        if request.param == "closed":
            with socket.socket() as sock:   # closed before the test runs: nothing listens, and the answer is a refusal
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
            yield f"http://127.0.0.1:{{port}}"
            return
        server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler)
        server.mode = request.param
        thread = threading.Thread(target=server.serve_forever, kwargs={{"poll_interval": 0.02}})
        thread.start()
        try:
            yield f"http://127.0.0.1:{{server.server_address[1]}}"
        finally:
            server.shutdown()
            server.server_close()
            thread.join()


    @pytest.fixture(autouse=True)
    def variables(monkeypatch):
        monkeypatch.setenv("T_TOKEN", TOKEN)
        monkeypatch.setenv("T_USER", USER)
        monkeypatch.setenv("T_CLIENT_SECRET", CLIENT_SECRET)


    def fails(call):
        """The call must fail with the error of the adapters (not with a mistake of this test); which is written down."""
        try:
            call()
        except (OutsideError, StoreBusy):
            with open(os.environ["T_MARKS"], "a") as marks:
                marks.write("outside\\n")
            raise
        except BaseException as other:
            with open(os.environ["T_MARKS"], "a") as marks:
                marks.write(f"other {{type(other).__name__}}\\n")
            raise


    def adapter(kind, tmp_path, options, **more):
        config = StoreConfig(name="s", kind=kind, version=None, access="read_only", service=None, options=options)
        return {{"github": GithubAdapter, "gitlab": GitlabAdapter, "jira": JiraCloudAdapter, "slack": SlackAdapter,
                "teams": TeamsGraphAdapter}}[kind](config, StoreRuntime(tmp_path, tmp_path, "r"), **more)


    def test_github_read_fails(address, tmp_path):
        fails(lambda: adapter("github", tmp_path, {{"repo": "o/r", "base_url": address,
                                                    "token_env": "T_TOKEN"}}).read("issues/1"))


    def test_gitlab_read_fails(address, tmp_path):
        fails(lambda: adapter("gitlab", tmp_path, {{"base_url": address, "project": "g/p",
                                                    "token_env": "T_TOKEN"}}).read("issues/1"))


    def test_jira_read_fails(address, tmp_path):
        fails(lambda: adapter("jira", tmp_path, {{"base_url": address, "project": "ORD", "user_env": "T_USER",
                                                  "token_env": "T_TOKEN"}}).read("issues/ORD-12"))


    def test_slack_read_fails(address, tmp_path):
        fails(lambda: adapter("slack", tmp_path, {{"channels": [SLACK_CHANNEL], "token_env": "T_TOKEN"}},
                              api_base=address).read(f"channels/{{SLACK_CHANNEL}}/messages/{{SLACK_MAIN}}"))


    def test_teams_read_fails(address, tmp_path):
        fails(lambda: adapter("teams", tmp_path, {{"version": "graph-v1.0", "tenant_id": TEAMS_TENANT,
                                                   "client_id": TEAMS_CLIENT, "team_id": TEAMS_TEAM,
                                                   "channels": [TEAMS_CHANNEL], "token_env": "T_CLIENT_SECRET"}},
                              api_base=address, login_base=address
                              ).read(f"channels/{{TEAMS_CHANNEL}}/messages/{{TEAMS_MAIN}}"))


    @pytest.mark.parametrize("address", ["big_token"], indirect=True)
    @pytest.mark.parametrize("limits", [Limits(), Limits(total_bytes=100_000)], ids=["one answer", "all together"])
    def test_a_token_answer_over_a_limit(address, limits):   # without an adapter, whose own error hides the first one
        fails(lambda: Http(address, lambda budget: {{}}, token_url=address + "/token").post_token(Budget(limits), {{}}))
''').format(secrets=SECRETS)


@pytest.mark.parametrize("options", [[], ["--showlocals", "--full-trace"]], ids=["default", "showlocals+full-trace"])
def test_the_adapters_print_no_secret_when_a_request_fails(tmp_path, options):
    (tmp_path / "test_failing.py").write_text(CHILD)
    run = subprocess.run(
        [sys.executable, "-m", "pytest", str(tmp_path / "test_failing.py"), "-p", "no:cacheprovider", "--rootdir",
         str(tmp_path), "-q", "--color=no", *options],
        cwd=REPO_ROOT, capture_output=True, text=True, timeout=300,
        env={**os.environ, "PYTHONPATH": str(REPO_ROOT), "T_MARKS": str(tmp_path / "marks")})
    output = run.stdout + run.stderr
    assert (tmp_path / "marks").read_text().split("\n")[:-1] == ["outside"] * 32, "every failure is OutsideError/StoreBusy"
    assert "32 failed" in output, "every one of the 32 requests must fail for this check to mean anything"
    found = [each for each in (*SECRETS, *ENCODED) if each in output]
    assert found == [], f"{len(found)} secret(s) in the output of pytest, first {found[0][:6]!r}..." if found else ""
