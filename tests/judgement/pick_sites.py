"""Fixes, before any paid run, the places of a target that are put into its service.

The candidates are shuffled by a seed and the target's name (rule_defects.ordered). They are taken
from the front, one at a time: the place is put into the target's starting copy, the build is run
without tests (the description's `compile` command), and the place is kept when the build passes.
A place that does not build could be caught by no test and would only blur the share. The first
`count` that build are kept; the ones dropped are written down with them. No test an agent made
is read here: the copy is the starting point of the runs.

    uv run python -m tests.judgement.pick_sites [target ...]     -> tests/judgement/fixtures/sites/<target>.json

One container per target, labelled bbtg-precheck=<this run>, removed on every way out.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable

from harness import safe_fs
from tests.judgement import compare_tests, rule_defects
from tests.judgement.precheck_targets import LABEL, PRE, SAFE_GIT, baseline, java_home, usable
from tests.judgement.targets import Target, names

SITES = Path(__file__).resolve().parent / "fixtures" / "sites"
SEED, COUNT = 20261225, 30


def choose(candidates: list[dict], builds: Callable[[dict], bool], count: int = COUNT) -> tuple[list[dict], list[dict]]:
    """The first `count` of the candidates that build, in their order, and the ones dropped on the way."""
    kept, dropped = [], []
    for site in candidates:
        if len(kept) == count:
            break
        if builds(site):
            kept.append(site)
        else:
            dropped.append({"name": site["name"], "reason": "the build does not pass with it"})
    return kept, dropped


def pick(target: Target, run_id: str, seed: int = SEED, count: int = COUNT) -> dict:
    copy, cache = PRE / "sites" / target.name, PRE / "cache" / target.name
    shutil.rmtree(copy, ignore_errors=True)
    copy.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run([*SAFE_GIT, "clone", "-q", str(baseline(target)), str(copy)], check=True)
    for path in target.dependency_caches:
        (cache / compare_tests.cache_name(path)).mkdir(parents=True, exist_ok=True)
    found = rule_defects.candidates(copy, target.source_root, target.left_out)
    container = f"bbtg-precheck-{run_id}-sites-{target.name}"

    def up() -> None:
        compare_tests.docker("rm", "-f", container)
        started = compare_tests.docker("run", "-d", "--name", container, "--label", f"{LABEL}={run_id}",
                                       *compare_tests.RESTRICT, *compare_tests.mounts(target, cache),
                                       "-v", f"{copy}:/work", "-w", "/work", compare_tests.IMAGE, "sleep", "infinity")
        if started.returncode != 0:
            raise RuntimeError(f"could not start a container: {started.stderr.strip()}")

    def build(command: str, timeout: int = 900) -> bool:
        try:
            done = compare_tests.docker("exec", "-w", "/work", container, "bash", "-lc",
                                        java_home(target.jdk) + f"( {command} ) >/tmp/build.log 2>&1", timeout=timeout)
        except subprocess.TimeoutExpired:
            up()   # the build would go on inside the container and write over the next one: start afresh
            return False
        return done.returncode == 0

    def builds(site: dict) -> bool:
        before = rule_defects._read(copy, target.source_root, site["file"])   # None for what cannot be written back as read
        if before is None or rule_defects.apply(copy, target.source_root, site) is not None:
            return False
        try:
            return build(target.compile)
        finally:   # no git on the host here: the build in the container has written to this folder
            safe_fs.write_text(copy, f"{target.source_root}/{site['file']}", before)

    try:
        up()
        if not build(target.build, 1800) or not build(target.compile):
            raise RuntimeError(f"{target.name}: the starting copy does not build")
        kept, dropped = choose(rule_defects.ordered(found, seed, target.name), builds, count)
    finally:
        compare_tests.docker("rm", "-f", container)
        shutil.rmtree(copy, ignore_errors=True)
    return {"target": target.name, "commit": target.source["commit"], "seed": seed, "candidates": len(found),
            "dropped": dropped, "sites": kept}


def main(arguments: list[str]) -> None:
    run_id = f"{os.getpid()}-{int(time.time())}"
    read, refused = usable(arguments or names())
    for name, problem in refused.items():
        print(f"refused: {problem}", flush=True)
    SITES.mkdir(parents=True, exist_ok=True)
    try:
        for target in read:
            picked = pick(target, run_id)
            (SITES / f"{target.name}.json").write_text(json.dumps(picked, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
            print(f"{target.name}: {len(picked['sites'])} kept of {picked['candidates']} candidates, "
                  f"{len(picked['dropped'])} dropped", flush=True)
    finally:
        mine = f"label={LABEL}={run_id}"
        left = compare_tests.docker("ps", "-aq", "--filter", mine).stdout.split()
        if left:
            compare_tests.docker("rm", "-f", *left)
        print(f"leftover containers: {len(compare_tests.docker('ps', '-aq', '--filter', mine).stdout.split())}")


if __name__ == "__main__":
    main(sys.argv[1:])
