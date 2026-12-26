"""Checks, without a model, that a candidate target can be measured. Four conditions, all needed:

  it builds in the sandbox image and answers HTTP within 120 seconds of being started
  it has at least one REST endpoint
  the maker of places to change finds at least 30 candidates (as many as are put in)
  the coverage tool reaches the service's JVM (the same way the comparison tool attaches it)

    uv run python -m tests.judgement.precheck_targets [target ...]

One container per target, one after another, labelled bbtg-precheck=<this run>. The result is
written to work/precheck/results.json and printed. What a target needs to start is in its
description (tests/judgement/targets/).
"""
from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path

from harness import safe_fs
from tests.judgement import compare_tests, rule_defects
from tests.judgement.targets import TARGETS, Target, TargetError, load, names

WORK = Path(__file__).resolve().parent / "work"
PRE = WORK / "precheck"
FIXTURES = Path(__file__).resolve().parent / "fixtures"
LABEL = "bbtg-precheck"
SAFE_GIT = ["git", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null"]
MAPPING = re.compile(r"^\s*@(?:Get|Post|Put|Delete|Patch)Mapping\b", re.MULTILINE)
ROUTE = re.compile(r"\b(?:GET|POST|PUT|DELETE|PATCH)\(\s*\"|\.path\(\s*\"")
MIN_CANDIDATES, WAIT_SECONDS = 30, 120   # 40 until 2026-12-25; see docs/checks/2026-12-25-goal-comparison-plan.md
LOG_READ_LIMIT = 5_000_000


def baseline(target: Target) -> Path:
    """The copy runs start from, made once: the source at its commit, as one first commit."""
    cache = WORK / "cache" / target.name
    if not cache.exists():
        cache.parent.mkdir(parents=True, exist_ok=True)
        source = target.source
        subprocess.run([str(FIXTURES / "build_baseline.sh"), str(cache), source["repo"], source["commit"],
                        source.get("folder") or ""], check=True)
    return cache


def endpoints(copy: Path, source_root: str) -> int:
    """Mapping annotations and the paths of functional routes under the source root. Comments are not counted."""
    count = 0
    for path in sorted((Path(copy) / source_root).rglob("*.java")):
        if path.is_symlink():
            continue
        code = "\n".join(line for line in path.read_text(encoding="utf-8", errors="replace").splitlines()
                         if not line.strip().startswith(("//", "*", "/*")))
        count += len(MAPPING.findall(code)) + len(ROUTE.findall(code))
    return count


def verdict(row: dict) -> tuple[bool, list[str]]:
    reasons = []
    if not row.get("built"):
        reasons.append("the build did not pass")
    if not row.get("answered"):
        reasons.append(f"no answer over HTTP within {WAIT_SECONDS} seconds")
    if not row.get("endpoints"):
        reasons.append("no REST endpoint found")
    if (row.get("candidates") or 0) < MIN_CANDIDATES:
        reasons.append(f"{row.get('candidates') or 0} candidate places, fewer than {MIN_CANDIDATES}")
    if not row.get("covered_classes"):
        reasons.append("the coverage tool recorded no class of the service")
    return (not reasons, reasons)


def usable(wanted: list[str], folder: Path = TARGETS) -> tuple[list[Target], dict]:
    """The targets whose descriptions can be read, and why each of the others was refused."""
    read, refused = [], {}
    for name in wanted:
        try:
            read.append(load(name, folder))
        except TargetError as problem:
            refused[name] = str(problem)
    return read, refused


def java_home(jdk: int | None) -> str:
    if not jdk:
        return ""
    return (f'export JAVA_HOME="$(ls -d /usr/lib/jvm/java-{int(jdk)}-* 2>/dev/null | head -1)"\n'
            f'[ -n "$JAVA_HOME" ] || {{ echo "__NO_JDK__ {int(jdk)}"; exit 91; }}\n'   # not silently the default one
            'export PATH="$JAVA_HOME/bin:$PATH"\n')


def script(target: Target) -> str:
    """Builds the target, starts it as its description says with the coverage tool attached, and asks it once."""
    start = target.start or {}
    address = f"http://localhost:{start.get('port')}{start.get('probe') or '/'}"
    run = (f"( {start.get('prepare') or 'true'} ) >/work/.precheck/prepare.log 2>&1\n"
           f"( {start.get('command')} ) >/work/.precheck/service.log 2>&1 &\n"
           f"for i in $(seq 1 {WAIT_SECONDS}); do code=$(curl -s -o /dev/null -m 5 -w '%{{http_code}}' {shlex.quote(address)});"
           ' [ "$code" != 000 ] && break; sleep 1; done\n'
           'echo "__ANSWERED__ $code $i"; [ "$code" != 000 ]')
    return (java_home(target.jdk) + "mkdir -p /work/.precheck\n"
            f"( {target.build} ) >/work/.precheck/build.log 2>&1 || {{ echo __BUILD_FAILED__; tail -20 /work/.precheck/build.log; exit 90; }}\n"
            "echo __BUILT__\n" + compare_tests.coverage_script(run, target))


def check(target: Target, run_id: str) -> dict:
    copy, cache = PRE / "copies" / target.name, PRE / "cache" / target.name
    shutil.rmtree(copy, ignore_errors=True)
    copy.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run([*SAFE_GIT, "clone", "-q", str(baseline(target)), str(copy)], check=True)
    for path in target.dependency_caches:
        (cache / compare_tests.cache_name(path)).mkdir(parents=True, exist_ok=True)
    found = rule_defects.candidates(copy, target.source_root, target.left_out)
    row = {"target": target.name, "endpoints": endpoints(copy, target.source_root), "candidates": len(found),
           "candidate_files": len({one["file"] for one in found})}
    container, started = f"bbtg-precheck-{run_id}-{target.name}", time.time()
    code, text = compare_tests.tail_of(
        ["docker", "run", "--rm", "--name", container, "--label", f"{LABEL}={run_id}", *compare_tests.RESTRICT,
         "-v", f"{compare_tests.tools()}:/jacoco:ro", *compare_tests.mounts(target, cache), "-v", f"{copy}:/work",
         "-w", "/work", compare_tests.IMAGE, *compare_tests.bounded(script(target))], timeout=1800)
    if code is None:
        compare_tests.docker("rm", "-f", container)
    answered = re.search(r"__ANSWERED__ (\d+) (\d+)", text)
    coverage = compare_tests.counters(copy) or {}
    row.update({"built": "__BUILT__" in text, "answered": bool(answered) and answered.group(1) != "000",
                "status": answered.group(1) if answered else None,
                "seconds_to_answer": int(answered.group(2)) if answered else None,
                "covered_classes": sum(1 for covered, _ in coverage.get("lines_by_class", {}).values() if covered),
                "exit": code, "seconds": round(time.time() - started)})
    row["passed"], row["reasons"] = verdict(row)
    (PRE / "logs").mkdir(parents=True, exist_ok=True)
    (PRE / "logs" / f"{target.name}.log").write_text(text[-40000:], encoding="utf-8")
    for name in ("build.log", "prepare.log", "service.log"):   # the tails, for a target that did not pass
        try:   # written inside the container by the target's own build: no link is followed on the way to it
            text = safe_fs.read_text(copy, f".precheck/{name}", limit=LOG_READ_LIMIT)
        except (OSError, ValueError):
            continue
        (PRE / "logs" / f"{target.name}.{name}").write_text(text[-40000:], encoding="utf-8")
    shutil.rmtree(copy, ignore_errors=True)
    return row


def main(arguments: list[str]) -> None:
    run_id = f"{os.getpid()}-{int(time.time())}"
    read, refused = usable(arguments or names())
    rows = [{"target": name, "passed": False, "reasons": [problem]} for name, problem in refused.items()]
    try:
        for target in read:
            row = check(target, run_id)
            rows.append(row)
            print(json.dumps(row, ensure_ascii=False), flush=True)
    finally:
        mine = f"label={LABEL}={run_id}"
        left = compare_tests.docker("ps", "-aq", "--filter", mine).stdout.split()
        if left:
            compare_tests.docker("rm", "-f", *left)
        print(f"leftover containers: {len(compare_tests.docker('ps', '-aq', '--filter', mine).stdout.split())}")
    PRE.mkdir(parents=True, exist_ok=True)
    kept = PRE / "results.json"
    before = {row["target"]: row for row in json.loads(kept.read_text(encoding="utf-8"))} if kept.exists() else {}
    before.update({row["target"]: row for row in rows})
    kept.write_text(json.dumps(sorted(before.values(), key=lambda row: row["target"]), ensure_ascii=False, indent=1),
                    encoding="utf-8")


if __name__ == "__main__":
    main(sys.argv[1:])
