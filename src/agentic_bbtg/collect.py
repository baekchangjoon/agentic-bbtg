"""Deterministic context collector: trigger event + repository -> context.json dict.

Spec '동작 흐름' 2 (맥락 수집, 코드): the collector builds one snapshot of the
situation and no LLM takes part. Its output is exactly the context dict that
:func:`agentic_bbtg.rules.allowed_actions` reads (tests/fixtures/scenarios/README.md,
'context 필드'), validated against the ``context`` schema.

What it works out itself, from git alone (no checkout, no build):

* **Requester** (row 71-72, 84; :func:`classify_requester`): a fork PR, or an actor
  without write permission (unknown permission included), is ``external``; an
  actor named in ``triggers.trust.bots`` (with or without GitHub's ``[bot]``
  suffix) is ``bot``; a manual instruction from ``triggers.trust.instructors`` is
  ``instructor``; a schedule run is ``member``. A fork is external even under a
  bot's name.
* **Diff**: ``changed_files`` and changed lines of the PR (merge base of ``base``
  and ``head`` to ``head``), or of ``base..head`` when another trigger gives a base.
* **TIA** (row 73, spec 97, 460-461): the baseline index (per-test covered lines,
  :class:`CollectInputs.tia_baseline`) selects the tests that cover a changed
  line (or live in a changed test class). Changed lines no test covers (lines of
  a modified file outside every test's coverage, and inserted lines, which are
  new code) add every test covering the same package (``tia.uncovered_change_fallback:
  package``; ``module`` widens to the module, ``off`` adds nothing). Run-all reasons
  other than age are listed in ``run_all_reasons``: ``dependency`` (build files and
  wrappers), ``sql``, ``config``, ``messaging``, ``batch`` and ``resource`` (main
  resources), ``new-class`` (a main source file the baseline cannot know).
  ``tia.modules`` are the modules the change touches (directories with a build
  file; the root module takes the repository's name). Baseline age is not a
  reason: ``rules.py`` compares the two times itself, and ``tia.run_all`` reports
  the same comparison (:func:`agentic_bbtg.rules.baseline_too_old`, the one
  function both use).
* **Inventory** (row 76): REST endpoints of ``@RestController``/``@Controller``
  classes, ``@KafkaListener``/``@RabbitListener``/``@JmsListener`` destinations
  and Spring Batch job names, read statically from ``src/main/java`` (comments and
  string contents never match). Targets are ``"GET /owners/{id}"``, ``"KAFKA
  orders"``, ``"RABBIT q"``, ``"JMS d"``, ``"JOB name"``. ``inventory_diff`` is the
  head against the PR base, or against the last run's ``inventory`` for other
  triggers (null when there is none).
* **Source manifest and name-rule tests** (row 83): ``manifest_present`` when
  ``.agentic-bbtg/manifest/`` has a file; ``existing_name_rule_tests`` are test
  classes named ``{PathPascal}{Method}BlackBoxTest`` that match an inventory
  endpoint.

What it takes from :class:`CollectInputs` (stores and tools the pipeline opened):
the TIA baseline, hotspot, the last run's context (inventory, ``gaps[]``),
backlog, test results, coverage, fault infrastructure and the budget. Each is
checked; anything malformed raises :class:`CollectError` (fail-closed: a broken
input must not turn into a quiet "nothing to do").

* ``test_results`` keep exact counts and ``failure_ratio`` as the exact fraction
  ``"failed/executed"`` (null when nothing ran); never a float.
* ``budget.estimate`` must give every kind in :data:`PAID_ESTIMATES`: the paid
  kinds of the rule table (``rules.PAID``) and ``plan`` (the planner's own
  prompt), each a finite number >= 0.

**Builds.** The collector itself never runs anything but read-only git
(``ls-tree``, ``cat-file``, ``diff``, ``merge-base``, ``rev-parse``) with external
diff drivers, textconv and fsmonitor switched off, so a PR's build scripts, hooks
or attributes cannot run. Analyses that need a build (``CollectInputs.build_steps``)
run only for member, instructor and schedule runs; for external and bot PRs they
are skipped and listed (row 71-72, spec 97 and 201), also when a writer approved
the external run (the approval lets the rule table treat it as a member's, but a
build of fork code belongs in the sandbox, not here).
"""

from __future__ import annotations

import copy
import math
import os
import posixpath
import re
import subprocess
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Iterable, Mapping, Sequence

from agentic_bbtg import schemas
from agentic_bbtg.config.load import LoadedConfig
from agentic_bbtg.records import check_run_id
from agentic_bbtg.guardrails.secrets import redact_urls
from agentic_bbtg.rules import PAID, RulesError, baseline_too_old

# Kinds the budget must carry an estimate for: the rule table's paid kinds and the
# planner's own prompt.
PAID_ESTIMATES = tuple(sorted(PAID | {"plan"}))
BUDGET_UNITS = ("usd", "credits")
TRIGGERS = ("pr", "schedule", "release_tag", "manual")
WRITE_PERMISSIONS = frozenset({"admin", "maintain", "write"})
FALLBACK_MODES = ("off", "package", "module")
MANIFEST_DIR = ".agentic-bbtg/manifest/"

BUILD_FILES = frozenset({
    "pom.xml", "build.gradle", "build.gradle.kts", "settings.gradle", "settings.gradle.kts",
    "gradle.properties", "build.xml", "mvnw", "mvnw.cmd", "gradlew", "gradlew.bat",
    "libs.versions.toml",
})
MODULE_FILES = frozenset({"pom.xml", "build.gradle", "build.gradle.kts"})
BUILD_DIRS = (".mvn/", "gradle/")
MESSAGING_WORDS = frozenset({"kafka", "rabbit", "rabbitmq", "amqp", "jms", "activemq",
                             "artemis", "mq", "ibmmq"})
CONFIG_EXTS = frozenset({".yml", ".yaml", ".properties", ".xml", ".json", ".conf", ".toml"})


class CollectError(ValueError):
    """The context cannot be collected (bad event, bad input, git failure)."""


@dataclass(frozen=True)
class CollectInputs:
    """What the collector reads besides the repository.

    ``budget``: ``{"unit": "usd"|"credits", "remaining": x, "estimate": {kind: x}}``
    (ledger and estimator), required.
    ``tia_baseline``: the per-test index of the default branch (records ref
    ``baselines/tia/<commit>.json``): ``{"commit": sha, "built_at": ISO time with
    zone, "tests": {test_id: {path: [line, ...]}}}``; None when there is none.
    ``last_run``: the previous run's context.json (schedule: the last schedule
    run), for ``inventory`` and ``gaps``. ``backlog``: backlog.json items.
    ``build_steps``: analyses that need a build, ``name -> step(repo_dir) -> JSON``.
    """

    budget: Mapping[str, Any]
    tia_baseline: Mapping[str, Any] | None = None
    hotspot: Sequence[Mapping[str, Any]] = ()
    last_run: Mapping[str, Any] | None = None
    backlog: Sequence[Mapping[str, Any]] = ()
    test_results: Mapping[str, Any] | None = None
    coverage: Mapping[str, Any] | None = None
    baseline_coverage: Mapping[str, Any] | None = None
    fault_infra: Sequence[str] = ()
    build_steps: Mapping[str, Callable[[Path], Any]] = field(default_factory=dict)


# ------------------------------------------------------------------------ git

# Public: the guardrails (paths, snapshot) run git with the same hardening.
GIT_SAFE = ("-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null",
            "-c", "diff.external=", "-c", "core.quotePath=false")
# The only variables of the orchestrator's environment git sees (an allowlist:
# no GIT_* variable can point git at another repository, object store, config,
# attribute source or program, and no secret reaches it). HOME keeps the
# orchestrator's own global config (e.g. safe.directory); the -c flags above win.
_GIT_ENV_KEEP = ("PATH", "HOME", "LANG", "LC_ALL", "LC_CTYPE", "TZ", "TMPDIR",
                 "USER", "LOGNAME", "SYSTEMROOT")
_GIT_ENV_SET = {"GIT_OPTIONAL_LOCKS": "0", "GIT_LITERAL_PATHSPECS": "1",
                "GIT_TERMINAL_PROMPT": "0"}


def git_env() -> dict[str, str]:
    """The environment git runs with: the allowlist above, nothing else."""
    env = {k: os.environ[k] for k in _GIT_ENV_KEEP if k in os.environ}
    env.update(_GIT_ENV_SET)
    return env


# Old private names, kept so existing importers keep working.
_GIT_SAFE = GIT_SAFE
_git_env = git_env


def _git(repo: Path, *args: str, data: bytes | None = None) -> bytes:
    res = subprocess.run(["git", *GIT_SAFE, "-C", str(repo), *args], input=data,
                         capture_output=True, env=git_env())
    if res.returncode != 0:
        raise CollectError(f"git {args[0]} failed: "
                           f"{redact_urls(res.stderr.decode(errors='replace').strip())}")
    return res.stdout


def _commit(repo: Path, rev: str, what: str) -> str:
    if not isinstance(rev, str) or not rev or rev.startswith("-"):
        raise CollectError(f"{what}: not a revision: {rev!r}")
    return _git(repo, "rev-parse", "--verify", "--end-of-options", f"{rev}^{{commit}}").decode().strip()


def _tree(repo: Path, commit: str) -> dict[str, str]:
    """path -> blob sha of every file at ``commit``."""
    out = {}
    for entry in _git(repo, "ls-tree", "-r", "-z", "--full-tree", commit).split(b"\0"):
        if not entry:
            continue
        meta, path = entry.split(b"\t", 1)
        _mode, kind, sha = meta.decode().split()
        if kind == "blob":
            out[path.decode("utf-8", "surrogateescape")] = sha
    return out


def _blobs(repo: Path, shas: Iterable[str]) -> dict[str, bytes]:
    wanted = sorted(set(shas))
    if not wanted:
        return {}
    raw = _git(repo, "cat-file", "--batch", data=("\n".join(wanted) + "\n").encode())
    out, pos = {}, 0
    for sha in wanted:
        end = raw.index(b"\n", pos)
        header = raw[pos:end].decode().split()
        if len(header) != 3 or header[0] != sha:
            raise CollectError(f"git cat-file: unexpected answer for {sha}")
        size = int(header[2])
        out[sha] = raw[end + 1:end + 1 + size]
        pos = end + 1 + size + 1
    return out


_HUNK = re.compile(rb"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", re.MULTILINE)


@dataclass(frozen=True)
class FileChange:
    path: str
    status: str  # A, M, D, T
    old_lines: frozenset[int] = frozenset()  # baseline-side lines the change touches
    inserts: bool = False  # lines added with no baseline line (new code)


def _changes(repo: Path, base: str, head: str) -> list[FileChange]:
    raw = _git(repo, "diff", "--no-ext-diff", "--no-textconv", "--no-renames",
               "--name-status", "-z", base, head, "--")
    parts = [p.decode("utf-8", "surrogateescape") for p in raw.split(b"\0") if p]
    out = []
    for status, path in zip(parts[0::2], parts[1::2]):
        status = status[0]
        if status != "A" and path.endswith(".java") and _in_dir(path, "src/main/java"):
            patch = _git(repo, "diff", "--no-ext-diff", "--no-textconv", "--no-renames",
                         "--no-color", "-U0", base, head, "--", path)
            old: set[int] = set()
            inserts = False
            for m in _HUNK.finditer(patch):
                start, count = int(m.group(1)), int(m.group(2) or b"1")
                if count == 0:
                    inserts = True
                old.update(range(start, start + count))
            out.append(FileChange(path, status, frozenset(old), inserts))
        else:
            out.append(FileChange(path, status))
    return sorted(out, key=lambda c: c.path)


def _in_dir(path: str, rel_dir: str) -> bool:
    """``path`` lies under ``<module>/<rel_dir>/`` for some module (or the root)."""
    return path.startswith(rel_dir + "/") or f"/{rel_dir}/" in path


# ------------------------------------------------------------------ requester

def classify_requester(event: Mapping[str, Any], cfg: Mapping | LoadedConfig) -> str:
    """member | bot | external | instructor (spec rows 71, 72, 84; trust config)."""
    if isinstance(cfg, LoadedConfig):
        cfg = cfg.values
    trust = (cfg.get("triggers") or {}).get("trust") or {}
    if event.get("trigger") == "schedule":
        return "member"
    if event.get("fork"):
        return "external"
    if event.get("author_kind") == "bot":
        # the event says a bot asked: a bot, listed in trust.bots or not (never member)
        return "bot"
    actor = event.get("actor")
    if not isinstance(actor, str) or not actor:
        return "external"
    name = actor[:-len("[bot]")] if actor.endswith("[bot]") else actor
    if name.lower() in {b.lower() for b in trust.get("bots") or []}:
        return "bot"
    if (event.get("trigger") == "manual" and event.get("instruction")
            and actor in (trust.get("instructors") or [])):
        return "instructor"
    if event.get("actor_permission") not in WRITE_PERMISSIONS:
        return "external"
    return "member"


# ------------------------------------------------------------------ inventory

_LITERAL = re.compile(r"\x01(\d+)\x01")
_TYPE_DECL = re.compile(r"\b(?:class|interface|enum|record)\s+\w+")
_CONTROLLER = re.compile(r"@(?:[\w.]*\.)?(?:RestController|Controller)\b")
_MAPPING = re.compile(r"@(?:[\w.]*\.)?(Get|Post|Put|Delete|Patch|Request)Mapping\b")
_LISTENERS = {"KafkaListener": ("KAFKA", ("topics", "value")),
              "RabbitListener": ("RABBIT", ("queues", "value")),
              "JmsListener": ("JMS", ("destination", "value"))}
_LISTENER = re.compile(r"@(?:[\w.]*\.)?(KafkaListener|RabbitListener|JmsListener)\b")
_JOBS = re.compile(r"(?:new\s+JobBuilder|(?:jobBuilderFactory|jobBuilders)\s*\.\s*get)"
                   r"\s*\(\s*\x01(\d+)\x01")
_METHODS = re.compile(r"\b(GET|POST|PUT|DELETE|PATCH|HEAD|OPTIONS)\b")


def _decode_escapes(s: str) -> str:
    return re.sub(r"\\(.)", lambda m: {"n": "\n", "t": "\t"}.get(m.group(1), m.group(1)), s)


def _tokenize(text: str) -> tuple[str, list[str]]:
    """Java text with comments blanked and each string literal replaced by
    ``\\x01<n>\\x01``; returns that code and the literals' values."""
    out: list[str] = []
    lits: list[str] = []
    i, n = 0, len(text)
    while i < n:
        if text.startswith("//", i):
            j = text.find("\n", i)
            i = n if j < 0 else j
        elif text.startswith("/*", i):
            j = text.find("*/", i + 2)
            i = n if j < 0 else j + 2
            out.append(" ")
        elif text.startswith('"""', i):
            j = text.find('"""', i + 3)
            j = n if j < 0 else j
            lits.append(_decode_escapes(text[i + 3:j]))
            out.append(f"\x01{len(lits) - 1}\x01")
            i = j + 3
        elif text[i] == '"':
            j = i + 1
            while j < n and text[j] not in '"\n':
                j += 2 if text[j] == "\\" else 1
            lits.append(_decode_escapes(text[i + 1:j]))
            out.append(f"\x01{len(lits) - 1}\x01")
            i = j + 1
        elif text[i] == "'":
            j = i + 1
            while j < n and text[j] not in "'\n":
                j += 2 if text[j] == "\\" else 1
            out.append("0")
            i = j + 1
        else:
            out.append(text[i])
            i += 1
    return "".join(out), lits


def _args(code: str, pos: int) -> str | None:
    """Text inside the balanced parentheses starting at ``pos`` (after spaces)."""
    while pos < len(code) and code[pos].isspace():
        pos += 1
    if pos >= len(code) or code[pos] != "(":
        return None
    depth = 0
    for j in range(pos, len(code)):
        if code[j] in "({[":
            depth += 1
        elif code[j] in ")}]":
            depth -= 1
            if depth == 0:
                return code[pos + 1:j]
    return None


def _named_args(args: str | None) -> dict[str, str]:
    """``value``/named parts of an annotation's arguments (top-level commas)."""
    if args is None:
        return {}
    parts, depth, cur = [], 0, []
    for c in args:
        if c in "({[":
            depth += 1
        elif c in ")}]":
            depth -= 1
        if c == "," and depth == 0:
            parts.append("".join(cur))
            cur = []
        else:
            cur.append(c)
    parts.append("".join(cur))
    out: dict[str, str] = {}
    for part in parts:
        m = re.match(r"\s*(\w+)\s*=(?!=)\s*(.*)\Z", part, re.DOTALL)
        key, value = (m.group(1), m.group(2)) if m else ("value", part)
        if part.strip():
            out[key] = value
    return out


def _strings(named: Mapping[str, str], keys: Sequence[str], lits: list[str]) -> list[str]:
    for key in keys:
        if key in named:
            return [lits[int(i)] for i in _LITERAL.findall(named[key])]
    return []


def _join(*parts: str) -> str:
    segs = [s for p in parts for s in p.split("/") if s]
    return "/" + "/".join(segs)


def _scan_java(text: str) -> set[str]:
    code, lits = _tokenize(text)
    found: set[str] = set()
    for m in _LISTENER.finditer(code):
        prefix, keys = _LISTENERS[m.group(1)]
        for name in _strings(_named_args(_args(code, m.end())), keys, lits):
            found.add(f"{prefix} {name}")
    for m in _JOBS.finditer(code):
        found.add(f"JOB {lits[int(m.group(1))]}")
    decl = _TYPE_DECL.search(code)
    if decl is None or not _CONTROLLER.search(code, 0, decl.start()):
        return found
    bases = [""]
    for m in _MAPPING.finditer(code, 0, decl.start()):
        if m.group(1) == "Request":
            bases = _strings(_named_args(_args(code, m.end())), ("value", "path"), lits) or [""]
    for m in _MAPPING.finditer(code, decl.end()):
        named = _named_args(_args(code, m.end()))
        paths = _strings(named, ("value", "path"), lits) or [""]
        if m.group(1) == "Request":
            methods = sorted(set(_METHODS.findall(named.get("method", "")))) or ["ANY"]
        else:
            methods = [m.group(1).upper()]
        for base in bases:
            for path in paths:
                for method in methods:
                    found.add(f"{method} {_join(base, path)}")
    return found


def _main_java(tree: Mapping[str, str]) -> dict[str, str]:
    return {p: s for p, s in tree.items() if p.endswith(".java") and _in_dir(p, "src/main/java")}


def _inventory(repo: Path, tree: Mapping[str, str]) -> list[str]:
    files = _main_java(tree)
    blobs = _blobs(repo, files.values())
    found: set[str] = set()
    for path in sorted(files):
        found |= _scan_java(blobs[files[path]].decode("utf-8", "replace"))
    return sorted(found)


def scan_inventory(repo: Path | str, rev: str) -> list[str]:
    """Sorted SUT targets at ``rev`` (static read; nothing is built or run)."""
    repo = Path(repo)
    return _inventory(repo, _tree(repo, _commit(repo, rev, "rev")))


def _pascal(text: str) -> str:
    return "".join(w[:1].upper() + w[1:] for w in re.split(r"[^A-Za-z0-9]+", text) if w)


def _name_rule_tests(tree: Mapping[str, str], inventory: Sequence[str]) -> list[dict]:
    """Test classes named ``{PathPascal}{Method}BlackBoxTest`` for an inventory endpoint."""
    expected = {}
    for target in inventory:
        method, _, path = target.partition(" ")
        if path.startswith("/") and method.isalpha():
            expected.setdefault(f"{_pascal(path)}{method.capitalize()}BlackBoxTest", target)
    out = []
    for path in tree:
        if _in_dir(path, "src/test") and path.endswith("BlackBoxTest.java"):
            name = PurePosixPath(path).stem
            if name in expected:
                out.append({"test": name, "target": expected[name]})
    return sorted(out, key=lambda t: (t["test"], t["target"]))


# ------------------------------------------------------------------------ TIA

def _modules(tree: Mapping[str, str]) -> list[str]:
    """Module directories ("" = root), deepest first."""
    dirs = {posixpath.dirname(p) for p in tree if posixpath.basename(p) in MODULE_FILES}
    return sorted(dirs, key=lambda d: (-d.count("/") - (d != ""), d))


def _module_of(path: str, modules: Sequence[str]) -> str | None:
    for mod in modules:
        if mod == "" or path.startswith(mod + "/"):
            return mod
    return None


def _module_name(mod: str, repo_name: str) -> str:
    return mod or repo_name.rsplit("/", 1)[-1]


def _within(path: str, mod: str | None) -> str:
    return path if not mod else path[len(mod) + 1:]


def _run_all_reason(change: FileChange, rel: str) -> str | None:
    name = posixpath.basename(rel)
    if name in BUILD_FILES or rel.startswith(BUILD_DIRS):
        return "dependency"
    if not rel.startswith("src/"):
        return None
    if rel.endswith(".sql"):
        return "sql"
    if rel.startswith("src/main/resources/"):
        words = set(re.split(r"[^a-z0-9]+", rel[len("src/main/resources/"):].lower()))
        if words & MESSAGING_WORDS:
            return "messaging"
        if "batch" in words:
            return "batch"
        if posixpath.splitext(name)[1] in CONFIG_EXTS or name.startswith(("application", "bootstrap")):
            return "config"
        return "resource"
    if change.status == "A" and rel.startswith("src/main/java/"):
        return "new-class"
    return None


def _relevant(rel: str) -> bool:
    return rel.startswith("src/") or posixpath.basename(rel) in BUILD_FILES or rel.startswith(BUILD_DIRS)


def _check_index(index: Any) -> dict[str, dict[str, frozenset[int]]]:
    if not isinstance(index, Mapping) or not isinstance(index.get("tests"), Mapping):
        raise CollectError("tia_baseline: needs a 'tests' mapping")
    out = {}
    for test, files in index["tests"].items():
        if not isinstance(test, str) or not test or not isinstance(files, Mapping):
            raise CollectError(f"tia_baseline: bad test entry {test!r}")
        lines = {}
        for path, nums in files.items():
            if (not isinstance(path, str) or not isinstance(nums, Sequence) or isinstance(nums, str)
                    or any(isinstance(x, bool) or not isinstance(x, int) or x < 1 for x in nums)):
                raise CollectError(f"tia_baseline: bad lines for {test!r} {path!r}")
            lines[path] = frozenset(nums)
        out[test] = lines
    return out


def _aware_text(value: Any, what: str) -> str:
    if isinstance(value, datetime):
        value = value.isoformat()
    try:
        moment = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        raise CollectError(f"{what}: not an ISO 8601 time: {value!r}") from None
    if moment.utcoffset() is None:
        raise CollectError(f"{what}: time zone missing in {value!r}")
    return value


def _tia(changes: Sequence[FileChange], index_doc: Mapping | None, modules: Sequence[str],
         repo_name: str, started_at: str, cfg: Mapping) -> dict:
    mode = (cfg.get("tia") or {}).get("uncovered_change_fallback", "package")
    if mode not in FALLBACK_MODES:
        raise CollectError(f"tia.uncovered_change_fallback: unknown mode {mode!r}")
    reasons, touched = set(), set()
    for change in changes:
        mod = _module_of(change.path, modules)
        if mod is None:
            continue
        rel = _within(change.path, mod)
        if not _relevant(rel):
            continue
        touched.add(mod)
        reason = _run_all_reason(change, rel)
        if reason:
            reasons.add(reason)

    built = None
    selected: set[str] = set()
    fallback: set[str] = set()
    if index_doc is not None:
        index = _check_index(index_doc)
        built = index_doc.get("built_at")
        if built is not None:
            built = _aware_text(built, "tia_baseline.built_at")
        covered: dict[str, set[str]] = {}  # path -> tests covering a line of it
        for test, files in index.items():
            for path, lines in files.items():
                if lines:
                    covered.setdefault(path, set()).add(test)
        known: dict[str, set[int]] = {}  # path -> lines some test covers
        for test, files in index.items():
            for path, lines in files.items():
                known.setdefault(path, set()).update(lines)
        uncovered_paths = []
        for change in changes:
            if change.old_lines or change.inserts:  # a main Java file the baseline may know
                selected |= {t for t in covered.get(change.path, ())
                             if index[t][change.path] & change.old_lines}
                if change.inserts or change.old_lines - known.get(change.path, set()):
                    uncovered_paths.append(change.path)
            elif _in_dir(change.path, "src/test") and change.path.endswith(".java"):
                stem = PurePosixPath(change.path).stem
                selected |= {t for t in index if t.split("#", 1)[0].rsplit(".", 1)[-1] == stem}
        for path in uncovered_paths:
            if mode == "package":
                scope = posixpath.dirname(path)
                fallback |= {t for p, ts in covered.items() if posixpath.dirname(p) == scope
                             for t in ts}
            elif mode == "module":
                mod = _module_of(path, modules)
                fallback |= {t for p, ts in covered.items()
                             if mod is not None and _module_of(p, modules) == mod for t in ts}
        fallback -= selected
    tia = {
        "selected": sorted(selected),
        "fallback_added": sorted(fallback),
        "run_all_reasons": sorted(reasons),
        "baseline_built_at": built,
        "baseline_commit": None if index_doc is None else index_doc.get("commit"),
        "modules": sorted(_module_name(m, repo_name) for m in touched),
    }
    try:
        tia["run_all"] = bool(reasons) or baseline_too_old(started_at, built, cfg)
    except RulesError as exc:
        raise CollectError(str(exc)) from None
    return tia


# ---------------------------------------------------------------- inputs

def _count(value: Any, what: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise CollectError(f"test_results.{what}: not a count: {value!r}")
    return value


def _test_results(raw: Mapping | None) -> dict:
    raw = raw or {"executed": 0, "failed": 0, "failed_tests": []}
    executed = _count(raw.get("executed"), "executed")
    failed = _count(raw.get("failed"), "failed")
    tests = raw.get("failed_tests")
    if not isinstance(tests, Sequence) or isinstance(tests, str) or \
            any(not isinstance(t, str) or not t for t in tests):
        raise CollectError("test_results.failed_tests: must be a list of test ids")
    if failed > executed:
        raise CollectError(f"test_results: {failed} failed of {executed} executed")
    if len(tests) != failed:
        raise CollectError(f"test_results: {failed} failed but {len(tests)} failed_tests")
    return {"executed": executed, "failed": failed, "failed_tests": list(tests),
            "failure_ratio": f"{failed}/{executed}" if executed else None}


def _finite(value: Any, what: str) -> float | int:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or \
            not math.isfinite(value) or value < 0:
        raise CollectError(f"{what}: must be a finite number >= 0: {value!r}")
    return value


def _budget(raw: Any) -> dict:
    if not isinstance(raw, Mapping):
        raise CollectError("budget: missing")
    if raw.get("unit") not in BUDGET_UNITS:
        raise CollectError(f"budget.unit: one of {BUDGET_UNITS}, not {raw.get('unit')!r}")
    remaining = _finite(raw.get("remaining"), "budget.remaining")
    estimate = raw.get("estimate")
    if not isinstance(estimate, Mapping):
        raise CollectError("budget.estimate: missing")
    for kind in PAID_ESTIMATES:
        if estimate.get(kind) is None:
            raise CollectError(f"budget.estimate.{kind}: missing (every paid kind needs one)")
    checked = {k: _finite(v, f"budget.estimate.{k}") for k, v in estimate.items()}
    return {"unit": raw["unit"], "remaining": remaining, "estimate": checked}


def _diff_lists(now: Sequence[str], before: Sequence[str] | None) -> dict | None:
    if before is None:
        return None
    a, b = set(now), set(before)
    return {"added": sorted(a - b), "removed": sorted(b - a)}


# ------------------------------------------------------------------- collect

def collect(trigger_event: Mapping[str, Any], repo: Path | str,
            cfg: Mapping | LoadedConfig, stores: CollectInputs) -> dict:
    """The context.json dict for one run (see the module notes).

    ``trigger_event``: ``run_id``, ``repo`` (``owner/name``), ``trigger``,
    ``started_at`` (ISO time with zone), ``head`` (default ``HEAD``), ``base``
    (required for a PR), ``actor``, ``actor_permission`` (GitHub collaborator
    permission), ``fork``, ``run_approved_by_writer``, ``tag``, ``instruction``
    (the structured instruction, or None). ``repo`` is a local clone.
    Raises :class:`CollectError` for anything it cannot judge.
    """
    values = cfg.values if isinstance(cfg, LoadedConfig) else cfg
    repo = Path(repo)
    event = dict(trigger_event)
    trigger = event.get("trigger")
    if trigger not in TRIGGERS:
        raise CollectError(f"trigger: one of {TRIGGERS}, not {trigger!r}")
    try:
        run_id = check_run_id(event.get("run_id"))
    except ValueError as exc:
        raise CollectError(str(exc)) from None
    repo_name = event.get("repo")
    if not isinstance(repo_name, str) or not re.fullmatch(r"[^/\s]+/[^/\s]+", repo_name):
        raise CollectError(f"repo: expected owner/name, got {repo_name!r}")
    started_at = _aware_text(event.get("started_at"), "started_at")
    instruction = event.get("instruction")
    if instruction is not None and not isinstance(instruction, Mapping):
        raise CollectError("instruction: must be an object or null")

    head = _commit(repo, event.get("head") or "HEAD", "head")
    base = event.get("base")
    if trigger == "pr" and not base:
        raise CollectError("base: a pull request needs its base revision")
    head_tree = _tree(repo, head)
    inventory = _inventory(repo, head_tree)
    changes: list[FileChange] = []
    if base:
        base_commit = _commit(repo, base, "base")
        if trigger == "pr":
            base_commit = _git(repo, "merge-base", base_commit, head).decode().strip()
        changes = _changes(repo, base_commit, head)
        before = _inventory(repo, _tree(repo, base_commit)) if trigger == "pr" else None
    else:
        before = None
    if trigger != "pr":
        last = stores.last_run or {}
        before = last.get("inventory") if stores.last_run is not None else None
        if before is not None and (not isinstance(before, Sequence) or isinstance(before, str)):
            raise CollectError("last_run.inventory: must be a list")

    requester = classify_requester({**event, "trigger": trigger}, values)
    tia = {}
    if trigger == "pr":
        tia = _tia(changes, stores.tia_baseline, _modules(head_tree), repo_name, started_at, values)

    backlog = copy.deepcopy(list(stores.backlog or []))
    try:
        schemas.validate("backlog", backlog)
    except schemas.SchemaError as exc:
        raise CollectError(f"backlog: {exc}") from None

    ctx: dict[str, Any] = {
        "run_id": run_id,
        "repo": repo_name,
        "commit_sha": head,
        "started_at": started_at,
        "trigger": trigger,
        "requester": requester,
        "author": "schedule" if trigger == "schedule" else event.get("actor"),
        "run_approved_by_writer": bool(event.get("run_approved_by_writer")),
        "tag": event.get("tag"),
        "changed_files": [c.path for c in changes],
        "tia": tia,
        "inventory": inventory,
        "inventory_diff": _diff_lists(inventory, before),
        "test_results": _test_results(stores.test_results),
        "baseline_coverage": copy.deepcopy(dict(stores.baseline_coverage or {})),
        "coverage": copy.deepcopy(dict(stores.coverage or {})),
        "hotspot": copy.deepcopy(list(stores.hotspot or [])),
        "gaps": copy.deepcopy(list((stores.last_run or {}).get("gaps") or [])),
        "backlog": backlog,
        "manifest_present": any(p.startswith(MANIFEST_DIR) for p in head_tree),
        "existing_name_rule_tests": _name_rule_tests(head_tree, inventory),
        "instruction": copy.deepcopy(instruction),
        "fault_infra": list(stores.fault_infra or []),
        "budget": _budget(stores.budget),
    }

    steps = dict(stores.build_steps or {})
    if requester in ("external", "bot"):
        ctx["build_steps"] = {"ran": [], "skipped": list(steps),
                              "skip_reason": f"{requester} pull request"}
    else:
        ctx["build_steps"] = {"ran": list(steps), "skipped": [], "skip_reason": None}
        if steps:
            ctx["analysis"] = {name: copy.deepcopy(step(repo)) for name, step in steps.items()}

    try:
        schemas.validate("context", ctx)
    except schemas.SchemaError as exc:
        raise CollectError(f"collected context is invalid: {exc}") from None
    return ctx
