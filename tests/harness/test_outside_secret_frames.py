"""A request of an adapter that fails must not print a token in what pytest shows of the failure: not in the default
output (it shows the arguments of the frames), and not with --showlocals --full-trace. Each of the five HTTP adapters
fails with a 401, on a closed port and on a malformed status line; the dummy secrets, and their base64, are looked for
in the whole output. No network: the service is a small server on this computer, run by the child process."""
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
    from tests.harness.outside_support import (SLACK_CHANNEL, SLACK_MAIN, TEAMS_CHANNEL, TEAMS_CLIENT, TEAMS_MAIN,
                                               TEAMS_TENANT)

    TOKEN, USER, CLIENT_SECRET, ACCESS_TOKEN = {secrets!r}
    TOKEN_ANSWER = b'{{"token_type": "Bearer", "access_token": "' + ACCESS_TOKEN.encode() + b'", "expires_in": 3600}}'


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
            elif mode == "api_401" and line.split()[1].endswith(b"/token"):
                self.wfile.write(b"HTTP/1.1 200 OK\\r\\nContent-Type: application/json\\r\\nContent-Length: "
                                 + str(len(TOKEN_ANSWER)).encode() + b"\\r\\nConnection: close\\r\\n\\r\\n" + TOKEN_ANSWER)
            else:
                self.wfile.write(b"HTTP/1.1 401 Unauthorized\\r\\nContent-Length: 0\\r\\nConnection: close\\r\\n\\r\\n")


    @pytest.fixture(params=["401", "api_401", "malformed", "closed"])
    def address(request):
        if request.param == "closed":
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                yield f"http://127.0.0.1:{{sock.getsockname()[1]}}"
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


    def adapter(kind, tmp_path, options, **more):
        config = StoreConfig(name="s", kind=kind, version=None, access="read_only", service=None, options=options)
        return {{"github": GithubAdapter, "gitlab": GitlabAdapter, "jira": JiraCloudAdapter, "slack": SlackAdapter,
                "teams": TeamsGraphAdapter}}[kind](config, StoreRuntime(tmp_path, tmp_path, "r"), **more)


    def test_github_read_fails(address, tmp_path):
        adapter("github", tmp_path, {{"repo": "o/r", "base_url": address, "token_env": "T_TOKEN"}}).read("issues/1")


    def test_gitlab_read_fails(address, tmp_path):
        adapter("gitlab", tmp_path, {{"base_url": address, "project": "g/p", "token_env": "T_TOKEN"}}).read("issues/1")


    def test_jira_read_fails(address, tmp_path):
        adapter("jira", tmp_path, {{"base_url": address, "project": "ORD", "user_env": "T_USER",
                                   "token_env": "T_TOKEN"}}).read("issues/ORD-12")


    def test_slack_read_fails(address, tmp_path):
        adapter("slack", tmp_path, {{"channels": [SLACK_CHANNEL], "token_env": "T_TOKEN"}},
                api_base=address).read(f"channels/{{SLACK_CHANNEL}}/messages/{{SLACK_MAIN}}")


    def test_teams_read_fails(address, tmp_path):
        adapter("teams", tmp_path, {{"version": "graph-v1.0", "tenant_id": TEAMS_TENANT, "client_id": TEAMS_CLIENT,
                                    "channels": [TEAMS_CHANNEL], "token_env": "T_CLIENT_SECRET"}},
                api_base=address, login_base=address).read(f"channels/{{TEAMS_CHANNEL}}/messages/{{TEAMS_MAIN}}")
''').format(secrets=SECRETS)


@pytest.mark.parametrize("options", [[], ["--showlocals", "--full-trace"]], ids=["default", "showlocals+full-trace"])
def test_the_adapters_print_no_secret_when_a_request_fails(tmp_path, options):
    (tmp_path / "test_failing.py").write_text(CHILD)
    run = subprocess.run(
        [sys.executable, "-m", "pytest", str(tmp_path / "test_failing.py"), "-p", "no:cacheprovider", "--rootdir",
         str(tmp_path), "-q", "--color=no", *options],
        cwd=REPO_ROOT, capture_output=True, text=True, timeout=300,
        env={**os.environ, "PYTHONPATH": str(REPO_ROOT)})
    output = run.stdout + run.stderr
    assert "20 failed" in output, "every one of the 20 requests must fail for this check to mean anything"
    found = [each for each in (*SECRETS, *ENCODED) if each in output]
    assert found == [], f"{len(found)} secret(s) in the output of pytest, first {found[0][:6]!r}..." if found else ""
