"""Secret scan (final review finding 1(b)): every write that leaves a run is
scanned for the run's credential values and common token shapes.

Fake tokens are built at run time ("ghp" + "_" + ...), so no token-shaped
literal sits in this public repository.
"""

from __future__ import annotations

import base64
import subprocess
from pathlib import Path

import pytest

from agentic_bbtg.gitstore import GitStoreError, RefStore, SecretRefused
from agentic_bbtg.guardrails import secrets
from agentic_bbtg.guardrails.secrets import Scanner, SecretFound

MODEL_KEY = "kiro-fake-key-" + "0123456789abcdef"
FAKE_GH = "ghp" + "_" + "EXAMPLE0" * 5
FAKE_AWS = "AKIA" + "EXAMPLE" + "000000000"


def test_finds_exact_value_and_names_only_the_variable():
    s = Scanner((("KIRO_API_KEY", MODEL_KEY),))
    with pytest.raises(SecretFound) as err:
        s.check("ref refs/heads/x", [("a.json", f'{{"v": "{MODEL_KEY}"}}'.encode())])
    assert err.value.kind == "credential value (KIRO_API_KEY)"
    assert MODEL_KEY not in str(err.value)
    assert [(h.where, h.kind) for h in s.hits] == [("ref refs/heads/x",
                                                    "credential value (KIRO_API_KEY)")]


@pytest.mark.parametrize("form", ["plain", "base64", "url"])
def test_finds_value_forms(form):
    key = "abc/def+ghi=jkl" + "0123"
    text = {"plain": key, "base64": base64.b64encode(key.encode()).decode(),
            "url": "abc%2Fdef%2Bghi%3Djkl0123"}[form]
    s = Scanner((("KIRO_API_KEY", key),))
    assert s.find(f"String x = \"{text}\";") == "credential value (KIRO_API_KEY)"


@pytest.mark.parametrize("token, kind", [
    (FAKE_GH, "GitHub token"),
    (FAKE_AWS, "AWS access key id"),
    ("-----BEGIN OPENSSH " + "PRIVATE KEY-----", "private key"),
    ("https://user:" + "s3cretvalue" + "@example.com/repo.git", "password in a URL"),
    ("sk-" + "ant-" + "a" * 30, "Anthropic API key"),
])
def test_finds_token_shapes(token, kind):
    assert Scanner().find(f"x {token} y") == kind


@pytest.mark.parametrize("text", [
    "http://sut:8080/owners", "jdbc:mysql://db:3306/app", "given().header(\"X-Run\", id)",
    "short", "task-runner-with-a-long-kebab-name-but-no-prefix",
])
def test_ordinary_text_passes(text):
    assert Scanner((("KIRO_API_KEY", MODEL_KEY),)).find(text) is None


def test_for_run_collects_credentials_and_configured_names():
    cfg = {"runtime": {"runners": {"kiro": {"api_key_env": "MODEL_KEY_VAR"}}},
           "jira": {"token_env": "JIRA_TOKEN"}}
    env = {"MODEL_KEY_VAR": MODEL_KEY, "GITHUB_TOKEN": "gh-fake-value-123",
           "PATH": "/usr/bin:/bin", "HOME": "/home/someone", "SHORT_TOKEN": "abc"}
    s = Scanner.for_run(cfg, env)
    names = {n for n, _ in s.values}
    assert names == {"MODEL_KEY_VAR", "GITHUB_TOKEN"}
    assert s.find("/usr/bin:/bin") is None


def test_redact_urls():
    assert secrets.redact_urls("fatal: unable to access 'https://x-access-token:abc123@"
                               "github.com/o/r.git/'") == \
        "fatal: unable to access 'https://***@github.com/o/r.git/'"


# -- every ref write is scanned while a scanner is active ----------------------

@pytest.fixture
def remote(tmp_path: Path) -> str:
    path = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", str(path)], check=True)
    return str(path)


def _remote_has(remote: str, ref: str) -> bool:
    out = subprocess.run(["git", "-C", remote, "for-each-ref", ref], capture_output=True,
                         text=True, check=True).stdout
    return bool(out.strip())


def test_ref_write_with_secret_is_refused_and_nothing_lands(tmp_path, remote):
    store = RefStore(remote, "agentic-bbtg/records", tmp_path / "w")
    scanner = Scanner((("KIRO_API_KEY", MODEL_KEY),))
    with secrets.active(scanner):
        with pytest.raises(SecretRefused) as err:
            store.commit_and_push(None, {"runs/r1/notes.md": f"key {MODEL_KEY}".encode()},
                                  "notes")
        assert isinstance(err.value, GitStoreError)
        assert MODEL_KEY not in str(err.value)
        with pytest.raises(SecretRefused):  # the commit message too
            store.commit_and_push(None, {"a": b"x"}, f"msg {FAKE_GH}")
    assert not _remote_has(remote, "refs/heads/agentic-bbtg/records")
    assert [h.kind for h in scanner.hits] == ["credential value (KIRO_API_KEY)", "GitHub token"]
    # outside a run nothing is scanned (store unit tests), and a clean write lands
    assert store.commit_and_push(None, {"a": b"clean"}, "clean")
    assert _remote_has(remote, "refs/heads/agentic-bbtg/records")
