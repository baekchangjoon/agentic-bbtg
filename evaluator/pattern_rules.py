"""Pattern rules: Semgrep rule files in `<rules folder>/patterns`, run over the selected Java files."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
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


def run_patterns(rules_dir: Path, files: list[Path], cwd: Path) -> list[Finding]:
    """Findings of the pattern rules; paths in `files` are relative to `cwd` (or absolute inside it).

    The repository is untrusted, so Semgrep gets the files as explicit absolute targets and runs
    in an empty folder: nothing the repository holds (`.semgrepignore`, `.semgrep/`, `.gitignore`,
    `nosemgrep` comments) can change what is scanned or reported. Afterwards every selected file
    must appear among the scanned files, or the run is not trusted.
    """
    if not files:
        return []
    root = cwd.resolve()
    selected = {(root / file).resolve(): _relative(root, root / file) for file in files}
    known_rules = set(pattern_rules(rules_dir))
    report = _run_semgrep(rules_dir / PATTERNS_DIR, sorted(selected))
    _require_trustworthy(report, selected)
    found: set[Finding] = set()
    for result in report.get("results", []):
        rule = _bare_rule_id(result["check_id"], known_rules)
        relative = selected.get(Path(result["path"]).resolve())
        if relative is None:
            raise ToolError(f"Semgrep가 고르지 않은 파일의 지적을 냈다: {result['path']}")
        found.add(Finding(rule=rule, level=DEFAULT_LEVEL, file=relative, line=result["start"]["line"],
                          message=" ".join(str(result["extra"]["message"]).split())))
    return sorted(found, key=lambda finding: (finding.file, finding.line, finding.rule))


def _relative(root: Path, path: Path) -> str:
    return Path(os.path.normpath(path)).relative_to(root).as_posix()


def _run_semgrep(patterns_dir: Path, targets: list[Path]) -> dict:
    command = [*semgrep_command(), *SEMGREP_OPTIONS, "--config", str(patterns_dir), *map(str, targets)]
    environment = {**os.environ, **SEMGREP_ENVIRONMENT}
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


def _require_trustworthy(report: dict, selected: dict[Path, str]) -> None:
    errors = report.get("errors") or []
    if errors:
        details = "; ".join(" ".join(str(error.get("message", error)).split())[:200]
                            for error in errors[:MAX_NAMED_FILES])
        raise ToolError(f"Semgrep가 규칙이나 파일을 처리하지 못했다({len(errors)}건): {details}")
    scanned = {Path(path).resolve() for path in report.get("paths", {}).get("scanned", [])}
    missing = sorted(relative for real, relative in selected.items() if real not in scanned)
    if missing:
        raise ToolError(f"Semgrep가 다음 파일을 검사하지 않았다: {', '.join(missing[:MAX_NAMED_FILES])}"
                        + (f" 외 {len(missing) - MAX_NAMED_FILES}개" if len(missing) > MAX_NAMED_FILES else ""))


def _bare_rule_id(check_id: str, known_rules: set[str]) -> str:
    """Semgrep prefixes ids with the rule file's path; the id itself is the last dot-separated part."""
    rule = check_id.rsplit(".", 1)[-1]
    if rule not in known_rules:
        raise ToolError(f"Semgrep가 모르는 규칙의 지적을 냈다: {check_id}")
    return rule
