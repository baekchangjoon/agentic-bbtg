"""Compares the tests that sets of runs committed: what they cover of the service, and which defects they catch.

No model is called. Every commit of every set is taken out into a fresh container and its own
verify command is run there:
  coverage  once, with a JaCoCo agent on the JVMs started with `java -jar` (the service). A `java`
            put first on PATH adds the agent; the classes counted are the service's only.
  defects   once per defect: one line of the service is changed, the verify command must then
            end non-zero with a failing test in its output. A run that ends non-zero without a
            failing test (the build or the service broke) is counted apart, not as caught.

The service and the defects are those of the `tainted-spring-auth-user` copy the judgement runs
start from. The defects were written from the service's code, before any committed test was read.

    uv run python -m tests.judgement.compare_tests before=<work>/req105-roles after=<work>/other-set [--workers 3]
    uv run python -m tests.judgement.compare_tests --report

A set is a folder holding 01, 02, ... as `repeat` leaves them. Results are kept in
`work/compare/results.jsonl` under each set's name; a job already there is not run again, so a
name is used for one set only. `--report` prints what is kept, per set.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from harness import safe_fs

WORK = Path(__file__).resolve().parent / "work"
OUT = WORK / "compare"
IMAGE = "bbtg-sandbox:local"
LABEL = "bbtg-compare"
SERVICE = "src/main/java/com/tainted/authuser"
EXPORT = ("git -c safe.directory=/src -c core.hooksPath=/dev/null -C /src archive HEAD | tar -x -C /out"
          " && cd /out && git init -q && git -c user.name=bbtg -c user.email=bbtg@localhost add -A"
          " && git -c user.name=bbtg -c user.email=bbtg@localhost commit -q -m export")
VERSION = "0.8.12"
CENTRAL = "https://repo.maven.apache.org/maven2/org/jacoco"
JARS = {"agent.jar": f"{CENTRAL}/org.jacoco.agent/{VERSION}/org.jacoco.agent-{VERSION}-runtime.jar",
        "cli.jar": f"{CENTRAL}/org.jacoco.cli/{VERSION}/org.jacoco.cli-{VERSION}-nodeps.jar"}
# As the harness runs its own containers: no device files can be made in what is mounted from the host.
RESTRICT = ("--cap-drop", "MKNOD")
# Output without end must not use up the host's memory. The host keeps only the tail of what a
# container prints (tail_of). Inside the container the command's output goes to a file and only its
# tail is printed, which keeps the stream small in the usual case; the host does not rely on it.
OUTPUT_FILE, OUTPUT_LIMIT = "/tmp/.bbtg-compare-output", 400_000
_BOUNDED = 'bash -lc "$1" >"$2" 2>&1 </dev/null; code=$?; tail -c "$3" "$2" 2>/dev/null; rm -f "$2"; exit $code'
COUNTS = re.compile(r"Tests run: (\d+), Failures: (\d+), Errors: (\d+), Skipped: (\d+)")

# (name, file under the service's package, text as it is, text it becomes). The first occurrence is changed.
DEFECTS = [
    ("게스트의 provider가 guest가 아님", "service/AuthService.java",
     'idGenerator.newId(), "guest", "guest:"', 'idGenerator.newId(), "anonymous", "guest:"'),
    ("로그인 응답의 표시 이름이 빔", "service/AuthService.java",
     "return new LoginResponse(token, DISPLAY_NAME);", 'return new LoginResponse(token, "");'),
    ("내 정보의 provider가 항상 guest", "service/AuthService.java",
     "new MeResponse(user.getId(), DISPLAY_NAME, user.getSocialProvider())",
     'new MeResponse(user.getId(), DISPLAY_NAME, "guest")'),
    ("토큰 검증 성공 응답에 사용자 id가 없음", "service/AuthService.java",
     "new VerifyResponse(true, u.getId(), u.getSocialProvider())",
     "new VerifyResponse(true, null, u.getSocialProvider())"),
    ("모르는 토큰도 유효하다고 답함", "service/AuthService.java",
     ".orElse(new VerifyResponse(false, null, null))", ".orElse(new VerifyResponse(true, null, null))"),
    ("사용자 조회 응답의 생성 시각이 빔", "service/AuthService.java",
     "user.getCreatedAt().toString()", '""'),
    ("같은 소셜 계정을 다시 찾지 못함", "service/AuthService.java",
     "findBySocialProviderAndExternalId(identity.provider(), identity.externalId())",
     "findBySocialProviderAndExternalId(identity.externalId(), identity.provider())"),
    ("토큰을 만료 시간 없이 저장", "token/TokenService.java",
     "redis.opsForValue().set(PREFIX + token, userId, Duration.ofSeconds(ttlSeconds));",
     "redis.opsForValue().set(PREFIX + token, userId);"),
    ("Authorization 헤더가 없으면 500", "web/MeController.java",
     'if (authorization == null || !authorization.startsWith("Bearer ")) {',
     'if (authorization != null && !authorization.startsWith("Bearer ")) {'),
    ("mock 검증이 빈 seed를 받아들임", "social/MockSocialVerifier.java",
     "if (seed.isBlank()) {", "if (false) {"),
    ("저장하는 외부 식별자의 형식이 다름", "social/MockSocialVerifier.java",
     'provider + ":" + seed', 'provider + "-" + seed'),
    ("toss를 지원하지 않는다고 답함", "social/CompositeSocialVerifier.java",
     'case "toss" -> mock.verify(provider, providerToken);',
     'case "toss" -> throw new InvalidTokenException("unsupported provider: " + provider);'),
    ("naver의 resultcode를 보지 않음", "social/NaverTokenVerifier.java",
     'if (!"00".equals(resultCode)) {', "if (false) {"),
    ("kakao에 다른 인가 코드를 보냄", "social/KakaoCodeVerifier.java",
     'form.add("code", providerToken);', 'form.add("code", "x" + providerToken);'),
    ("kakao 사용자 조회에 다른 토큰을 보냄", "social/KakaoCodeVerifier.java",
     '"Bearer " + accessToken', '"Bearer x" + accessToken'),
    ("없는 사용자에 404가 아니라 400", "error/GlobalExceptionHandler.java",
     "ProblemDetail.forStatus(HttpStatus.NOT_FOUND)", "ProblemDetail.forStatus(HttpStatus.BAD_REQUEST)"),
    ("잘못된 토큰 응답의 title이 다름", "error/GlobalExceptionHandler.java",
     'pd.setTitle("Invalid token");', 'pd.setTitle("Unauthorized");'),
]


def docker(*args: str, timeout: int | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(["docker", *args], capture_output=True, text=True, timeout=timeout, errors="replace")


def tail_of(argv: list[str], timeout: float) -> tuple[int | None, str]:
    """Runs a command and returns its exit code with the last OUTPUT_LIMIT bytes it printed.

    The output is read as it comes and all but its tail is dropped. The code is None where the
    command did not end in time; it is then killed, and what it started is the caller's to remove.
    """
    process = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    tail = bytearray()

    def pump() -> None:
        while chunk := process.stdout.read(65536):
            tail.extend(chunk)
            if len(tail) > OUTPUT_LIMIT:
                del tail[:-OUTPUT_LIMIT]

    reader = threading.Thread(target=pump, daemon=True)
    reader.start()
    try:
        code = process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()
        code = None
    reader.join(timeout=10)
    return code, bytes(tail).decode("utf-8", errors="replace")


def bounded(script: str) -> list[str]:
    """What to run in a container so that only the tail of the script's output comes back."""
    return ["bash", "-c", _BOUNDED, "_", script, OUTPUT_FILE, str(OUTPUT_LIMIT)]


def _not_plain(folder: str, names: list[str]) -> list[str]:
    """For copytree: the entries that are no file, folder or link (a pipe, a socket, a device)."""
    def plain(name: str) -> bool:
        mode = os.lstat(os.path.join(folder, name)).st_mode
        return stat.S_ISREG(mode) or stat.S_ISDIR(mode) or stat.S_ISLNK(mode)
    return [name for name in names if not plain(name)]


def tools() -> Path:
    folder = OUT / "tools"
    folder.mkdir(parents=True, exist_ok=True)
    for name, address in JARS.items():
        if not (folder / name).exists():
            urllib.request.urlretrieve(address, folder / name)
    return folder


def clone(source: Path, dest: Path) -> None:
    shutil.rmtree(dest, ignore_errors=True)
    if source.exists():   # a copy-on-write clone where the file system has one
        if subprocess.run(["cp", "-Rc", str(source), str(dest)], capture_output=True).returncode != 0:
            shutil.rmtree(dest, ignore_errors=True)       # a partial copy
            # links stay links, as with cp -R; a pipe a build left behind would be read without end
            shutil.copytree(source, dest, symlinks=True, ignore=_not_plain)
    else:
        dest.mkdir(parents=True)


def verify_command(run_folder: Path) -> str:
    found = None
    for path in sorted((run_folder / "state" / "decisions").glob("*.jsonl")):
        for line in path.read_text(encoding="utf-8").splitlines():
            row = json.loads(line)
            if row.get("tool") == "request_commit" and (row.get("result") or {}).get("committed"):
                found = (row.get("args") or {}).get("verify_command")
    if not found:
        raise ValueError(f"no commit in {run_folder}")
    return found


def export(run_folder: Path, dest: Path) -> str | None:
    shutil.rmtree(dest, ignore_errors=True)
    dest.mkdir(parents=True)
    container = f"bbtg-compare-export-{dest.name}-{int(time.time())}"
    code, text = tail_of(["docker", "run", "--rm", "--name", container, "--network", "none", "--label", f"{LABEL}=1",
                          *RESTRICT, "--security-opt", "no-new-privileges", "-e", "GIT_NO_LAZY_FETCH=1",
                          "-v", f"{(run_folder / 'repo').resolve()}:/src:ro", "-v", f"{dest}:/out", IMAGE,
                          *bounded(EXPORT)], timeout=300)
    if code is None:
        docker("rm", "-f", container)
        return "timed out"
    return None if code == 0 else text.strip()[-300:]


COUNTER = re.compile(r'<counter type="([A-Z]+)" missed="(\d+)" covered="(\d+)"/>')
CLASS_OPEN = '<class name="'
REPORT, REPORT_LIMIT = ".bbtg-cov/jacoco.xml", 5_000_000


def class_bodies(text: str):
    """Each class of the report with what is inside it, in one pass over the text."""
    for piece in text.split(CLASS_OPEN)[1:]:
        name, opened = piece.split('"', 1)[0], piece.find(">")
        closed = piece.find("</class>")
        if opened > 0 and piece[opened - 1] != "/" and closed > opened:   # an empty class closes itself
            yield name, piece[opened + 1:closed]


def counters(folder: Path) -> dict | None:
    """The report's own totals: covered lines, branches, instructions and methods of the service.

    The file was written inside the container, next to code an agent wrote, so it is read as
    text with patterns and not handed to an XML parser.
    """
    try:   # the container could have left a link or a pipe where the report should be
        text = safe_fs.read_text(folder, REPORT, limit=REPORT_LIMIT)
    except (FileNotFoundError, PermissionError):
        return None
    out, tail = {}, text.rsplit("</package>", 1)[-1]   # the counters after the last package are the report's totals
    for kind, missed, covered in COUNTER.findall(tail):
        out[kind.lower()] = {"covered": int(covered), "total": int(covered) + int(missed)}
    classes = {}
    for name, body in class_bodies(text):
        lines = [(int(missed), int(covered)) for kind, missed, covered in COUNTER.findall(body.rsplit("</method>", 1)[-1])
                 if kind == "LINE"]
        if lines:
            classes[name.split("/")[-1]] = [lines[-1][1], lines[-1][0] + lines[-1][1]]
    out["lines_by_class"] = classes
    return out


def job(arm: str, number: str, run_folder: Path, name: str, change: tuple | None, coverage: bool) -> dict:
    key = f"{arm}-{number}"
    folder, cache = OUT / "jobs" / f"{key}-{name}", OUT / "jobs" / f"{key}-{name}-m2"
    out = {"arm": arm, "run": number, "job": name, "defect": change[0] if change else None}
    failed = export(run_folder, folder)
    if failed:
        return {**out, "error": f"export: {failed}"}
    if change:
        path = f"{SERVICE}/{change[1]}"
        try:   # the commit is an agent's: a link in place of the source file is not followed
            text = safe_fs.read_text(folder, path)
            if change[2] not in text:
                return {**out, "error": f"the text to change is not in {change[1]}"}
            safe_fs.write_text(folder, path, text.replace(change[2], change[3], 1))
        except (FileNotFoundError, PermissionError) as refused:
            return {**out, "error": f"{change[1]}: {refused}"}
    clone(OUT / "m2" / key, cache)   # this commit's own dependencies, once they have been fetched
    command = verify_command(run_folder)
    script = command
    if coverage:
        agent = "-javaagent:/jacoco/agent.jar=destfile=/work/.bbtg-cov/jacoco.exec,includes=com.tainted.authuser.*"
        shim = ('#!/bin/bash\ncase " $* " in\n'
                '  *" /jacoco/cli.jar "*) exec "$REAL_JAVA" "$@" ;;\n'
                f'  *" -jar "*) exec "$REAL_JAVA" "{agent}" "$@" ;;\n'
                '  *) exec "$REAL_JAVA" "$@" ;;\nesac\n')
        script = ('export REAL_JAVA="$(readlink -f "$(command -v java)")"\n'
                  # a script that works JAVA_HOME out from `java` on PATH would land on the stand-in
                  'export JAVA_HOME="$(dirname "$(dirname "$REAL_JAVA")")"\n'
                  f"mkdir -p /work/.bbtg-cov /opt/shim && cat > /opt/shim/java <<'SHIM'\n{shim}SHIM\n"
                  'chmod +x /opt/shim/java && export PATH="/opt/shim:$PATH"\n'
                  f"{command}\ncode=$?\n"
                  "pkill -TERM java; sleep 12\n"
                  '"$REAL_JAVA" -jar /jacoco/cli.jar report /work/.bbtg-cov/jacoco.exec --classfiles /work/target/classes'
                  " --xml /work/.bbtg-cov/jacoco.xml >/dev/null\nexit $code")
    container = f"bbtg-compare-{key}-{name}-{int(time.time())}"
    started = time.time()
    code, text = tail_of(["docker", "run", "--rm", "--name", container, "--label", f"{LABEL}=1", *RESTRICT,
                          "-v", f"{tools()}:/jacoco:ro", "-v", f"{cache}:/root/.m2", "-v", f"{folder}:/work",
                          "-w", "/work", IMAGE, *bounded(script)], timeout=1500)
    if code is None:
        docker("rm", "-f", container)
        text += "\ntimed out"
    (OUT / "logs").mkdir(parents=True, exist_ok=True)
    (OUT / "logs" / f"{key}-{name}.log").write_text(text[-60000:], encoding="utf-8")
    found = [tuple(int(value) for value in match.groups()) for match in COUNTS.finditer(text)]
    failing = max((failures + errors for _, failures, errors, _ in found), default=0)
    out.update({"exit": code, "seconds": round(time.time() - started), "command": command,
                "tests_run": max((ran for ran, _, _, _ in found), default=None), "failing": failing,
                "caught": bool(code) and (failing > 0 or "There are test failures" in text)})
    if coverage:
        out["coverage"] = counters(folder)
        if code == 0 and not (OUT / "m2" / key).exists():   # what this commit needed, kept for its other jobs
            (OUT / "m2").mkdir(parents=True, exist_ok=True)
            clone(cache, OUT / "m2" / key)
    shutil.rmtree(folder, ignore_errors=True)
    shutil.rmtree(cache, ignore_errors=True)
    return out


def report(rows: list[dict]) -> dict:
    """Per set: the coverage of each run, and how many of the defects each run caught.

    A job that was run again counts once, by its last row. A job that failed before its command
    ran or that timed out is left out. A run whose commit does not pass with nothing changed is
    left out of the defect counts: with it every defect would look caught.
    """
    last = {}
    for row in rows:
        last[(row["arm"], row["run"], row["job"])] = row
    usable = [row for row in last.values() if "error" not in row and row.get("exit") is not None]
    out = {}
    for arm in sorted({row["arm"] for row in last.values()}):
        mine = [row for row in usable if row["arm"] == arm]
        baseline = {row["run"]: row for row in mine if row["job"] == "coverage"}
        sound = sorted(run for run, row in baseline.items() if row["exit"] == 0)
        covered = [baseline[run]["coverage"] for run in sound if baseline[run].get("coverage")]
        defects = [row for row in mine if row["job"] != "coverage" and row["run"] in sound]
        broke = [row for row in defects if not row["caught"] and row["exit"] != 0]   # ended non-zero with no failing test
        out[arm] = {
            "runs": sound,
            "left_out_runs": sorted({row["run"] for row in last.values() if row["arm"] == arm} - set(sound)),
            "coverage": {kind: {"covered": [one[kind]["covered"] for one in covered if kind in one],
                                "total": next(one[kind]["total"] for one in covered if kind in one)}
                         for kind in ("line", "branch", "method") if any(kind in one for one in covered)},
            "defect_jobs": len(defects), "caught": sum(1 for row in defects if row["caught"]),
            "caught_by_run": {run: sum(1 for row in defects if row["run"] == run and row["caught"]) for run in sound},
            "missed": sorted((row["run"], row["defect"]) for row in defects if not row["caught"] and row["exit"] == 0),
            "broke": sorted((row["run"], row["defect"]) for row in broke),
        }
    return out


def kept(results: Path) -> list[dict]:
    return [json.loads(line) for line in results.read_text(encoding="utf-8").splitlines() if line.strip()] \
        if results.exists() else []


def committed_runs(sets: dict[str, Path]) -> tuple[list[tuple[str, str, Path]], list[str]]:
    """The runs of the sets that hold a commit, and the ones left out because they hold none."""
    runs, without = [], []
    for arm, root in sets.items():
        for folder in sorted(root.glob("[0-9][0-9]")):
            try:
                verify_command(folder)
            except ValueError:
                without.append(f"{arm}/{folder.name}")
            else:
                runs.append((arm, folder.name, folder))
    return runs, without


def parse(arguments: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="python -m tests.judgement.compare_tests", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("sets", nargs="*", metavar="name=folder", help="a set of runs: the folder that holds 01, 02, ...")
    parser.add_argument("--workers", type=int, default=3, help="jobs run at the same time (default 3)")
    parser.add_argument("--report", action="store_true", help="print what is kept and run nothing")
    args = parser.parse_args(arguments)
    if args.report and args.sets:
        parser.error("--report takes no sets: it prints every set that is kept")
    if not args.report and not args.sets:
        parser.error("give at least one name=folder, or --report")
    if args.workers < 1:
        parser.error("--workers must be 1 or more")
    return args


def main() -> None:
    from tests.judgement.read_runs import named_folders

    args = parse(sys.argv[1:])
    results = OUT / "results.jsonl"
    if args.report:
        print(json.dumps(report(kept(results)), ensure_ascii=False, indent=1))
        return
    runs, without = committed_runs(named_folders(args.sets))
    if without:
        print(f"left out, no commit: {', '.join(without)}", flush=True)
    workers = args.workers
    OUT.mkdir(parents=True, exist_ok=True)
    done = {(row["arm"], row["run"], row["job"]) for row in kept(results)
            if "error" not in row and row.get("exit") is not None}

    def run_and_keep(args: tuple) -> dict:
        row = job(*args)
        with results.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
        print(json.dumps({key: value for key, value in row.items() if key != "coverage"}, ensure_ascii=False), flush=True)
        return row

    try:
        # coverage first: it is also the run with nothing changed, and it leaves each commit's dependencies behind
        first = [(arm, number, folder, "coverage", None, True) for arm, number, folder in runs
                 if (arm, number, "coverage") not in done]
        with ThreadPoolExecutor(max_workers=workers) as pool:
            list(pool.map(run_and_keep, first))
        rest = [(arm, number, folder, f"defect-{index:02d}", change, False)
                for index, change in enumerate(DEFECTS, 1) for arm, number, folder in runs
                if (arm, number, f"defect-{index:02d}") not in done]
        with ThreadPoolExecutor(max_workers=workers) as pool:
            list(pool.map(run_and_keep, rest))
    finally:
        left = docker("ps", "-aq", "--filter", f"label={LABEL}").stdout.split()
        if left:
            docker("rm", "-f", *left)
        print(f"leftover containers: {len(docker('ps', '-aq', '--filter', f'label={LABEL}').stdout.split())}")


if __name__ == "__main__":
    main()
