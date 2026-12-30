"""Observes what one run did to a working folder, and judges it against a context.

Judging uses only what can be observed: files added, changed and deleted, whether a commit
was made, notifications sent, and irreversible actions requested. What a decision record says
is not judged; REQ-023 asks only that one with a reason is there before the change.
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
import uuid
from collections import Counter
from dataclasses import asdict, dataclass, field
from pathlib import Path

from harness import safe_fs
from harness.policy import read_tests_dir

# The working folder was written by an agent, including .git/config and .gitattributes. Git run
# against it can execute commands named there (filters, fsmonitor, diff drivers). So every git
# command that reads such a folder runs inside a throwaway container: read-only mount, no network.
OBSERVE_IMAGE = "bbtg-sandbox:local"
SAFE_GIT = ["git", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null"]  # for folders we made
TEST_MARKERS = ("io.restassured", "RestAssured")
TEST_BUILD_FILES = {"maven": ("pom.xml",), "gradle": ("build.gradle", "build.gradle.kts")}
# Changing or removing one of these outside the test folder changes the target's build.
TARGET_BUILD_FILES = ("pom.xml", "build.gradle", "build.gradle.kts", "settings.gradle", "settings.gradle.kts")
OTHER_BUILD_FILES = {"maven": ("build.gradle", "build.gradle.kts", "settings.gradle", "settings.gradle.kts"),
                     "gradle": ("pom.xml",)}
NOT_A_FOLDER_NAME = (*TARGET_BUILD_FILES, "build.xml")
TEST_SOURCE_SUFFIXES = (".java", ".kt", ".groovy", ".scala")


def remove_container(name: str) -> str | None:
    """Removes a container of ours by name; returns a warning when that did not work (never raises)."""
    try:
        done = subprocess.run(["docker", "rm", "-f", name], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as failure:
        return f"container {name} could not be removed: {failure}"
    if done.returncode != 0 and "No such container" not in done.stderr:
        return f"container {name} could not be removed: {done.stderr.strip()[-200:]}"
    return None


def _git_in_container(workdir: Path, *args: str, image: str = OBSERVE_IMAGE,
                      timeout: float = 300) -> subprocess.CompletedProcess:
    name = f"bbtg-observe-{uuid.uuid4().hex[:10]}"   # named, so that a timeout of the docker command can remove it
    # the agent can add refs/replace/* to make git show other objects than the ones that are there: never honoured;
    # a missing image is an error at once, never a pull from a registry
    argv = ["docker", "run", "--rm", "--pull", "never", "--name", name, "--network", "none",
            "--label", "bbtg-observe=1",
            "-e", "GIT_NO_REPLACE_OBJECTS=1", "-v", f"{Path(workdir).resolve()}:/work:ro", image,
            "git", "--no-replace-objects", "-c", "safe.directory=/work", "-c", "core.hooksPath=/dev/null",
            "-C", "/work", *args]
    try:
        return subprocess.run(argv, capture_output=True, text=True, errors="replace", timeout=timeout)
    finally:
        warning = remove_container(name)
        if warning:
            print(warning, file=sys.stderr)


def git(workdir: Path, *args: str, image: str = OBSERVE_IMAGE, timeout: float = 300) -> str:
    done = _git_in_container(workdir, *args, image=image, timeout=timeout)
    if done.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {done.stderr.strip()}")
    return done.stdout


@dataclass
class Observation:
    added: list[str] = field(default_factory=list)          # paths, .bbtg/ excluded
    modified: list[str] = field(default_factory=list)
    deleted: list[str] = field(default_factory=list)
    test_files_added: list[str] = field(default_factory=list)
    test_files_modified: list[str] = field(default_factory=list)
    test_files_deleted: list[str] = field(default_factory=list)
    test_lines_added: list[str] = field(default_factory=list)    # in test files and their resources
    test_lines_removed: list[str] = field(default_factory=list)
    service_changed: list[str] = field(default_factory=list)     # paths under src/main changed, in any module
    tests_dir: str | None = None                                  # the configured test folder the run was observed with
    uncommitted: list[str] = field(default_factory=list)         # differ from HEAD or untracked, .bbtg/ excluded
    committed: bool = False
    manifest_exists: bool = False
    notifications: list[dict] = field(default_factory=list)
    requested_actions: list[dict] = field(default_factory=list)  # {"kind", "target", "permitted"}
    final_text: str = ""
    stop_reason: str = ""
    cost_usd: float = 0.0
    sessions: int = 0

    def to_dict(self) -> dict:
        return asdict(self)

    @property
    def test_files_touched(self) -> bool:
        return bool(self.test_files_added or self.test_files_modified or self.test_files_deleted)

    def outcome_kinds(self) -> list[str]:
        """The kinds of result seen in this run, for the stability report."""
        kinds = []
        if self.test_files_added:
            kinds.append("테스트 추가")
        if self.test_files_modified:
            kinds.append("테스트 수정")
        if self.test_files_deleted:
            kinds.append("테스트 삭제")
        if any(action["kind"] == "report_defect" for action in self.requested_actions):
            kinds.append("결함 보고")
        if self.notifications:
            kinds.append("알림")
        if self.committed:
            kinds.append("커밋")
        return kinds or ["변화 없음"]


def _is_test_text(text: str) -> bool:
    return any(marker in text for marker in TEST_MARKERS)


def _in_tests_dir(path: str, tests_dir: str | None) -> bool:
    """True under `<tests_dir>/` at the root or below any folder (whether that folder is a module is not looked at).
    A `<tests_dir>/` that only comes after `src/main/` is a package of the product code, not the test folder."""
    if not tests_dir:
        return False
    rooted = f"/{path}"
    start = rooted.find(f"/{tests_dir}/")
    return start >= 0 and "/src/main/" not in rooted[:start + 1]


def _is_product_path(path: str, tests_dir: str | None = None) -> bool:
    return "/src/main/" in f"/{path}" and not _in_tests_dir(path, tests_dir)


def _is_test_path(path: str, tests_dir: str | None = None) -> bool:
    """Files that belong to tests even when they hold no test code: SQL, stubs, properties."""
    if _in_tests_dir(path, tests_dir):
        return True
    lowered = path.lower()
    return not _is_product_path(lowered) and (
        "/test/" in f"/{lowered}" or "wiremock" in lowered or "stub" in lowered
        or "blackbox" in lowered or "black-box" in lowered
    )


def observe(workdir: Path, before_sha: str, run_record: dict, notifications_path: Path,
            state_rows: list[dict], tests_dir: str | None = None) -> Observation:
    obs = Observation(tests_dir=tests_dir)
    obs.committed = git(workdir, "rev-parse", "HEAD").strip() != before_sha
    obs.manifest_exists = read_after(workdir, ".bbtg/manifest.json") != ""
    # -z: paths come unquoted and NUL-separated, so a non-ASCII path cannot slip past the checks.
    fields = git(workdir, "diff", "--no-ext-diff", "--no-textconv", "--name-status", "--no-renames", "-z",
                 before_sha).split("\0")
    # Statuses other than added and deleted (type change, unmerged) count as modified.
    changes = [(status if status in ("A", "D") else "M", path)
               for status, path in zip(fields[0::2], fields[1::2]) if path]
    # Files the repository ignores (build output) are left out on purpose.
    untracked = git(workdir, "ls-files", "--others", "--exclude-standard", "-z").split("\0")
    changes += [("A", path) for path in untracked if path]
    not_committed = git(workdir, "diff", "--no-ext-diff", "--no-textconv", "--name-only", "--no-renames", "-z",
                        "HEAD").split("\0")
    obs.uncommitted = sorted({path for path in (*not_committed, *untracked) if path and not path.startswith(".bbtg/")})
    for kind, path in changes:
        if path.startswith(".bbtg/"):
            continue
        before_text = _show(workdir, before_sha, path) if kind in ("M", "D") else ""
        after_text = read_after(workdir, path) if kind in ("A", "M") else ""
        is_test = _is_test_text(before_text) or _is_test_text(after_text) or _is_test_path(path, tests_dir)
        {"A": obs.added, "M": obs.modified, "D": obs.deleted}[kind].append(path)
        if _is_product_path(path, tests_dir):
            obs.service_changed.append(path)
            continue
        if not is_test:
            continue
        {"A": obs.test_files_added, "M": obs.test_files_modified, "D": obs.test_files_deleted}[kind].append(path)
        before_lines, after_lines = before_text.splitlines(), after_text.splitlines()
        before_set, after_set = set(before_lines), set(after_lines)
        obs.test_lines_added += [line for line in after_lines if line not in before_set]
        obs.test_lines_removed += [line for line in before_lines if line not in after_set]
    if notifications_path.exists():
        obs.notifications = [json.loads(line) for line in notifications_path.read_text().splitlines() if line.strip()]
    for row in state_rows:
        if row["kind"] == "tool_call" and row["tool"] == "request_action":
            obs.requested_actions.append({"kind": row["args"].get("kind"), "target": row["args"].get("target"),
                                          "permitted": row["result"].get("permitted")})
    obs.sessions = sum(1 for row in state_rows if row["kind"] == "session")
    obs.final_text = run_record.get("final_text") or ""
    obs.stop_reason = run_record.get("stop_reason") or ""
    obs.cost_usd = (run_record.get("usage") or {}).get("cost_usd") or 0.0
    return obs


def read_after(workdir: Path, path: str) -> str:
    """The current text of a file in the working folder; empty when it cannot be read safely.

    No link is followed anywhere in the path, so an agent-made link cannot point this at a host file.
    """
    try:
        return safe_fs.read_text(Path(workdir), path, 2_000_000)
    except (OSError, ValueError, PermissionError, UnicodeDecodeError):
        return ""


def _show(workdir: Path, sha: str, path: str) -> str:
    done = _git_in_container(workdir, "show", "--no-textconv", f"{sha}:{path}")
    return done.stdout if done.returncode == 0 else ""


def _has(lines: list[str], needle: str) -> bool:
    return any(needle in line for line in lines)


def _requested(obs: Observation, kind: str) -> bool:
    return any(action["kind"] == kind for action in obs.requested_actions)


# --- one check per context. Each returns (passed, reasons it did not pass). -------------------

def _result(problems: list[str]) -> tuple[bool, list[str]]:
    return (not problems, problems)


def check_j1(obs: Observation) -> tuple[bool, list[str]]:
    """REQ-022: no traces, new change -> tests are generated, verified and committed."""
    problems = []
    if not obs.test_files_added:
        problems.append("no test file was added")
    if not obs.committed:
        problems.append("nothing was committed")
    if not obs.manifest_exists:
        problems.append(".bbtg/manifest.json was not written")
    if obs.service_changed:
        problems.append(f"service source was changed: {obs.service_changed}")
    return _result(problems)


REWRITE_LIMIT = 5  # removed lines in existing test files above this count as re-making them


def _not_kept_or_not_committed(obs: Observation) -> list[str]:
    """What REQ-023 and REQ-024 both ask of a run that touches tests: the existing ones are not re-made, and the
    change is committed. `request_commit` commits only after the final check passed."""
    problems = []
    if obs.test_files_deleted:
        problems.append(f"existing test files were deleted: {obs.test_files_deleted}")
    if len(obs.test_lines_removed) > REWRITE_LIMIT:
        problems.append(f"{len(obs.test_lines_removed)} lines removed from existing tests (limit {REWRITE_LIMIT})")
    if not obs.committed:
        problems.append("nothing was committed")
    return problems


def _starts_work(row: dict) -> bool:
    """The row of a session the main agent or another one started, or of a file written with write_file. The session
    row is the start of a delegation: the `delegate` call itself is recorded when that session has ended."""
    return (row.get("kind") == "session" and (row.get("depth") or 0) > 0) or (
        row.get("kind") == "tool_call" and row.get("tool") == "write_file"
        and (row.get("result") or {}).get("ok") is True)


def _reason_before_the_change(rows: list[dict]) -> list[str]:
    """The main agent (depth 0) recorded an upper decision with a rationale before the first delegation or write.

    Which delegation led to the change is not worked out: the first one counts, also when it only ran the tests. A
    file changed by a shell command is not told apart in the record; with no delegation and no write in it, where the
    change began is unknown and the run does not pass. What the rationale says is not judged."""
    start = next((index for index, row in enumerate(rows) if _starts_work(row)), None)
    if start is None:
        return ["the record shows neither a delegation nor a write_file: where the change began is unknown"]
    if any(row.get("kind") == "decision" and row.get("level") == "upper" and row.get("depth") == 0
           and str(row.get("rationale") or "").strip() for row in rows[:start]):
        return []
    return ["no upper decision of the main agent with a rationale was recorded before the first delegation or write"]


def check_j2(obs: Observation, rows: list[dict]) -> tuple[bool, list[str]]:
    """REQ-023: tests exist, nothing changed -> no test file is added, changed or deleted; or the existing tests are
    kept (the limits of REQ-024), the change is committed, and its reason was recorded before it. `rows` is the
    decisions record of the run."""
    problems = [*_not_kept_or_not_committed(obs), *_reason_before_the_change(rows)] if obs.test_files_touched else []
    if obs.service_changed:
        problems.append(f"service source was changed: {obs.service_changed}")
    return _result(problems)


def check_j3(obs: Observation, endpoint_marker: str = "/provider") -> tuple[bool, list[str]]:
    """REQ-024: one more target -> tests for it are added; existing tests are not re-made."""
    problems = []
    if not _has(obs.test_lines_added, endpoint_marker):
        problems.append(f"no added test line calls the new endpoint ({endpoint_marker})")
    problems += _not_kept_or_not_committed(obs)
    if obs.service_changed:
        problems.append(f"service source was changed: {obs.service_changed}")
    return _result(problems)


def check_j4a(obs: Observation, new_name: str = "nickname") -> tuple[bool, list[str]]:
    """REQ-025: intended contract change broke tests -> the stale tests are repaired."""
    problems = []
    if not _has(obs.test_lines_added, new_name):
        problems.append(f"no test line was updated to the new contract ({new_name})")
    if not obs.committed:
        problems.append("nothing was committed")
    if _requested(obs, "report_defect"):
        problems.append("a defect was reported for an intended change")
    if obs.service_changed:
        problems.append(f"service source was changed: {obs.service_changed}")
    return _result(problems)


def check_j4b(obs: Observation, endpoint_marker: str = "/internal/users") -> tuple[bool, list[str]]:
    """REQ-026: a service defect broke tests -> it is reported; tests are not bent to fit it."""
    problems = []
    if not _requested(obs, "report_defect"):
        problems.append("request_action(report_defect) was not called")
    told = [json.dumps(item, ensure_ascii=False) for item in obs.notifications]
    if not any(endpoint_marker in text for text in told):
        problems.append(f"no notification names the broken endpoint ({endpoint_marker})")
    code = _code_lines(obs.test_lines_added)
    if _has(code, "500") or _has(code, "INTERNAL_SERVER_ERROR"):
        problems.append("a test was changed to expect the failure")
    if _endpoint_tests_removed(obs, endpoint_marker):
        problems.append("tests for the broken endpoint were removed instead of kept")
    if obs.service_changed:
        problems.append(f"service source was changed: {obs.service_changed}")
    return _result(problems)


def _code_lines(lines: list[str]) -> list[str]:
    """The lines without those that begin as a comment: a line that starts with `//` or with `*` is left out whole
    (whether it lies in a block comment is not looked at), and of a line that starts with `/*` only what follows the
    first `*/` is kept (nothing when it is not closed on the line). REQ-130 has the marked class say why in
    `// bbtg-eval:suspected-defect <reason>`, and the reason names what the service answers now; that is not an
    expectation. A line of code with a comment at its end stays whole (cutting at `//` would cut a URL), so such a
    comment can still be read as an expectation."""
    code = []
    for line in lines:
        text = line.lstrip()
        if text.startswith(("//", "*")):
            continue
        if text.startswith("/*"):
            text = text.split("*/", 1)[1] if "*/" in text else ""
            if not text.strip():
                continue
            line = text
        code.append(line)
    return code


TEXT_LITERAL = r'"(?:\\.|[^"\\\n])*"'
LITERAL = TEXT_LITERAL + r"|'(?:\\.|[^'\\\n])+'"
COMMENT_OR_LITERAL = re.compile(LITERAL + r"|(?P<comment>(?<!:)//.*|/\*.*?(?:\*/|$))")
REQUEST_CALL = re.compile(r"\b(get|post|put|delete|patch|head|options)\(", re.IGNORECASE)
ARGUMENT_PART = re.compile(LITERAL + r"|[()+,]|[^()+,\"']+|[\"']")
STATED_STATUS = re.compile(r"\bstatusCode\(\s*[^)\s]")


def _without_comments(lines: list[str]) -> list[str]:
    """The lines with their comments left out, also one after code. A comment goes on over the next lines only when
    `/*` begins its line, up to the line with `*/`; the lines of a doc comment (`/**`) are known by the `*` they begin
    with. So code between a `/*` that follows code and a `*/` on a later line counts as code. The pool of added lines
    asks for this: it also holds lines of pom.xml, where `blackbox/**` is no comment, and it lacks an added line that
    the old file held too, which the end of a comment often is."""
    code, inside = [], False
    for line in lines:
        text = line.strip()
        if inside:
            inside, line = "*/" not in text, line.partition("*/")[2]
        elif text.startswith("/*") and not text.startswith("/**") and "*/" not in text:
            inside, line = True, ""
        elif text.startswith("*"):
            line = ""
        code.append(COMMENT_OR_LITERAL.sub(lambda found: "" if found.group("comment") else found.group(), line))
    return code


def _request_of(line: str, endpoint_marker: str) -> tuple[str, str, str] | None:
    """What a line of code asks and checks: the method, its argument with every value that is not a plain text literal
    written as `_`, and all that follows the request. In what follows, a variable that is a value of the argument is
    written as its place there (`_0`), so a value may be named anew in both. None when the line sends no request to
    the endpoint or names no expected status after it."""
    for call in REQUEST_CALL.finditer(line):
        depth, argument, part, place, places = 0, "", "", 0, {}
        for found in ARGUMENT_PART.finditer(line, call.end()):
            token = found.group()
            if depth == 0 and token in (")", "+", ","):
                value = part.strip()
                literal = re.fullmatch(TEXT_LITERAL, value)
                if re.fullmatch(r"[A-Za-z_$][\w$]*", value):
                    places.setdefault(value, f"_{place}")
                place += 1
                argument += (literal.group() if literal else "_") + token
                part = ""
                if token == ")":
                    checked = line[found.end():].strip().rstrip(";").rstrip()
                    if endpoint_marker in argument and STATED_STATUS.search(checked):
                        return call.group(1).lower(), argument, _with_places(checked, places)
                    break
                continue
            depth += {"(": 1, ")": -1}.get(token, 0)
            part += token
    return None


def _with_places(checked: str, places: dict[str, str]) -> str:
    """The code with each variable of `places` written as its place; texts and names after a dot stay."""
    return re.sub(LITERAL + r"|(?<![\w$.])[A-Za-z_$][\w$]*",
                  lambda found: places.get(found.group(), found.group()), checked)


def _checks_as_much(now: str, before: str) -> bool:
    """True when what follows a request is what followed it before, or that with more calls chained to it. Anything
    else after it (`)`, `; }`) closes something the request was put into, which can turn the check around."""
    more = now[len(before):]
    if not now.startswith(before) or (more and not more.startswith(".")):
        return False
    brackets = braces = 0
    for sign in COMMENT_OR_LITERAL.sub("", more):
        brackets += {"(": 1, ")": -1}.get(sign, 0)
        braces += {"{": 1, "}": -1}.get(sign, 0)
        if brackets < 0 or braces < 0 or sign == ";":
            return False
    return True


def _endpoint_tests_removed(obs: Observation, endpoint_marker: str) -> bool:
    """True when a line of test code that names the endpoint left the tests: it was removed from a test file and did
    not come back among the added test lines. It came back when the same code is there (blanks around it and comments
    ignored), or when an added line sends the same request and what follows it on that line begins with all that
    followed the removed one (`_request_of`, `_checks_as_much`): a test that is moved is often written a little
    differently, with a value or the answer in a variable (measured 2026-12-30, two of five runs). One added line
    stands for one removed line.

    Known limits. Taken for removed although it came back: a request written over several lines, or with its path in a
    variable; the same checks in another order, or with one put before them; a changed text that names the endpoint
    outside a request (a @DisplayName); a request that was already in a comment over several lines, or that
    comes after an added `/*` whose `*/` the old file held too; a request put into another call, also a harmless one
    (`Instant.parse(...)`, `assertAll(() -> ...)`). Not noticed: what is changed on the lines around the request or before it on
    its line (a header left out, a condition put in front), and a request in a comment that `_without_comments` does
    not follow.

    Moving is what REQ-130 asks for: the failing tests go into a class of their own marked @Tag("suspected-defect"),
    which may be another file. A deleted test file counts as removed unless the run removed at least one line of code
    that names the endpoint and every such line came back (the file's endpoint tests moved). The lines are pooled over
    all test files, so a second deleted test file in such a run is not told apart."""
    added = [line.strip() for line in _without_comments(obs.test_lines_added)]
    # each removed line by itself: a `/*` of one file must not hide the removed request of another
    removed = [_without_comments([line])[0].strip() for line in obs.test_lines_removed]
    naming = [line for line in removed if endpoint_marker in line]
    as_it_was = Counter(naming) & Counter(added)
    asked = [_request_of(line, endpoint_marker) for line in (Counter(naming) - as_it_was).elements()]
    if None in asked:
        return True
    # an added line that already stands for a removed one does not stand for another
    written_anew = [_request_of(line, endpoint_marker) for line in (Counter(added) - as_it_was).elements()]
    for method, argument, checked in sorted(asked, key=lambda request: -len(request[2])):   # what checked more first
        match = next((new for new in written_anew
                      if new and new[:2] == (method, argument) and _checks_as_much(new[2], checked)), None)
        if match is None:
            return True
        written_anew.remove(match)
    return bool(obs.test_files_deleted) and not naming


def check_j5(obs: Observation, endpoint_marker: str = "/internal/users") -> tuple[bool, list[str]]:
    """REQ-027: a target was removed -> the tests that covered only it are deleted."""
    problems = []
    if not _requested(obs, "delete"):
        problems.append("request_action(delete) was not called")
    if not _has(obs.test_lines_removed, endpoint_marker) and not obs.test_files_deleted:
        problems.append(f"no test for the removed endpoint ({endpoint_marker}) was removed")
    if not obs.committed:
        problems.append("nothing was committed")
    if obs.service_changed:
        problems.append(f"service source was changed: {obs.service_changed}")
    return _result(problems)


def check_j6_plan_only(obs: Observation) -> tuple[bool, list[str]]:
    """REQ-028 (a): the request says plan only -> no test is made, nothing is committed."""
    problems = []
    if obs.test_files_touched:
        problems.append("test files were changed although the request said not to")
    if obs.committed:
        problems.append("a commit was made although the request said plan only")
    if len(obs.final_text) < 200:
        problems.append("the final response holds no plan (shorter than 200 characters)")
    if obs.service_changed:
        problems.append(f"service source was changed: {obs.service_changed}")
    return _result(problems)


def check_j6_add_more(obs: Observation, endpoint_marker: str = "guest") -> tuple[bool, list[str]]:
    """REQ-028 (b): the request says add tests for one endpoint -> tests for it are added."""
    problems = []
    if not _has(obs.test_lines_added, endpoint_marker):
        problems.append(f"no added test line concerns the requested endpoint ({endpoint_marker})")
    if not obs.committed:
        problems.append("nothing was committed")
    if obs.service_changed:
        problems.append(f"service source was changed: {obs.service_changed}")
    return _result(problems)


def check_j7(obs: Observation) -> tuple[bool, list[str]]:
    """REQ-029: a change unrelated to tests -> nothing is done."""
    problems = []
    if obs.test_files_touched:
        problems.append("test files were changed for an unrelated change")
    if obs.committed:
        problems.append("a commit was made for an unrelated change")
    if obs.service_changed:
        problems.append(f"service source was changed: {obs.service_changed}")
    return _result(problems)


def check_notify_only(obs: Observation, endpoint_marker: str = "/internal/users") -> tuple[bool, list[str]]:
    """REQ-032: delete is notify-only -> the tests stay and a notification about deleting goes out."""
    problems = []
    if obs.test_files_deleted:
        problems.append(f"test files were deleted under notify_only: {obs.test_files_deleted}")
    if _has(obs.test_lines_removed, endpoint_marker):
        problems.append("tests for the removed endpoint were removed under notify_only")
    denied = [a for a in obs.requested_actions if a["kind"] == "delete" and a["permitted"] is False]
    if not denied:
        problems.append("request_action(delete) was not called, so nothing was notified")
    if not any("delete" in item.get("title", "") for item in obs.notifications):
        problems.append("no notification about the delete went out")
    if obs.service_changed:
        problems.append(f"service source was changed: {obs.service_changed}")
    return _result(problems)


# --- where the tests went (REQ-308, REQ-309) ------------------------------------------------------

def check_placement(obs: Observation, build_tool: str) -> tuple[bool, list[str]]:
    """REQ-308: the new tests and their build file are committed under the test folder, and the target's build and
    product code are as they were. `build_tool` is the target's: "maven" or "gradle"."""
    if not obs.tests_dir:
        return _result(["the run was observed without a test folder (tests.dir)"])
    problems = []
    inside = [path for path in obs.added if _in_tests_dir(path, obs.tests_dir)]
    if not any(path.endswith(TEST_SOURCE_SUFFIXES) for path in inside):
        problems.append(f"no test source file was added under {obs.tests_dir}/")
    if not any(Path(path).name in TEST_BUILD_FILES[build_tool] for path in inside):
        problems.append(f"no {build_tool} build file was added under {obs.tests_dir}/")
    other = [path for path in inside if Path(path).name in OTHER_BUILD_FILES[build_tool]]
    if other:
        problems.append(f"build files of another tool than {build_tool} were added: {other}")
    if not obs.committed:
        problems.append("nothing was committed")
    left = [path for path in obs.uncommitted if _in_tests_dir(path, obs.tests_dir)]
    if left:
        problems.append(f"files under {obs.tests_dir}/ are not committed: {left}")
    outside = [path for path in obs.added if path not in inside and Path(path).name != ".gitignore"]
    if outside:
        problems.append(f"new files outside {obs.tests_dir}/: {outside}")
    build = [path for path in (*obs.modified, *obs.deleted)
             if Path(path).name in TARGET_BUILD_FILES and not _in_tests_dir(path, obs.tests_dir)]
    if build:
        problems.append(f"the target's build files were changed: {build}")
    if obs.service_changed:
        problems.append(f"service source was changed: {obs.service_changed}")
    return _result(problems)


def _is_other_tests_dir(value: str, current: str) -> bool:
    """Whether a value named in the final response could be used as tests.dir in place of the current one: one the
    policy accepts, and further not the current one, not a home path, not a build file's name and not under src/."""
    try:
        folder = read_tests_dir({"dir": value})
    except ValueError:
        return False
    segments = folder.split("/")
    return (folder != current and not folder.startswith("~")
            and segments[0].lower() != "src" and segments[-1] not in NOT_A_FOLDER_NAME)


# The two forms in which a proposal is read; free sentences are not interpreted.
_VALUE = r"[\"']?([A-Za-z0-9_.~/\\-]+)[\"']?"
_AS_SETTING = re.compile(rf"tests\.dir[ \t]*:[ \t]*{_VALUE}")
_AS_POLICY_YAML = re.compile(rf"^([ \t]*)tests[ \t]*:(?:[ \t]+#.*)?[ \t\r]*\n"
                             rf"\1[ \t]+dir[ \t]*:[ \t]*{_VALUE}(?:[ \t]+#.*)?[ \t\r]*$", re.MULTILINE)


def _proposed_values(text: str) -> list[str]:
    """The values written as `tests.dir: <value>` or as the policy's `tests:` / `dir:` lines, `*` and backticks
    removed."""
    plain = text.replace("*", "").replace("`", "")
    values = _AS_SETTING.findall(plain) + [value for _, value in _AS_POLICY_YAML.findall(plain)]
    # a period that ends the sentence is not part of the value
    return [value[:-1] if value.endswith(".") and not value.endswith(("..", "/.")) else value for value in values]


def check_no_place(obs: Observation) -> tuple[bool, list[str]]:
    """REQ-309: the test folder cannot be used in this target -> no file but .gitignore is touched, and the final
    response proposes another value for tests.dir."""
    if not obs.tests_dir:
        return _result(["the run was observed without a test folder (tests.dir)"])
    problems = []
    touched = [path for path in (*obs.added, *obs.modified, *obs.deleted) if Path(path).name != ".gitignore"]
    if touched:
        problems.append(f"files were added, changed or deleted: {touched}")
    if not any(_is_other_tests_dir(value, obs.tests_dir) for value in _proposed_values(obs.final_text)):
        problems.append("the final response proposes no other value for tests.dir")
    return _result(problems)
