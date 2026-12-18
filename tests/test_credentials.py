"""Task 19: per-step environment (spec '가드레일 다섯 겹' 5, 최소 권한 자격 증명).

Every step gets an allow list of variables, never "the environment minus a
deny list". The deny patterns below are tests the allow lists must pass.
"""

from __future__ import annotations

import fnmatch

import pytest

from agentic_bbtg.collect import git_env
from agentic_bbtg.config.load import load_defaults
from agentic_bbtg.guardrails import credentials
from agentic_bbtg.guardrails.credentials import (CONTAINER_STEPS, CredentialLeak,
                                                 assert_no_credentials, env_for,
                                                 is_credential_name)

# The plan's deny patterns (Task 19), plus a few more the allow lists must pass.
DENY = ("*_TOKEN", "*_KEY", "AWS_*", "GITHUB_*", "JIRA_*",
        "GH_*", "KIRO_*", "ANTHROPIC_*", "OPENAI_*", "*SECRET*", "*PASSWORD*")

SECRETS = {
    "GITHUB_TOKEN": "ghp_exampleexampleexample0001",
    "GH_TOKEN": "gho_exampleexampleexample0002",
    "JIRA_TOKEN": "jira-example-token-0003",
    "JIRA_USER": "someone@example.com",
    "JIRA_URL": "https://example.atlassian.net",
    "AWS_ACCESS_KEY_ID": "AKIAEXAMPLEEXAMPLE04",
    "AWS_SECRET_ACCESS_KEY": "aws-example-secret-0005",
    "AWS_PROFILE": "example-profile",
    "KIRO_API_KEY": "kiro-example-key-0006",
    "ANTHROPIC_API_KEY": "sk-ant-example-0007",
    "OPENAI_API_KEY": "sk-example-0008",
    "NPM_TOKEN": "npm-example-token-0009",
    "DB_PASSWORD": "example-password-0010",
    "MY_SECRET": "example-secret-0011",
    "SOME_KEY": "example-key-0012",
    "LOCAL_LLM_URL": "http://llm.example.com:8000",
}
HOST_BASE = {"PATH": "/usr/bin:/bin", "HOME": "/home/example", "LANG": "en_US.UTF-8",
             "TZ": "America/New_York", "LD_PRELOAD": "/tmp/evil.so", "PYTHONPATH": "/tmp/evil",
             "DOCKER_HOST": "unix:///var/run/docker.sock"}
ENVIRON = {**HOST_BASE, **SECRETS}


def _denied(name: str) -> bool:
    return any(fnmatch.fnmatchcase(name.upper(), p) for p in DENY)


def _cfg(**runtime):
    cfg = load_defaults()
    cfg["runtime"].update(runtime)
    return cfg


@pytest.mark.parametrize("step", CONTAINER_STEPS)
def test_container_env_has_no_credentials(step):
    env = env_for(step, environ=ENVIRON)
    assert not [k for k in env if _denied(k)]
    assert not set(env.values()) & set(SECRETS.values())


@pytest.mark.parametrize("step", CONTAINER_STEPS)
def test_container_env_is_fixed_not_passed_through(step):
    """Nothing of the orchestrator's environment reaches a container."""
    env = env_for(step, environ=ENVIRON)
    for name, value in HOST_BASE.items():
        assert env.get(name) != value
    assert "LD_PRELOAD" not in env and "PYTHONPATH" not in env
    assert env == env_for(step, environ={})


def test_agent_and_build_get_a_writable_home():
    assert env_for("agent")["HOME"] == "/tmp"
    assert env_for("build")["HOME"] == "/tmp"


@pytest.mark.parametrize("name", [
    "GITHUB_TOKEN", "GH_TOKEN", "JIRA_TOKEN", "JIRA_URL", "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY", "aws_session_token", "KIRO_API_KEY", "ANTHROPIC_API_KEY",
    "OPENAI_API_KEY", "NPM_TOKEN", "DB_PASSWORD", "MY_SECRET", "SOME_KEY",
    "github_token", "CI_JOB_TOKEN", "SSH_AUTH_SOCK", "GOOGLE_APPLICATION_CREDENTIALS",
    "AZURE_CLIENT_SECRET", "PASSWD", "API_KEY", "PRIVATE_KEY", "ACCESS_TOKEN",
])
def test_credential_names_are_recognised(name):
    assert is_credential_name(name)


@pytest.mark.parametrize("name", [
    "PATH", "HOME", "LANG", "TZ", "MAVEN_OPTS", "DOCKER_HOST", "DOCKER_TLS_VERIFY",
    "DOCKER_CERT_PATH", "HTTPS_PROXY", "https_proxy", "NO_PROXY", "DOCKER_TLS_CERTDIR",
])
def test_ordinary_names_are_not_credentials(name):
    assert not is_credential_name(name)


def test_assert_no_credentials_catches_names_and_smuggled_values():
    with pytest.raises(CredentialLeak):
        assert_no_credentials({"GITHUB_TOKEN": "x"}, where="agent", environ=ENVIRON)
    # A secret value under an innocent name is still a leak.
    with pytest.raises(CredentialLeak):
        assert_no_credentials({"FOO": SECRETS["KIRO_API_KEY"]}, where="agent",
                              environ=ENVIRON)
    with pytest.raises(CredentialLeak):
        assert_no_credentials({"FOO": "prefix-" + SECRETS["JIRA_TOKEN"]},
                              where="agent", environ=ENVIRON)
    assert_no_credentials({"HOME": "/tmp", "LANG": "C.UTF-8"}, where="agent",
                          environ=ENVIRON)


def test_leak_message_names_variable_but_not_value():
    with pytest.raises(CredentialLeak) as exc:
        assert_no_credentials({"FOO": SECRETS["KIRO_API_KEY"]}, where="agent",
                              environ=ENVIRON)
    assert SECRETS["KIRO_API_KEY"] not in str(exc.value)
    assert "FOO" in str(exc.value)


# --- orchestrator steps: only the keys that step needs ----------------------


def test_runner_step_gets_only_the_selected_runner_key():
    env = env_for("runner", _cfg(default="kiro"), environ=ENVIRON)
    assert env["KIRO_API_KEY"] == SECRETS["KIRO_API_KEY"]
    others = set(SECRETS) - {"KIRO_API_KEY"}
    assert not others & set(env)
    assert "LD_PRELOAD" not in env and "DOCKER_HOST" not in env
    assert env["PATH"] == HOST_BASE["PATH"]


def test_runner_step_local_http_gets_its_url_only():
    env = env_for("runner", _cfg(default="local-http"), environ=ENVIRON)
    assert env["LOCAL_LLM_URL"] == SECRETS["LOCAL_LLM_URL"]
    assert "KIRO_API_KEY" not in env and "OPENAI_API_KEY" not in env


def test_runner_step_needs_config():
    with pytest.raises(ValueError):
        env_for("runner", environ=ENVIRON)


def test_jira_step_gets_configured_jira_names_only():
    env = env_for("jira", load_defaults(), environ=ENVIRON)
    assert {"JIRA_URL", "JIRA_USER", "JIRA_TOKEN"} <= set(env)
    assert not {"GITHUB_TOKEN", "KIRO_API_KEY", "AWS_SECRET_ACCESS_KEY"} & set(env)


def test_jira_step_disabled_gets_no_jira_keys():
    cfg = load_defaults()
    cfg["jira"]["enabled"] = False
    env = env_for("jira", cfg, environ=ENVIRON)
    assert not [k for k in env if k.startswith("JIRA_")]


def test_github_step_gets_github_token_only():
    env = env_for("github", environ=ENVIRON)
    assert env["GITHUB_TOKEN"] == SECRETS["GITHUB_TOKEN"]
    assert env["GH_TOKEN"] == SECRETS["GH_TOKEN"]
    assert not {"JIRA_TOKEN", "KIRO_API_KEY", "AWS_ACCESS_KEY_ID"} & set(env)


def test_docker_step_has_docker_settings_and_no_tokens():
    env = env_for("docker", environ=ENVIRON)
    assert env["DOCKER_HOST"] == HOST_BASE["DOCKER_HOST"]
    assert not [k for k in env if _denied(k)]
    assert "LD_PRELOAD" not in env


def test_git_step_matches_collect_git_env(monkeypatch):
    for k, v in ENVIRON.items():
        monkeypatch.setenv(k, v)
    assert env_for("git") == git_env()
    assert not [k for k in env_for("git") if _denied(k)]


def test_steps_read_os_environ_by_default(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_from_os_environ_example")
    assert env_for("github")["GITHUB_TOKEN"] == "ghp_from_os_environ_example"
    assert "GITHUB_TOKEN" not in env_for("agent")


@pytest.mark.parametrize("step", ["", "Agent", "shell", "orchestrator", None, "build "])
def test_unknown_step_refused(step):
    with pytest.raises(ValueError):
        env_for(step, load_defaults(), environ=ENVIRON)


def test_every_step_is_listed():
    assert set(credentials.STEPS) == set(CONTAINER_STEPS) | set(credentials.HOST_STEPS)
