"""Pattern rules: Semgrep rule files in `<rules folder>/patterns`, run over the selected Java files."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

from evaluator.config import PATTERNS_DIR, pattern_rules
from evaluator.errors import ToolError
from evaluator.findings import Finding

SEMGREP_VERSION = "1.189.0"
SEMGREP_ENVIRONMENT_VARIABLE = "BBTG_EVAL_SEMGREP"
SANDBOX_SEMGREP = Path("/opt/semgrep/bin/semgrep")
SEMGREP_TIMEOUT_SECONDS = 600
SEMGREP_OPTIONS = ("scan", "--json", "--quiet", "--metrics=off", "--disable-version-check",
                   "--disable-nosem", "--no-git-ignore")
"""`--disable-nosem`: only a `bbtg-eval:ignore` comment with a reason may suppress a finding."""
SEMGREP_ENVIRONMENT = {"SEMGREP_SEND_METRICS": "off", "SEMGREP_ENABLE_VERSION_CHECK": "0"}
DEFAULT_LEVEL = "block"
"""The level a finding has until the rule configuration is applied."""
MAX_NAMED_FILES = 5


def semgrep_command() -> list[str]:
    explicit = os.environ.get(SEMGREP_ENVIRONMENT_VARIABLE)
    if explicit:
        return [explicit]
    if SANDBOX_SEMGREP.exists():
        return [str(SANDBOX_SEMGREP)]
    if shutil.which("uv"):
        return ["uv", "tool", "run", "--quiet", "--from", f"semgrep=={SEMGREP_VERSION}", "semgrep"]
    found = shutil.which("semgrep")
    if found:
        return [found]
    raise ToolError("Semgrep를 찾을 수 없다. 환경 변수 BBTG_EVAL_SEMGREP에 실행 파일의 경로를 주거나 "
                    f"uv나 semgrep=={SEMGREP_VERSION}을 PATH에 둔다")


@dataclass(frozen=True)
class PatternResult:
    findings: list[Finding]
    problems: list[str]
    """Why the run is not trustworthy for some files; the findings are still those Semgrep reported."""


def run_patterns(rules_dir: Path, files: list[Path], cwd: Path) -> PatternResult:
    """Findings of the pattern rules; paths in `files` are relative to `cwd` (or absolute inside it).

    The repository is untrusted, so Semgrep gets the files as explicit absolute targets and runs
    in an empty folder: nothing the repository holds (`.semgrepignore`, `.semgrep/`, `.gitignore`,
    `nosemgrep` comments) can change what is scanned or reported. Afterwards every selected file
    must appear among the scanned files and Semgrep must report no error; otherwise the result
    carries problems (the verdict is then "not evaluated") next to the findings that were made.
    Raises ToolError when nothing usable came back: Semgrep missing, not startable, or its output
    not understood.
    """
    if not files:
        return PatternResult([], [])
    root = cwd.resolve()
    selected = {(root / file).resolve(): _relative(root, root / file) for file in files}
    known_rules = set(pattern_rules(rules_dir))
    report = _run_semgrep(rules_dir / PATTERNS_DIR, sorted(selected))
    results, errors, scanned = _read_report(report)
    found: set[Finding] = set()
    for result in results:
        relative = selected.get(Path(result["path"]).resolve())
        if relative is None:
            raise ToolError(f"Semgrep가 고르지 않은 파일의 지적을 냈다: {result['path']}")
        found.add(Finding(rule=_bare_rule_id(result["check_id"], known_rules), level=DEFAULT_LEVEL,
                          file=relative, line=result["line"], message=result["message"]))
    findings = sorted(found, key=lambda finding: (finding.file, finding.line, finding.rule))
    return PatternResult(findings, _problems(errors, scanned, selected))


def _problems(errors: list[str], scanned: set[Path], selected: dict[Path, str]) -> list[str]:
    problems = []
    if errors:
        details = "; ".join(errors[:MAX_NAMED_FILES])
        problems.append(f"Semgrep가 규칙이나 파일을 처리하지 못했다({len(errors)}건): {details}")
    missing = sorted(relative for real, relative in selected.items() if real not in scanned)
    if missing:
        problems.append(f"Semgrep가 다음 파일을 검사하지 않았다: {', '.join(missing[:MAX_NAMED_FILES])}"
                        + (f" 외 {len(missing) - MAX_NAMED_FILES}개" if len(missing) > MAX_NAMED_FILES else ""))
    return problems


def _read_report(report: dict) -> tuple[list[dict], list[str], set[Path]]:
    """The results (path, check_id, line, message), error texts and scanned paths of Semgrep's JSON.

    This is the one place that reads the shape of Semgrep's output; a mismatch is a ToolError.
    """
    try:
        results = [{"path": str(result["path"]), "check_id": str(result["check_id"]),
                    "line": _line_number(result["start"]["line"]),
                    "message": " ".join(str(result["extra"]["message"]).split())}
                   for result in _list_of(report["results"])]
        errors = [_error_text(error) for error in _list_of(report["errors"])]
        scanned = {Path(str(path)).resolve() for path in _list_of(report["paths"]["scanned"])}
    except (KeyError, TypeError, AttributeError, ValueError, OSError, RuntimeError) as error:
        raise ToolError(f"Semgrep의 출력을 이해하지 못했다: {type(error).__name__}: {error}") from error
    return results, errors, scanned


def _list_of(value: object) -> list:
    if not isinstance(value, list):
        raise TypeError(f"목록이어야 한다: {type(value).__name__}")
    return value


def _line_number(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"줄 번호가 아니다: {value!r}")
    return value


def _error_text(error: object) -> str:
    if not isinstance(error, dict):
        return " ".join(str(error).split())[:200]
    where = f"{error['path']}: " if isinstance(error.get("path"), str) else ""
    return (where + " ".join(str(error.get("message", error)).split()))[:300]


def _relative(root: Path, path: Path) -> str:
    return Path(os.path.normpath(path)).relative_to(root).as_posix()


def _run_semgrep(patterns_dir: Path, targets: list[Path]) -> dict:
    command = [*semgrep_command(), *SEMGREP_OPTIONS, "--config", str(patterns_dir), *map(str, targets)]
    # Semgrep is a Python program: nothing in the caller's PYTHON* variables may reach it.
    inherited = {name: value for name, value in os.environ.items() if not name.startswith("PYTHON")}
    environment = {**inherited, **SEMGREP_ENVIRONMENT}
    try:
        with tempfile.TemporaryDirectory(prefix="bbtg-eval-semgrep-") as empty_folder:
            completed = subprocess.run(command, cwd=empty_folder, env=environment, capture_output=True,
                                       text=True, timeout=SEMGREP_TIMEOUT_SECONDS)
    except (OSError, subprocess.SubprocessError) as error:
        raise ToolError(f"Semgrep를 돌리지 못했다: {error}") from error
    try:
        report = json.loads(completed.stdout)
    except ValueError as error:
        detail = completed.stderr.strip()[-500:]
        raise ToolError(f"Semgrep의 출력을 읽을 수 없다(종료 코드 {completed.returncode}): {detail}") from error
    if not isinstance(report, dict):
        raise ToolError("Semgrep의 출력이 JSON 객체가 아니다")
    return report


def _bare_rule_id(check_id: str, known_rules: set[str]) -> str:
    """Semgrep prefixes ids with the rule file's path; the id itself is the last dot-separated part."""
    rule = check_id.rsplit(".", 1)[-1]
    if rule not in known_rules:
        raise ToolError(f"Semgrep가 모르는 규칙의 지적을 냈다: {check_id}")
    return rule
