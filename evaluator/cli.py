"""Command-line entry point of bbtg-eval. The working folder is the root of the target repository."""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import traceback
from pathlib import Path

from evaluator import coverage, output
from evaluator.config import ConfigError, list_rules, load_config, options_in_force, pattern_rules
from evaluator.environment import in_container
from evaluator.errors import ToolError
from evaluator.findings import apply_ignores, apply_levels, exit_code_for
from evaluator.pattern_rules import run_patterns
from evaluator.procgroup import Terminated
from evaluator.runs import DOCKER_CHECK, evaluate_runs
from evaluator.selection import SelectionError, select
from evaluator.structure import RULES as STRUCTURE_RULES

DEFAULT_RULES_DIR = Path(__file__).resolve().parent / "rules"
DEFAULT_REPEATS = 3
DEFAULT_TIMEOUT_SECONDS = 1800
DEFAULT_COVERAGE_DIR = Path(".bbtg-eval/coverage")
COVERAGE_RULE = "coverage-per-test"
EVALUATING_MODES = ("format", "full")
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


class ArgumentsRejected(Exception):
    """argparse refused the arguments; the message is argparse's own error line."""


class Parser(argparse.ArgumentParser):
    """Raises ArgumentsRejected instead of exiting, so that the JSON result can still be written.

    Abbreviated options are refused (`--js` is not `--json`); subcommand parsers share this class.
    """

    def __init__(self, *args, **kwargs) -> None:
        kwargs.setdefault("allow_abbrev", False)
        super().__init__(*args, **kwargs)

    def error(self, message: str):
        self.print_usage(sys.stderr)
        raise ArgumentsRejected(f"{self.prog}: error: {message}")


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = Parser(prog="bbtg-eval")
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
        mode.add_argument("--json", type=Path, help="JSON 결과를 쓸 파일. -를 주면 표준 출력에 쓰고(그곳에는 JSON만 나온다), 요약은 표준 error로 간다")
    format_mode.add_argument("--command", help="돌리지 않는다. 병렬 실행 옵션을 읽는 데만 쓴다")
    full_mode.add_argument("--command", required=True, help="테스트를 돌리는 셸 명령 한 줄")
    full_mode.add_argument("--repeats", type=positive_int, default=DEFAULT_REPEATS)
    full_mode.add_argument("--timeout", type=positive_int, default=DEFAULT_TIMEOUT_SECONDS,
                           help="실행 하나의 시간 상한(초)")
    full_mode.add_argument("--fault", type=fault_setting, action="append", default=[],
                           help="결함 주입 <이름>=<값>. 여러 번 줄 수 있다")
    full_mode.add_argument("--coverage-dir", type=Path, help="기본은 작업 폴더 아래 .bbtg-eval/coverage")
    full_mode.add_argument("--classes", type=Path, action="extend", nargs="+", default=[],
                           help="대상의 클래스 폴더. 여러 개를 이어 적거나 여러 번 줄 수 있다")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    try:
        args = parse_args(argv)
    except SystemExit as exit_request:
        return exit_request.code if isinstance(exit_request.code, int) else 2
    except ArgumentsRejected as rejection:
        print(rejection, file=sys.stderr)
        return report_rejected_arguments(argv, str(rejection))
    try:
        if args.mode == "rules":
            return show_rules(args.rules)
        return evaluate(args)
    except (KeyboardInterrupt, Terminated) as interruption:
        return report_failure(args, _with_notes(f"평가가 중단되었다: {type(interruption).__name__}", interruption))
    except Exception as error:  # noqa: BLE001 - exit code 1 must mean "unmet" and nothing else
        if os.environ.get("BBTG_EVAL_DEBUG") == "1":
            traceback.print_exc(file=sys.stderr)
        return report_failure(args, _with_notes(f"평가 중 오류: {type(error).__name__}: {error}", error))


def _with_notes(problem: str, error: BaseException) -> str:
    """The problem with the notes the exception carries (e.g. a container the tool could not remove), in order."""
    notes = [str(note) for note in getattr(error, "__notes__", ())]
    return "; ".join([problem, *notes])


def show_rules(rules_dir: Path) -> int:
    try:
        infos = list_rules(rules_dir)
        options = options_in_force(load_config(rules_dir))
    except ConfigError as error:
        print(f"규칙 설정 오류: {error}", file=sys.stderr)
        return 2
    print(f"규칙 폴더: {rules_dir}")
    print("식별자\t종류\t수준\t설명")
    for info in infos:
        print(f"{info.id}\t{info.kind}\t{info.level}\t{info.description}")
    print("종류: pattern(패턴), structure(구조). 수준: block(차단), warn(경고), off(끔).")
    print("지금 쓰는 옵션 (끈 규칙은 적지 않는다. db-compare는 이 정규식에 맞는 조회와 단언만 알아본다):")
    levels = {info.id: info.level for info in infos}
    for rule_id, values in options.items():
        if levels.get(rule_id) == "off":
            continue
        rendered = "; ".join(f"{key}: {json.dumps(value, ensure_ascii=False)}" if isinstance(value, list)
                             else f"{key}: {value}" for key, value in values.items())
        print(f"{rule_id}\t옵션\t{rendered}")
    print(f"예외 주석: {IGNORE_COMMENT}")
    print("지적이 난 줄의 끝이나 바로 윗줄에 적는다. 메서드나 클래스에 대한 지적은 그 선언의 윗줄"
          "(애너테이션이 있으면 애너테이션들의 윗줄이나 사이)에, 파일 전체에 대한 지적은 클래스 선언 위에 적는다."
          " 이유가 없는 예외 주석은 받아들이지 않는다.")
    return 0


def evaluate(args: argparse.Namespace) -> int:
    """Format checks, then for `full` the runs; the exit code follows the contract's order here only."""
    config = None
    selection = None
    findings = []
    ignored = 0
    setup_problems: list[str] = []
    not_sure: list[str] = []
    runs = None
    coverage_block = None
    try:
        config = load_config(args.rules)
        selection = select(Path.cwd(), args.files, args.base)
    except (ConfigError, SelectionError) as error:
        setup_problems.append(str(error))
    if selection is not None and not selection.tests:
        setup_problems.append("넘겨진 파일 가운데 테스트 파일(JUnit 5의 테스트 표시가 있는 Java 파일)이 없다")
    if not setup_problems:
        findings, ignored, not_sure = check_format(args.rules, config, selection, args.command)
        not_sure += [f"끝까지 읽지 못한 파일이다: {java.path}: {java.unread_reason}"
                     for java in [*selection.tests, *selection.helpers] if java.unread_reason is not None]
        if args.mode == "full":
            runs, coverage_block, coverage_findings, coverage_ignored, full_problems = run_full(args, config, selection)
            findings = sorted([*findings, *coverage_findings], key=lambda finding: (finding.file, finding.line, finding.rule))
            ignored += coverage_ignored
            not_sure += full_problems
    if setup_problems or not_sure:
        exit_code = 2
    elif exit_code_for(findings) == 1 or (runs is not None and runs.unmet):
        exit_code = 1
    else:
        exit_code = 0
    result = output.build_result(
        mode=args.mode,
        exit_code=exit_code,
        environment=detect_environment(runs),
        selection=selection,
        config=config,
        findings=findings,
        problems=[*setup_problems, *not_sure, *(runs.unmet if runs else [])],
        ignored=ignored,
        runs=runs,
        coverage=coverage_block,
    )
    if args.json is not None:
        output.write_json(args.json, result)
    output.print_summary(result, args.json)
    return result["exit_code"]


def run_full(args: argparse.Namespace, config, selection) -> tuple:
    """The runs, the JSON coverage block (None when the rule is off or did not run), the coverage
    findings (levels and ignore comments applied), how many were ignored, and what cannot be evaluated.

    With the coverage rule on, JaCoCo and the class folders are checked before the command runs.
    """
    coverage_on = config.level_of(COVERAGE_RULE) != "off"
    tools = None
    if coverage_on:
        try:
            tools = coverage.prepare(config, args.classes, Path.cwd())
        except ToolError as error:
            return None, None, [], 0, [str(error)]
    coverage_root = (args.coverage_dir or DEFAULT_COVERAGE_DIR) if coverage_on else None
    runs = evaluate_runs(selection, Path.cwd(), args.command, args.repeats, args.timeout,
                         dict(args.fault), coverage_root)
    problems = list(runs.not_evaluated)
    if tools is None:
        return runs, None, [], 0, problems
    jacoco = tools
    try:
        found, block, coverage_problems = coverage.check(runs, selection, config, args.classes, jacoco)
    except ToolError as error:
        return runs, None, [], 0, [*problems, f"{COVERAGE_RULE}: {error}"]
    kept, ignored = settle(found, config, selection)
    return runs, block, kept, ignored, [*problems, *(f"{COVERAGE_RULE}: {problem}" for problem in coverage_problems)]


def check_format(rules_dir: Path, config, selection, command: str | None) -> tuple[list, int, list[str]]:
    """The findings of the format rules in report order, the number of ignored ones, and problems.

    A rule family or structure rule that cannot run adds a problem and leaves the findings of the others.
    Semgrep is not started when every pattern rule is off. `command` is never run; the structure rules
    only read it.
    """
    chosen = [*selection.tests, *selection.helpers]
    findings: list = []
    problems: list[str] = []
    try:
        if any(config.level_of(rule_id) != "off" for rule_id in pattern_rules(rules_dir)):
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
    kept, ignored = settle(findings, config, selection)
    return sorted(kept, key=lambda finding: (finding.file, finding.line, finding.rule)), ignored, problems


def settle(findings: list, config, selection) -> tuple[list, int]:
    """The findings with the configured levels and without those an ignore comment covers, and the number ignored."""
    chosen = [*selection.tests, *selection.helpers]
    return apply_ignores(apply_levels(findings, config), {java.path: java.line_comments for java in chosen})


def report_failure(args: argparse.Namespace, problem: str) -> int:
    """A failure that escaped evaluation means the tests were not evaluated: exit code 2, never 1."""
    if args.mode == "rules":
        print(problem, file=sys.stderr)
        return 2
    return write_not_evaluated(args.mode, args.json, problem)


def report_rejected_arguments(argv: list[str], problem: str) -> int:
    """Rejected arguments are exit code 2; the JSON result is written when `--json <file>` is in argv."""
    mode = argv[0] if argv and argv[0] in EVALUATING_MODES else None
    json_path = next((Path(value) for flag, value in zip(argv, argv[1:]) if flag == "--json"), None)
    json_path = next((Path(arg.split("=", 1)[1]) for arg in argv if arg.startswith("--json=")), json_path)
    if mode is None or json_path is None:
        return 2
    return write_not_evaluated(mode, json_path, problem, show_summary=False)


def write_not_evaluated(mode: str, json_path: Path | None, problem: str, show_summary: bool = True) -> int:
    result = output.build_result(mode=mode, exit_code=2, environment=detect_environment(),
                                 selection=None, config=None, findings=[], problems=[problem])
    if show_summary:
        output.print_summary(result, json_path)
    if json_path is not None:
        try:
            output.write_json(json_path, result)
        except OSError as json_error:
            print(f"JSON 결과를 쓰지 못했다: {json_error}", file=sys.stderr)
    return 2


def detect_environment(runs=None) -> dict:
    """`docker` says whether Docker was usable: after runs, whether the leftover check could be made."""
    skipped_checks = list(runs.skipped_checks) if runs else []
    docker = shutil.which("docker") is not None
    if runs and runs.runs:
        docker = DOCKER_CHECK not in skipped_checks
    container = runs.in_container if runs else in_container()
    return {"in_container": container, "docker": docker, "skipped_checks": skipped_checks}


if __name__ == "__main__":
    sys.exit(main())
