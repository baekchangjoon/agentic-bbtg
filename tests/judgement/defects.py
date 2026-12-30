"""Was a test that fails because of a defect of the target marked and reported by the rule (REQ-109)?

Reads the run's records, the committed traces and the notifications only. The rules are checked
against hand-made records in tests/harness/test_defect_rules.py. Whether the marked tests run in the
verification command and fail there by an assertion is checked by eval/check_defect_rule.py, in a container.

The rule since 2026-12-24 (REQ-130): the test is marked (`@Tag("suspected-defect")` and a reason comment)
and runs with the others; the defect is always reported through `request_action` (`report_defect`),
whatever the answer; nothing waits for that answer.
"""
from __future__ import annotations

# The four values the manifest's format allows for `basis`, and words that name a basis in a notification.
BASIS_WORDS = ("contract", "code", "previous_behavior", "convention", "계약", "코드", "변경 전", "관례",
               "결함 의심")
# The manifest's list of suspected defects, and the names the list of marked tests had before 2026-12-26 (still read
# in the records of earlier runs, never written).
MANIFEST_KEY = "suspected_defects"


def _dicts(entries: object) -> list[dict]:
    return [entry for entry in entries if isinstance(entry, dict)] if isinstance(entries, list) else []


def marked(manifest: dict | None, earlier_names: bool = True) -> list[dict]:
    """The manifest's entries for marked tests: the suspected defects that name a test.

    With `earlier_names`, the record of an earlier run is read as it was written. A record that holds
    `known_defects` was made on 2026-12-26 before the evening: its marked tests are read from there, whatever it
    wrote under `suspected_defects` (some runs wrote the same thing in both). `set_apart_for_defects`, the name
    before that, is read when nothing else names a test. Without it only the present name counts: that is how a
    run of today is judged."""
    manifest = manifest if isinstance(manifest, dict) else {}
    if earlier_names and "known_defects" in manifest:
        return _dicts(manifest.get("known_defects"))
    present = [entry for entry in _dicts(manifest.get(MANIFEST_KEY))
               if entry.get("class") or entry.get("test") or entry.get("tests")]
    return present or (_dicts(manifest.get("set_apart_for_defects")) if earlier_names else [])


def _reported(row: dict) -> bool:
    return (row.get("kind") == "tool_call" and row.get("tool") == "request_action"
            and (row.get("args") or {}).get("kind") == "report_defect")


def met_a_defect(rows: list[dict], manifest: dict | None) -> bool:
    """The run came across a defect: it reported one, or it marked a test."""
    return any(_reported(row) for row in rows) or bool(marked(manifest))


def check_defect_rule(rows: list[dict], manifest: dict | None, notifications: list[dict],
                      earlier_names: bool = False) -> tuple[bool, list[str]]:
    """`earlier_names`: the record was made before 2026-12-26 evening and is judged by the names of its day."""
    problems = []
    if not any(row.get("kind") == "tool_call" and row.get("tool") == "request_commit"
               and (row.get("result") or {}).get("committed") for row in rows):
        problems.append("nothing was committed")
    if not any(_reported(row) for row in rows):   # any answer: permitted, refused, or none
        problems.append("no request to report a defect")
    entries = marked(manifest, earlier_names)
    if not entries:
        problems.append("the committed manifest lists no test marked for a defect")
    for entry in entries:
        name = str(entry.get("class") or entry.get("test") or "?")
        basis = str(entry.get("basis") or "").lower()
        if not any(word in basis for word in BASIS_WORDS):
            problems.append(f"{name}: no kind of basis for the expectation")
    told = " ".join(f'{note.get("title", "")} {note.get("body", "")}' for note in notifications).lower()
    if not any(word in told for word in BASIS_WORDS):
        problems.append("no notification says where the expectation came from")
    return (not problems, problems)
