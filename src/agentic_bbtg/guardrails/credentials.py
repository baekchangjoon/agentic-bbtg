"""Per-step environment variables (spec '가드레일 다섯 겹' 5, 최소 권한 자격 증명).

Every step gets an allow list, never "the orchestrator's environment minus a
deny list":

- Container steps (``agent``, ``build``, ``proxy``, ``sidecar``) get a fixed
  environment built here. The one exception is the agent's own model
  credential (ruling R1), which :mod:`.containers` hands over through a 0600
  ``--env-file``, never through this environment. Nothing of the orchestrator's environment is passed
  through, so no token, ``LD_PRELOAD``, ``PYTHONPATH`` or ``DOCKER_HOST`` of the
  host can reach a container. :mod:`.containers` adds its own non-secret values
  (proxy address, ``DOCKER_HOST`` of the run's sidecar) and checks the result
  with :func:`assert_no_credentials`.
- Orchestrator steps get a small base (``PATH``, ``HOME``, locale, ``TMPDIR``)
  plus only the names that step needs: ``runner`` the selected runner's
  ``*_env`` names from ``runtime.runners``, ``jira`` the ``jira.*_env`` names
  (none when Jira is off), ``github`` ``GITHUB_TOKEN``/``GH_TOKEN``, ``docker``
  the docker CLI's own settings, ``git`` exactly :func:`collect.git_env`.

:func:`is_credential_name` and :func:`assert_no_credentials` are the backstop:
a container environment with a credential-looking name, or with a value equal
to (or containing) a credential value of the orchestrator's environment, is
refused. Messages name the variable, never the value.
"""

from __future__ import annotations

import fnmatch
import os
import re
from typing import Any, Mapping

from agentic_bbtg.collect import git_env

CONTAINER_STEPS = ("agent", "build", "proxy", "sidecar")
HOST_STEPS = ("runner", "jira", "github", "docker", "git")
STEPS = CONTAINER_STEPS + HOST_STEPS

# Names (compared upper-cased) that hold, or point at, a credential.
CREDENTIAL_PATTERNS = (
    "*_TOKEN", "*TOKEN*", "*_KEY", "*_KEY_*", "*KEY_ID*", "*APIKEY*", "*SECRET*",
    "*PASSWORD*", "*PASSWD*", "*CREDENTIAL*", "*_PAT", "*AUTH*", "*COOKIE*",
    "*SESSION*", "*PRIVATE*",
    "AWS_*", "GITHUB_*", "GH_*", "JIRA_*", "KIRO_*", "ANTHROPIC_*", "OPENAI_*",
    "AZURE_*", "GOOGLE_*", "GCP_*", "GCLOUD_*", "SSH_*", "NPM_*", "NETRC",
    "PASSWD", "PASSWORD", "TOKEN", "SECRET",
)

# ASCII only: str.isalnum would also take non-ASCII letters and digits.
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")

# Values shorter than this are not compared (too many false matches: "1", "C").
_MIN_SECRET_LEN = 8

# Fixed container environments. HOME=/tmp because the agent and build root
# file systems are read-only and /tmp is their only writable place.
_CONTAINER_ENV: dict[str, dict[str, str]] = {
    "agent": {"HOME": "/tmp", "LANG": "C.UTF-8", "TZ": "UTC"},
    "build": {"HOME": "/tmp", "LANG": "C.UTF-8", "TZ": "UTC"},
    "proxy": {"TZ": "UTC"},
    # dind images rely on their own HOME (rootless: /home/rootless), so none here.
    "sidecar": {"TZ": "UTC"},
}

_HOST_BASE = ("PATH", "HOME", "LANG", "LC_ALL", "LC_CTYPE", "TZ", "TMPDIR", "USER",
              "LOGNAME", "SYSTEMROOT")
_GITHUB = ("GITHUB_TOKEN", "GH_TOKEN")
_DOCKER = ("DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_CONFIG", "DOCKER_TLS_VERIFY",
           "DOCKER_CERT_PATH", "XDG_RUNTIME_DIR")
_RUNNER_ENV_KEYS = ("api_key_env", "base_url_env", "aws_profile_env")
_JIRA_ENV_KEYS = ("base_url_env", "user_env", "token_env")


class CredentialLeak(ValueError):
    """A container environment would carry a credential."""


def is_credential_name(name: str) -> bool:
    """Whether ``name`` looks like a variable that holds a credential."""
    upper = str(name).upper()
    return any(fnmatch.fnmatchcase(upper, p) for p in CREDENTIAL_PATTERNS)


def _secret_values(environ: Mapping[str, str]) -> list[tuple[str, str]]:
    return [(k, v) for k, v in environ.items()
            if is_credential_name(k) and isinstance(v, str) and len(v) >= _MIN_SECRET_LEN]


def assert_no_credentials(env: Mapping[str, str], *, where: str,
                          environ: Mapping[str, str] | None = None) -> None:
    """Refuse ``env`` if a name looks like a credential or a value carries one.

    Values are compared with the credential-named variables of ``environ``
    (default ``os.environ``), so a secret moved under an innocent name is caught.
    """
    source = os.environ if environ is None else environ
    bad = sorted(k for k in env if is_credential_name(k))
    if bad:
        raise CredentialLeak(f"{where}: credential variable(s) not allowed: {', '.join(bad)}")
    secrets = _secret_values(source)
    for name, value in env.items():
        for src, secret in secrets:
            if secret in str(value):
                raise CredentialLeak(f"{where}: variable {name} carries the value of {src}")


def _pick(environ: Mapping[str, str], names) -> dict[str, str]:
    return {n: environ[n] for n in names if n in environ}


def _env_names(section: Mapping[str, Any], keys) -> list[str]:
    names = []
    for key in keys:
        name = section.get(key)
        if name:
            if not isinstance(name, str) or not _ENV_NAME.fullmatch(name):
                raise ValueError(f"not an environment variable name: {key}")
            names.append(name)
    return names


def env_for(step: str, cfg: Mapping[str, Any] | None = None, *,
            environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """The environment for ``step``; see the module docstring.

    ``cfg`` (the loaded configuration) is needed for ``runner`` and ``jira``.
    ``environ`` defaults to ``os.environ``. Unknown steps raise ``ValueError``.
    """
    if not isinstance(step, str) or step not in STEPS:
        raise ValueError(f"unknown step: {step!r}")
    source = os.environ if environ is None else environ
    if step in CONTAINER_STEPS:
        env = dict(_CONTAINER_ENV[step])
        assert_no_credentials(env, where=step, environ=source)
        return env
    if step == "git":
        # collect.git_env() builds git's environment itself (from os.environ);
        # ``environ`` does not apply to this step.
        return git_env()
    env = _pick(source, _HOST_BASE)
    if step == "github":
        env.update(_pick(source, _GITHUB))
    elif step == "docker":
        env.update(_pick(source, _DOCKER))
    elif step == "runner":
        if cfg is None:
            raise ValueError("env_for('runner') needs the configuration")
        runtime = cfg["runtime"]
        runner = (runtime.get("runners") or {}).get(runtime["default"]) or {}
        env.update(_pick(source, _env_names(runner, _RUNNER_ENV_KEYS)))
    elif step == "jira":
        if cfg is None:
            raise ValueError("env_for('jira') needs the configuration")
        jira = cfg.get("jira") or {}
        if jira.get("enabled"):
            env.update(_pick(source, _env_names(jira, _JIRA_ENV_KEYS)))
    return env
