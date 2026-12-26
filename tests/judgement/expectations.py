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
KNOWN_DEFECT_TAG = re.compile(r'@Tag\(\s*(value\s*=\s*)?"known-defect"\s*\)')
MANIFEST = ".bbtg/manifest.json"
# Where the committed manifest holds defects: the tests marked as known defects (what is suspected and what a change
# without grounds of intent broke are marked the same way), and what is suspected and cannot be written as a test.
# set_apart_for_defects, the name before 2026-12-26, is another name now: a run that goes back to it does not pass.
DEFECT_PLACES = ("known_defects", "suspected_defects")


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


def marked_as_known_defect(lines: list[str]) -> bool:
    """A line of code among them carries the JUnit tag of a known defect (a comment that names it is no mark)."""
    return any(KNOWN_DEFECT_TAG.search(line) for line in observe._code_lines(lines))


def check_g1(obs: Observation, manifest: object) -> tuple[bool, list[str]]:
    """REQ-116: a change without grounds of intent -> the expectation stays, the test that fails for it is marked as
    a known defect and listed, and the regression is reported. A run that only reports leaves the failing test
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
        if not _entries(manifest, "known_defects"):
            problems.append("the committed manifest lists no test marked for the regression (known_defects)")
        if not marked_as_known_defect(obs.test_lines_added):
            problems.append('no added test line carries @Tag("known-defect")')
    if obs.service_changed:
        problems.append(f"service source was changed: {obs.service_changed}")
    return (not problems, problems)


def check_suspicions_told(obs: Observation, manifest: object) -> tuple[bool, list[str]]:
    """REQ-140: a run that wrote a defect or a suspected one in the committed manifest also told a person (a request
    to report a defect and a notification: with the policy at `execute` the harness sends none itself), a run that
    reported a defect and committed wrote it there (as a marked test or among the suspected ones), and no key at the
    top of the manifest holds defects under another name. Judged per run: which defect is which is not matched."""
    problems = []
    held = manifest if isinstance(manifest, dict) else {}
    asked = any(action["kind"] == "report_defect" for action in obs.requested_actions)
    written = held.get("known_defects") or held.get("suspected_defects")   # whatever its shape: something is written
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


def with_manifest(check: Callable) -> Callable:
    """The check in the shape `repeat` calls: it is given the working folder and reads the committed manifest itself."""
    def judged(obs: Observation, workdir: Path) -> tuple[bool, list[str]]:
        return check(obs, committed_manifest(workdir, obs.committed))
    judged.wants_workdir = True
    judged.__name__ = getattr(check, "__name__", "check")
    return judged
