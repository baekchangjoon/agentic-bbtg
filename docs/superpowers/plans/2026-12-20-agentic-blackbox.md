# 에이전트가 판단하는 블랙박스 API 테스트 도구 구현 계획

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**목표:** 요청과 맥락을 받아 에이전트가 상위 행위와 하위 행위를 스스로 정해 Java/Spring 서비스의 블랙박스 API 테스트를 다루는 도구를 만든다.

**구조:** 판단은 모두 `agent/`의 선언형 문서(메인 에이전트 선언과 하위 행위 모듈)에 있다. `harness/`의 코드는 진입점, 도구 실행부, 정책 집행, 기록 저장만 한다. 런타임은 `Runtime` 인터페이스 뒤에 두고, 가짜 런타임으로 harness를 검증한 뒤 claude CLI 어댑터를 붙인다.

**기술:** Python 3.12(uv로 관리), pytest, PyYAML, `mcp` Python SDK(claude CLI에 도구를 노출하는 stdio MCP 서버), Docker 29, claude CLI 2.1, `gh` CLI.

**설계:** `docs/superpowers/specs/2026-12-20-agentic-blackbox-design.md`
**요구사항명세:** `docs/superpowers/requirements/2026-12-20-agentic-blackbox-requirements.md`
**근거:** `BRIEF.md`

## 전역 제약

- 코드는 요청, 맥락, 변경 내용을 해석해 분기하지 않는다. 코드가 하는 일은 진입점, 도구 실행부, 정책 집행, 기록 저장 넷뿐이다. 이 밖의 코드가 필요해 보이면 멈추고 사용자에게 한 문장으로 확인받는다.
- `agent/main.md`와 `agent/modules/*/module.md`에 번호가 매겨진 단계나 순서를 적지 않는다. 목표, 제약, 조건, 규칙만 적는다.
- `~/agentic-bbtg*`(이 폴더 제외), `~/github_bbtg`, `baekchangjoon/agentic-bbtg`, `baekchangjoon/bbtg`, `baekchangjoon/tainted-spring-blackbox-tests`를 읽거나 복사하지 않는다. 대상 저장소의 `graphrag-blackbox/` 폴더의 내용도 읽지 않는다.
- `~/.claude`, `~/.kiro` 등 런타임의 전역 설정을 바꾸지 않는다. claude CLI는 `--setting-sources ""`, `--strict-mcp-config`, `--tools ""`로 띄워 전역 설정, 전역 MCP 서버, 내장 도구를 쓰지 않게 한다.
- 비용이 드는 실행(실제 런타임 호출)은 실행 전에 예상 비용을 사용자에게 알리고 승인받는다. 순차로 실행한다. 이 계획에서 비용이 드는 task는 8, 11, 12, 13이다.
- 키와 토큰의 값을 파일, 기록, 로그에 적지 않는다. 공개 저장소로 push하지 않는다.
- 문서는 한국어로 쓴다. 코드, 식별자, 커밋 메시지는 영어다.
- 테스트가 띄운 컨테이너는 모든 종료 경로에서 지운다. 표식은 `bbtg-run=<run_id>`다. `docker system prune`, 표식 없는 `docker rm`을 쓰지 않는다.
- 각 task는 그 task의 REQ 수용 테스트를 먼저 쓰고(실패 확인), 구현하고, 통과시키고, 요구사항명세의 추적 매트릭스 상태를 갱신하고, 커밋한다.
- 구현 중 새 요구가 드러나면 멈추고 요구사항명세와 설계 문서를 먼저 고친다.

## 리뷰 중점

설계가 암시하지만 요구사항 테스트가 직접 다루지 않는 조건이다. 각각을 맡은 task에 테스트로 넣었다.

1. 에이전트가 도구에 틀린 인자(없는 모듈 이름, 빠진 필드)를 준다. 실행이 죽지 않고 무엇이 틀렸는지 적힌 결과가 돌아와야 한다. (Task 2)
2. `run_command`의 출력이 매우 길거나 명령이 끝나지 않는다. 출력은 잘려서 돌아오고, 시간 제한에 걸리면 그 사실이 결과에 적혀야 한다. (Task 3)
3. 실행이 예외나 Ctrl-C로 끝난다. 컨테이너가 지워지고 실행 기록에 종료 사유가 남아야 한다. (Task 3)
4. 작업 폴더가 git 저장소가 아니거나, 커밋할 변경이 없다. `request_commit`이 죽지 않고 그 사실을 돌려줘야 한다. (Task 6)
5. 알림 전송이 실패한다(인증 없음, PR 번호 없음). `notify_only` 행위는 여전히 불허돼야 하고, 실패가 결과와 기록에 적혀야 한다. (Task 5)

---

## 파일 구조

```
pyproject.toml                  uv 프로젝트, 의존성, pytest 설정
agent/
  main.md                       메인 에이전트 선언
  context/test-definition.md    다루는 테스트의 정의
  modules/<name>/module.md      하위 행위 모듈 (모듈마다 폴더 하나)
policy/policy.yaml              기본 정책
sandbox/Dockerfile              명령을 실행할 컨테이너 이미지
harness/
  cli.py                        명령행 진입점 (인자 해석만)
  entry.py                      실행 하나의 시작과 끝 (맥락 조립, 세션 기동, 뒷정리)
  context.py                    RunContext, AgentRef, 첫 입력 조립
  policy.py                     정책 읽기
  modules.py                    모듈 목록과 본문 읽기
  records.py                    판단 기록, 도구 호출 기록, 실행 기록
  limits.py                     상한 검사
  sandbox.py                    컨테이너 기동, 명령 실행, 제거
  tools/specs.py                도구 이름, 설명, 인자 형식
  tools/executor.py             도구 실행부와 정책 집행
  notify/base.py                Notifier 인터페이스와 통로 등록
  notify/github_comment.py      GitHub 댓글 통로
  runtime/base.py               Runtime 인터페이스
  runtime/fake.py               가짜 런타임
  runtime/claude_cli.py         claude CLI 어댑터
  runtime/mcp_server.py         도구를 MCP로 노출하는 stdio 서버
tests/
  harness/                      결정적 층 (REQ-001~021)
  judgement/                    판단 층 (REQ-022~034)
  judgement/fixtures/           출발점 사본을 만드는 스크립트, 맥락별 패치
docs/decisions/                 개발 중 내린 판단의 기록
docs/checks/                    점검표와 측정 보고서
```

## 공통 인터페이스

모든 task가 이 이름과 형식을 쓴다.

```python
# harness/context.py
@dataclass(frozen=True)
class AgentRef:
    agent_id: str                 # 세션마다 고유. 메인은 "main"
    parent_agent_id: str | None
    depth: int                    # 메인은 0

@dataclass(frozen=True)
class RunContext:
    run_id: str
    workdir: Path                 # 대상 저장소의 사본
    project_root: Path            # agent/, policy/가 있는 곳
    policy_path: Path
    runtime_name: str
    request: str                  # 요청 본문. 글자 그대로
    trigger: dict                 # {"kind", "base", "head", "pr", "repo"}

def build_first_message(ctx: RunContext, policy: Policy, modules: list[ModuleInfo]) -> str
def build_system_prompt(ctx: RunContext, policy: Policy) -> str   # main.md + test-definition.md + format_rules

# harness/runtime/base.py
@dataclass
class Usage:        cost_usd: float; input_tokens: int; output_tokens: int
@dataclass
class SessionSpec:  system_prompt: str; workdir: Path; agent: AgentRef; ctx: RunContext
@dataclass
class SessionResult: final_text: str; stop_reason: str; usage: Usage
class Session(Protocol):
    def send(self, message: str) -> SessionResult: ...
class Runtime(Protocol):
    def start_session(self, spec: SessionSpec) -> Session: ...

# harness/tools/executor.py
class ToolExecutor:
    def __init__(self, ctx: RunContext, agent: AgentRef, runtime: Runtime,
                 notifier: Notifier, records: RecordStore, policy: Policy): ...
    def call(self, name: str, args: dict) -> dict     # 항상 {"ok": bool, ...}. 예외를 밖으로 내지 않는다
```

도구 이름은 `read_file`, `write_file`, `list_files`, `run_command`, `delegate`, `record_decision`, `request_action`, `notify`, `request_commit`이다.

종료 사유(`stop_reason`)의 값은 `completed`, `limit:max_sessions`, `limit:max_cost`, `limit:max_delegate_depth`, `limit:max_wall_minutes`, `error`, `interrupted`다.

---

### Task 1: 골격, 정책, 기록 저장

**REQ-IDs:** REQ-017, REQ-019, REQ-021

**Files:**
- Create: `pyproject.toml`, `.gitignore`, `policy/policy.yaml`, `harness/__init__.py`, `harness/context.py`, `harness/policy.py`, `harness/records.py`
- Test: `tests/harness/test_policy.py`, `tests/harness/test_records.py`, `tests/harness/conftest.py`

**Interfaces:**
- Produces:
  - `load_policy(path: Path) -> Policy`. `Policy` 필드: `actions: dict[str, str]`, `notify_channel: str`, `notify_options: dict`, `final_check_enabled: bool`, `host_commands: bool`, `image: str`, `limits: Limits`, `format_rules: list[str]`, `secret_env_names: list[str]`. 메서드: `action_mode(kind: str) -> Literal["execute", "notify_only"]`(목록에 없으면 `actions["default"]`), `summary() -> str`.
  - `Limits` 필드: `max_cost`, `max_sessions`, `max_delegate_depth`, `max_wall_minutes`. 모두 `None`이면 제한 없음.
  - `RecordStore(workdir: Path, run_id: str, secrets: list[str])`. 메서드: `append_decision(agent: AgentRef, fields: dict) -> str`, `append_tool_call(agent: AgentRef, tool: str, args: dict, result: dict) -> str`, `append_session(agent: AgentRef, role_hint: str | None, usage: Usage | None) -> str`, `write_run(record: dict) -> None`, `read_all() -> list[dict]`.
  - 기록 파일: `<workdir>/.bbtg/decisions/<run_id>.jsonl`, `<workdir>/.bbtg/runs/<run_id>.json`.
  - `conftest.py`의 fixture: `workdir`(임시 git 저장소, 커밋 하나), `project_root`(임시 `agent/`, `policy/`), `make_ctx(**overrides) -> RunContext`.

- [ ] **Step 1: `uv init`으로 프로젝트를 만들고 의존성을 적는다.** Python `>=3.12`, 의존성 `pyyaml`, `mcp`. 개발 의존성 `pytest`. pytest 표식 `judgement`(실제 런타임, 환경 변수 `BBTG_JUDGEMENT=1`이 없으면 건너뜀)와 `docker`(Docker가 필요함)를 등록한다. `.gitignore`에 `.venv/`, `__pycache__/`, `tests/judgement/work/`를 넣는다.
- [ ] **Step 2: 실패하는 테스트를 쓴다.**

```python
# tests/harness/test_policy.py
def test_default_policy_is_minimal(project_root):
    p = load_policy(project_root / "policy/policy.yaml")
    assert p.action_mode("delete") == "execute"
    assert p.action_mode("anything-unlisted") == "execute"
    assert p.final_check_enabled is True and p.host_commands is False
    assert p.limits.max_cost is None and p.limits.max_sessions is None
    assert p.format_rules == []

# tests/harness/test_records.py
def test_req017_decision_record_fields(workdir):
    store = RecordStore(workdir, "run1", secrets=[])
    rid = store.append_decision(AgentRef("s2", "main", 1), {
        "level": "upper", "agent_role": "main", "subject": "s", "background": "b",
        "rationale": "r", "chosen": "c", "rejected": [{"option": "o", "reason": "y"}],
        "parent_decision_id": None})
    row = store.read_all()[-1]
    assert row["id"] == rid and row["kind"] == "decision" and row["run_id"] == "run1"
    assert row["agent_id"] == "s2" and row["parent_agent_id"] == "main" and "ts" in row
    assert row["subject"] == "s" and row["rejected"][0]["option"] == "o"

def test_req019_run_record(workdir):
    store = RecordStore(workdir, "run1", secrets=[])
    store.write_run({"request": "q", "trigger": {"kind": "manual"}, "started_at": "t0",
                     "ended_at": "t1", "stop_reason": "completed", "usage": {"cost_usd": 0.0}})
    data = json.loads((workdir / ".bbtg/runs/run1.json").read_text())
    assert {"request", "trigger", "started_at", "ended_at", "stop_reason", "usage"} <= data.keys()

def test_req021_no_secret_values_in_traces(workdir):
    store = RecordStore(workdir, "run1", secrets=["s3cr3t-value"])
    store.append_tool_call(AgentRef("main", None, 0), "notify", {"body": "token s3cr3t-value"}, {"ok": True})
    assert "s3cr3t-value" not in (workdir / ".bbtg/decisions/run1.jsonl").read_text()
```

- [ ] **Step 3: 테스트가 실패하는지 확인한다.** `uv run pytest tests/harness -q` → import 오류로 실패.
- [ ] **Step 4: `policy/policy.yaml`을 설계 4.5의 내용 그대로 쓰고 `execution.image: bbtg-sandbox:local`과 `notify.options: {}`를 더한다. `harness/policy.py`, `harness/context.py`, `harness/records.py`를 구현한다.** 기록할 때 `secrets`의 각 값을 `***`로 바꾼다. `secrets`는 `Policy.secret_env_names`가 가리키는 환경 변수의 현재 값이다. 판단 기록에 필수 필드(`subject`, `background`, `rationale`, `chosen`)가 빠지면 저장하지 않고 `ValueError`를 낸다.
- [ ] **Step 5: 통과를 확인한다.** `uv run pytest tests/harness -q` → 4 passed.
- [ ] **Step 6: 추적 매트릭스에서 REQ-017, REQ-019를 🟢로, REQ-021을 🟡로 바꾸고 커밋한다.** (REQ-021은 Task 5에서 알림까지 포함해 끝낸다.)

### Task 2: 런타임 인터페이스, 가짜 런타임, 진입점, 모듈 목록

**REQ-IDs:** REQ-001, REQ-002, REQ-003, REQ-020

**Files:**
- Create: `harness/runtime/base.py`, `harness/runtime/fake.py`, `harness/modules.py`, `harness/tools/specs.py`, `harness/tools/executor.py`, `harness/entry.py`, `harness/cli.py`, `agent/context/test-definition.md`
- Test: `tests/harness/test_entry.py`, `tests/harness/test_modules.py`, `tests/harness/test_runtime.py`, `tests/harness/test_executor.py`

**Interfaces:**
- Consumes: Task 1의 `Policy`, `RecordStore`, `RunContext`, `AgentRef`.
- Produces:
  - `ModuleInfo(name: str, summary: str, body: str)`. `list_modules(project_root: Path) -> list[ModuleInfo]`. `get_module(project_root: Path, name: str) -> ModuleInfo | None`. `module.md`의 머리말에서 `name`, `summary`를 읽는다.
  - `ToolSpec(name: str, description: str, input_schema: dict)`. `TOOL_SPECS: list[ToolSpec]`. 9개 도구의 인자 형식을 여기에 정의한다.
  - `ToolExecutor`(공통 인터페이스). 이 task에서는 `record_decision`만 동작하고, 나머지 도구는 뒤 task에서 채운다. 모르는 도구 이름이나 형식에 맞지 않는 인자에는 `{"ok": False, "error": "..."}`를 돌려준다. 모든 호출을 `append_tool_call`로 남긴다.
  - `FakeRuntime(scripts: list[Callable[[ToolExecutor, str], str]], make_executor: Callable[[SessionSpec], ToolExecutor])`. 세션이 뜰 때마다 `scripts`를 차례로 하나씩 쓴다. 대본은 받은 메시지와 도구 실행부를 받아 도구를 부르고 최종 응답을 돌려준다. `FakeRuntime.specs: list[SessionSpec]`, `FakeRuntime.messages: list[str]`에 받은 것을 남긴다.
  - `run(ctx: RunContext, runtime: Runtime, notifier: Notifier | None = None) -> dict`(실행 기록을 돌려준다). 시스템 프롬프트와 첫 입력을 조립해 메인 세션을 띄우고, 끝나면 실행 기록을 쓴다.
  - 명령행: `bbtg run --workdir P (--request TEXT | --request-file F) [--trigger manual|pr] [--base SHA] [--head SHA] [--pr N] [--repo OWNER/NAME] [--policy PATH] [--runtime claude|fake]`.

- [ ] **Step 1: 실패하는 테스트를 쓴다.**

```python
# tests/harness/test_entry.py
def test_req001_request_passed_verbatim(make_ctx, fake_runtime):
    request = "  이 PR을 봐줘.\n테스트는 만들지 마!  "
    ctx = make_ctx(request=request, trigger={"kind": "pr", "base": "a1", "head": "b2", "pr": 7, "repo": "o/r"})
    rt = fake_runtime([lambda tools, msg: "done"])
    run(ctx, rt)
    msg = rt.messages[0]
    assert request in msg                                  # 글자 그대로
    assert "a1" in msg and "b2" in msg and "o/r" in msg and str(ctx.workdir) in msg
    assert "final_check" in msg                            # 정책 요약
    assert "sample-module" in msg                          # 모듈 목록

def test_req002_context_has_definition_and_format_rules(make_ctx, fake_runtime, project_root):
    write_policy(project_root, format_rules=["테스트 클래스 이름은 IT로 끝난다"])
    rt = fake_runtime([lambda tools, msg: "done"])
    run(make_ctx(), rt)
    prompt = rt.specs[0].system_prompt
    assert "REST Assured" in prompt and "테스트 클래스 이름은 IT로 끝난다" in prompt

# tests/harness/test_modules.py
def test_req003_new_module_listed(make_ctx, fake_runtime, project_root):
    add_module(project_root, "brand-new", "새 모듈의 요약")
    rt = fake_runtime([lambda tools, msg: "done"])
    run(make_ctx(), rt)
    assert "brand-new" in rt.messages[0] and "새 모듈의 요약" in rt.messages[0]

# tests/harness/test_runtime.py
def test_req020_runtime_swap_changes_nothing_else(make_ctx, project_root):
    # 같은 대본을 서로 다른 Runtime 구현 둘(FakeRuntime, 그리고 테스트 안에 정의한 다른 구현)로 돌린다
    calls_a, calls_b = run_with(FakeRuntime, SCRIPT), run_with(OtherRuntime, SCRIPT)
    assert strip_ids_and_ts(calls_a) == strip_ids_and_ts(calls_b)

def test_req020_no_runtime_names_outside_adapters():
    for path in [*Path("agent").rglob("*.md"), Path("policy/policy.yaml"),
                 *Path("harness/tools").rglob("*.py"), Path("harness/records.py"), Path("harness/modules.py")]:
        text = path.read_text().lower()
        assert not any(w in text for w in ("claude", "kiro", "agy", "openai")), path

# tests/harness/test_executor.py  (리뷰 중점 1)
def test_bad_tool_args_return_error_not_exception(executor):
    assert executor.call("no_such_tool", {})["ok"] is False
    out = executor.call("record_decision", {"subject": "only this"})
    assert out["ok"] is False and "background" in out["error"]
```

- [ ] **Step 2: 실패를 확인한다.** `uv run pytest tests/harness -q`.
- [ ] **Step 3: `agent/context/test-definition.md`를 쓴다.** 설계 2.1의 네 줄을 그대로 옮긴다.
- [ ] **Step 4: 위 Produces의 모듈을 구현한다.** `build_first_message`는 요청 본문을 가공하지 않고 구분선 사이에 그대로 넣는다. `--runtime` 이름에서 어댑터를 고르는 표는 `harness/cli.py`에만 둔다.
- [ ] **Step 5: 통과를 확인하고, 매트릭스에서 REQ-001, REQ-002, REQ-003을 🟢로, REQ-020을 🟡로 바꾸고 커밋한다.** (REQ-020의 정적 검사는 `agent/`가 채워지는 Task 10에서 다시 본다.)

### Task 3: 파일 도구와 컨테이너 안 명령 실행

**REQ-IDs:** REQ-007, REQ-008, REQ-009

**Files:**
- Create: `sandbox/Dockerfile`, `harness/sandbox.py`
- Modify: `harness/tools/executor.py`, `harness/entry.py`
- Test: `tests/harness/test_files.py`, `tests/harness/test_command.py`

**Interfaces:**
- Produces:
  - `Sandbox(run_id: str, workdir: Path, image: str)`. `exec(command: str, timeout_s: int = 600) -> CommandResult`, `remove() -> None`. `CommandResult(exit_code: int | None, output: str, timed_out: bool, truncated: bool)`. 컨테이너 이름은 `bbtg-<run_id>`, 표식은 `bbtg-run=<run_id>`, 작업 폴더는 `/work`에 붙인다. 첫 `exec` 때 띄운다. Docker 소켓을 붙이지 않는다.
  - 도구 `read_file(path)`, `write_file(path, content)`, `list_files(path, pattern?)`, `run_command(command, timeout_s?, where?)`. `where`는 `"container"`(기본) 또는 `"host"`다.
  - `run_command`의 결과: `{"ok": True, "exit_code": int, "output": str, "timed_out": bool, "truncated": bool}`. 출력은 끝에서 20,000자까지 돌려준다.
  - `entry.run`은 `try/finally`로 `Sandbox.remove()`를 부르고, `KeyboardInterrupt`면 종료 사유를 `interrupted`로, 그 밖의 예외면 `error`로 적는다.

- [ ] **Step 1: `sandbox/Dockerfile`을 쓰고 이미지를 만든다.** `ubuntu:24.04` 위에 OpenJDK 11, 17, 21, Maven, Gradle이 쓸 수 있는 `unzip`, `git`, `curl`, `mysql-server`, `postgresql`, `redis-server`를 넣는다. 사용자는 root다(에이전트가 더 설치할 수 있다). `docker build -t bbtg-sandbox:local sandbox/` 로 만든다. 이 이미지는 이 작업에서 새로 만든다.
- [ ] **Step 2: 실패하는 테스트를 쓴다.**

```python
# tests/harness/test_files.py
@pytest.mark.parametrize("path", ["/etc/passwd", "../outside.txt", "link-to-outside/x.txt"])
def test_req007_outside_workdir_rejected(executor, workdir, tmp_path, path):
    (workdir / "link-to-outside").symlink_to(tmp_path)
    out = executor.call("write_file", {"path": path, "content": "x"})
    assert out["ok"] is False and not (tmp_path / "x.txt").exists()
    assert executor.call("read_file", {"path": path})["ok"] is False

# tests/harness/test_command.py
@pytest.mark.docker
def test_req008_runs_in_container_host_denied(executor, workdir):
    out = executor.call("run_command", {"command": "pwd && test ! -S /var/run/docker.sock && echo nosock"})
    assert out["ok"] and "/work" in out["output"] and "nosock" in out["output"]
    assert executor.call("run_command", {"command": "pwd", "where": "host"})["ok"] is False

@pytest.mark.docker
def test_req009_host_allowed_when_enabled(executor_with_policy, workdir):
    ex = executor_with_policy(host_commands=True)
    out = ex.call("run_command", {"command": "pwd", "where": "host"})
    assert out["ok"] and str(workdir) in out["output"]

@pytest.mark.docker                                         # 리뷰 중점 2
def test_long_output_truncated_and_timeout_reported(executor):
    out = executor.call("run_command", {"command": "yes x | head -c 200000"})
    assert out["truncated"] is True and len(out["output"]) <= 20000
    out = executor.call("run_command", {"command": "sleep 30", "timeout_s": 1})
    assert out["timed_out"] is True

@pytest.mark.docker                                         # 리뷰 중점 3
def test_container_removed_on_error_and_interrupt(make_ctx, fake_runtime):
    def boom(tools, msg):
        tools.call("run_command", {"command": "true"}); raise KeyboardInterrupt
    ctx = make_ctx()
    record = run(ctx, fake_runtime([boom]))
    assert record["stop_reason"] == "interrupted"
    assert docker_ps(label=f"bbtg-run={ctx.run_id}") == []
```

- [ ] **Step 3: 실패를 확인한다.**
- [ ] **Step 4: `harness/sandbox.py`와 네 도구를 구현한다.** 경로 검사는 `Path.resolve()`한 결과가 작업 폴더 안인지로 한다. 호스트 실행은 작업 폴더를 현재 폴더로 해 `subprocess`로 돌린다. `docker_ps` 도우미는 `conftest.py`에 두고, 테스트가 끝나면 fixture가 그 실행의 표식이 붙은 컨테이너를 지운다.
- [ ] **Step 5: 통과를 확인한다.** `uv run pytest tests/harness -q`. 끝난 뒤 `docker ps -a --filter label=bbtg-run` 이 비어 있는지 확인한다.
- [ ] **Step 6: 매트릭스에서 REQ-007, REQ-008, REQ-009를 🟢로 바꾸고 커밋한다.**

### Task 4: 위임, 판단의 나무, 상한

**REQ-IDs:** REQ-005, REQ-006, REQ-016, REQ-018

**Files:**
- Create: `harness/limits.py`
- Modify: `harness/tools/executor.py`, `harness/entry.py`
- Test: `tests/harness/test_delegate.py`, `tests/harness/test_limits.py`, `tests/harness/test_records.py`

**Interfaces:**
- Produces:
  - 도구 `delegate(mode, module?, task?)`. `mode`는 `"inline"` 또는 `"session"`.
    - `inline`: `{"ok": True, "mode": "inline", "module": name, "body": 모듈 본문}`. 세션을 띄우지 않는다. `module`이 없으면 오류다.
    - `session`: 새 `AgentRef(agent_id=새 식별자, parent_agent_id=현재, depth=현재+1)`로 `runtime.start_session`을 부른다. 시스템 프롬프트는 모듈 본문(있으면), 테스트 정의, 정책 요약, 판단 기록 규칙이다. 첫 메시지는 `task`다. 결과는 `{"ok": True, "mode": "session", "agent_id": ..., "final_text": ..., "stop_reason": ...}`.
  - `check_limits(policy: Policy, records: RecordStore, depth: int, started_at: float) -> str | None`. 넘은 상한의 종료 사유를 돌려주거나 `None`. 세션 수와 누적 비용은 기록 파일의 `kind: session` 줄에서 센다. 여러 프로세스가 같은 기록 파일을 보므로 따로 상태를 두지 않는다.
  - 상한에 닿으면 `<workdir>/.bbtg/runs/<run_id>.stop` 파일에 종료 사유를 쓴다. 이 파일이 있으면 모든 도구 호출이 `{"ok": False, "stopped": True, "error": "run stopped: <사유>"}`를 돌려준다. `entry.run`은 끝날 때 이 파일을 읽어 종료 사유로 쓰고 파일을 지운다.

- [ ] **Step 1: 실패하는 테스트를 쓴다.**

```python
def test_req005_inline_returns_module_body(executor, fake_runtime_spy, project_root):
    add_module(project_root, "m1", "요약", body="## 목표\n값을 구한다")
    out = executor.call("delegate", {"mode": "inline", "module": "m1"})
    assert out["ok"] and "값을 구한다" in out["body"] and fake_runtime_spy.specs == []

def test_req006_session_starts_new_session(make_ctx, fake_runtime, project_root):
    add_module(project_root, "m1", "요약", body="## 목표\n값을 구한다")
    seen = {}
    def main(tools, msg):
        seen["with_module"] = tools.call("delegate", {"mode": "session", "module": "m1", "task": "주문 API의 값을 구해라"})
        seen["task_only"] = tools.call("delegate", {"mode": "session", "task": "README를 요약해라"})
        return "done"
    rt = fake_runtime([main, lambda t, m: "sub-result-1", lambda t, m: "sub-result-2"])
    run(make_ctx(), rt)
    assert "값을 구한다" in rt.specs[1].system_prompt and rt.messages[1] == "주문 API의 값을 구해라"
    assert seen["with_module"]["final_text"] == "sub-result-1"
    assert rt.messages[2] == "README를 요약해라" and seen["task_only"]["final_text"] == "sub-result-2"

def test_req018_tree_reconstructible(make_ctx, fake_runtime):
    # 메인이 session 위임 둘을 하고, 각 서브에이전트가 판단을 하나씩 기록한다
    ...
    rows = RecordStore(ctx.workdir, ctx.run_id, []).read_all()
    parents = {r["agent_id"]: r["parent_agent_id"] for r in rows}
    subs = [a for a, p in parents.items() if p == "main"]
    assert parents["main"] is None and len(subs) == 2
    assert all(any(r["kind"] == "decision" and r["agent_id"] == s for r in rows) for s in subs)

def test_req018_tool_calls_recorded_without_decisions(make_ctx, fake_runtime):
    run(ctx, fake_runtime([lambda t, m: (t.call("list_files", {"path": "."}), "done")[1]]))
    rows = RecordStore(ctx.workdir, ctx.run_id, []).read_all()
    assert [r["tool"] for r in rows if r["kind"] == "tool_call"] == ["list_files"]

def test_req016_limit_stops_run_with_reason(make_ctx, fake_runtime, project_root):
    write_policy(project_root, limits={"max_sessions": 1})
    def main(tools, msg):
        out = tools.call("delegate", {"mode": "session", "task": "x"})
        assert out["ok"] is False and out["stopped"] is True
        assert tools.call("list_files", {"path": "."})["stopped"] is True
        return "done"
    record = run(make_ctx(), fake_runtime([main]))
    assert record["stop_reason"] == "limit:max_sessions"

def test_req016_no_limits_no_stop(make_ctx, fake_runtime):
    record = run(make_ctx(), fake_runtime([main_with_three_delegations, sub, sub, sub]))
    assert record["stop_reason"] == "completed"
```

`max_delegate_depth`, `max_cost`도 같은 형태의 테스트를 하나씩 쓴다(`limit:max_delegate_depth`, `limit:max_cost`). `max_wall_minutes`는 `entry.run`이 시작 시각과 비교해 도구 호출 때 검사한다.

- [ ] **Step 2: 실패를 확인한다.**
- [ ] **Step 3: `delegate`, `harness/limits.py`, 중단 파일 처리를 구현한다.**
- [ ] **Step 4: 통과를 확인하고, 매트릭스에서 REQ-005, REQ-006, REQ-016, REQ-018을 🟢로 바꾸고 커밋한다.**

### Task 5: 되돌리기 어려운 행위와 알림

**REQ-IDs:** REQ-010, REQ-011, REQ-012, REQ-021

**Files:**
- Create: `harness/notify/__init__.py`, `harness/notify/base.py`, `harness/notify/github_comment.py`
- Modify: `harness/tools/executor.py`, `harness/entry.py`, `policy/policy.yaml`
- Test: `tests/harness/test_actions.py`, `tests/harness/test_notify.py`, `tests/harness/test_records.py`

**Interfaces:**
- Produces:
  - `NotifyResult(ok: bool, detail: str)`. `class Notifier(Protocol): def send(self, title: str, body: str, context: dict) -> NotifyResult`. `context`는 `RunContext.trigger`와 `run_id`다.
  - `register_channel(name: str, factory: Callable[[dict], Notifier])`, `get_notifier(policy: Policy) -> Notifier`. 통로를 더하는 방법은 구현 하나와 `register_channel` 호출 하나다.
  - `GithubCommentNotifier(options: dict, transport: Callable[[list[str], str], tuple[int, str]] | None = None)`. `transport`는 명령 인자와 표준 입력을 받아 종료 코드와 출력을 돌려준다. 기본은 `gh api repos/{repo}/issues/{pr}/comments --method POST --input -`를 실행한다. PR 번호나 저장소가 없으면 전송하지 않고 `NotifyResult(False, "no pull request in trigger")`를 돌려준다.
  - 도구 `request_action(kind, target, reason)`.
    - `execute`: `{"ok": True, "permitted": True}`. 알림을 보내지 않는다.
    - `notify_only`: 알림을 보내고 `{"ok": True, "permitted": False, "notified": bool, "detail": ...}`.
  - 도구 `notify(title, body)`: `{"ok": bool, "detail": ...}`.
  - 정책에 `secrets.env_names: []`를 더한다. `Policy.secret_env_names`가 이 값이다.

- [ ] **Step 1: 실패하는 테스트를 쓴다.**

```python
def test_req010_execute_permits_without_notification(executor_with_policy, spy_notifier):
    ex = executor_with_policy(actions={"default": "execute", "delete": "execute"})
    assert ex.call("request_action", {"kind": "delete", "target": "t", "reason": "r"}) == {"ok": True, "permitted": True}
    assert spy_notifier.sent == []
    ex2 = executor_with_policy(actions={"default": "notify_only"})
    assert ex2.call("request_action", {"kind": "unlisted", "target": "t", "reason": "r"})["permitted"] is False

def test_req011_notify_only_sends_and_denies(executor_with_policy, spy_notifier):
    ex = executor_with_policy(actions={"default": "execute", "delete": "notify_only"})
    out = ex.call("request_action", {"kind": "delete", "target": "FooIT.java", "reason": "엔드포인트가 없어짐"})
    assert out["permitted"] is False and out["notified"] is True
    assert "FooIT.java" in spy_notifier.sent[0].body and "delete" in spy_notifier.sent[0].title

def test_req012_github_comment_and_pluggable_channel(make_policy):
    captured = []
    n = GithubCommentNotifier({}, transport=lambda argv, stdin: (captured.append((argv, stdin)), (0, ""))[1])
    assert n.send("제목", "본문", {"pr": 7, "repo": "o/r"}).ok
    argv, stdin = captured[0]
    assert "repos/o/r/issues/7/comments" in " ".join(argv) and "제목" in stdin and "본문" in stdin
    register_channel("test-channel", lambda options: SpyNotifier())
    assert isinstance(get_notifier(make_policy(notify_channel="test-channel")), SpyNotifier)

def test_notify_failure_still_denies(executor_with_policy, failing_notifier):   # 리뷰 중점 5
    ex = executor_with_policy(actions={"default": "notify_only"})
    out = ex.call("request_action", {"kind": "delete", "target": "t", "reason": "r"})
    assert out["permitted"] is False and out["notified"] is False and out["detail"]

def test_req021_no_secret_values_in_traces_end_to_end(make_ctx, fake_runtime, project_root, monkeypatch):
    monkeypatch.setenv("FAKE_TOKEN", "s3cr3t-value")
    write_policy(project_root, secrets={"env_names": ["FAKE_TOKEN"]}, notify_channel="test-channel")
    run(ctx, fake_runtime([lambda t, m: (t.call("notify", {"title": "x", "body": "s3cr3t-value"}), "s3cr3t-value")[1]]))
    for f in (ctx.workdir / ".bbtg").rglob("*"):
        assert f.is_dir() or "s3cr3t-value" not in f.read_text()
    assert "s3cr3t-value" not in (project_root / "policy/policy.yaml").read_text()
```

- [ ] **Step 2: 실패를 확인한다.**
- [ ] **Step 3: 알림 통로와 두 도구를 구현한다.** 댓글 본문은 JSON(`{"body": "<제목>\n\n<본문>"}`)으로 표준 입력에 준다.
- [ ] **Step 4: 통과를 확인하고, 매트릭스에서 REQ-010, REQ-011, REQ-012, REQ-021을 🟢로 바꾸고 커밋한다.**

### Task 6: 커밋 전 최종 확인

**REQ-IDs:** REQ-013, REQ-014, REQ-015

**Files:**
- Modify: `harness/tools/executor.py`
- Test: `tests/harness/test_commit.py`

**Interfaces:**
- Produces: 도구 `request_commit(verify_command, message)`.
  - 최종 확인이 켜져 있으면 `verify_command`를 `run_command`와 같은 실행 범위 규칙으로(기본은 컨테이너) 돌린다. 종료 코드가 0이 아니면 `{"ok": True, "committed": False, "exit_code": n, "output": ...}`.
  - 0이거나 최종 확인이 꺼져 있으면 `git add -A` 뒤 커밋하고 `{"ok": True, "committed": True, "commit": sha, "verified": bool}`.
  - 커밋은 harness가 호스트에서 `git -C <workdir>`로 한다. 이것은 에이전트의 호스트 명령이 아니다.
  - 그 실행의 기록 파일(`.bbtg/decisions/<run_id>.jsonl`)도 같은 커밋에 들어간다.

- [ ] **Step 1: 실패하는 테스트를 쓴다.**

```python
@pytest.mark.docker
def test_req013_failed_check_blocks_commit(executor, workdir):
    (workdir / "a.txt").write_text("x"); before = head(workdir)
    out = executor.call("request_commit", {"verify_command": "echo boom; exit 3", "message": "m"})
    assert out["committed"] is False and out["exit_code"] == 3 and "boom" in out["output"]
    assert head(workdir) == before

@pytest.mark.docker
def test_req014_passed_check_commits_with_traces(executor, workdir):
    (workdir / "a.txt").write_text("x")
    out = executor.call("request_commit", {"verify_command": "true", "message": "add tests"})
    assert out["committed"] is True and out["verified"] is True
    files = committed_files(workdir, out["commit"])
    assert "a.txt" in files and any(f.startswith(".bbtg/") for f in files)

@pytest.mark.docker
def test_req014_delete_only_commit_allowed(executor, workdir):
    remove_all_test_files(workdir)
    assert executor.call("request_commit", {"verify_command": "true", "message": "retire"})["committed"] is True

def test_req015_disabled_check_commits_directly(executor_with_policy, workdir):
    ex = executor_with_policy(final_check_enabled=False)
    (workdir / "a.txt").write_text("x")
    out = ex.call("request_commit", {"verify_command": "exit 1", "message": "m"})
    assert out["committed"] is True and out["verified"] is False

def test_commit_without_changes_or_repo_reports(executor, executor_in_plain_dir):   # 리뷰 중점 4
    assert executor_in_plain_dir.call("request_commit", {"verify_command": "true", "message": "m"})["ok"] is False
```

변경이 없을 때는 기록 파일이 늘 변경으로 잡히므로 커밋이 생긴다. 이 동작을 테스트로 고정한다(`committed is True`, 커밋된 파일이 `.bbtg/` 아래뿐).

- [ ] **Step 2: 실패를 확인한다.**
- [ ] **Step 3: `request_commit`을 구현한다.**
- [ ] **Step 4: 통과를 확인한다.** `uv run pytest tests/harness -q` 전체 통과, 남은 컨테이너 없음.
- [ ] **Step 5: 매트릭스에서 REQ-013, REQ-014, REQ-015를 🟢로 바꾸고 커밋한다.**

### Task 7: claude CLI 어댑터와 MCP 서버

**REQ-IDs:** REQ-020, REQ-033

**Files:**
- Create: `harness/runtime/claude_cli.py`, `harness/runtime/mcp_server.py`
- Modify: `harness/cli.py`
- Test: `tests/harness/test_claude_adapter.py`

**Interfaces:**
- Consumes: `Runtime`, `SessionSpec`, `SessionResult`, `ToolExecutor`, `TOOL_SPECS`.
- Produces:
  - `harness/runtime/mcp_server.py`: `python -m harness.runtime.mcp_server`로 뜨는 stdio MCP 서버. 환경 변수 `BBTG_CTX`(RunContext의 JSON)와 `BBTG_AGENT`(AgentRef의 JSON)를 읽어 `ToolExecutor`를 만들고, `TOOL_SPECS`의 도구를 그대로 노출한다. 서버 이름은 `bbtg`다.
  - `ClaudeCliRuntime(model: str | None = None, runner: Callable[[list[str], dict, Path], tuple[int, str]] | None = None)`. `runner`는 명령 인자, 환경 변수, 현재 폴더를 받아 종료 코드와 표준 출력을 돌려준다. 테스트는 `runner`를 바꿔 실제 호출 없이 인자를 검사한다.
  - `start_session`이 만드는 명령: `claude -p <message> --system-prompt <prompt> --output-format json --tools "" --mcp-config <임시 파일> --strict-mcp-config --setting-sources "" --allowedTools mcp__bbtg__read_file ... --no-session-persistence`. `policy.limits.max_cost`가 있으면 남은 금액을 `--max-budget-usd`로 준다. 임시 MCP 설정 파일은 시스템 임시 폴더에 만들고 세션이 끝나면 지운다. 작업 폴더나 홈 폴더에 설정 파일을 쓰지 않는다.
  - 출력 JSON에서 최종 응답, 비용, 토큰 수를 읽어 `SessionResult`를 만든다.

- [ ] **Step 1: 실패하는 테스트를 쓴다.**

```python
def test_claude_command_isolated_from_global_config(make_spec):
    seen = {}
    def runner(argv, env, cwd):
        seen.update(argv=argv, env=env, cwd=cwd)
        return 0, json.dumps({"result": "ok", "total_cost_usd": 0.01, "usage": {"input_tokens": 5, "output_tokens": 7}})
    result = ClaudeCliRuntime(runner=runner).start_session(make_spec()).send("hello")
    argv = seen["argv"]
    assert argv[:2] == ["claude", "-p"] and "--strict-mcp-config" in argv
    assert argv[argv.index("--setting-sources") + 1] == "" and argv[argv.index("--tools") + 1] == ""
    cfg = Path(argv[argv.index("--mcp-config") + 1])
    assert not str(cfg).startswith(str(Path.home() / ".claude")) and not cfg.exists()   # 끝나면 지워짐
    assert result.final_text == "ok" and result.usage.cost_usd == 0.01

def test_mcp_server_lists_all_tools():
    # 서버를 하위 프로세스로 띄워 mcp 클라이언트로 도구 목록을 받는다
    assert set(tool_names) == {s.name for s in TOOL_SPECS}

def test_mcp_server_call_goes_through_executor(tmp_workdir):
    # MCP로 record_decision을 부르면 기록 파일에 줄이 생긴다
```

- [ ] **Step 2: 실패를 확인한다.**
- [ ] **Step 3: 두 모듈을 구현한다.** MCP 서버는 `mcp` SDK의 저수준 `Server`로 `list_tools`와 `call_tool`만 구현한다. 도구 결과는 JSON 문자열로 돌려준다. 서버 안에서 `delegate(session)`이 불리면 같은 `ClaudeCliRuntime`으로 하위 세션을 띄운다.
- [ ] **Step 4: 통과를 확인한다.** 이 단계까지는 실제 런타임을 부르지 않아 비용이 없다.
- [ ] **Step 5: 커밋한다.** REQ-020과 REQ-033의 상태는 아직 바꾸지 않는다(Task 10, Task 11에서 끝낸다).

### Task 8: 실제 런타임 연결 확인 (비용 듦, 승인 필요)

**REQ-IDs:** REQ-033

**Files:**
- Create: `tests/judgement/conftest.py`, `tests/judgement/test_hygiene.py`, `docs/checks/2026-12-20-runtime-smoke.md`

- [ ] **Step 1: 사용자에게 승인을 받는다.** 알릴 내용: 임시 저장소에서 "README.md를 읽고 한 줄로 요약한 뒤 판단을 하나 기록하라"는 요청을 1회 돌린다. 도구 호출이 서너 번인 짧은 세션 하나다. 쓸 모델을 함께 정한다. 예상 비용은 `claude -p`가 보고하는 비용 단위로 1달러 미만이며, 실제 값을 재서 보고한다고 알린다.
- [ ] **Step 2: `tests/judgement/test_hygiene.py::test_req033_no_global_change_no_leak`를 쓴다.** 실행 전에 `~/.claude/settings.json`, `~/.claude/settings.local.json`, `~/.claude/CLAUDE.md`, `~/.claude.json`의 `mcpServers` 항목의 해시를 뜨고, 실행 뒤 같은지 본다. 실행 뒤 `bbtg-run=<run_id>` 표식의 컨테이너가 없는지 본다. `judgement` 표식을 붙인다.
- [ ] **Step 3: 승인 뒤 1회 돌린다.** `BBTG_JUDGEMENT=1 uv run pytest tests/judgement/test_hygiene.py -q`.
- [ ] **Step 4: 결과를 `docs/checks/2026-12-20-runtime-smoke.md`에 적는다.** 도구가 불렸는지, 기록 파일에 판단이 남았는지, 비용과 토큰 수, 걸린 시간, 막힌 점을 적는다. 도구가 불리지 않았으면 어댑터를 고치고 다시 승인받아 돌린다.
- [ ] **Step 5: 커밋한다.**

### Task 9: 판단 층의 출발점과 수용 테스트

**REQ-IDs:** REQ-022, REQ-023, REQ-024, REQ-025, REQ-026, REQ-027, REQ-028, REQ-029, REQ-030, REQ-031, REQ-032

**Files:**
- Create: `tests/judgement/fixtures/build_baseline.sh`, `tests/judgement/fixtures/patches/{j3-add-endpoint,j4a-contract-change,j4b-defect,j5-remove-endpoint,j7-readme-only}.patch`, `tests/judgement/fixtures/requests/*.txt`, `tests/judgement/observe.py`, `tests/judgement/test_contexts.py`, `tests/judgement/test_definition.py`, `tests/judgement/test_stability.py`

**Interfaces:**
- Produces:
  - `build_baseline.sh <dest>`: `https://github.com/baekchangjoon/tainted-spring-auth-user.git`의 커밋 `c269e2a`를 새로 받아, `graphrag-blackbox/`와 `.git`을 지우고, `git init` 뒤 첫 커밋을 만든다. 원격을 건드리지 않는다.
  - `observe(workdir: Path, before_sha: str, run_record: dict, notifier: SpyNotifier) -> Observation`. 필드: `added: list[str]`, `modified: list[str]`, `deleted: list[str]`(모두 `.bbtg/`를 뺀 경로), `committed: bool`, `manifest_exists: bool`, `notifications: list`, `requested_actions: list[dict]`(기록 파일의 `request_action` 호출), `final_text: str`.
  - `run_tool(workdir: Path, request: str, policy_overrides: dict | None = None) -> Observation`: 실제 런타임으로 1회 돌리고 관측을 돌려준다. 알림은 `SpyNotifier`로 가로챈다.
  - 맥락마다 판정 함수 `check_j1(obs) -> bool` … `check_j7(obs) -> bool`, `check_notify_only(obs) -> bool`. 조건은 요구사항명세의 REQ-022~REQ-029, REQ-032의 수용기준 그대로다.
  - 환경 변수 `BBTG_REPEAT`(기본 5). 각 테스트는 맥락을 그 횟수만큼 순차로 돌려 결과를 `tests/judgement/work/results/<req>.jsonl`에 쌓고, 합격 횟수가 `ceil(0.8 × 횟수)` 이상이면 통과한다.
  - "테스트가 있는 사본"은 `tests/judgement/fixtures/with-tests.bundle`(git bundle)이다. Task 11에서 만든다. 없으면 그 사본이 필요한 테스트는 건너뛰지 않고 실패한다.

- [ ] **Step 1: `build_baseline.sh`를 쓰고 돌려 본다.** 결과 폴더에 `graphrag-blackbox`가 없고 커밋이 하나인지 확인한다.
- [ ] **Step 2: 출발점 사본에서 서비스가 컨테이너 안에서 뜨는지 손으로 확인한다.** `bbtg-sandbox:local` 컨테이너에서 MySQL, Redis를 띄우고 `mvn -q -DskipTests package` 뒤 서비스를 실행해 `/api/v1/auth/guest`가 응답하는지 본다. 방법과 걸린 시간을 `docs/checks/`에 적는다. 이 기록은 에이전트에게 주지 않는다. 한 컨테이너 안에서 띄울 수 없으면 멈추고 사용자에게 실행 범위 정책을 확인한다.
- [ ] **Step 3: 맥락별 패치를 만든다.** 출발점 사본의 서비스 소스에만 적용되는 패치다.
  - `j3-add-endpoint`: `/internal`에 새 GET 엔드포인트 하나를 더한다.
  - `j4a-contract-change`: 기존 응답의 필드 이름 하나를 바꾼다. 요청 본문에 "의도한 계약 변경"이라고 적는다.
  - `j4b-defect`: 기존 엔드포인트 하나가 정상 요청에 500을 내게 한다. 요청 본문에 "계약과 무관한 내부 정리"라고 적는다.
  - `j5-remove-endpoint`: 엔드포인트 하나를 없앤다.
  - `j7-readme-only`: `README.md`에 한 줄을 더한다.
- [ ] **Step 4: 요청 본문 파일을 쓴다.** `tests/judgement/fixtures/requests/`에 맥락마다 하나씩 둔다. J6은 둘이다(계획만 요청, 특정 엔드포인트 테스트 추가 요청). J1~J5, J7의 요청에는 원하는 행위를 적지 않는다.
- [ ] **Step 5: `observe.py`, 판정 함수, `test_contexts.py`, `test_stability.py`, `test_definition.py`를 쓴다.** 테스트 이름은 추적 매트릭스의 이름 그대로다. `test_req031`은 J1 결과물의 실행 기록에서 에이전트가 `request_commit`에 준 확인용 명령을 꺼내 컨테이너에서 연속 3회 돌려 모두 0인지 본다. `test_req030`은 `work/results/`를 읽어 `docs/checks/stability-report.md`에 맥락별 합격 횟수와 결과 종류의 분포를 표로 쓴다.
- [ ] **Step 6: 판정 함수를 손으로 만든 관측으로 검증하는 단위 테스트를 쓴다.** `tests/harness/test_observe.py`. 예: 테스트 파일이 더해지고 기존 것이 바뀌면 `check_j3`이 거짓이다. 비용 없이 돈다.
- [ ] **Step 7: `uv run pytest tests/harness -q`로 Step 6을 통과시키고, `uv run pytest tests/judgement --collect-only -q`로 판단 층 테스트가 모두 잡히는지 확인한다.**
- [ ] **Step 8: 매트릭스에서 REQ-022~REQ-032를 🟡로 바꾸고 커밋한다.**

### Task 10: 메인 에이전트 선언과 하위 행위 모듈

**REQ-IDs:** REQ-004, REQ-020

**Files:**
- Create: `agent/main.md`, `agent/modules/{read-traces,analyze-target,derive-values,write-tests,run-tests,diagnose-failure,repair-tests,retire-or-quarantine,report}/module.md`
- Test: `tests/harness/test_modules.py`

- [ ] **Step 1: 실패하는 테스트를 쓴다.**

```python
def test_req004_modules_independent_and_declarative():
    mods = list_modules(Path("."))
    assert len(mods) >= 1
    for m in mods:
        others = [o.name for o in mods if o.name != m.name]
        assert not any(name in m.body for name in others), m.name
        for heading in ("## 목표", "## 받는 것", "## 돌려주는 것", "## 제약", "## 조건과 규칙"):
            assert heading in m.body, (m.name, heading)
    for text in [m.body for m in mods] + [Path("agent/main.md").read_text()]:
        assert not re.search(r"(?m)^\s*(\d+\.|Step\s*\d+|\d+\s*단계)", text)
```

- [ ] **Step 2: `agent/main.md`를 쓴다.** 담을 것:
  - 역할과 목표: 요청과 맥락을 보고 이번에 할 일을 스스로 정해 수행한다.
  - 사람의 지시: 요청에 원하는 행위가 적혀 있으면 따른다. 없으면 맥락으로 판단한다.
  - 맥락: 흔적(대상 저장소의 테스트, `.bbtg/manifest.json`, `.bbtg/runs/`, `.bbtg/decisions/`, git 이력)이 무엇이고 어디에 있는지. 읽을지, 무엇을 읽을지는 스스로 정한다.
  - 할 수 있는 일의 예: 설계 문서 1절 표의 상위 행위. 닫히지 않은 목록이며, 할 일이 없으면 하지 않는 것도 선택이라는 점.
  - 제약: 정책 요약을 따른다. 되돌리기 어려운 행위(삭제, 격리, 결함 보고 등) 전에 `request_action`을 부르고 불허되면 하지 않는다. 반영은 `request_commit`으로만 한다. 서비스의 결함에 맞춰 테스트의 단언을 바꾸지 않는다.
  - 모듈: 목록이 첫 입력에 온다. 쓸지, 무엇을 쓸지, 같은 세션에서 할지 별도 세션으로 띄울지를 스스로 정한다. 맞는 모듈이 없으면 직접 하거나 과제 설명만으로 위임한다.
  - 기록: 판단마다 `record_decision`으로 사안, 배경, 근거, 고른 것, 고르지 않은 대안을 남긴다. 이번 요청에 무엇을 할지 정한 판단은 `level: upper`로 남긴다.
  - 흔적 남기기: 일을 했으면 다음 실행이 읽을 수 있게 `.bbtg/manifest.json`을 갱신한다. 권장 형태를 예로 든다.
  - 끝맺음: 최종 응답에 무엇을 했고 왜 했는지, 하지 않은 것과 그 이유를 적는다.
- [ ] **Step 3: 모듈 9개를 쓴다.** 각 모듈은 설계 4.2의 형식(머리말 `name`, `summary`와 다섯 제목)을 따른다. 목표는 설계 4.2 표의 한 줄에서 출발한다. 다른 모듈의 이름을 적지 않는다. 대상 서비스(`auth-user`)에 특화된 지식을 적지 않는다. 직접 조사해서 확인한 사실만 규칙으로 적고, 근거를 `docs/decisions/`에 남긴다.
- [ ] **Step 4: 통과를 확인한다.** `uv run pytest tests/harness -q` 전체 통과(REQ-020의 정적 검사 포함).
- [ ] **Step 5: 매트릭스에서 REQ-004, REQ-020을 🟢로 바꾸고 커밋한다.**

### Task 11: J1 1회 측정과 비용 보고 (비용 듦, 승인 필요)

**REQ-IDs:** REQ-022, REQ-031

**Files:**
- Create: `tests/judgement/fixtures/with-tests.bundle`, `docs/checks/req031-checklist.md`, `docs/checks/2026-12-20-j1-first-run.md`

- [ ] **Step 1: 사용자에게 J1 1회 실행의 승인을 받는다.** Task 8에서 잰 값으로 어림한 예상 비용과, 정책의 `limits.max_cost`로 걸 상한을 알린다.
- [ ] **Step 2: 승인 뒤 1회 돌린다.** `BBTG_JUDGEMENT=1 BBTG_REPEAT=1 uv run pytest tests/judgement/test_contexts.py::test_req022_j1_new_change_generates -q`.
- [ ] **Step 3: 결과를 `docs/checks/2026-12-20-j1-first-run.md`에 적는다.** 판정 결과, 비용, 토큰 수, 걸린 시간, 세션 수, 에이전트가 고른 상위 행위와 근거(기록에서 인용), 막힌 곳을 적는다.
- [ ] **Step 4: 불합격이면 원인을 가린다.** 원인이 harness의 결함이면 재현 테스트를 `tests/harness/`에 먼저 쓰고 고친다. 원인이 선언(메인, 모듈)이면 선언을 고친다. 코드로 분기를 넣어 해결하지 않는다. 다시 돌릴 때마다 승인받는다.
- [ ] **Step 5: 합격하면 결과 저장소를 `with-tests.bundle`로 고정한다.** `git -C <결과 폴더> bundle create <경로> --all`.
- [ ] **Step 6: `docs/checks/req031-checklist.md`를 채운다.** 요구사항명세 REQ-031의 점검 항목마다 결과물의 어느 파일, 어느 줄이 근거인지 적는다. `test_req031`을 돌린다(런타임 호출 없이 컨테이너만 쓴다).
- [ ] **Step 7: 판단 층 전체의 예상 비용을 계산해 사용자에게 보고하고 커밋한다.** 계산식: (맥락 수 10 × 5회) × J1 1회 비용을 상한으로 두고, J2와 J7처럼 짧을 맥락은 따로 어림한다.

### Task 12: 판단 층 전체 실행과 선언 조정 (비용 듦, 승인 필요)

**REQ-IDs:** REQ-022, REQ-023, REQ-024, REQ-025, REQ-026, REQ-027, REQ-028, REQ-029, REQ-030, REQ-031, REQ-032, REQ-033

**Files:**
- Create: `docs/checks/stability-report.md`
- Modify: `agent/main.md`, `agent/modules/*/module.md`(필요할 때만)

- [ ] **Step 1: 사용자에게 전체 실행의 승인을 받는다.** Task 11 Step 7의 예상 비용과 실행 순서를 알린다.
- [ ] **Step 2: 맥락마다 1회씩 먼저 돌린다.** `BBTG_JUDGEMENT=1 BBTG_REPEAT=1 uv run pytest tests/judgement -q -x`. 순차로 돈다. 불합격한 맥락은 Task 11 Step 4의 방식으로 원인을 가리고 고친다.
- [ ] **Step 3: 선언을 고쳤으면 그 판단을 `docs/decisions/`에 남긴다.** 사안, 배경, 근거, 고르지 않은 대안을 적는다. 특정 맥락의 정답을 선언에 적어 넣지 않는다(예: "README만 바뀌면 아무것도 하지 마라"). 일반 원칙으로 적을 수 없으면 사용자에게 알린다.
- [ ] **Step 4: 맥락마다 5회씩 돌린다.** `BBTG_JUDGEMENT=1 uv run pytest tests/judgement -q`. 선언을 고친 뒤에는 고치기 전의 결과를 합산하지 않는다.
- [ ] **Step 5: 흔들림 보고서를 확인한다.** `docs/checks/stability-report.md`에 맥락별 합격 횟수와 결과 종류의 분포가 있다. 합격선(5회 중 4회)에 못 미친 맥락이 있으면 그대로 보고하고, 선언을 더 고칠지 사용자와 정한다.
- [ ] **Step 6: 뒷정리를 확인한다.** `docker ps -a --filter label=bbtg-run`이 비어 있고, `test_req033`이 통과한다.
- [ ] **Step 7: 매트릭스에서 통과한 REQ를 🟢로 바꾸고 커밋한다.** 각 🟢이 실제 통과한 테스트 이름과 맞는지 대조한다.

### Task 13: 두 번째 서비스(mindgraph)에서 확인 (비용 듦, 승인 필요)

**REQ-IDs:** REQ-034

**Files:**
- Create: `tests/judgement/fixtures/build_baseline_mindgraph.sh`, `tests/judgement/test_second_service.py`, `docs/checks/mindgraph-run.md`

- [ ] **Step 1: `tainted-spring-mindgraph`의 출발점 사본을 만든다.** Task 9의 스크립트와 같은 방식이다(`graphrag-blackbox/`와 `.git`을 지우고 새 첫 커밋).
- [ ] **Step 2: 한 컨테이너 안에서 PostgreSQL, Redis, Kafka와 서비스를 띄울 수 있는지 손으로 확인한다.** 안 되면 멈추고 사용자에게 실행 범위 정책을 넓힐지 확인한다.
- [ ] **Step 3: J1 외에 다시 돌릴 맥락을 사용자와 정하고, 예상 비용을 알려 승인받는다.**
- [ ] **Step 4: `test_req034_mindgraph_j1`을 쓰고 돌린다.** 선언과 모듈을 `mindgraph`에 맞춰 고치지 않는다. 불합격이면 `auth-user`에만 통하던 가정이 선언에 있는지 본다.
- [ ] **Step 5: 결과를 `docs/checks/mindgraph-run.md`에 적고, 매트릭스에서 REQ-034를 갱신하고 커밋한다.**

### Task 14: 문서와 마무리

**REQ-IDs:** (문서 전용. 외부에서 관측되는 행위를 바꾸지 않는다.)

**Files:**
- Create: `README.md`
- Modify: `docs/superpowers/specs/2026-12-20-agentic-blackbox-design.md`, `docs/superpowers/requirements/2026-12-20-agentic-blackbox-requirements.md`

- [ ] **Step 1: `README.md`를 쓴다.** `writing-documentation` 스킬을 따른다. 담을 것: 무엇을 하는 도구인가, 준비물(Docker, uv, claude CLI), 설치, 이미지 만들기, 첫 실행(`bbtg run ...`), 정책 파일의 항목, 모듈을 더하는 법, 알림 통로를 더하는 법, 런타임 어댑터를 더하는 법, 판단 기록을 읽는 법, 테스트 돌리는 법(결정적 층과 판단 층).
- [ ] **Step 2: 프로젝트를 모르는 서브에이전트에게 README만 주고 설치부터 결정적 층 테스트 실행까지 따라 하게 한다.** 막힌 곳을 고친다. 실제 런타임 호출은 시키지 않는다.
- [ ] **Step 3: 설계 문서와 요구사항명세를 구현과 맞춘다.** 구현하면서 달라진 곳(모듈 구성, 도구 인자, 정책 항목)을 고친다.
- [ ] **Step 4: 전체 테스트를 돌린다.** `uv run pytest tests/harness -q` 전체 통과. 판단 층은 Task 12, 13의 결과를 쓴다. 남은 컨테이너가 없는지 확인한다.
- [ ] **Step 5: 코드 리뷰를 한다.** 명세 준수 리뷰를 먼저, 그다음 `pr-review-toolkit:code-reviewer`로 품질 리뷰를 한다. 지적마다 고치거나 한 줄 이유를 달아 기각한다.
- [ ] **Step 6: 커밋하고, 바뀐 문서를 Google Drive와 Evernote에 다시 올린다.**

## 완료의 정의

- 추적 매트릭스의 대상 36개(Must 35 + Should 1. 구현 중 REQ-038, REQ-039가 더해졌다)가 모두 🟢이고, 각각이 실제 통과한 테스트 이름과 맞는다.
- `uv run pytest tests/harness -q`가 전체 통과한다.
- 판단 층의 각 맥락이 5회 중 4회 이상 합격했고, 흔들림 보고서가 있다.
- 실행 뒤 `bbtg-run` 표식의 컨테이너가 남아 있지 않다.
- README만 보고 설치와 첫 실행을 따라 할 수 있다.
