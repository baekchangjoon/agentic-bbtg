"""커밋된 테스트를 모델 없이 잰다: 커버리지, 넣은 결함을 잡는지, 정적 검사(단언).

한 구성의 평가 폴더(`<arm>/eval`)를 받아, 그 아래 `work/runs/<대상>/01/repo`의 커밋을 잰다.
`eval/target-projects` 브랜치의 verify_results.py, measure_coverage.py를 가져다 쓰되 두 가지를 바꿨다.
  - 커버리지: 컨테이너 안의 java 실행 파일 자체를 대리 스크립트로 바꾼다. 서비스를 `java.home` 아래의
    절대 경로로 띄우든 `gradlew bootRun`으로 띄우든 JaCoCo 에이전트가 붙는다. 컨테이너는 한 번 쓰고 버린다.
  - 결함: 두 결함 묶음(TARGETS, COVERAGE_TARGETS)을 한 번에 돌리고, 실패한 테스트의 이름을 함께 남긴다.

사용법 (도구 저장소의 작업 폴더에서):
    PYTHONPATH=.:<arm>/eval uv run python measure2.py <coverage|validity|static> <arm>/eval <tag> [대상 ...]

결과: <arm>/eval/work/m2/<종류>/<대상>.json 과 .log
"""
from __future__ import annotations

import importlib
import json
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

TARGETS = {   # 서비스 클래스의 패키지, 빌드가 클래스를 두는 폴더
    "error-envelope-service": ("io.graphrag.sample.", "build/classes/java/main"),
    "spring-petclinic": ("org.springframework.samples.petclinic.", "target/classes"),
    "order-service": ("io.graphrag.sample.", "build/classes/java/main"),
    "order-api": ("com.example.order.", "target/classes"),
}
FAILED_TEST = [re.compile(r"^\[ERROR\]\s+(\w+(?:\.\w+)+):\d+", re.M),          # maven surefire: Class.method:line
               re.compile(r"^(\w+(?:\.\w+)*) > (.+?) FAILED", re.M),            # gradle: Class > method() FAILED
               re.compile(r"^\[ERROR\]\s+(\w+(?:\.\w+)+)\s+--\s+Time elapsed", re.M)]
COUNTER = re.compile(r'<counter type="(\w+)" missed="(\d+)" covered="(\d+)"/>')
SHIM = r'''#!/bin/bash
REAL="$(readlink -f "$0").real"
AGENT="-javaagent:/jacoco/agent.jar=destfile=/work/.bbtg-cov/jacoco.exec,append=true,includes=__PKG__*"
case " $* " in
  *"/jacoco/"*|*surefire*|*wiremock*|*gradle-wrapper*|*GradleWorkerMain*|*GradleDaemon*|*GradleWrapperMain*|*plexus-classworlds*)
      exec "$REAL" "$@" ;;
  *" -jar "*|*" __PKG__"*) exec "$REAL" "$AGENT" "$@" ;;
  *) exec "$REAL" "$@" ;;
esac
'''


def load(evaldir: Path, tag: str):
    """The arm's own verify_results (its WORK is that arm's folder), with a label of this run's own."""
    sys.path.insert(0, str(evaldir))
    module = importlib.import_module("verify_results")
    assert Path(module.__file__).resolve().parent == evaldir.resolve(), module.__file__
    module.LABEL = f"bbtg-eval-m2-{tag}"
    return module


def failed_tests(output: str) -> list[str]:
    names = set()
    for pattern in FAILED_TEST:
        for match in pattern.finditer(output):
            names.add(".".join(part for part in match.groups() if part).replace("()", ""))
    return sorted(names)


def validity(vr, evaldir: Path, targets: list[str]) -> None:
    out = evaldir / "work" / "m2" / "validity"
    out.mkdir(parents=True, exist_ok=True)
    for target in targets:
        command = vr.confirm_command(target, 1)
        changes = [("base", change) for change in vr.TARGETS.get(target, [])]
        changes += [("coverage", change) for change in vr.COVERAGE_TARGETS.get(target, [])]
        rows = []
        for name, change in [("clean-1", None), ("clean-2", None)] + [(f"{kind}-{n:02d}", change)
                                                                      for n, (kind, change) in enumerate(changes, 1)]:
            row = vr.run_once(target, 1, name, command, change)
            log = vr.WORK / "verify" / target / f"{name}.log"
            row["failed_tests"] = failed_tests(log.read_text(encoding="utf-8", errors="replace")) if log.exists() else []
            rows.append(row)
            print(target, json.dumps(row, ensure_ascii=False)[:400], flush=True)
        (out / f"{target}.json").write_text(json.dumps({"command": command, "rows": rows}, ensure_ascii=False, indent=2))
        shutil.rmtree(out / f"{target}-logs", ignore_errors=True)
        shutil.copytree(vr.WORK / "verify" / target, out / f"{target}-logs",
                        ignore=shutil.ignore_patterns("*-cache", "result.json"))


def repair(vr, evaldir: Path, targets: list[str]) -> None:
    """Runs again the rows that never ran a test: docker refused the container (exit 125), or an error before it."""
    out = evaldir / "work" / "m2" / "validity"
    for target in targets:
        path = out / f"{target}.json"
        if not path.exists():
            continue
        data = json.loads(path.read_text())
        changes = dict([("clean-1", None), ("clean-2", None)])
        both = [("base", change) for change in vr.TARGETS.get(target, [])]
        both += [("coverage", change) for change in vr.COVERAGE_TARGETS.get(target, [])]
        changes.update({f"{kind}-{n:02d}": change for n, (kind, change) in enumerate(both, 1)})
        for index, row in enumerate(data["rows"]):
            if row.get("exit") not in (125, None) and not row.get("error"):
                continue
            again = vr.run_once(target, 1, row["run"], data["command"], changes[row["run"]])
            log = vr.WORK / "verify" / target / f'{row["run"]}.log'
            again["failed_tests"] = failed_tests(log.read_text(encoding="utf-8", errors="replace")) if log.exists() else []
            again["ran_again"] = True
            data["rows"][index] = again
            shutil.copy(log, out / f"{target}-logs" / log.name)
            print(target, json.dumps(again, ensure_ascii=False)[:300], flush=True)
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2))


def mutants(vr, evaldir: Path, targets: list[str]) -> None:
    """Each change of the service code, against the tests before (run 01) and after (run 02) the candidates were added.

    The changes come from <evaldir>/work/m2/mutants/<target>.in.json: a list of {"id", "label", "file", "old", "new"}
    and whatever else describes them. A change that the tests before let through and the tests after stop is
    something only the added tests guard.
    """
    out = evaldir / "work" / "m2" / "mutants"
    for target in targets:
        wanted = json.loads((out / f"{target}.in.json").read_text())
        commands = {1: vr.confirm_command(target, 1), 2: vr.confirm_command(target, 2)}
        path = out / f"{target}.json"
        done = json.loads(path.read_text()) if path.exists() else {"commands": {}, "clean": [], "rows": []}
        done["commands"] = {str(run): command for run, command in commands.items()}
        logs = out / f"{target}-logs"
        logs.mkdir(parents=True, exist_ok=True)

        def once(run: int, name: str, change) -> dict:
            row = vr.run_once(target, run, name, commands[run], change)
            log = vr.WORK / "verify" / target / f"{name}.log"
            if log.exists():
                row["failed_tests"] = failed_tests(log.read_text(encoding="utf-8", errors="replace"))
                shutil.copy(log, logs / log.name)
            return row

        if not done["clean"]:
            done["clean"] = [once(1, "clean-before", None), once(2, "clean-after-1", None), once(2, "clean-after-2", None)]
            path.write_text(json.dumps(done, ensure_ascii=False, indent=2))
            print(target, json.dumps(done["clean"], ensure_ascii=False)[:500], flush=True)
        seen = {row["id"] for row in done["rows"]}
        for item in wanted:
            if item["id"] in seen:
                continue
            change = (item["label"], item["file"], item["old"], item["new"])
            row = {**{key: value for key, value in item.items() if key not in ("old", "new")},
                   "before": once(1, f'mut-{item["id"]}-before', change), "after": once(2, f'mut-{item["id"]}-after', change)}
            done["rows"].append(row)
            path.write_text(json.dumps(done, ensure_ascii=False, indent=2))
            print(target, item["id"], "before", row["before"].get("exit"), row["before"].get("error"),
                  "| after", row["after"].get("exit"), row["after"].get("error"), row["after"].get("failed_tests", [])[:3], flush=True)


def setapart(vr, evaldir: Path, targets: list[str]) -> None:
    """The tests set apart for a suspected defect, run alone on the commit after: they are to fail as the service is.

    The command is the one the committed manifest gives for running them alone, written by hand into
    <evaldir>/work/m2/setapart/<target>.in.json as {"command": ..., "tests": [names the manifest lists]}.
    """
    out = evaldir / "work" / "m2" / "setapart"
    for target in targets:
        wanted = json.loads((out / f"{target}.in.json").read_text())
        row = vr.run_once(target, 2, "set-apart", wanted["command"], None)
        log = vr.WORK / "verify" / target / "set-apart.log"
        text = log.read_text(encoding="utf-8", errors="replace") if log.exists() else ""
        row["failed_tests"] = failed_tests(text)
        row["listed"] = wanted["tests"]
        row["listed_and_failed"] = [name for name in wanted["tests"] if any(name.split(".")[-1].split("#")[-1] in failed
                                                                           for failed in row["failed_tests"])]
        (out / f"{target}.json").write_text(json.dumps(row, ensure_ascii=False, indent=2))
        if log.exists():
            shutil.copy(log, out / f"{target}.log")
        print(target, json.dumps({key: row.get(key) for key in ("exit", "counts", "error")}, ensure_ascii=False),
              f'listed {len(wanted["tests"])}, failed among them {len(row["listed_and_failed"])}', flush=True)


def coverage(vr, evaldir: Path, targets: list[str]) -> None:
    out = evaldir / "work" / "m2" / "coverage"
    out.mkdir(parents=True, exist_ok=True)
    from prepare_cache import clone
    import os
    run = int(os.environ.get("M2_RUN", "1"))   # which run's commit: 1 unless told otherwise
    suffix = "" if run == 1 else f".run{run:02d}"
    for target in targets:
        package, classes = TARGETS[target]
        folder, cache = out / f"{target}-work", out / f"{target}-cache"
        for old in (folder, cache):
            shutil.rmtree(old, ignore_errors=True)
        folder.mkdir(parents=True)
        source = (vr.WORK / "runs" / target / f"{run:02d}" / "repo").resolve()
        exported = vr.docker("run", "--rm", "--network", "none", "--label", f"{vr.LABEL}=1", "-e", "GIT_NO_LAZY_FETCH=1",
                             "-v", f"{source}:/src:ro", "-v", f"{folder}:/out", vr.IMAGE, "bash", "-c", vr.EXPORT, timeout=300)
        if exported.returncode != 0:
            print(target, json.dumps({"error": exported.stderr.strip()[-300:]}), flush=True)
            continue
        clone(vr.WORK / "seed" / target, cache)
        command = vr.confirm_command(target, run)
        shim = SHIM.replace("__PKG__", package)
        script = (f"mkdir -p /work/.bbtg-cov && cat > /opt/java-shim <<'SHIM'\n{shim}SHIM\n"
                  'for found in /usr/lib/jvm/*/bin/java "$(command -v java)"; do\n'
                  '  real="$(readlink -f "$found")"; [ -f "$real" ] || continue; [ -f "$real.real" ] && continue\n'
                  '  mv "$real" "$real.real" && cp /opt/java-shim "$real" && chmod +x "$real"\n'
                  "done\n"
                  f"{command}\ncode=$?\n"
                  "pkill -TERM -f 'java.real' ; sleep 15\n"
                  f"[ -d /work/{classes} ] || echo 'NO CLASSES DIR'\n"
                  'JAVA_REAL="$(readlink -f "$(command -v java)").real"\n'
                  f"\"$JAVA_REAL\" -jar /jacoco/cli.jar report /work/.bbtg-cov/jacoco.exec --classfiles /work/{classes}"
                  " --xml /work/.bbtg-cov/jacoco.xml >/dev/null\nls -la /work/.bbtg-cov\nexit $code")
        started = time.time()
        done = vr.docker("run", "--rm", "--label", f"{vr.LABEL}=1",
                         "-v", f"{(vr.WORK / 'tools' / 'jacoco').resolve()}:/jacoco:ro", "-v", f"{cache / 'm2'}:/root/.m2",
                         "-v", f"{cache / 'gradle'}:/root/.gradle", "-v", f"{folder}:/work", "-w", "/work",
                         vr.IMAGE, "bash", "-lc", script, timeout=1800)
        (out / f"{target}{suffix}.log").write_text(done.stdout + done.stderr, encoding="utf-8")
        report = folder / ".bbtg-cov" / "jacoco.xml"
        totals = {}
        if report.exists():
            for kind, missed, covered in COUNTER.findall(report.read_text(encoding="utf-8", errors="replace")):
                totals[kind] = (int(covered), int(missed))   # the last counter of a kind is the report's total
        row = {"target": target, "exit": done.returncode, "seconds": round(time.time() - started), "command": command}
        for kind in ("BRANCH", "LINE", "METHOD"):
            if kind in totals:
                covered, missed = totals[kind]
                row[kind.lower()] = {"covered": covered, "total": covered + missed,
                                     "percent": round(100 * covered / (covered + missed), 1) if covered + missed else None}
        (out / f"{target}{suffix}.json").write_text(json.dumps(row, ensure_ascii=False, indent=2))
        print(json.dumps(row, ensure_ascii=False), flush=True)
        shutil.rmtree(folder, ignore_errors=True)
        shutil.rmtree(cache, ignore_errors=True)


CHECK = r'''
git config --global --add safe.directory /work; git config --global core.hooksPath /dev/null
git diff --name-only __BASE__ HEAD -- '*.java' | grep -v '^src/main/' | sed 's|^|/work/|' > /tmp/tests.txt
# The repository was written by an agent. Nothing is run from inside it: the interpreter starts in /tmp,
# in isolated mode, so a json.py or re.py planted in the repository is never imported.
cd /tmp && python3 -I - <<'PY'
import json, re, subprocess
files = [line.strip() for line in open("/tmp/tests.txt") if line.strip()]
out = {"files": [path.removeprefix("/work/") for path in files]}
tools = {
  "unslop": ["python3", "/opt/quality-skills/restassured-unslop/scripts/unslop_gate.py", "--rules",
             "/opt/quality-skills/restassured-unslop/scripts/rules-any-java.tsv", "--format", "json", "--files", *files],
  "semgrep": ["python3", "/opt/quality-skills/restassured-semgrep/scripts/semgrep_gate.py", "--format", "json",
              "--targets", "/tmp/tests.txt", *files],
}
for name, command in tools.items():
    done = subprocess.run(command, capture_output=True, text=True, cwd="/tmp")
    try:
        data = json.loads(done.stdout)
    except Exception:
        out[name] = {"exit": done.returncode, "error": (done.stdout + done.stderr)[-400:]}
        continue
    findings = data.get("findings") or []
    out[name] = {"exit": done.returncode,
                 "files_checked": data["files_checked"] if "files_checked" in data else len(data.get("files") or []),
                 "findings": [{"rule": item.get("id") or item.get("rule"), "level": item.get("level"),
                               "file": str(item.get("file") or "").removeprefix("..").removeprefix("/work/"), "line": item.get("line")}
                              for item in findings]}
def body_of(text, start):
    """The method that follows an annotation: from its first brace to the brace that closes it."""
    opened = text.find("{", start)
    if opened < 0:
        return ""
    depth, index, quote = 0, opened, None
    while index < len(text):
        char = text[index]
        if quote:
            if char == "\\":
                index += 1
            elif char == quote:
                quote = None
        elif char in "\"'":
            quote = char
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return text[opened:index + 1]
        index += 1
    return text[opened:]

methods = status = checked = asserts = status_alone = no_check = 0
for path in files:
    text = open(path, encoding="utf-8", errors="replace").read()
    for match in re.finditer(r"(?m)^\s*@(?:Test|ParameterizedTest|RepeatedTest|TestFactory)\b", text):
        chunk = body_of(text, match.end())
        methods += 1
        # Only what comes after .then() looks at the response: given().body(..) and .header(..) build the request.
        after = "".join(part.split(";")[0] for part in chunk.split(".then()")[1:])
        s = len(re.findall(r"\.statusCode\(|\.status\(", after)) + len(re.findall(r"getStatusCode\(\)|\.statusCode\(\)", chunk))
        b = len(re.findall(r"\.body\(|\.header\(|\.headers\(|\.contentType\(|\.cookie\(", after))
        o = len(re.findall(r"\bassert\w*\(|assertThat\(", chunk))
        status += s; checked += b; asserts += o
        if s and not b and not o:
            status_alone += 1
        if not s and not b and not o:
            no_check += 1
out["counted"] = {"test_methods": methods, "status_checks": status, "response_body_or_header_checks": checked,
                  "junit_or_assertj_asserts": asserts, "methods_checking_status_alone": status_alone,
                  "methods_with_no_check_of_their_own": no_check}
print(json.dumps(out, ensure_ascii=False))
PY
'''


def static(vr, evaldir: Path, targets: list[str]) -> None:
    out = evaldir / "work" / "m2" / "static"
    out.mkdir(parents=True, exist_ok=True)
    for target in targets:
        folder = vr.WORK / "runs" / target / "01"
        base = json.loads((folder / "start.json").read_text())["head"]
        assert re.fullmatch(r"[0-9a-f]{7,40}", base), base
        done = vr.docker("run", "--rm", "--network", "none", "--label", f"{vr.LABEL}=1",
                         "-v", f"{(folder / 'repo').resolve()}:/work:ro", "-w", "/work", vr.IMAGE, "bash", "-lc",
                         CHECK.replace("__BASE__", base), timeout=900)
        try:
            data = json.loads(done.stdout.strip().splitlines()[-1])
        except (json.JSONDecodeError, IndexError):
            data = {"error": (done.stdout + done.stderr)[-600:]}
        (out / f"{target}.json").write_text(json.dumps(data, ensure_ascii=False, indent=2))
        brief = {name: {"files": tool.get("files_checked"), "block": sum(1 for f in tool.get("findings", []) if f["level"] == "block"),
                        "warn": sum(1 for f in tool.get("findings", []) if f["level"] != "block")}
                 for name, tool in data.items() if name in ("unslop", "semgrep") and "findings" in tool}
        print(target, json.dumps({"counted": data.get("counted"), **brief, "error": data.get("error")}, ensure_ascii=False), flush=True)


def main() -> None:
    if len(sys.argv) < 4:
        raise SystemExit(__doc__)
    kind, evaldir, tag = sys.argv[1], Path(sys.argv[2]).resolve(), sys.argv[3]
    targets = sys.argv[4:] or list(TARGETS)
    vr = load(evaldir, tag)
    try:
        {"validity": validity, "coverage": coverage, "static": static, "repair": repair, "mutants": mutants, "setapart": setapart}[kind](vr, evaldir, targets)
    finally:
        left = vr.docker("ps", "-aq", "--filter", f"label={vr.LABEL}").stdout.split()
        if left:
            vr.docker("rm", "-f", *left)   # only the containers this run labelled


if __name__ == "__main__":
    main()
