"""Secret scan before anything leaves the run (final review, finding 1(b)).

The agent's model key sits in the agent container's environment (ruling R1),
and an agent steered by repository content may try to put it, or another
credential, into its answer. Every write that leaves the run is scanned first:

- every git ref write (:class:`agentic_bbtg.gitstore.RefStore`: records,
  ``runs/<id>/`` progress, notes, ``cost.json``, backlog, ledger, context);
- generated files before they are handed to the gates (the work tree);
- the work branch's files and commit message before the push;
- the pull request's title and body.

What is looked for:

- the exact value of every credential the run holds: each credential-named
  variable of the run's environment (:func:`credentials.is_credential_name`)
  and each variable the configuration names as a credential (the runtime's
  ``api_key_env``, ``jira.token_env``), 8 characters or longer, as text, and
  also as its base64 and its URL-encoded form;
- common token shapes (:data:`TOKEN_PATTERNS`): GitHub, AWS, Slack, OpenAI,
  Anthropic, Google, Atlassian API tokens, private key blocks, and a URL with
  a password in it.

A hit refuses the write (:class:`SecretFound`; through ``RefStore`` it is a
:class:`~agentic_bbtg.gitstore.GitStoreError`, so every caller's fail-closed
path applies), and is kept in :attr:`Scanner.hits` as *where* and *kind*: the
kind names the variable or the token shape, never the value. The pipeline
writes one ``guardrail-block`` record per hit and ends the run as an
environment problem (exit 4).

A scanner is made active for one run with :func:`active`; writes outside a run
(unit tests of the stores) are not scanned.
"""

from __future__ import annotations

import base64
import re
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Iterable, Iterator, Mapping
from urllib.parse import quote

MIN_SECRET_LEN = 8

# (kind, pattern) - shapes of well-known tokens. Kinds name the shape only.
TOKEN_PATTERNS: tuple[tuple[str, re.Pattern[bytes]], ...] = tuple(
    (kind, re.compile(p)) for kind, p in (
        ("GitHub token", rb"\b(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{60,})"),
        ("AWS access key id", rb"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
        ("Slack token", rb"\bxox[abposr]-[A-Za-z0-9-]{10,}"),
        ("Anthropic API key", rb"\bsk-ant-[A-Za-z0-9_-]{20,}"),
        ("OpenAI API key", rb"\bsk-(?:proj-)?[A-Za-z0-9_-]{32,}"),
        ("Google API key", rb"\bAIza[0-9A-Za-z_-]{35}"),
        ("Atlassian API token", rb"\bATATT[A-Za-z0-9_=-]{40,}"),
        ("private key", rb"-----BEGIN (?:[A-Z ]+ )?PRIVATE KEY-----"),
        ("password in a URL", rb"\b[a-z][a-z0-9+.-]*://[^\s/:@]+:[^\s/@]+@"),
    ))

_URL_USERINFO = re.compile(r"(\b[a-zA-Z][a-zA-Z0-9+.-]*://)[^\s/@]+@")


class SecretFound(ValueError):
    """A write would carry a secret. The message names where and the kind only."""

    def __init__(self, where: str, kind: str) -> None:
        super().__init__(f"secret scan refused a write to {where}: it holds a {kind}")
        self.where = where
        self.kind = kind


@dataclass(frozen=True)
class Hit:
    where: str
    kind: str


def _forms(value: str) -> list[bytes]:
    raw = value.encode("utf-8", "replace")
    forms = [raw, base64.b64encode(raw).rstrip(b"="), quote(value, safe="").encode()]
    return list(dict.fromkeys(f for f in forms if len(f) >= MIN_SECRET_LEN))


@dataclass
class Scanner:
    """Values (by the name they came from) and the token shapes to look for."""

    values: tuple[tuple[str, str], ...] = ()
    patterns: bool = True
    hits: list[Hit] = field(default_factory=list)

    def __post_init__(self) -> None:
        self._lock = threading.Lock()
        self._forms = [(name, form) for name, value in self.values
                       if isinstance(value, str) and len(value) >= MIN_SECRET_LEN
                       for form in _forms(value)]

    @classmethod
    def for_run(cls, cfg: Mapping | None, environ: Mapping[str, str]) -> "Scanner":
        """Every credential the run holds (see the module notes)."""
        from agentic_bbtg.guardrails import credentials
        values = dict(credentials._secret_values(environ))
        for name in _configured_secret_names(cfg or {}):
            value = environ.get(name)
            if isinstance(value, str) and len(value) >= MIN_SECRET_LEN:
                values.setdefault(name, value)
        return cls(tuple(sorted(values.items())))

    def find(self, data: bytes | str) -> str | None:
        """The kind of the first secret in ``data``, or None."""
        raw = data.encode("utf-8", "replace") if isinstance(data, str) else bytes(data)
        for name, form in self._forms:
            if form in raw:
                return f"credential value ({name})"
        if self.patterns:
            for kind, pattern in TOKEN_PATTERNS:
                if pattern.search(raw):
                    return kind
        return None

    def check(self, where: str, items: Iterable[tuple[str, bytes | str | None]]) -> None:
        """Raise :class:`SecretFound` (and keep the hit) if any item holds a secret.
        Items are ``(label, content)``; ``None`` content (a deletion) is skipped."""
        for label, content in items:
            if content is None:
                continue
            kind = self.find(label) or self.find(content)
            if kind is not None:
                hit = Hit(where, kind)
                with self._lock:
                    if hit not in self.hits:
                        self.hits.append(hit)
                raise SecretFound(where, kind)


def _configured_secret_names(cfg: Mapping) -> list[str]:
    names = []
    runtime = cfg.get("runtime") or {}
    for runner in (runtime.get("runners") or {}).values():
        if isinstance(runner, Mapping) and isinstance(runner.get("api_key_env"), str):
            names.append(runner["api_key_env"])
    jira = cfg.get("jira") or {}
    if isinstance(jira.get("token_env"), str):
        names.append(jira["token_env"])
    names += ["GITHUB_TOKEN", "GH_TOKEN"]
    return [n for n in names if n]


_active: Scanner | None = None
_active_lock = threading.Lock()


@contextmanager
def active(scanner: Scanner) -> Iterator[Scanner]:
    """Make ``scanner`` the one every write checks, for the ``with`` block."""
    global _active
    with _active_lock:
        previous, _active = _active, scanner
    try:
        yield scanner
    finally:
        with _active_lock:
            _active = previous


def current() -> Scanner | None:
    return _active


def check(where: str, items: Iterable[tuple[str, bytes | str | None]]) -> None:
    """:meth:`Scanner.check` with the active scanner; nothing when none is active."""
    scanner = _active
    if scanner is not None:
        scanner.check(where, items)


def redact_urls(text: str) -> str:
    """``scheme://user:token@host`` -> ``scheme://***@host`` (error text from git)."""
    return _URL_USERINFO.sub(r"\1***@", text)
