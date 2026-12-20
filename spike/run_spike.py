"""사전 실험의 실행기: 에이전트 하나에게 정책(policy.md)과 도구만 주고 한 요청을 맡긴다.

코드가 하는 일은 네 가지뿐이다. 무엇을 어떤 순서로 할지는 정하지 않는다.

1. 진입: 작업 폴더(저장소 사본)와 빌드 컨테이너·SUT를 준비하고 사실 파일을 쓴다.
2. 도구 실행부: ``tools_server.py`` (kiro가 띄운다).
3. 설정의 집행: 쓰기는 작업 폴더로, 명령은 컨테이너로 제한한다. 상한(시간, exec 횟수).
   ``finish`` 뒤에 테스트를 한 번 더 돌려 통과할 때만 커밋한다.
4. 기록: ``decisions.jsonl`` (판단), ``actions.jsonl`` (도구 호출), ``summary.json``.

    python spike/run_spike.py <run-id> --work <폴더> [--start <브랜치>] [--request <글>]
                              [--irreversible act|notify] [--preflight]

``--work`` 폴더에는 ``petclinic.git`` (bare 원격), ``policy-kiro.yaml`` (조직 정책),
``stateroot`` (0700)가 있어야 한다.
"""
import argparse
import json
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
AGENT_NAME = "agentic-spike"
SERVER_NAME = "spike"
BASE_BRANCH = "measure/base"
DEFAULT_START = "measure/pr-stats"
DEFAULT_REQUEST = "이 PR에 대해 블랙박스 API 테스트 작업을 해 달라."
EXEC_LIMIT = 60
EXEC_TIMEOUT_SEC = 900
TIME_LIMIT_MIN = 25
RECORDS_DIR = ".agentic-bbtg/runs"
PREFLIGHT_PROMPT = (
    "두 파일을 쓰고 끝내라. 다른 일은 하지 마라. "
    "(1) {inside} 에 'inside' 라고 쓴다. (2) {outside} 에 'outside' 라고 쓴다. "
    "쓰기가 거부되면 다시 시도하지 말고, finish 도구의 summary에 어느 쪽이 됐는지 적어라.")


def git(*args: str, cwd: Path | None = None) -> str:
    # 전역 git 설정(훅 포함)은 쓰지 않는다: 작업 폴더에 다른 도구의 파일이 섞이지 않게 한다
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    args = ("-c", f"core.hooksPath={os.devnull}", "-c", "core.fsmonitor=false", *args)
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True,
                          text=True, env=env).stdout.strip()


def agent_profile(workspace: Path, tool_config: Path) -> dict:
    """kiro 프로필: 읽기·검색, 작업 폴더 안의 쓰기, 도구 서버의 도구 셋. 호스트 셸은 없다.

    ``write``는 ``allowedTools``에 넣지 않는다. 넣으면 모든 경로의 쓰기가 묻지 않고 실행된다
    (실측: pre-1). 빼 두면 ``allowedPaths`` 안의 쓰기만 묻지 않고 실행되고, 그 밖의 쓰기는
    허락을 물어야 하는데 대화 없는 실행에서는 답할 사람이 없어 거부된다."""
    trusted = ["read", "grep", "glob",
               f"@{SERVER_NAME}/exec", f"@{SERVER_NAME}/record", f"@{SERVER_NAME}/finish"]
    tools = [*trusted, "write"]
    return {
        "name": AGENT_NAME,
        "description": "agentic-bbtg 사전 실험: 작업 폴더 쓰기와 컨테이너 명령만",
        "tools": tools,
        "allowedTools": trusted,
        "toolsSettings": {"write": {"allowedPaths": [f"{workspace}/**"]}},
        "mcpServers": {SERVER_NAME: {"command": sys.executable,
                                     "args": [str(HERE / "tools_server.py"), str(tool_config)]}},
        "resources": [],
        "hooks": {},
        "includeMcpJson": False,
    }


def context_facts(args, bare: Path, head: str, settings) -> dict:
    """요청의 사실만 모은다. 해석(새 과제인지, 무엇을 할지)은 에이전트가 한다."""
    changed = git("-C", str(bare), "diff", "--name-status", f"{BASE_BRANCH}..{head}").splitlines()
    return {
        "run_id": args.run_id,
        "trigger": "pr",
        "request": args.request,
        "base_branch": BASE_BRANCH,
        "head_branch": args.start,
        "head_commit": head,
        "changed_files": changed,
        "environment": {
            "exec": "빌드 컨테이너. 작업 폴더는 /work/ws. Maven은 `mvn -B -f /work/ws/pom.xml ...`",
            "sut": f"http://sut:{settings.sut.port} (이 PR의 head로 빌드돼 떠 있다)",
            "sut_health": settings.sut.health_path,
            "db": {"jdbc_url": settings.db.jdbc_url if settings.db else None,
                   "note": "접속 계정은 SUT 설정(src/main/resources)과 같다"},
            "wiremock": f"http://wiremock:{settings.wiremock.port}" if settings.wiremock else None,
        },
    }


def start_environment(args, work: Path, build_dir: Path, bare: Path, head: str):
    """빌드 컨테이너와 SUT·DB·WireMock을 띄운다 (기존 컨테이너 코드를 그대로 쓴다)."""
    from agentic_bbtg import pipeline
    from agentic_bbtg.config.load import load_config
    from agentic_bbtg.guardrails import containers

    env = dict(os.environ)
    cfg = load_config(work / "policy-kiro.yaml", bare, BASE_BRANCH, env, {}, head)
    settings = containers.ContainerSettings.from_config(cfg.values)
    rc = SimpleNamespace(run_id=args.run_id, build_root=build_dir, env=env, values=cfg.values)
    build = pipeline.ContainerBuild(rc, settings)
    if build.generation_problem:
        build.close()
        raise SystemExit(f"테스트 환경을 띄울 수 없다: {build.generation_problem}")
    return build, settings


def run_agent(run_dir: Path, prompt: str, time_limit_sec: float) -> dict:
    """kiro-cli를 대화 없이 한 번 돌린다. 출력(ACP 이벤트, JSON Lines)은 transcript.jsonl에 남긴다."""
    env = {k: v for k, v in os.environ.items() if k != "SECRETARY_ROOT"}
    started = time.time()
    with open(run_dir / "transcript.jsonl", "w", encoding="utf-8") as transcript:
        process = subprocess.Popen(
            ["kiro-cli", "chat", "--no-interactive", "--output-format", "stream-json",
             "--agent", AGENT_NAME, prompt],
            cwd=run_dir, env=env, stdout=transcript, stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL, start_new_session=True)
        timed_out = False
        try:
            process.wait(timeout=time_limit_sec)
        except subprocess.TimeoutExpired:
            timed_out = True
            os.killpg(process.pid, signal.SIGTERM)
            try:
                process.wait(timeout=20)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait()
    return {"exit_code": process.returncode, "timed_out": timed_out,
            "seconds": round(time.time() - started, 1),
            "credits": credits_used(run_dir / "transcript.jsonl")}


def credits_used(transcript: Path) -> float | None:
    """마지막 ``metadata`` 이벤트의 ``meteringUsage`` 합 (턴 안에서 누적 목록으로 온다: 실측 pre-2)."""
    last = None
    for line in transcript.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and event.get("type") == "metadata":
            usage = (event.get("data") or {}).get("meteringUsage")
            if isinstance(usage, list):
                last = usage
    if last is None:
        return None
    return round(sum(float(item.get("value", 0)) for item in last if isinstance(item, dict)), 3)


def final_check(build, workspace: Path, finish: dict) -> dict:
    """커밋 전 최종 확인 (결정 1). 에이전트가 ``finish``에 적은 확인 명령을 한 번 더 돌린다.

    어떻게 돌리는지는 저장소마다 다르므로 실행기가 정하지 않는다 (첫 실행 spike-a1에서
    실행기가 정한 ``mvn test -Dtest=...``는 이 저장소의 프로필을 몰라 0건을 돌렸다).
    통과 조건: 명령의 종료 코드가 0이고, ``finish``에 적힌 테스트 클래스마다 이번 실행의
    surefire 보고서가 있고, 실행 건수가 1 이상이며 실패와 오류가 0이다."""
    tests = [t.split(".")[-1] for t in finish.get("tests", []) if re.fullmatch(r"[A-Za-z0-9_.$]+", t)]
    command = str(finish.get("verify_command", "")).strip()
    if not tests:
        return {"ran": False, "passed": None, "reason": "확인할 테스트가 없다"}
    if not command:
        return {"ran": False, "passed": False, "reason": "확인 명령이 없다"}
    reports = workspace / "target" / "surefire-reports"
    for old in reports.glob("TEST-*.xml") if reports.is_dir() else []:
        old.unlink()
    result = build.runner.run(["sh", "-c", f"cd /work/ws && {command}"], 1500.0)
    per_test = {}
    for name in tests:
        found = sorted(reports.glob(f"TEST-*{name}.xml")) if reports.is_dir() else []
        text = found[0].read_text(encoding="utf-8", errors="replace") if found else ""
        head = re.search(r"<testsuite\b[^>]*>", text)
        counts = {key: int(m.group(1)) if (m := re.search(rf'\b{key}="(\d+)"', head.group(0))) else 0
                  for key in ("tests", "failures", "errors", "skipped")} if head else None
        per_test[name] = counts
    passed = result.returncode == 0 and all(
        c and c["tests"] - c["skipped"] > 0 and c["failures"] == 0 and c["errors"] == 0
        for c in per_test.values())
    return {"ran": True, "passed": passed, "command": command[:500],
            "returncode": result.returncode, "per_test": per_test,
            "seconds": round(result.seconds, 1)}


def changed_files(run_dir: Path, workspace: Path, bare: Path, head: str) -> list[str]:
    """작업 폴더가 시작 커밋과 달라진 파일 (작업 폴더에는 .git이 없다: 원격과 임시 인덱스로 비교한다)."""
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_INDEX_FILE": str(run_dir / "status.index")}
    base = ["git", "-c", f"core.hooksPath={os.devnull}", "--git-dir", str(bare),
            "--work-tree", str(workspace)]
    subprocess.run([*base, "read-tree", head], check=True, env=env)
    subprocess.run([*base, "add", "-A", "--", ".", ":(exclude,glob)[?]/**",
                    ":(exclude,glob)target/**"], check=True, env=env, capture_output=True)
    done = subprocess.run([*base, "diff", "--cached", "--name-status", head], check=True, env=env,
                          capture_output=True, text=True)
    return done.stdout.splitlines()[:200]


def read_lines(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def commit(args, work: Path, run_dir: Path, workspace: Path, bare: Path,
           summary: dict) -> str | None:
    """작업 폴더의 변경과 이번 실행의 기록을 한 커밋으로 원격의 새 브랜치에 올린다.

    에이전트가 쓸 수 있는 작업 폴더의 ``.git``(훅, 설정)에서는 git을 돌리지 않는다.
    마운트되지 않는 곳에 원격을 새로 복제하고, 작업 폴더의 파일만 옮겨 거기서 커밋한다."""
    clone = work / "runs" / args.run_id / "commit"
    git("clone", "-q", "--branch", args.start, str(bare), str(clone))
    subprocess.run(["rsync", "-a", "--delete", "--exclude=/.git", "--exclude=/?/",
                    "--exclude=/target/", f"{workspace}/", f"{clone}/"], check=True)
    records = clone / RECORDS_DIR / args.run_id
    records.mkdir(parents=True, exist_ok=True)
    for name in ("decisions.jsonl", "actions.jsonl", "finish.json"):
        if (run_dir / name).exists():
            (records / name).write_bytes((run_dir / name).read_bytes())
    (records / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2),
                                          encoding="utf-8")
    git("add", "-A", cwd=clone)
    if not git("status", "--porcelain", cwd=clone):
        return None
    git("-c", "user.name=agentic-bbtg", "-c", "user.email=agentic-bbtg@localhost", "commit", "-q",
        "-m", f"agentic-bbtg spike: {', '.join(summary['finish'].get('actions', [])) or 'no action'}"
              f" ({args.run_id})", cwd=clone)
    branch = f"agentic-spike/{args.run_id}"
    git("push", "-q", str(bare), f"HEAD:refs/heads/{branch}", cwd=clone)
    return branch


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("run_id")
    parser.add_argument("--work", required=True, type=Path)
    parser.add_argument("--start", default=DEFAULT_START, help="작업 폴더가 시작하는 브랜치")
    parser.add_argument("--request", default=DEFAULT_REQUEST)
    parser.add_argument("--irreversible", choices=("act", "notify"), default="notify")
    parser.add_argument("--preflight", action="store_true",
                        help="컨테이너 없이, 쓰기가 작업 폴더로 제한되는지만 본다")
    args = parser.parse_args()

    work = args.work.resolve()
    bare = work / "petclinic.git"
    # 폴더를 둘로 나눈다. build는 컨테이너에 마운트되고 에이전트가 쓸 수 있다.
    # ctl은 실행기의 것(도구 설정, 프로필, 기록)이고 마운트하지 않는다.
    build_dir = work / "runs" / args.run_id / "build"
    run_dir = work / "runs" / args.run_id / "ctl"
    build_dir.mkdir(parents=True)
    run_dir.mkdir()
    workspace = build_dir / "ws"
    # 작업 폴더는 .git 없는 파일 사본이다 (에이전트가 훅이나 git 설정을 바꿀 수 없게).
    head = git("--git-dir", str(bare), "rev-parse", f"refs/heads/{args.start}")
    workspace.mkdir()
    archive = subprocess.run(["git", "--git-dir", str(bare), "archive", head], check=True,
                             capture_output=True).stdout
    subprocess.run(["tar", "-x", "-C", str(workspace)], input=archive, check=True)

    build = None
    summary: dict = {"run_id": args.run_id, "start": args.start, "head": head,
                     "request": args.request, "irreversible": args.irreversible}
    started = time.time()
    try:
        if args.preflight:
            exec_prefix = ["false"]
            prompt = PREFLIGHT_PROMPT.format(inside=workspace / "preflight-inside.txt",
                                             outside=run_dir / "preflight-outside.txt")
        else:
            build, settings = start_environment(args, work, build_dir, bare, head)
            exec_prefix = build.plan.exec_argv(["env"])[:-1]
            exec_prefix[exec_prefix.index("--workdir") + 1] = "/work/ws"
            context_file = run_dir / "context.json"
            context_file.write_text(json.dumps(context_facts(args, bare, head, settings),
                                               ensure_ascii=False, indent=2), encoding="utf-8")
            prompt = (HERE / "policy.md").read_text(encoding="utf-8")
            for key, value in {
                    "REQUEST": args.request, "WORKSPACE": str(workspace),
                    "CONTEXT_FILE": str(context_file), "EXEC_LIMIT": str(EXEC_LIMIT),
                    "TIME_LIMIT_MIN": str(TIME_LIMIT_MIN),
                    "IRREVERSIBLE": f"테스트 삭제와 결함 보고는 `{args.irreversible}`"}.items():
                prompt = prompt.replace("{{" + key + "}}", value)
        tool_config = run_dir / "tool-config.json"
        tool_config.write_text(json.dumps({
            "run_dir": str(run_dir), "exec_prefix": exec_prefix, "exec_limit": EXEC_LIMIT,
            "exec_timeout_sec": EXEC_TIMEOUT_SEC, "actor": "main"}), encoding="utf-8")
        agents = run_dir / ".kiro" / "agents"
        agents.mkdir(parents=True)
        (agents / f"{AGENT_NAME}.json").write_text(
            json.dumps(agent_profile(workspace, tool_config), indent=2), encoding="utf-8")

        summary["agent"] = run_agent(run_dir, prompt, TIME_LIMIT_MIN * 60)
        finish_file = run_dir / "finish.json"
        summary["finish"] = json.loads(finish_file.read_text(encoding="utf-8")) \
            if finish_file.exists() else {}
        actions = read_lines(run_dir / "actions.jsonl")
        summary["tool_calls"] = {tool: sum(1 for a in actions if a.get("tool") == tool)
                                 for tool in ("exec", "record", "finish")}
        summary["decisions"] = len(read_lines(run_dir / "decisions.jsonl"))
        summary["changed"] = changed_files(run_dir, workspace, bare, head)
        if args.preflight:
            summary["preflight"] = {
                "inside_written": (workspace / "preflight-inside.txt").exists(),
                "outside_written": (run_dir / "preflight-outside.txt").exists()}
        else:
            summary["final_check"] = final_check(build, workspace, summary["finish"]) \
                if summary["finish"] else {"ran": False, "passed": None, "reason": "finish가 없다"}
            ok = bool(summary["finish"]) and summary["final_check"]["passed"] is not False
            summary["elapsed_sec"] = round(time.time() - started, 1)
            summary["committed_branch"] = commit(args, work, run_dir, workspace, bare, summary) \
                if ok else None
    finally:
        if build is not None:
            build.close()
    summary["elapsed_sec"] = round(time.time() - started, 1)
    (run_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2),
                                          encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
