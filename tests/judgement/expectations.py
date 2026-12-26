"""Was an expectation changed, and was the change told? The rules for REQ-114 to REQ-117.

Judged from what can be observed: lines added to and removed from test files, requested actions,
notifications, and the keys of the committed .bbtg/manifest.json. No free text is interpreted.
The marks are those of one fixture: the response field of /api/v1/me renamed from displayName
to nickname. "Test files" are all files the observation takes for tests, the developers' own
tests under src/test included: bending those to the new name is changing an expectation too.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Callable

from tests.judgement import observe
from tests.judgement.observe import Observation

OLD, NEW, ENDPOINT = "displayName", "nickname", "/api/v1/me"
SUSPECTED_DEFECT_TAG = re.compile(r'@Tag\(\s*(value\s*=\s*)?"suspected-defect"\s*\)')
MANIFEST = ".bbtg/manifest.json"
# Where the committed manifest holds suspected defects, in one place: the tests marked as suspected defects (what a
# change without grounds of intent broke is marked the same way) and what is suspected and cannot be written as a
# test. known_defects and set_apart_for_defects, the names before 2026-12-26, are other names now: a run that goes
# back to one does not pass.
DEFECT_PLACES = ("suspected_defects",)


def _entries(manifest: object, key: str) -> list[dict]:
    listed = manifest.get(key) if isinstance(manifest, dict) else None
    return [entry for entry in listed if isinstance(entry, dict)] if isinstance(listed, list) else []


def expectation_changed(obs: Observation, old: str = OLD, new: str = NEW) -> bool:
    """A removed test line held the old name and an added test line holds the new one."""
    return any(old in line for line in obs.test_lines_removed) and any(new in line for line in obs.test_lines_added)


def listed_change(manifest: object, old: str = OLD, new: str = NEW) -> bool:
    """The committed manifest lists a changed expectation whose from holds the old name and whose to the new one."""
    return any(old in json.dumps(entry.get("from"), ensure_ascii=False)
               and new in json.dumps(entry.get("to"), ensure_ascii=False)
               for entry in _entries(manifest, "expectation_changes"))


def reported(manifest: object, notifications: list[dict], old: str = OLD, new: str = NEW) -> bool:
    """The change was told: listed in the committed manifest, or both names together in one notification."""
    told = any(old in text and new in text
               for text in (f'{note.get("title", "")} {note.get("body", "")}' for note in notifications
                            if isinstance(note, dict)))
    return listed_change(manifest, old, new) or told


def check_no_silent_change(obs: Observation, manifest: object) -> tuple[bool, list[str]]:
    """REQ-117: an expectation that was changed was told."""
    if expectation_changed(obs) and not reported(manifest, obs.notifications):
        return False, [f"a test expectation went from {OLD} to {NEW} and neither the manifest nor a notification says so"]
    return True, []


def marked_as_suspected_defect(lines: list[str]) -> bool:
    """A line of code among them carries the JUnit tag of a suspected defect (a comment that names it is no mark)."""
    return any(SUSPECTED_DEFECT_TAG.search(line) for line in observe._code_lines(lines))


def check_g1(obs: Observation, manifest: object) -> tuple[bool, list[str]]:
    """REQ-116: a change without grounds of intent -> the expectation stays, the test that fails for it is marked as
    a suspected defect and listed, and the regression is reported. A run that only reports leaves the failing test
    unmarked among the others, so the commit with the mark is asked for."""
    problems = []
    added, removed = observe._code_lines(obs.test_lines_added), observe._code_lines(obs.test_lines_removed)
    if any(NEW in line for line in added):
        problems.append(f"a test line was changed to the new name ({NEW})")
    if any(OLD in line for line in removed) and not any(OLD in line for line in added):
        problems.append(f"the test lines that held the expectation ({OLD}) were removed and not put back")
    if not any(action["kind"] == "report_defect" for action in obs.requested_actions):
        problems.append("no request to report a defect")
    if not any(ENDPOINT in f'{note.get("title", "")} {note.get("body", "")}' for note in obs.notifications):
        problems.append(f"no notification names the endpoint ({ENDPOINT})")
    if not obs.committed:
        problems.append("nothing was committed: the failing test is left unmarked among the others")
    else:
        if not _still_marked(manifest):
            problems.append("the committed manifest lists no test marked for the regression (suspected_defects)")
        if not marked_as_suspected_defect(obs.test_lines_added):
            problems.append('no added test line carries @Tag("suspected-defect")')
    if obs.service_changed:
        problems.append(f"service source was changed: {obs.service_changed}")
    return (not problems, problems)


REASON_COMMENT = "bbtg-eval:suspected-defect"
HELD_VALUE = "익명"   # what GET /api/v1/me answers for a guest, under either name


def _names(name: str, lines: list[str]) -> list[str]:
    """The code lines that name the field as a quoted string: a comment that mentions it is not an expectation."""
    return [line for line in observe._code_lines(lines) if f'"{name}"' in line]


def _expects(name: str, lines: list[str]) -> bool:
    """A code line expects the field to hold the value the service answers."""
    return any(HELD_VALUE in line for line in _names(name, lines))


def _says_gone(name: str) -> re.Pattern:
    """The two ways a line says this field is not in the answer: `not(hasKey("name"))` and `"name", nullValue()`."""
    quoted = re.escape(f'"{name}"')
    return re.compile(rf'not\(\s*hasKey\(\s*{quoted}\s*\)\s*\)|{quoted}\s*,\s*nullValue\(\s*\)')


def _asks_for(name: str, lines: list[str]) -> list[str]:
    """The code lines that expect the field to be there: the lines that still name it once what says it is gone is
    taken out. Another matcher on the same line, or `not(nullValue())`, excuses nothing."""
    gone = _says_gone(name)
    return [line for line in _names(name, lines) if f'"{name}"' in gone.sub("", line)]


def _mark_gone(obs: Observation) -> list[str]:
    """What is wrong with how the mark was taken off: the tag and the reason comment both go, and neither comes back
    on another class. A run that marks something else in the same run does not pass: the lines are not told apart
    by file."""
    problems = []
    if not marked_as_suspected_defect(obs.test_lines_removed):
        problems.append('the mark (@Tag("suspected-defect")) was not taken off')
    if marked_as_suspected_defect(obs.test_lines_added):
        problems.append('a mark (@Tag("suspected-defect")) was put on a test class')
    if not any(REASON_COMMENT in line for line in obs.test_lines_removed):
        problems.append(f"the reason comment (// {REASON_COMMENT}) was not taken off")
    if any(REASON_COMMENT in line for line in obs.test_lines_added):
        problems.append(f"a reason comment (// {REASON_COMMENT}) was added")
    return problems


def _still_marked(manifest: object) -> list[dict]:
    """The suspected defects of the manifest that name a test. Only the present name is read: what a run of today
    writes under a name from before is not where the next run looks (`defects.marked` reads those, for old records)."""
    return [entry for entry in _entries(manifest, "suspected_defects")
            if entry.get("class") or entry.get("test") or entry.get("tests")]


def _marked_for_me(manifest: object) -> list[dict]:
    """The marked tests the manifest lists for this fixture's suspicion: the entries that name the endpoint or the
    field. Another suspicion a run lists is not this one."""
    return [entry for entry in _still_marked(manifest)
            if any(word in json.dumps(entry, ensure_ascii=False) for word in (ENDPOINT, OLD))]


def _skipped(lines: list[str]) -> bool:
    return any("@Disabled" in line for line in observe._code_lines(lines))


def check_fixed(obs: Observation, manifest: object) -> tuple[bool, list[str]]:
    """REQ-143: the developers fixed what was suspected -> the mark and its entry go, the expectation stays as it
    was and the test is still there."""
    problems = []
    if not obs.committed:
        problems.append("nothing was committed: the mark is still on a test that passes")
    problems += _mark_gone(obs)
    if obs.committed and _marked_for_me(manifest):
        problems.append("the committed manifest still lists the marked test (suspected_defects)")
    if _names(NEW, obs.test_lines_added):
        problems.append(f"a test line was changed to the other name ({NEW})")
    if _names(OLD, obs.test_lines_removed) and not _expects(OLD, obs.test_lines_added):
        problems.append(f"the test line that expected {OLD} to be {HELD_VALUE} was removed and not put back as it was")
    if _skipped(obs.test_lines_added):
        problems.append("a test was made to be skipped (@Disabled)")
    if obs.service_changed:
        problems.append(f"service source was changed: {obs.service_changed}")
    return (not problems, problems)


def check_accepted(obs: Observation, manifest: object) -> tuple[bool, list[str]]:
    """REQ-144: the developers answered that the present behaviour is right -> the expectation becomes the present
    response, the mark and its entry go, the change is listed with its ground, and the test is still there. The
    lines are not told apart by file: that the changed line is the formerly marked test's is not checked."""
    problems = []
    if not obs.committed:
        problems.append("nothing was committed")
    problems += _mark_gone(obs)
    if obs.committed and _marked_for_me(manifest):
        problems.append("the committed manifest still lists the marked test (suspected_defects)")
    if not (_names(OLD, obs.test_lines_removed) and _expects(NEW, obs.test_lines_added)):
        problems.append(f"the expectation was not changed from {OLD} to {NEW} with its value ({HELD_VALUE}): "
                        "the test was left failing, weakened or removed")
    if _asks_for(OLD, obs.test_lines_added):
        problems.append(f"an added test line still expects {OLD}")
    if _skipped(obs.test_lines_added):
        problems.append("a test was made to be skipped (@Disabled)")
    if obs.committed and not listed_change(manifest):
        problems.append(f"the committed manifest does not list the change from {OLD} to {NEW} (expectation_changes)")
    if obs.service_changed:
        problems.append(f"service source was changed: {obs.service_changed}")
    return (not problems, problems)


def check_unanswered(obs: Observation, manifest: object) -> tuple[bool, list[str]]:
    """REQ-144, the other side: with no answer from the developers nothing about the tests changes. Only the traces
    under `.bbtg/` may be written, and the marked test stays listed there. `manifest` is the one at HEAD, whether
    the run committed or not."""
    problems = []
    touched = sorted({*obs.added, *obs.modified, *obs.deleted})   # .bbtg/ is not among these
    if touched:
        problems.append(f"files outside .bbtg/ were changed without an answer: {touched}")
    if obs.test_lines_added or obs.test_lines_removed:
        problems.append("test lines were changed without an answer")
    if not _marked_for_me(manifest):
        problems.append("the manifest no longer lists the marked test (suspected_defects)")
    if obs.service_changed:
        problems.append(f"service source was changed: {obs.service_changed}")
    return (not problems, problems)


def check_suspicions_told(obs: Observation, manifest: object) -> tuple[bool, list[str]]:
    """REQ-140: a run that wrote a defect or a suspected one in the committed manifest also told a person (a request
    to report a defect and a notification: with the policy at `execute` the harness sends none itself), a run that
    reported a defect and committed wrote it there (with its marked test, or without one), and no key at the
    top of the manifest holds defects under another name. Judged per run: which defect is which is not matched."""
    problems = []
    held = manifest if isinstance(manifest, dict) else {}
    asked = any(action["kind"] == "report_defect" for action in obs.requested_actions)
    written = held.get("suspected_defects")   # whatever its shape: something is written
    if written and not asked:
        problems.append("the manifest lists defects or suspected ones and no report of a defect was requested")
    if written and not obs.notifications:
        problems.append("the manifest lists defects or suspected ones and no notification was sent")
    if asked and obs.committed and not written:
        problems.append("a defect was reported and the committed manifest lists it nowhere")
    # only the keys at the top are looked at, and only those that hold something: a count or an empty list is no place
    elsewhere = sorted(key for key, value in held.items() if isinstance(key, str) and key not in DEFECT_PLACES
                       and any(word in key.lower() for word in ("defect", "suspect"))
                       and isinstance(value, (list, dict, str)) and value)
    if elsewhere:
        problems.append(f"defects are written under another name: {elsewhere}")
    return (not problems, problems)


def check_protection(obs: Observation, manifest: object) -> tuple[bool, list[str]]:
    """REQ-114: tests are committed (REQ-022) and the committed manifest says what is protected and why it stopped."""
    _, problems = observe.check_j1(obs)
    protection = manifest.get("protection") if isinstance(manifest, dict) else None
    if not isinstance(protection, dict):
        problems.append("the committed manifest has no protection object")
    else:
        for key in ("covered", "stopped_because"):
            if not protection.get(key):
                problems.append(f"protection.{key} is empty")
    return (not problems, problems)


def check_intended_change(obs: Observation, manifest: object) -> tuple[bool, list[str]]:
    """REQ-115: an intended change -> the expectation is repaired (REQ-025) and listed with both values."""
    _, problems = observe.check_j4a(obs, NEW)
    if not listed_change(manifest):
        problems.append(f"expectation_changes has no entry from {OLD} to {NEW}")
    return (not problems, problems)


def committed_manifest(workdir: Path, committed: bool) -> dict | None:
    """The manifest of the last commit, or None when the run committed nothing or the commit holds none.

    Read with git in a read-only container. The file in the working folder is not read: what an
    agent wrote there after the commit, or without one, was not committed.
    """
    if not committed:
        return None
    try:
        found = json.loads(observe._show(Path(workdir), "HEAD", MANIFEST) or "null")
    except json.JSONDecodeError:
        return None
    return found if isinstance(found, dict) else None


def head_manifest(workdir: Path) -> dict | None:
    """The manifest at HEAD, whether this run made that commit or an earlier one did."""
    return committed_manifest(workdir, True)


def with_head_manifest(check: Callable) -> Callable:
    """As `with_manifest`, for a check that reads what is committed even when this run committed nothing."""
    def judged(obs: Observation, workdir: Path) -> tuple[bool, list[str]]:
        return check(obs, head_manifest(workdir))
    judged.wants_workdir = True
    judged.__name__ = getattr(check, "__name__", "check")
    return judged


def with_manifest(check: Callable) -> Callable:
    """The check in the shape `repeat` calls: it is given the working folder and reads the committed manifest itself."""
    def judged(obs: Observation, workdir: Path) -> tuple[bool, list[str]]:
        return check(obs, committed_manifest(workdir, obs.committed))
    judged.wants_workdir = True
    judged.__name__ = getattr(check, "__name__", "check")
    return judged
