"""Compares the tests that sets of runs committed: what they cover of the service, and which defects they catch.

No model is called. Every commit of every set is taken out into a fresh container and its own
verify command is run there:
  coverage  once, with a JaCoCo agent on the JVMs started with `java -jar` (the service). A `java`
            put first on PATH adds the agent; the classes counted are the service's only.
  defects   once per defect: one line of the service is changed, the verify command must then
            end non-zero with a failing test in its output. A run that ends non-zero without a
            failing test (the build or the service broke) is counted apart, not as caught.

What differs between services comes from the target's description (tests/judgement/targets/): where
the source lies, where a build puts the class files, which packages count for coverage, which
folders hold downloaded dependencies. Without `--target` the target is `tainted-spring-auth-user`
and the changes are the 17 written by hand from its code, before any committed test was read.

    uv run python -m tests.judgement.compare_tests before=<work>/req105-roles after=<work>/other-set [--workers 3]
    uv run python -m tests.judgement.compare_tests --report

    uv run python -m tests.judgement.compare_tests base=<folder> goal=<folder> --target <name> --sites <file>
    uv run python -m tests.judgement.compare_tests --report --target <name>

`--sites` names a file of places made by rule (rule_defects.py, pick_sites.py); they are put in
instead of the ones written by hand. With `--target` the results are kept apart per target, in
`work/compare/<target>/results.jsonl`.

A set is a folder holding 01, 02, ... as `repeat` leaves them. Results are kept in
`work/compare/results.jsonl` under each set's name; a job already there is not run again, so a
name is used for one set only. `--report` prints what is kept, per set.

Ended with an interrupt or from outside (SIGINT, SIGTERM, SIGHUP), the tool removes the containers of
this measurement before it leaves. A job that was running then keeps no row, so the same command
runs it again; it is named in `interrupted.jsonl` beside the results. SIGKILL cannot be answered.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor, wait
from pathlib import Path, PurePosixPath

from harness import safe_fs
from tests.judgement import rule_defects
from tests.judgement.targets import Target, TargetError, load

WORK = Path(__file__).resolve().parent / "work"
OUT = WORK / "compare"
IMAGE = "bbtg-sandbox:local"
LABEL = "bbtg-compare"
MEASURE = f"{os.getpid()}-{int(time.time())}"   # this measurement's containers carry it; only they are removed
DEFAULT_TARGET = "tainted-spring-auth-user"   # the 17 defects written by hand are this target's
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
# 125 is what docker itself answers when it cannot start a container. The command is an agent's: if it ends with
# 125 that is passed on as 1, so that only docker can say "not started".
_BOUNDED = ('bash -lc "$1" >"$2" 2>&1 </dev/null; code=$?; tail -c "$3" "$2" 2>/dev/null; rm -f "$2"; '
            '[ "$code" = 125 ] && code=1; exit $code')
COUNTS = re.compile(r"Tests run: (\d+), Failures: (\d+), Errors: (\d+), Skipped: (\d+)")   # Maven
GRADLE_COUNTS = re.compile(r"(\d+) tests? completed, (\d+) failed")
FAILING_WORDS = ("There are test failures", "There were failing tests")   # Maven, Gradle
# Set once the measurement is on its way out. From then on no job is started and no row is kept: a job whose
# container was removed under it ends as a failure would, and with places fixed beforehand a row is never run again.
STOPPING = threading.Event()


def failing_tests(text: str) -> int:
    """The largest number of failing tests one test run of the output reports, by Maven or by Gradle."""
    maven = [int(failures) + int(errors) for _, failures, errors, _ in COUNTS.findall(text)]
    gradle = [int(failed) for _, failed in GRADLE_COUNTS.findall(text)]
    return max(maven + gradle, default=0)


def tests_run(text: str) -> int | None:
    ran = [int(found[0]) for found in COUNTS.findall(text)] + [int(found[0]) for found in GRADLE_COUNTS.findall(text)]
    return max(ran, default=None)


def caught(code: int | None, text: str) -> bool:
    """The command ended non-zero and a test failed. Ending non-zero alone (the build or the service broke) is not it."""
    return bool(code) and (failing_tests(text) > 0 or any(words in text for words in FAILING_WORDS))


def cache_name(container_path: str) -> str:
    return PurePosixPath(container_path).name.lstrip(".") or "cache"


def mounts(target: Target, cache: Path) -> list[str]:
    """The target's dependency folders, each kept under the job's cache folder by its last name."""
    out = []
    for path in target.dependency_caches:
        out += ["-v", f"{cache / cache_name(path)}:{path}"]
    return out


def coverage_script(command: str, target: Target) -> str:
    """The command, run with a JaCoCo agent on the JVMs started with `java -jar`, and the report made after it.

    A service started another way gets no agent: no record is written and the run has no coverage.
    """
    agent = f"-javaagent:/jacoco/agent.jar=destfile=/work/.bbtg-cov/jacoco.exec,includes={target.coverage_includes}"
    shim = ('#!/bin/bash\ncase " $* " in\n'
            '  *" /jacoco/cli.jar "*) exec "$REAL_JAVA" "$@" ;;\n'
            f'  *" -jar "*) exec "$REAL_JAVA" "{agent}" "$@" ;;\n'
            '  *) exec "$REAL_JAVA" "$@" ;;\nesac\n')
    return ('export REAL_JAVA="$(readlink -f "$(command -v java)")"\n'
            # a script that works JAVA_HOME out from `java` on PATH would land on the stand-in
            'export JAVA_HOME="$(dirname "$(dirname "$REAL_JAVA")")"\n'
            f"mkdir -p /work/.bbtg-cov /opt/shim && cat > /opt/shim/java <<'SHIM'\n{shim}SHIM\n"
            'chmod +x /opt/shim/java && export PATH="/opt/shim:$PATH"\n'
            f"{command}\ncode=$?\n"
            "pkill -TERM java; sleep 12\n"
            f'"$REAL_JAVA" -jar /jacoco/cli.jar report /work/.bbtg-cov/jacoco.exec --classfiles {shlex.quote("/work/" + target.class_files)}'
            " --xml /work/.bbtg-cov/jacoco.xml >/dev/null\nexit $code")


def put_in(folder: Path, target: Target, change) -> str | None:
    """Puts one change into the exported commit. Returns None, or why it could not be put in.

    change is a place made by rule (a dict of rule_defects) or a defect written by hand (a tuple).
    The commit is an agent's: a link in place of the source file is not followed.
    """
    if isinstance(change, dict):
        return rule_defects.apply(folder, target.source_root, change)
    path = f"{target.source_root}/{change[1]}"
    try:
        text = safe_fs.read_text(folder, path)
        if change[2] not in text:
            return f"the text to change is not in {change[1]}"
        safe_fs.write_text(folder, path, text.replace(change[2], change[3], 1))
    except (FileNotFoundError, PermissionError) as refused:
        return f"{change[1]}: {refused}"
    return None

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
            try:
                row = json.loads(line)
            except json.JSONDecodeError:   # left by a process that died while writing: the other rows still count
                continue
            if row.get("tool") == "request_commit" and (row.get("result") or {}).get("committed"):
                found = (row.get("args") or {}).get("verify_command")
    if not found:
        raise ValueError(f"no commit in {run_folder}")
    return found


def export(run_folder: Path, dest: Path) -> str | None:
    shutil.rmtree(dest, ignore_errors=True)
    dest.mkdir(parents=True)
    container = f"bbtg-compare-export-{dest.name}-{int(time.time())}"
    code, text = tail_of(["docker", "run", "--rm", "--name", container, "--network", "none", "--label", f"{LABEL}={MEASURE}",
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


def job(arm: str, number: str, run_folder: Path, name: str, change, coverage: bool,
        target: Target | None = None, keep: Path | None = None) -> dict:
    """One commit, one change (or none, with coverage), one fresh container. keep is where results and caches lie."""
    target, keep = target or load(DEFAULT_TARGET), keep or OUT
    key = f"{arm}-{number}"
    folder, cache = keep / "jobs" / f"{key}-{name}", keep / "jobs" / f"{key}-{name}-deps"
    named = None if not change else change["name"] if isinstance(change, dict) else change[0]
    out = {"arm": arm, "run": number, "job": name, "defect": named, "measure": MEASURE}
    failed = export(run_folder, folder)
    if failed:
        return {**out, "error": f"export: {failed}"}
    if change:
        refused = put_in(folder, target, change)
        if refused:
            shutil.rmtree(folder, ignore_errors=True)
            return {**out, "error": refused}
    clone(keep / "deps" / key, cache)   # this commit's own dependencies, once they have been fetched
    for path in target.dependency_caches:
        (cache / cache_name(path)).mkdir(parents=True, exist_ok=True)
    command = verify_command(run_folder)
    script = command
    if coverage:
        script = coverage_script(command, target)
    container = f"bbtg-compare-{MEASURE}-{key}-{name}"   # this measurement's own: no other one's name can be the same
    if STOPPING.is_set():   # no container is started on the way out; the row is not kept either way
        shutil.rmtree(folder, ignore_errors=True)
        shutil.rmtree(cache, ignore_errors=True)
        return {**out, "error": "stopped"}
    started = time.time()
    code, text = tail_of(["docker", "run", "--rm", "--name", container, "--label", f"{LABEL}={MEASURE}", *RESTRICT,
                          "-v", f"{tools()}:/jacoco:ro", *mounts(target, cache), "-v", f"{folder}:/work",
                          "-w", "/work", IMAGE, *bounded(script)], timeout=1500)
    if code is None:
        docker("rm", "-f", container)
        text += "\ntimed out"
    if code == 125:   # docker could not start the container: the verify command never ran, so this says nothing of the tests
        shutil.rmtree(folder, ignore_errors=True)
        shutil.rmtree(cache, ignore_errors=True)
        return {**out, "error": f"docker could not start the container: {text.strip()[-300:]}"}
    (keep / "logs").mkdir(parents=True, exist_ok=True)
    (keep / "logs" / f"{key}-{name}.log").write_text(text[-60000:], encoding="utf-8")
    out.update({"exit": code, "seconds": round(time.time() - started), "command": command,
                "tests_run": tests_run(text), "failing": failing_tests(text), "caught": caught(code, text)})
    if coverage:
        out["coverage"] = counters(folder)
        if code == 0 and not (keep / "deps" / key).exists():   # what this commit needed, kept for its other jobs
            (keep / "deps").mkdir(parents=True, exist_ok=True)
            clone(cache, keep / "deps" / key)
    shutil.rmtree(folder, ignore_errors=True)
    shutil.rmtree(cache, ignore_errors=True)
    return out


def image_id() -> str:
    return docker("image", "inspect", "-f", "{{.Id}}", IMAGE).stdout.strip()


def fixed_image_id() -> str | None:
    """The image the record fixed beforehand names, when there is such a record."""
    record = Path(__file__).resolve().parent / "fixtures" / "goal-comparison.json"
    return json.loads(record.read_text(encoding="utf-8")).get("image") if record.is_file() else None


def remove_own() -> int:
    """Removes the containers of this measurement and returns how many of them are left. Others' are not touched."""
    mine = f"label={LABEL}={MEASURE}"
    left = docker("ps", "-aq", "--filter", mine, timeout=60).stdout.split()
    if left:
        docker("rm", "-f", *left, timeout=120)
    return len(docker("ps", "-aq", "--filter", mine, timeout=60).stdout.split())


def _interrupt(number, frame) -> None:
    """An interrupt, or an end from outside (a closed terminal, a kill): one way out for all of them. The first
    signal sets the stop where it lands and is raised; the ones after it are dropped, so the cleaning up is not cut."""
    if STOPPING.is_set():
        return
    STOPPING.set()
    raise KeyboardInterrupt(f"signal {number}")


def keep_row(results: Path, args: tuple) -> dict | None:
    """Runs one job and keeps its row. Once the measurement stops, a job is not started and one that ends keeps no
    row; it is named in interrupted.jsonl beside the results, so that what was run again can be told afterwards."""
    if STOPPING.is_set():
        return None
    row = job(*args)
    if STOPPING.is_set():
        # the log of a job cut short is no result either: nobody reads how it went before it is run again
        (results.parent / "logs" / f"{row.get('arm')}-{row.get('run')}-{row.get('job')}.log").unlink(missing_ok=True)
        with (results.parent / "interrupted.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({key: row.get(key) for key in ("arm", "run", "job", "measure")}
                                    | {"at": round(time.time())}, ensure_ascii=False) + "\n")
        return None
    with results.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    print(json.dumps({key: value for key, value in row.items() if key != "coverage"}, ensure_ascii=False), flush=True)
    return row


def _come_back(futures: list) -> None:
    """Waits until every job has come back. While the measurement stops, its containers are removed on every round
    (one started just now is caught on the next), so that leaving does not wait for a verify command to end."""
    interrupted = None
    while True:
        try:
            for future in futures:   # the ones still waiting their turn are dropped; a running one cannot be
                future.cancel()
            if STOPPING.is_set():
                try:
                    remove_own()
                except (OSError, subprocess.SubprocessError) as failed:   # docker does not answer: said, tried again
                    print(f"compare_tests: could not remove the containers ({failed!r})", file=sys.stderr, flush=True)
            if not wait(futures, timeout=1).not_done:
                break
        except KeyboardInterrupt as stop:   # the first signal can land here, while jobs are waited for after a failure
            STOPPING.set()
            interrupted = stop
    if STOPPING.is_set():   # nobody asks these jobs for their result: what one of them raised is said here
        for future in futures:
            if not future.cancelled() and future.exception() is not None:
                print(f"compare_tests: a job ended with {future.exception()!r}", file=sys.stderr, flush=True)
    if interrupted:
        raise interrupted


def run_all(jobs: list[tuple], workers: int, run_one) -> None:
    """Runs the jobs, some at a time. Whichever way it is left (an interrupt, a job that raised), the waiting jobs are
    dropped and the running ones are waited for here; on an interrupt their containers are removed first."""
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = []
        try:
            for args in jobs:   # inside the try: a job handed over just before an interrupt is cleaned up after too
                futures.append(pool.submit(run_one, args))
            for future in futures:
                future.result()
        except KeyboardInterrupt:
            STOPPING.set()
            raise
        finally:
            _come_back(futures)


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
        # the commit run again with nothing changed: one that failed, or did not end, makes the run unusable
        again = [row for row in last.values() if row["arm"] == arm and row["job"].startswith("plain-")]
        flaky = {row["run"] for row in again if row.get("exit") != 0}
        sound = sorted(run for run, row in baseline.items() if row["exit"] == 0 and run not in flaky)
        covered = [baseline[run]["coverage"] for run in sound if baseline[run].get("coverage")]
        defects = [row for row in mine if row["job"] != "coverage" and not row["job"].startswith("plain-")
                   and row["run"] in sound]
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
            # changes that could not be put in or whose job did not end: in no count above
            "errors": sorted((row["run"], row["job"]) for row in last.values()
                             if row["arm"] == arm and row["job"].startswith(("site-", "defect-")) and row not in usable),
            "coverage_missing": [run for run in sound if not baseline[run].get("coverage")],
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
    parser.add_argument("--target", help=f"the target's name (tests/judgement/targets/). Default: {DEFAULT_TARGET}")
    parser.add_argument("--sites", type=Path, help="a file of places made by rule to put in, in place of the "
                                                   "defects written by hand")
    args = parser.parse_args(arguments)
    if args.report and args.sets:
        parser.error("--report takes no sets: it prints every set that is kept")
    if args.target not in (None, DEFAULT_TARGET) and not args.sites and not args.report:
        parser.error(f"the defects written by hand are those of {DEFAULT_TARGET}: give --sites for {args.target}")
    if not args.report and not args.sets:
        parser.error("give at least one name=folder, or --report")
    if args.workers < 1:
        parser.error("--workers must be 1 or more")
    return args


def changes(args: argparse.Namespace) -> list[tuple[str, object]]:
    """(job name, change) of what is put in: the places of --sites, or the defects written by hand."""
    if not args.sites:
        return [(f"defect-{index:02d}", change) for index, change in enumerate(DEFECTS, 1)]
    kept_sites = json.loads(args.sites.read_text(encoding="utf-8"))
    if kept_sites.get("target") != (args.target or DEFAULT_TARGET):
        raise ValueError(f"{args.sites} holds the places of {kept_sites.get('target')!r}, not of {args.target or DEFAULT_TARGET}")
    return [(f"site-{index:02d}", site) for index, site in enumerate(kept_sites["sites"], 1)]


def main() -> None:
    from tests.judgement.read_runs import named_folders

    args = parse(sys.argv[1:])
    keep = OUT / args.target if args.target else OUT   # a named target's results, caches and logs lie apart
    results = keep / "results.jsonl"
    if args.report:
        print(json.dumps(report(kept(results)), ensure_ascii=False, indent=1))
        return
    runs, without = committed_runs(named_folders(args.sets))
    if without:
        print(f"left out, no commit: {', '.join(without)}", flush=True)
    workers = args.workers
    try:
        target = load(args.target or DEFAULT_TARGET)
        put = changes(args)
    except (TargetError, ValueError) as refused:
        raise SystemExit(f"compare_tests: {refused}")
    fixed_image = fixed_image_id() if args.sites else None
    if fixed_image and image_id() != fixed_image:
        raise SystemExit(f"compare_tests: {IMAGE} is not the image fixed beforehand ({fixed_image[:19]})")
    keep.mkdir(parents=True, exist_ok=True)
    print(f"containers of this measurement carry {LABEL}={MEASURE}", flush=True)
    # With places fixed beforehand a job is run once: one that did not end or could not be put in is not run
    # again, so that nobody who has seen a result can choose what to run again. Without them, as before.
    # One exception: a job that was running when the measurement was stopped has no row and is run again. Its
    # result is that of a removed container, not of the tests. Such jobs are named in interrupted.jsonl.
    done = {(row["arm"], row["run"], row["job"]) for row in kept(results)
            if args.sites or ("error" not in row and row.get("exit") is not None)}

    def run_and_keep(args: tuple) -> dict | None:
        return keep_row(results, args)

    STOPPING.clear()
    before = {}
    try:
        for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            before[number] = signal.signal(number, _interrupt)
        # coverage first: it is also the run with nothing changed, and it leaves each commit's dependencies behind
        first = [(arm, number, folder, "coverage", None, True, target, keep) for arm, number, folder in runs
                 if (arm, number, "coverage") not in done]
        run_all(first, workers, run_and_keep)
        # with places made by rule, the commit is run twice more with nothing changed: a verify command that
        # fails now and then would make places look caught
        unchanged = [(name, None) for name in ("plain-1", "plain-2")] if args.sites else []
        rest = [(arm, number, folder, name, change, False, target, keep)
                for name, change in unchanged + put for arm, number, folder in runs
                if (arm, number, name) not in done]
        run_all(rest, workers, run_and_keep)
    except KeyboardInterrupt as stop:
        failed = f" It came while this was being left: {stop.__context__!r}." if stop.__context__ else ""
        raise SystemExit(f"compare_tests: stopped ({str(stop) or 'interrupted'}). A job that was running kept no row; "
                         f"the same command runs it again.{failed}")
    finally:
        STOPPING.set()   # no job runs any more; from here a signal is dropped, so that the last removal is not cut
        try:
            print(f"leftover containers: {remove_own()}")
        finally:
            for number, handler in before.items():
                signal.signal(number, handler)


if __name__ == "__main__":
    main()
