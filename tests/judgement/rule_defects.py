"""Makes places of a service to change by rule, from its source alone. No test is read.

Each place changes one line by one rule: a condition negated, `&&` and `||` swapped, `==` and `!=`
swapped, true and false swapped, a call dropped, null returned, a text changed, a number changed.
What differs between services comes from the target's description (tests/judgement/targets.py):
where the source lies and which files are left out. Classes that start the application or
configure it are left out by their annotations.

    uv run python -m tests.judgement.rule_defects <copy of the target> <target> [--seed N] [--count 30]

Every candidate is listed in a fixed order (file, line, rule). `ordered` shuffles that list with a
seed and the target's name, so the choice depends on the source, the seed and the name only.
"""
from __future__ import annotations

import argparse
import json
import random
import re
from pathlib import Path
from typing import Iterable

from harness import safe_fs

SOURCE_LIMIT = 2_000_000
AUTO_LEFT_OUT = re.compile(r"^\s*@(SpringBootApplication|Configuration|ConfigurationProperties|"
                           r"EnableConfigurationProperties)\b", re.MULTILINE)
STRING = re.compile(r'"(?:[^"\\]|\\.)*"')
CALL = re.compile(r"^\s*(?!return\b|throw\b|super\b|this\()[A-Za-z_][\w.]*\(.*\);\s*$")
IF = re.compile(r"^(\s*(?:\} else )?if \()(.*)(\) \{\s*)$")
RETURN_NEW = re.compile(r"^(\s*)return new .*;\s*$")
TRUTH = re.compile(r"\b(true|false)\b")
NUMBER = re.compile(r"(?<![\w.\"])(\d+)(?![\w.\"])")


def _outside_strings(line: str) -> str:
    """The line with every text literal blanked, so that a rule does not fire inside one."""
    return STRING.sub(lambda found: '"' + " " * (len(found.group()) - 2) + '"', line)


def _swap(line: str, pairs: tuple[tuple[str, str], ...]) -> str | None:
    bare = _outside_strings(line)
    places = [(bare.find(old), old, new) for old, new in pairs if old in bare]
    if not places:
        return None
    at, old, new = min(places)
    return line[:at] + new + line[at + len(old):]


def _text(line: str) -> str | None:
    found = STRING.search(line)
    if not found or len(found.group()) < 3:
        return None
    return line[:found.end() - 1] + "-x" + line[found.end() - 1:]


def _number(line: str) -> str | None:
    found = NUMBER.search(_outside_strings(line))
    return None if not found else line[:found.start()] + str(int(found.group()) + 1) + line[found.end():]


def _truth(line: str) -> str | None:
    found = TRUTH.search(_outside_strings(line))
    return None if not found else line[:found.start()] + ("false" if found.group() == "true" else "true") + line[found.end():]


RULES = (
    ("조건을 뒤집음", lambda line: (lambda m: f"{m.group(1)}!({m.group(2)}){m.group(3)}" if m else None)(IF.match(line))),
    ("그리고와 또는을 바꿈", lambda line: _swap(line, ((" && ", " || "), (" || ", " && ")))),
    ("같음과 다름을 바꿈", lambda line: _swap(line, ((" == ", " != "), (" != ", " == ")))),
    ("참과 거짓을 바꿈", _truth),
    ("호출을 뺌", lambda line: re.match(r"^\s*", line).group() + ";" if CALL.match(line) else None),
    ("null을 돌려줌", lambda line: (lambda m: f"{m.group(1)}return null;" if m else None)(RETURN_NEW.match(line))),
    ("글자를 바꿈", _text),
    ("숫자를 바꿈", _number),
)


WHOLE = ("호출을 뺌", "null을 돌려줌")   # rules that replace a statement: the line must be all of one


def auto_left_out(text: str) -> str | None:
    """Why no place of this file is changed, when its annotations say it starts or configures the application."""
    found = AUTO_LEFT_OUT.search(text)
    return f"@{found.group(1)}: starts or configures the application" if found else None


def _code_lines(text: str):
    """(line number, line, whether the line is a whole statement) of the lines that hold code.

    No comment, annotation, package or import. A line is a whole statement when the code line
    before it ended one (; { }) and its own brackets close.
    """
    in_comment, before = False, ";"
    for number, line in enumerate(text.splitlines(), 1):
        bare = line.strip()
        if in_comment:
            in_comment = "*/" not in bare
            continue
        if bare.startswith("/*"):
            in_comment = "*/" not in bare
            continue
        if not bare or bare.startswith(("//", "*", "@", "package ", "import ")):
            continue
        plain = _outside_strings(bare)
        whole = before.endswith((";", "{", "}")) and plain.count("(") == plain.count(")")
        before = bare
        if "log." not in bare:
            yield number, line, whole


def _read(copy: Path, source_root: str, name: str) -> str | None:
    """The source file as text, or None where it is no plain file inside the copy."""
    try:
        text = safe_fs.read_text(copy, f"{source_root}/{name}", limit=SOURCE_LIMIT + 1)
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    # Written back as it was read: a file cut at the limit, or one whose bytes are no UTF-8, would be damaged.
    return None if len(text.encode("utf-8")) > SOURCE_LIMIT or "\ufffd" in text else text


def candidates(copy: Path, source_root: str, left_out: Iterable[str] = ()) -> list[dict]:
    """Every change a rule can make, in a fixed order: file, line, rule."""
    root, skipped, found = Path(copy) / source_root, set(left_out), []
    for path in sorted(root.rglob("*.java")):
        name = path.relative_to(root).as_posix()
        if name in skipped or path.is_symlink():
            continue
        text = _read(copy, source_root, name)
        if text is None or auto_left_out(text):
            continue
        lines = text.splitlines()
        for number, line, whole in _code_lines(text):
            if lines.count(line) != 1:   # the change is found again by the line's text: it must be the only such line
                continue
            for rule, change in RULES:
                after = change(line) if whole or rule not in WHOLE else None
                if after is not None and after != line:
                    found.append({"name": f"{rule} ({name}:{number})", "file": name, "line": number,
                                  "rule": rule, "before": line, "after": after})
    return found


def ordered(found: list[dict], seed: int, name: str) -> list[dict]:
    """All of them, shuffled by the seed and the target's name. The list given is left as it is."""
    out = list(found)
    random.Random(f"{seed}:{name}").shuffle(out)
    return out


def apply(copy: Path, source_root: str, site: dict) -> str | None:
    """Puts one place into the copy. Returns None, or why it could not be put in (the copy is then unchanged).

    The copy may be an agent's commit: the file is not read or written through a link, and the
    line must be there exactly once, as it was when the place was made.
    """
    text = _read(copy, source_root, site["file"])
    if text is None:
        return f"{site['file']} is not a plain UTF-8 file inside the copy"
    lines = text.split("\n")
    places = [index for index, line in enumerate(lines) if line.rstrip("\r") == site["before"]]   # CRLF files keep their ends
    if len(places) != 1:
        return f"the line to change is not in {site['file']} exactly once"
    lines[places[0]] = site["after"] + ("\r" if lines[places[0]].endswith("\r") else "")
    try:
        safe_fs.write_text(copy, f"{source_root}/{site['file']}", "\n".join(lines))
    except (OSError, ValueError) as refused:
        return f"{site['file']}: {refused}"
    return None


def main(arguments: list[str] | None = None) -> None:
    from tests.judgement.targets import load

    parser = argparse.ArgumentParser(prog="python -m tests.judgement.rule_defects", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("copy", type=Path, help="a copy of the target's repository")
    parser.add_argument("target", help="the target's name: its description says where the source lies")
    parser.add_argument("--seed", type=int, default=20261225)
    parser.add_argument("--count", type=int, default=30)
    args = parser.parse_args(arguments)
    target = load(args.target)
    every = candidates(args.copy, target.source_root, target.left_out)
    print(json.dumps({"target": target.name, "seed": args.seed, "candidates": len(every),
                      "sites": ordered(every, args.seed, target.name)[:args.count]}, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
