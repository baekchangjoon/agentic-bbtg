"""Calls JaCoCo's command-line tool on coverage files that the evaluated repository's test command wrote.

Inside the sandbox image the tool is called directly. Anywhere else (the host, a CI job) it runs in a
throwaway container of the sandbox image: no network, the coverage folder and the class folders mounted
read-only, a folder the evaluator made outside the evaluated folder as the only place it can write.
One call handles every file: `inspect` runs one `execinfo` over all files (per-file calls only when that
fails or prints an unexpected number of sections) and then one `report` per job, in one bash script whose
text is fixed; folders, file names and job members reach it only as arguments. What JaCoCo prints is
data derived from repository-controlled files. The `execinfo` text never leaves the script: a fixed awk
program reduces it to a count of class lines per file, and only those counts and the CSV of `report`
are read, with size limits and validation, before any number is used. The CSV of `report` stays in the
script's scratch folder too: a second fixed awk program reduces it to its LINE_MISSED and LINE_COVERED sums.
"""
from __future__ import annotations

import math
import os
import re
import shutil
import signal
import stat
import subprocess
import tempfile
import uuid
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path

from evaluator.environment import in_sandbox
from evaluator.errors import ToolError
from evaluator.procgroup import sigterm_raises
from evaluator.selection import (DEFAULT_SANDBOX_IMAGE, DOCKER_FAILURES, TOOL_LABEL, UNMOUNTABLE_CHARACTERS,
                                 SelectionError, left_containers_message, remove_containers,
                                 require_image)

JACOCO_JAR = "/opt/jacoco/jacococli.jar"
JACOCO_BUDGET_S = 900
"""All JaCoCo work of one evaluation, whatever the number of files: past it the container is removed and
the evaluation is not evaluated."""
MAX_OUTPUT_BYTES = 32 * 1024 * 1024
"""The most of a `report` CSV, log or status file that is read."""
MAX_COUNTS_BYTES = 1024 * 1024
"""The most of a counts file that is read (about 10 bytes per file, at most MAX_FILES_INSPECTED files)."""
MAX_CSV_DIGITS = 12
JAR_OR_JAVA_MISSING = 90
OUTPUT_TOO_LARGE = 93
SIZE_UNKNOWN = 94
NUMBER = re.compile(rf"[0-9]{{1,{MAX_CSV_DIGITS}}}")
PASSED_ENVIRONMENT = ("PATH", "JAVA_HOME", "HOME", "LANG", "LC_ALL")
# Usage: bash -c SCRIPT bash <jar> <coverage folder> <output folder> <raw parent> <class folder count> <class folder>...
#        <exec file name>... -- <job> -- <job> -- ...
# A job is a list of positions in the exec file list. Exit 90: the JAR or `java` is missing.
# One `execinfo` call reads every file; its raw text goes to a scratch file inside the script and an awk
# program with a fixed text turns it into info-all.counts ("sections <n>", then "<index> <class lines>" per
# section; a section starts at a `CLASS ID` header line). info-all.ok is 1 when the call exited 0 and
# printed exactly one section per file. Otherwise each file gets its own call (info-<position>.{rc,counts})
# to find the unreadable ones. report-<job>.{counts,log,rc} per job that has at least one readable file;
# the CSV of `report` stays in the scratch folder and report-<job>.counts holds one line, `lines <missed>
# <covered>` (sums of the LINE_MISSED and LINE_COVERED columns found by name in the header), or
# `malformed header` or `malformed row`: any line with a double quote, a line whose field count differs
# from the header's, or a non-numeric value in those columns rejects the whole report.
# JaCoCo refuses class folders that hold different classes of one name (two services of one repository).
# When the `report` over all folders fails and there is more than one, each folder gets its own `report`
# and the sums are added, for this job and, once that worked, for the ones after it. Those reports read
# folders of links in the scratch folder, where a file with the same bytes as one of an earlier folder is
# left out: a class both folders hold is counted once, two different classes of one name are both counted.
# The raw text goes to a folder under <raw parent> (an argument: Python's own scratch folder, or the
# container's /tmp), which is removed with it on every path. `ulimit -S -f 524288` (512 MiB, in 1 KiB
# blocks) applies only around the `execinfo` calls: about 5.7 million class lines, far more than 5000
# files normally print, and a runaway output still cannot fill the disk. Everything else is held to
# 32 MiB per file (`ulimit -S -f 32768`) and to 256 MiB in all in the output folder (exit 93; exit 94
# when `du` cannot say how much it holds).
SCRIPT = r'''
jar=$1; coverage_folder=$2; output_folder=$3; raw_parent=$4; class_count=$5; shift 5
{ [ -f "$jar" ] && command -v java >/dev/null 2>&1; } || exit 90
ulimit -S -f 32768
scratch=$(mktemp -d "$raw_parent/raw.XXXXXX") || exit 92
trap 'rm -rf "$scratch"' EXIT
count_sections() {
  awk '/^CLASS ID / { sections++; next }
       sections > 0 && length($1) == 16 && $1 ~ /^[0-9a-f]+$/ && $2 ~ /^[0-9]+$/ && $3 == "of" { entries[sections]++ }
       END { print "sections", sections + 0; for (index_ = 1; index_ <= sections; index_++) print index_, entries[index_] + 0 }' "$1"
}
reduce_report() {
  awk -F, 'index($0, "\"") > 0 { bad = 1; exit }
           FNR == 1 { n = NF; missed_at = ""; covered_at = ""
                      for (i = 1; i <= NF; i++) { if ($i == "LINE_MISSED") missed_at = i; if ($i == "LINE_COVERED") covered_at = i }
                      if (missed_at == "" || covered_at == "") { failed = 1; exit }
                      next }
           { if (NF != n || $missed_at !~ /^[0-9]+$/ || $covered_at !~ /^[0-9]+$/ || length($missed_at) > 12 || length($covered_at) > 12) { bad = 1; exit }
             rows++; missed += $missed_at; covered += $covered_at }
           END { if (failed) print "malformed header"; else if (bad) print "malformed row"; else if (rows == 0) print "empty"; else printf "lines %.0f %.0f\n", missed, covered }' "$@"
}
stage_folders() {
  mkdir "$scratch/staged" || return 1
  for ((at = 1; at < ${#classes[@]}; at += 2)); do
    mkdir "$scratch/staged/$at" || return 1
    find -L "${classes[$at]}" -type f -print0 >"$scratch/files" || return 1
    broken=$(find -L "${classes[$at]}" -type l) || return 1
    if [ -n "$broken" ]; then echo "java.io.IOException: broken link in the class folder: $broken"; return 1; fi
    last=
    while IFS= read -r -d '' file; do
      inside=${file#"${classes[$at]}"/}
      folder="$scratch/staged/$at/$inside"; folder=${folder%/*}
      if [ "$folder" != "$last" ]; then mkdir -p "$folder" || return 1; last=$folder; fi
      ln -s "$file" "$scratch/staged/$at/$inside" || return 1
    done <"$scratch/files"
  done
  ( set -o pipefail; cd "$scratch/staged" || exit 1
    for ((at = 1; at < ${#classes[@]}; at += 2)); do find "$at" -type l -print0 | xargs -0 -r sha256sum || exit 1; done |
      awk '{ hash = substr($0, 1, 64); path = substr($0, 67); folder = path; sub(/\/.*/, "", folder)
             if (hash in first && first[hash] != folder) print path; else first[hash] = folder }' |
      tr '\n' '\0' | xargs -0 -r rm -f -- )
}
report_by_folder() {
  parts=()
  if [ "$staged" = 0 ]; then
    rm -rf "$scratch/staged"
    stage_folders >"$scratch/part.log" 2>&1 || return 1
    staged=1
  fi
  for ((at = 1; at < ${#classes[@]}; at += 2)); do
    java -jar "$jar" report "${members[@]}" --classfiles "$scratch/staged/$at" --csv "$scratch/part-$at.csv" \
      >"$scratch/part.log" 2>&1 && [ -f "$scratch/part-$at.csv" ] || return 1
    parts+=("$scratch/part-$at.csv")
  done
}
classes=()
while [ "$class_count" -gt 0 ]; do classes+=(--classfiles "$1"); shift; class_count=$((class_count - 1)); done
cd "$coverage_folder" || exit 91
names=()
while [ "$#" -gt 0 ] && [ "$1" != "--" ]; do names+=("$1"); shift; done
readable=()
if [ "${#names[@]}" -gt 0 ]; then
  paths=()
  for name in "${names[@]}"; do paths+=("./$name"); done
  ( ulimit -S -f 524288; exec java -jar "$jar" execinfo "${paths[@]}" ) >"$scratch/all.txt" 2>"$scratch/all.err"
  status=$?
  count_sections "$scratch/all.txt" >"$output_folder/info-all.counts"
  read -r _ sections <"$output_folder/info-all.counts"
  rm -f "$scratch/all.txt"
  if [ "$status" -eq 0 ] && [ "$sections" -eq "${#names[@]}" ]; then
    echo 1 >"$output_folder/info-all.ok"
    for name in "${names[@]}"; do readable+=(1); done
  else
    echo 0 >"$output_folder/info-all.ok"
    position=0
    for name in "${names[@]}"; do
      ( ulimit -S -f 524288; exec java -jar "$jar" execinfo "./$name" ) >"$scratch/one.txt" 2>"$scratch/one.err"
      status=$?
      echo "$status" >"$output_folder/info-$position.rc"
      count_sections "$scratch/one.txt" >"$output_folder/info-$position.counts"
      rm -f "$scratch/one.txt"
      if [ "$status" -eq 0 ]; then readable+=(1); else readable+=(0); fi
      position=$((position + 1))
    done
  fi
fi
[ "$#" -gt 0 ] && shift
job=0
by_folder=0
staged=0
while [ "$#" -gt 0 ]; do
  members=()
  while [ "$#" -gt 0 ] && [ "$1" != "--" ]; do
    if [ "${readable[$1]}" = 1 ]; then members+=("./${names[$1]}"); fi
    shift
  done
  [ "$#" -gt 0 ] && shift
  if [ "${#members[@]}" -gt 0 ]; then
    status=1; parts=("$scratch/report.csv")
    if [ "$by_folder" = 0 ]; then
      java -jar "$jar" report "${members[@]}" "${classes[@]}" --csv "$scratch/report.csv" \
        >"$output_folder/report-$job.log" 2>&1
      status=$?
    fi
    if [ "$status" -ne 0 ] && [ "${#classes[@]}" -gt 2 ]; then
      if report_by_folder; then status=0; by_folder=1
      else cp "$scratch/part.log" "$output_folder/report-$job.log"; fi
    fi
    echo "$status" >"$output_folder/report-$job.rc"
    if [ "$status" -eq 0 ]; then
      if [ -f "${parts[0]}" ]; then
        reduce_report "${parts[@]}" >"$output_folder/report-$job.counts" || echo "malformed row" >"$output_folder/report-$job.counts"
      else
        echo "malformed header" >"$output_folder/report-$job.counts"
      fi
    fi
    rm -f "$scratch"/*.csv
    size=$(du -sk "$output_folder") || exit 94
    size=${size%%[[:space:]]*}
    case "$size" in ''|*[!0-9]*) exit 94 ;; esac
    [ "$size" -le 262144 ] || exit 93
  fi
  job=$((job + 1))
done
exit 0
'''


@dataclass(frozen=True)
class LineCounts:
    covered: int
    missed: int

    @property
    def percent(self) -> float:
        """Rounded to two decimals, for display."""
        return round(100 * self.covered / (self.covered + self.missed), 2)

    @property
    def floor_percent(self) -> float:
        """Rounded down to two decimals: a value below a threshold never shows as the threshold."""
        return math.floor(10000 * self.covered / (self.covered + self.missed)) / 100

    def at_least(self, threshold: float) -> bool:
        """Exact comparison (the threshold as the decimal it was written as)."""
        return 100 * self.covered >= Fraction(str(threshold)) * (self.covered + self.missed)


@dataclass(frozen=True)
class Inspection:
    class_entries: list[int | None]
    """For each exec file, in the order given: the number of classes with execution data, or None when
    JaCoCo could not read the file."""
    lines: list[LineCounts | None]
    """For each job, in the order given: its merged line counts; None when none of its files was readable."""


class Jacoco:
    """How to call JaCoCo here; build it with `Jacoco.prepare()`."""

    def __init__(self, image: str | None, root: Path) -> None:
        self.image = image
        """The sandbox image of the throwaway container; None inside the sandbox image."""
        self.root = root

    @classmethod
    def prepare(cls, root: Path) -> Jacoco:
        """Checks that JaCoCo can be called; raises ToolError naming the cause when it cannot."""
        resolved = root.resolve()
        if in_sandbox():
            if not Path(JACOCO_JAR).is_file() or shutil.which("java") is None:
                raise ToolError(f"JaCoCo의 도구를 부를 수 없다: 샌드박스 이미지 안인데 {JACOCO_JAR}나 java가 없다")
            return cls(None, resolved)
        image = os.environ.get("BBTG_SANDBOX_IMAGE", DEFAULT_SANDBOX_IMAGE)
        needs = f"JaCoCo의 도구를 부를 수 없다: 호스트에서는 Docker와 샌드박스 이미지({image})가 있어야 한다"
        try:
            require_image(image, needs)
        except SelectionError as error:
            raise ToolError(str(error)) from error
        return cls(image, resolved)

    def inspect(self, coverage_folder: Path, exec_names: list[str], jobs: list[list[int]],
                classes: list[Path]) -> Inspection:
        """`execinfo` of every file, then one `report` per job (positions in `exec_names`) over `classes`.

        `coverage_folder` and `classes` are absolute and exist. A job whose files JaCoCo could not read
        is not run. Raises ToolError when the tool cannot run or its output cannot be understood.
        """
        scratch = Path(tempfile.mkdtemp(prefix="bbtg-eval-jacoco-")).resolve()
        try:
            if scratch.is_relative_to(self.root):
                raise ToolError(f"JaCoCo의 결과를 둘 임시 폴더가 평가할 폴더 안이다: {scratch}")
            output_folder = scratch / "out"
            raw_folder = scratch / "raw"
            output_folder.mkdir()
            raw_folder.mkdir()
            timeout = JACOCO_BUDGET_S
            if self.image is None:
                arguments = [JACOCO_JAR, str(coverage_folder), str(output_folder), str(raw_folder),
                             str(len(classes)), *map(str, classes)]
                self._run_directly(arguments, exec_names, jobs, timeout)
            else:
                self._run_in_container(coverage_folder, output_folder, classes, exec_names, jobs, timeout)
            return _read_inspection(output_folder, exec_names, jobs)
        finally:
            shutil.rmtree(scratch, ignore_errors=True)

    def _run_directly(self, arguments: list[str], exec_names: list[str], jobs: list[list[int]],
                      timeout: float) -> None:
        environment = {name: os.environ[name] for name in PASSED_ENVIRONMENT if name in os.environ}
        argv = ["bash", "-c", SCRIPT, "bash", *arguments, *exec_names, *_job_arguments(jobs)]
        completed = _run_process(argv, environment, timeout)
        _require_script_success(completed.returncode, completed.stderr)

    def _run_in_container(self, coverage_folder: Path, output_folder: Path, classes: list[Path],
                          exec_names: list[str], jobs: list[list[int]], timeout: float) -> None:
        mounts = [(coverage_folder, "/cov", True), *((path, f"/classes/{number}", True)
                                                     for number, path in enumerate(classes)),
                  (output_folder, "/out", False)]
        for path, _target, _readonly in mounts:
            require_mountable(path)
        identifier = uuid.uuid4().hex
        label = f"{TOOL_LABEL}={identifier}"
        mount_args = [argument for path, target, readonly in mounts
                      for argument in ("--mount", f"type=bind,source={path},target={target}"
                                       + (",readonly" if readonly else ""))]
        argv = ["docker", "run", "--rm", "--pull", "never", "--network", "none", "--label", label,
                "--name", f"bbtg-eval-jacoco-{identifier}", "--user", f"{os.getuid()}:{os.getgid()}",
                *mount_args, self.image, "bash", "-c", SCRIPT, "bash", JACOCO_JAR, "/cov", "/out", "/tmp",
                str(len(classes)),
                *(f"/classes/{number}" for number in range(len(classes))), *exec_names, *_job_arguments(jobs)]
        try:
            completed = _run_process(argv, None, timeout)
        except BaseException as error:   # the client was ended (time limit, interruption): the container may stay
            left = remove_containers(label, client_ended=True)
            if left and isinstance(error, ToolError):
                raise ToolError(f"{error}; {left_containers_message(left)}") from error
            if left:
                error.add_note(left_containers_message(left))
            raise
        left = remove_containers(label, client_ended=False)
        if left:
            raise ToolError(left_containers_message(left))
        if completed.returncode in DOCKER_FAILURES:
            raise ToolError(f"JaCoCo를 부를 컨테이너를 띄우지 못했다 ({' '.join(completed.stderr.split())})")
        _require_script_success(completed.returncode, completed.stderr)


def require_mountable(path: Path) -> None:
    """Refuses a folder whose path would break the CSV value of `docker run --mount`."""
    if any(character in str(path) for character in UNMOUNTABLE_CHARACTERS):
        raise ToolError(f"쉼표, 큰따옴표, 줄바꿈이 든 폴더는 컨테이너에 붙일 수 없다: {path}")


def _job_arguments(jobs: list[list[int]]) -> list[str]:
    arguments = []
    for job in jobs:
        arguments += ["--", *map(str, job)]
    return arguments or ["--"]


def _require_script_success(status: int, stderr: str) -> None:
    if status == JAR_OR_JAVA_MISSING:
        raise ToolError(f"JaCoCo의 도구를 부를 수 없다: {JACOCO_JAR}나 java가 없다")
    if status == OUTPUT_TOO_LARGE:
        raise ToolError("JaCoCo가 결과 폴더에 256MiB보다 많이 썼다")
    if status == SIZE_UNKNOWN:
        raise ToolError("결과 폴더의 크기를 알 수 없다(du가 실패했거나 숫자가 아닌 것을 냈다)")
    if status != 0:
        raise ToolError(f"JaCoCo의 도구를 부르는 스크립트가 종료 코드 {status}로 끝났다: {' '.join(stderr.split())[:300]}")


def _run_process(argv: list[str], environment: dict[str, str] | None, timeout: float) -> subprocess.CompletedProcess:
    """Runs `argv` in its own session; any way out other than a normal end (time limit, Ctrl-C, SIGTERM)
    ends the whole group first."""
    with sigterm_raises():
        try:
            process = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                       stderr=subprocess.PIPE, env=environment, start_new_session=True,
                                       text=True, errors="replace")
        except OSError as error:
            raise ToolError(f"JaCoCo를 부를 프로세스를 시작하지 못했다: {error}") from error
        try:
            stdout, stderr = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired as error:
            _end_group(process)
            raise ToolError(f"JaCoCo의 작업이 예산 {timeout:g}초 안에 끝나지 않았다") from error
        except BaseException:
            _end_group(process)
            raise
    return subprocess.CompletedProcess(argv, process.returncode, stdout, stderr)


def _end_group(process: subprocess.Popen) -> None:
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except OSError:
        process.kill()
    process.wait()


def _read_inspection(output_folder: Path, exec_names: list[str], jobs: list[list[int]]) -> Inspection:
    entries: list[int | None] = []
    if exec_names and _read_status(output_folder / "info-all.ok", "execinfo") == 1:
        entries = list(_read_counts(output_folder / "info-all.counts"))
        if len(entries) != len(exec_names):
            raise ToolError(f"JaCoCo의 execinfo가 파일 {len(exec_names)}개에 구역 {len(entries)}개를 냈다")
    elif exec_names:
        for position in range(len(exec_names)):
            if _read_status(output_folder / f"info-{position}.rc", "execinfo") != 0:
                entries.append(None)
                continue
            counts = _read_counts(output_folder / f"info-{position}.counts")
            if len(counts) != 1:
                raise ToolError(f"JaCoCo의 execinfo가 파일 하나에 구역 {len(counts)}개를 냈다")
            entries.append(counts[0])
    lines: list[LineCounts | None] = []
    for number, members in enumerate(jobs):
        if all(entries[position] is None for position in members):
            lines.append(None)
            continue
        status = _read_status(output_folder / f"report-{number}.rc", "report")
        if status != 0:
            raise ToolError(f"JaCoCo의 report가 종료 코드 {status}로 끝났다: "
                            f"{_cause(_read_output(output_folder / f'report-{number}.log'))}")
        lines.append(_read_line_counts(output_folder / f"report-{number}.counts"))
    return Inspection(entries, lines)


def _cause(log: str) -> str:
    """What a failed `report` said, without its progress lines and stack frames, for one line of output."""
    said = [line.strip() for line in log.splitlines()
            if line.strip() and not line.startswith("[INFO]") and not line.lstrip().startswith(("at ", "... "))]
    text = " ".join(" ".join(said or log.splitlines()).split())[:600]
    text = "".join(character if character.isprintable() else repr(character)[1:-1] for character in text)
    if "different class with same name" in text:
        text += (" (한 클래스 폴더 안에 이름이 같고 내용이 다른 클래스가 있다. 서비스마다 클래스 폴더를 따로 "
                 "--classes에 준다)")
    return text


def _read_counts(path: Path) -> list[int]:
    """The class-line counts of a counts file the script wrote: `sections <n>`, then `<1..n> <count>` lines."""
    malformed = ToolError(f"JaCoCo의 execinfo 집계 파일을 읽을 수 없다: {path.name}")
    lines = _read_output(path, MAX_COUNTS_BYTES).splitlines()
    header = lines[0].split() if lines else []
    if len(header) != 2 or header[0] != "sections" or not NUMBER.fullmatch(header[1]):
        raise malformed
    counts = []
    for expected, line in enumerate(lines[1:], start=1):
        fields = line.split()
        if len(fields) != 2 or not all(NUMBER.fullmatch(field) for field in fields) or int(fields[0]) != expected:
            raise malformed
        counts.append(int(fields[1]))
    if len(counts) != int(header[1]):
        raise malformed
    return counts


def _read_status(path: Path, what: str) -> int:
    text = _read_output(path).strip()
    if not NUMBER.fullmatch(text):
        raise ToolError(f"JaCoCo의 {what} 결과를 읽을 수 없다: 종료 코드가 숫자가 아니다")
    return int(text)


def _read_output(path: Path, limit: int | None = None) -> str:
    """A file the tool script wrote: a regular file (not followed if it is a link), at most `limit` bytes
    (MAX_OUTPUT_BYTES unless given)."""
    limit = MAX_OUTPUT_BYTES if limit is None else limit
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(descriptor, "rb") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                raise ToolError(f"JaCoCo의 결과가 일반 파일이 아니다: {path.name}")
            content = handle.read(limit + 1)
    except OSError as error:
        raise ToolError(f"JaCoCo의 결과를 읽을 수 없다: {path.name}: {error.strerror}") from error
    if len(content) > limit:
        raise ToolError(f"JaCoCo의 결과가 {limit}바이트보다 커서 읽지 않는다: {path.name}")
    return content.decode("utf-8", errors="replace")


def _read_line_counts(path: Path) -> LineCounts:
    """The line counts a counts file of the script holds: `lines <missed> <covered>`; any deviation is an error."""
    fields = _read_output(path, MAX_COUNTS_BYTES).split()
    if fields == ["malformed", "header"]:
        raise ToolError("JaCoCo의 CSV 보고서를 읽을 수 없다: LINE_COVERED, LINE_MISSED 열이 없다")
    if fields == ["empty"]:
        raise ToolError("JaCoCo의 CSV 보고서가 비어 있다: 헤더 아래에 클래스가 한 줄도 없다 (클래스 폴더가 맞지 않다)")
    if fields == ["malformed", "row"]:
        raise ToolError("JaCoCo의 CSV 보고서를 읽을 수 없다: 줄 수가 숫자가 아니거나 열의 수가 다르다")
    if len(fields) != 3 or fields[0] != "lines" or not all(NUMBER.fullmatch(field) for field in fields[1:]):
        raise ToolError(f"JaCoCo의 줄 집계 파일을 읽을 수 없다: {path.name}")
    missed, covered = int(fields[1]), int(fields[2])
    if covered + missed == 0:
        raise ToolError("클래스 폴더에 줄 정보가 있는 클래스가 없어 줄 커버리지를 구할 수 없다 "
                        "(디버그 정보 없이 컴파일했거나 클래스 폴더가 맞지 않다)")
    return LineCounts(covered, missed)
