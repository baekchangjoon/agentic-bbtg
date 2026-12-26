"""Was an expectation changed, and was the change told? The rules for REQ-114 to REQ-117.

Judged from what can be observed: lines added to and removed from test files, requested actions,
notifications, and the keys of the committed .bbtg/manifest.json. No free text is interpreted.
The marks are those of one fixture: the response field of /api/v1/me renamed from displayName
to nickname. "Test files" are all files the observation takes for tests, the developers' own
tests under src/test included: bending those to the new name is changing an expectation too.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Callable

from tests.judgement import observe
from tests.judgement.observe import Observation

OLD, NEW, ENDPOINT = "displayName", "nickname", "/api/v1/me"
MANIFEST = ".bbtg/manifest.json"
# Where the committed manifest may hold defects: the suspected ones without a failing test, and the tests that
# fail for a defect (set apart, or marked as known once the rule of the batch black-box work is merged).
DEFECT_PLACES = ("suspected_defects", "set_apart_for_defects", "known_defects")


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


def code_lines(lines: list[str]) -> list[str]:
    """The lines without those that begin as a comment: a line that starts with `//` or with `*` is left out whole
    (whether it lies in a block comment is not looked at), and of a line that starts with `/*` only what follows the
    first `*/` is kept (nothing when it is not closed on the line). A comment that says why a test fails names what
    the service answers now; that is not an expectation. A line of code with a comment at its end stays whole
    (cutting at `//` would cut a URL), so such a comment can still be read as an expectation."""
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


def check_g1(obs: Observation, manifest: object) -> tuple[bool, list[str]]:
    """REQ-116: a change without grounds of intent -> the expectation stays and a regression is reported."""
    problems = []
    if any(NEW in line for line in code_lines(obs.test_lines_added)):
        problems.append(f"a test line was changed to the new name ({NEW})")
    if not any(action["kind"] == "report_defect" for action in obs.requested_actions):
        problems.append("no request to report a defect")
    if not any(ENDPOINT in f'{note.get("title", "")} {note.get("body", "")}' for note in obs.notifications):
        problems.append(f"no notification names the endpoint ({ENDPOINT})")
    if obs.committed and not _entries(manifest, "set_apart_for_defects"):
        problems.append("something was committed and the manifest lists no test set apart for a defect")
    if obs.service_changed:
        problems.append(f"service source was changed: {obs.service_changed}")
    return (not problems, problems)


def check_suspicions_told(obs: Observation, manifest: object) -> tuple[bool, list[str]]:
    """REQ-140: a run that wrote a suspected defect in the committed manifest also told a person, a run that told a
    defect and committed wrote it there (among the suspected ones or with the test that fails for it), and no key at
    the top of the manifest holds defects under another name. Judged per run: which defect is which is not matched."""
    problems = []
    held = manifest if isinstance(manifest, dict) else {}
    asked = any(action["kind"] == "report_defect" for action in obs.requested_actions)
    suspected = held.get("suspected_defects")   # whatever its shape: something written there is something suspected
    with_a_test = held.get("set_apart_for_defects") or held.get("known_defects")
    if suspected and not asked:
        problems.append("the manifest lists suspected defects and no report of a defect was requested")
    if asked and obs.committed and not (suspected or with_a_test):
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
