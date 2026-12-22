"""Command-line entry point of bbtg-eval. The working folder is the root of the target repository."""
from __future__ import annotations

import argparse
import os
import shutil
import sys
import traceback
from pathlib import Path

from evaluator import output
from evaluator.config import ConfigError, list_rules, load_config
from evaluator.environment import in_container
from evaluator.errors import ToolError
from evaluator.findings import apply_ignores, apply_levels, exit_code_for
from evaluator.pattern_rules import run_patterns
from evaluator.selection import SelectionError, select
from evaluator.structure import RULES as STRUCTURE_RULES

DEFAULT_RULES_DIR = Path(__file__).resolve().parent / "rules"
DEFAULT_REPEATS = 3
DEFAULT_TIMEOUT_SECONDS = 1800
IGNORE_COMMENT = "// bbtg-eval:ignore <식별자> <이유>"


def positive_int(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError(f"1 이상이어야 한다: {value}")
    return number


def fault_setting(value: str) -> tuple[str, str]:
    name, separator, setting = value.partition("=")
    if not separator or not name:
        raise argparse.ArgumentTypeError(f"<이름>=<값> 형식이어야 한다: {value}")
    return name, setting


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="bbtg-eval")
    commands = parser.add_subparsers(dest="mode", required=True)

    rules = commands.add_parser("rules", help="규칙의 목록과 지금의 수준을 보인다")
    rules.add_argument("--rules", type=Path, default=DEFAULT_RULES_DIR, help="규칙 폴더")

    format_mode = commands.add_parser("format", help="형식만 평가한다")
    full_mode = commands.add_parser("full", help="형식과 유효성을 평가한다")
    for mode in (format_mode, full_mode):
        chooser = mode.add_mutually_exclusive_group()
        chooser.add_argument("--files", nargs="+", help="평가할 파일의 경로나 패턴")
        chooser.add_argument("--base", help="이 커밋과 작업 폴더를 견주어 바뀐 Java 파일을 고른다")
        mode.add_argument("--rules", type=Path, default=DEFAULT_RULES_DIR, help="규칙 폴더")
        mode.add_argument("--json", type=Path, help="JSON 결과를 쓸 파일")
    format_mode.add_argument("--command", help="돌리지 않는다. 병렬 실행 옵션을 읽는 데만 쓴다")
    full_mode.add_argument("--command", required=True, help="테스트를 돌리는 셸 명령 한 줄")
    full_mode.add_argument("--repeats", type=positive_int, default=DEFAULT_REPEATS)
    full_mode.add_argument("--timeout", type=positive_int, default=DEFAULT_TIMEOUT_SECONDS,
                           help="실행 하나의 시간 상한(초)")
    full_mode.add_argument("--fault", type=fault_setting, action="append", default=[],
                           help="결함 주입 <이름>=<값>. 여러 번 줄 수 있다")
    full_mode.add_argument("--coverage-dir", type=Path, help="기본은 작업 폴더 아래 .bbtg-eval/coverage")
    full_mode.add_argument("--classes", type=Path, nargs="+", default=[], help="대상의 클래스 폴더")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    try:
        args = parse_args(sys.argv[1:] if argv is None else argv)
    except SystemExit as exit_request:
        return exit_request.code if isinstance(exit_request.code, int) else 2
    try:
        if args.mode == "rules":
            return show_rules(args.rules)
        return evaluate(args)
    except Exception as error:  # noqa: BLE001 - exit code 1 must mean "unmet" and nothing else
        if os.environ.get("BBTG_EVAL_DEBUG") == "1":
            traceback.print_exc(file=sys.stderr)
        return report_failure(args, error)


def show_rules(rules_dir: Path) -> int:
    try:
        infos = list_rules(rules_dir)
    except ConfigError as error:
        print(f"규칙 설정 오류: {error}", file=sys.stderr)
        return 2
    print(f"규칙 폴더: {rules_dir}")
    print("식별자\t종류\t수준\t설명")
    for info in infos:
        print(f"{info.id}\t{info.kind}\t{info.level}\t{info.description}")
    print("종류: pattern(패턴), structure(구조). 수준: block(차단), warn(경고), off(끔).")
    print(f"예외 주석: {IGNORE_COMMENT}")
    print("지적이 난 줄의 끝이나 바로 윗줄에 적는다. 메서드나 클래스에 대한 지적은 그 선언의 윗줄"
          "(애너테이션이 있으면 애너테이션들의 윗줄이나 사이)에, 파일 전체에 대한 지적은 클래스 선언 위에 적는다."
          " 이유가 없는 예외 주석은 받아들이지 않는다.")
    return 0


def evaluate(args: argparse.Namespace) -> int:
    config = None
    selection = None
    findings = []
    ignored = 0
    problems: list[str] = []
    try:
        config = load_config(args.rules)
        selection = select(Path.cwd(), args.files, args.base)
    except (ConfigError, SelectionError) as error:
        problems.append(str(error))
    if selection is not None and not selection.tests:
        problems.append("넘겨진 파일 가운데 테스트 파일(JUnit 5의 테스트 표시가 있는 Java 파일)이 없다")
    if not problems:
        findings, ignored, format_problems = check_format(args.rules, config, selection, args.command)
        problems += format_problems
        problems += [f"끝까지 읽지 못한 파일이다: {java.path}: {java.unread_reason}"
                     for java in [*selection.tests, *selection.helpers] if java.unread_reason is not None]
    exit_code = 2 if problems else exit_code_for(findings)
    result = output.build_result(
        mode=args.mode,
        exit_code=exit_code,
        environment=detect_environment(),
        selection=selection,
        config=config,
        findings=findings,
        problems=problems,
        ignored=ignored,
    )
    if args.json is not None:
        output.write_json(args.json, result)
    print(output.render_summary(result))
    return result["exit_code"]


def check_format(rules_dir: Path, config, selection, command: str | None) -> tuple[list, int, list[str]]:
    """The findings of the format rules in report order, the number of ignored ones, and problems.

    A rule family or structure rule that cannot run adds a problem and leaves the findings of the others.
    `command` is never run; the structure rules only read it.
    """
    chosen = [*selection.tests, *selection.helpers]
    findings: list = []
    problems: list[str] = []
    try:
        pattern_result = run_patterns(rules_dir, [Path(java.path) for java in chosen], Path.cwd())
        findings += pattern_result.findings
        problems += pattern_result.problems
    except ToolError as error:
        problems.append(str(error))
    for rule_id, (_description, check) in STRUCTURE_RULES.items():
        if check is None or config.level_of(rule_id) == "off":
            continue
        try:
            findings += check(selection, Path.cwd(), config, command)
        except ToolError as error:
            problems.append(f"{rule_id}: {error}")
    kept, ignored = apply_ignores(apply_levels(findings, config), {java.path: java.line_comments for java in chosen})
    return sorted(kept, key=lambda finding: (finding.file, finding.line, finding.rule)), ignored, problems


def report_failure(args: argparse.Namespace, error: Exception) -> int:
    """A failure that escaped evaluation means the tests were not evaluated: exit code 2, never 1."""
    problem = f"평가 중 오류: {type(error).__name__}: {error}"
    if args.mode == "rules":
        print(problem, file=sys.stderr)
        return 2
    result = output.build_result(mode=args.mode, exit_code=2, environment=detect_environment(),
                                 selection=None, config=None, findings=[], problems=[problem])
    print(output.render_summary(result))
    if args.json is not None:
        try:
            output.write_json(args.json, result)
        except OSError as json_error:
            print(f"JSON 결과를 쓰지 못했다: {json_error}", file=sys.stderr)
    return 2


def detect_environment() -> dict:
    return {
        "in_container": in_container(),
        "docker": shutil.which("docker") is not None,
        "skipped_checks": [],
    }


if __name__ == "__main__":
    sys.exit(main())
