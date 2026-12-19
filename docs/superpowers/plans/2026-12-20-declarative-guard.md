# 선언형 변형(정책 + 가드) 구현 계획

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 순서를 적지 않은 정책 파일과 가드로, 에이전트가 도구 순서를 스스로 정해 REST 블랙박스 테스트를 생성하는 `run-declarative` 명령을 만든다.

**Architecture:** 준비와 마감은 `phase1`의 `_Run` 메서드를 그대로 쓴다. 그 사이에 에이전트 세션 하나를 두고, 에이전트의 모든 행동은 kiro가 띄우는 MCP 프록시를 거쳐 오케스트레이터 프로세스 안의 가드 본체로 온다. 가드는 `when` 조건, 상한, 사유 기록을 강제한 뒤 실제 도구(렌더러, 게이트, SUT 요청)를 부른다.

**Tech Stack:** Python 3.11+, PyYAML, jsonschema, pytest. MCP와 ACP는 표준 라이브러리로 직접 구현한다(새 의존성 없음).

**Spec:** `docs/superpowers/specs/2026-12-20-declarative-guard-design.md`
**요구사항명세:** `docs/superpowers/requirements/2026-12-20-declarative-guard-requirements.md` (REQ-001~030, 완료 정의는 Must 29개 green)

## Global Constraints

- Python은 `/opt/homebrew/bin/python3.12`로 만든 `.venv`를 쓴다. 시스템 `python3`(3.9.6)는 쓰지 않는다.
- 테스트는 항상 이 환경으로 돌린다: `env -u SECRETARY_ROOT GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1 PYTHONPATH=src .venv/bin/pytest …`. 이 Mac의 전역 git 설정과 `SECRETARY_ROOT` 변수가 기존 테스트 64건을 떨어뜨리기 때문이다(실측 I-18, I-19).
- 새 런타임 의존성을 추가하지 않는다. `tests/test_no_vendor_sdk.py`가 통과해야 한다.
- 기존 `run` 명령과 기존 테스트의 동작을 바꾸지 않는다. Task 0의 기준 결과에서 통과하던 테스트는 계속 통과해야 한다.
- kiro-cli를 실행하지 않는다. docker를 띄우지 않는다. 어디에도 push하지 않는다.
- 새 코드는 `src/agentic_bbtg/declarative/` 아래에, 새 테스트는 `tests/declarative/` 아래에 둔다.
- 수용 테스트 이름은 요구사항명세의 추적 매트릭스와 글자 그대로 같아야 한다(`test_req0NN_…`).
- 제품 코드와 프롬프트에 도구 순서를 적지 않는다. 순서는 테스트의 대본에만 있다.
- `.codegraph/`는 커밋하지 않는다.
- 문서 산문은 한국어, 코드·식별자·커밋 메시지는 영어.

## Review Focus

명세가 말하지 않았지만 실제로 부딪힐 입력이다. 각 줄의 테스트는 괄호 안 Task에 들어 있다.

1. 대상 이름에 공백, 슬래시, 중괄호가 있다(`GET /stats/owners/{ownerId}/pets`). 상태 키와 파일 이름으로 써도 깨지지 않아야 한다. (Task 2)
2. 에이전트가 인자를 틀리게 보낸다: 문자열 자리에 객체, 모르는 인자, 수 MB짜리 spec. 가드는 예외로 죽지 않고 거부로 답해야 한다. (Task 2)
3. macOS의 유닉스 소켓 경로는 104바이트를 넘지 못한다. 상태 디렉터리가 깊어도 소켓이 열려야 한다. (Task 5)
4. 가드 본체가 먼저 죽거나 소켓이 닫히면 프록시가 멈춰 있지 않고 도구 오류로 답해야 한다. (Task 5)
5. 게이트가 도는 중에 세션이 취소된다. 마감은 진행 중인 호출이 끝나거나 중단된 뒤에 시작해야 하고, 중간 상태의 대상을 커밋하지 않아야 한다. (Task 8)

## 파일 구조

| 파일 | 책임 |
|---|---|
| `src/agentic_bbtg/declarative/policy.yaml` | 기본 정책(목표, 제약, 선호, 도구와 `when`) |
| `src/agentic_bbtg/schemas/declarative-policy.json` | 정책 스키마(`additionalProperties: false`) |
| `src/agentic_bbtg/declarative/policy.py` | 정책 로드, 조직 상한과 병합, 조건 이름 검사 |
| `src/agentic_bbtg/declarative/state.py` | 가드 상태와 저장 |
| `src/agentic_bbtg/declarative/conditions.py` | `when` 조건 이름 → 판정 함수 |
| `src/agentic_bbtg/declarative/guard.py` | 가드 본체: 조건·상한·사유 검사, 도구 실행, 호출 기록 |
| `src/agentic_bbtg/declarative/backend.py` | 도구 백엔드 Protocol과 결과 타입 |
| `src/agentic_bbtg/declarative/server.py` | 가드 본체를 유닉스 소켓으로 내놓는 서버 |
| `src/agentic_bbtg/declarative/mcp_proxy.py` | kiro가 띄우는 stdio MCP 서버(단독 실행 스크립트, 표준 라이브러리만) |
| `src/agentic_bbtg/declarative/pipeline_backend.py` | 실제 도구 백엔드(렌더러, 게이트, probe, defer) |
| `src/agentic_bbtg/declarative/session.py` | 에이전트 세션 한 번: 프로필 확인, 프롬프트, 감시, 취소 |
| `src/agentic_bbtg/declarative/run.py` | `run_declarative`: 준비 → 세션 → 마감 |
| 수정: `gates.py` | 검증 단계와 실행 단계 분리, surefire 실패 메시지 파싱 |
| 수정: `pipeline.py`, `guardrails/containers.py` | 빌드 환경의 `probe` |
| 수정: `runners/kiro.py`, `runners/acp.py` | 가드 프로필, 세션 모드 |
| 수정: `cli.py`, `config/defaults.yaml`, `schemas/config.json`, `progress.py` | 하위 명령, `declarative.*` 설정, `guard-calls` 산출물 |
| `tests/declarative/` | 수용 테스트, 단위 테스트, 가짜 백엔드, 대본 에이전트 |

## 실행 순서와 병렬 묶음

| 묶음 | Task | 비고 |
|---|---|---|
| 1 | Task 0 | 혼자 |
| 2 | Task 1, Task 3, Task 4 | 서로 다른 파일. 병렬 |
| 3 | Task 2, Task 6 | 병렬 |
| 4 | Task 5, Task 7 | 병렬 |
| 5 | Task 8 | 혼자 |
| 6 | Task 9 | 혼자 |

같은 체크아웃에서 병렬로 일하는 작업자는 커밋하지 않는다. 묶음이 끝나면 관리자가 묶음 단위로 커밋한다.

---

### Task 0: 환경과 기준 결과

**REQ-IDs:** REQ-027

**Files:**
- Create: `docs/declarative/baseline-tests.md`
- Modify: `.git/info/exclude` (`.codegraph/`, `.venv/` 추가. 추적되는 파일은 바꾸지 않는다)

- [x] **Step 1:** `/opt/homebrew/bin/python3.12 -m venv .venv && .venv/bin/pip install -e '.[test]'`
- [x] **Step 2:** Global Constraints의 환경으로 `pytest -q --ignore=tests/e2e`와 `pytest -q tests/e2e`를 돌린다.
- [x] **Step 3:** `docs/declarative/baseline-tests.md`에 커밋 `eba129f`, 명령, 통과·실패·건너뜀 수, 실패한 테스트 id 목록을 적는다. 이 목록이 REQ-027의 "분기 시점에 통과하던 테스트" 기준이다.

### Task 1: 가드 수용 테스트 (실패하는 상태로)

**REQ-IDs:** REQ-001, REQ-003, REQ-004, REQ-005, REQ-006, REQ-007, REQ-008, REQ-009, REQ-010, REQ-011, REQ-012, REQ-013, REQ-014, REQ-015, REQ-016, REQ-017, REQ-018, REQ-029

**Files:**
- Create: `tests/declarative/__init__.py`, `tests/declarative/fakes.py`, `tests/declarative/test_at_guard.py`

**Interfaces:**
- Consumes (Task 2가 만든다. 이 Task에서는 import가 실패해도 된다):
  - `agentic_bbtg.declarative.policy`: `load_policy(path: Path | None, org_limits: Limits) -> Policy`, `Limits(runs_per_target: int, probes_per_target: int, tool_calls_per_run: int)`, `PolicyError`
  - `agentic_bbtg.declarative.guard`: `Guard(policy, backend, *, state_path: Path, log_path: Path, scanner: Callable[[str], str | None] = lambda text: None, clock=time.time)`, `Guard.call(tool: str, args: dict) -> GuardReply`, `Guard.allowed_tools(target: str | None) -> frozenset[str]`, `Guard.passed_targets() -> list[str]`
  - `GuardReply(outcome: Literal["ok", "fail", "rejected"], detail: dict, unmet: tuple[str, ...] = ())`
  - `agentic_bbtg.declarative.backend`: `ToolBackend` Protocol, `ToolResult(ok: bool, detail: dict)`, `SpecError(pointer: str, message: str)`
- Produces: `tests/declarative/fakes.py`의 `FakeBackend(targets: list[str], *, run_results: dict[str, list[ToolResult]], validate_results=…, probe_response=…, spec_errors=…)`. 호출된 도구 이름을 `calls: list[tuple[str, str | None]]`에 쌓는다. Task 5와 Task 7이 다시 쓴다.

- [x] **Step 1:** `fakes.py`에 `FakeBackend`를 쓴다. `ToolBackend`의 메서드는 Task 2의 Interfaces에 있다.
- [x] **Step 2:** `test_at_guard.py`에 매트릭스의 가드 수준 테스트 18개를 쓴다. 각 테스트의 Given-When-Then은 요구사항명세의 수용기준을 그대로 옮긴다. 값은 다음으로 고정한다.
  - 대상은 `"GET /stats/vets"`와 `"GET /stats/owners/{ownerId}/pets"` 두 개.
  - 조직 상한은 `Limits(runs_per_target=3, probes_per_target=5, tool_calls_per_run=80)`.
  - REQ-004는 거부 응답의 `unmet`에 조건 이름(`has_spec`, `rendered_current`, `validated_current`)이 있는지 본다.
  - REQ-013은 `FakeBackend`가 `ToolResult(False, {"gate": "green", "failures": [{"case": "non_numeric_owner_id", "expected_status": 400, "actual_status": 404}]})`를 주게 하고, 가드 응답 `detail["failures"]`가 같은지 본다.
  - REQ-018은 스레드 40개(같은 대상에 `edit-spec` 20, `render` 20)를 `threading.Barrier`로 동시에 출발시킨다.
  - REQ-029는 `scanner`가 `"token"`을 돌려주게 하고, 응답과 `log_path` 파일 어디에도 본문 문자열이 없는지 본다.
- [x] **Step 3:** 돌려서 전부 실패(import 오류 포함)하는지 확인한다: `pytest -q tests/declarative/test_at_guard.py`.

### Task 2: 정책, 상태, 조건, 가드 본체

**REQ-IDs:** REQ-001, REQ-003, REQ-004, REQ-005, REQ-006, REQ-007, REQ-008, REQ-009, REQ-010, REQ-011, REQ-012, REQ-013, REQ-014, REQ-015, REQ-016, REQ-017, REQ-018, REQ-029

**Files:**
- Create: `src/agentic_bbtg/declarative/{__init__,policy,state,conditions,guard,backend}.py`, `src/agentic_bbtg/declarative/policy.yaml`, `src/agentic_bbtg/schemas/declarative-policy.json`
- Test: `tests/declarative/test_at_guard.py`(Task 1), `tests/declarative/test_guard_inputs.py`(새로)

**Interfaces:**
- Produces:
  - `Policy(goal: str, constraints: tuple[dict, ...], preferences: tuple[str, ...], tools: tuple[ToolSpec, ...], limits: Limits)`, `ToolSpec(name: str, does: str, when: tuple[str, ...], takes_target: bool)`
  - `Policy.tool_definitions() -> list[dict]`: MCP `tools/list` 항목(`name`, `description`, `inputSchema`). 모든 가드 도구의 `inputSchema`는 `reason`, `alternatives`를 필수로 갖는다.
  - `ToolBackend` 메서드: `facts() -> dict`, `probe(target, method, path, headers) -> ToolResult`, `check_spec(target, spec: dict) -> None`(틀리면 `SpecError`), `render(target, spec: dict) -> ToolResult`, `validate(target) -> ToolResult`, `run(target) -> ToolResult`, `defer(target, reason: str) -> None`
  - 가드 도구 이름: `facts`, `probe-sut`, `write-spec`, `edit-spec`, `render`, `validate`, `run`, `defer`, `finish`
  - 조건 이름: `target_selected`, `has_spec`, `rendered_current`, `validated_current`, `under_attempt_limit`, `under_probe_limit`. 판정식은 설계 4.4의 표 그대로다.
  - 호출 기록 한 줄(`log_path`, JSONL): `ts`, `tool`, `target`, `reason`, `alternatives`, `outcome`, `detail`, `rejection`.
  - 상태 파일(`state_path`, JSON): 실행 단위 `tool_calls`, `finished`, 대상별 `spec_version`, `rendered_version`, `validated_version`, `runs`, `probes`, `last_run`(`spec_version`, `passed`), `deferred`, 그리고 대상별 현재 spec.

**결정 사항:**
- 가드는 한 프로세스 안에서 `threading.Lock` 하나로 호출을 직렬 처리한다. 상태 파일은 호출이 끝날 때마다 임시 파일에 쓰고 `os.replace`로 바꾼다.
- 검사 순서: 종료 여부 → 도구 이름 → 인자 형식 → 사유·대안 → 도구 호출 상한(`finish`는 면제) → 대상 → `finish` 상태 조건 → `when`. 처음 걸린 것으로 거부한다.
- `tool_calls`는 거부된 호출도 센다.
- `write-spec`과 `edit-spec`은 둘 다 spec 전체를 받는다. `check_spec`이 통과하면 저장하고 `spec_version`을 1 올린다. `SpecError`면 `outcome="fail"`이고 `detail`에 `pointer`와 `message`를 준다.
- `render`가 성공하면 `rendered_version = spec_version`, `validate`가 성공하면 `validated_version = rendered_version`. `run`은 성공·실패와 무관하게 `runs`를 1 올리고 `last_run`을 쓴다.
- `probe-sut`: 메서드는 `GET`, `HEAD`만. `path`는 `/`로 시작해야 하고 `://`나 `//`로 시작하는 값은 거부한다. 응답 본문은 4000자로 자르고, `scanner(본문)`이 값을 돌려주면 `outcome="fail"`, `detail={"error": "response withheld: secret-like content"}`로 답한다. 본문은 기록하지 않는다.
- `finish`의 `status`는 `success`, `partial`, `stopped`. 조건은 설계 4.3의 6번 그대로다.
- `passed_targets()`: `last_run.passed`이고 `last_run.spec_version == spec_version == validated_version`인 대상.
- 정책의 상한이 조직 상한보다 크면 `PolicyError`. 조건 이름이 `CONDITIONS`에 없으면 `PolicyError`이고 메시지에 그 이름이 들어간다.

- [x] **Step 1:** Review Focus 1·2의 테스트를 `test_guard_inputs.py`에 쓴다.
  - `test_target_names_with_slashes_and_braces_round_trip`: 대상 `"GET /stats/owners/{ownerId}/pets"`로 `write-spec → render`를 하고 새 `Guard`를 같은 `state_path`로 만들어 `allowed_tools`가 같은지 본다.
  - `test_malformed_arguments_are_rejected_not_raised`: `args`가 `{"reason": {"x": 1}}`, 모르는 키 포함, `target`이 정수, 2 MB짜리 spec인 네 경우 모두 `outcome == "rejected"`이고 예외가 없다. spec 크기 상한은 256 KiB다.
- [x] **Step 2:** 실패 확인.
- [x] **Step 3:** 위 Interfaces와 결정 사항대로 구현한다. `policy.yaml`의 도구 `when`은 설계 4.2 표 그대로다.
- [x] **Step 4:** `pytest -q tests/declarative/test_at_guard.py tests/declarative/test_guard_inputs.py`가 전부 통과한다.

### Task 3: 게이트를 검증 단계와 실행 단계로 나누기

**REQ-IDs:** REQ-013, REQ-027

**Files:**
- Modify: `src/agentic_bbtg/gates.py` (`check_attempt` `:1219` 부근, `parse_surefire` `:421` 부근)
- Test: `tests/declarative/test_gates_split.py`, 기존 `tests/test_gates.py`

**Interfaces:**
- Produces:
  - `gates.validate_attempt(target, files, attempt, ctx) -> ValidatedAttempt`: paths, static, compile, template 게이트만 돈다. `ValidatedAttempt`는 `gates: list[GateResult]`, `ok: bool`과 실행 단계가 이어 쓸 값(`head`, `fqcn`, `module`, `ids`, `compile_tree` 등)을 가진다.
  - `gates.run_attempt(validated: ValidatedAttempt, ctx) -> AttemptResult`: green과 coverage를 돈다. 돌려주는 `AttemptResult.gates`는 검증 단계의 결과를 포함한다.
  - `check_attempt`는 두 함수를 이어 부르고 지금과 같은 `AttemptResult`를 돌려준다.
  - `gates.make_gate_context(...)`: `run_gates`가 안에서 만들던 `_Ctx`를 밖에서 만들 수 있게 하는 공개 함수. 인자는 `run_gates`의 것을 따른다.
  - `gates.surefire_failures(xml_text: str) -> list[CaseFailure]`, `CaseFailure(case: str, message: str, expected_status: int | None, actual_status: int | None)`. 상태 코드는 메시지의 `Expected status code <N> but was <M>`에서 읽고, 그 형식이 아니면 둘 다 `None`이다.
  - green 게이트 실패 `GateResult.detail`에 `failures: list[dict]`(위 `CaseFailure`의 필드)가 더해진다. 기존 키는 그대로 둔다.

- [x] **Step 1:** `test_gates_split.py`를 쓴다.
  - `test_surefire_failures_reads_expected_and_actual`: `<failure message="1 expectation failed.&#10;Expected status code &lt;400&gt; but was &lt;404&gt;.">`가 든 XML에서 `expected_status == 400`, `actual_status == 404`.
  - `test_surefire_failures_keeps_message_when_format_differs`: `message="boom"`이면 `message == "boom"`, 상태 코드는 `None`.
  - `test_validate_then_run_equals_check_attempt`: 기존 `tests/test_gates.py`의 대역으로 같은 입력에 대해 `run_attempt(validate_attempt(...))`와 `check_attempt(...)`의 게이트 이름·상태 목록이 같다.
  - `test_validate_failure_does_not_run_tests`: 컴파일이 실패하면 `validate_attempt(...).ok`가 거짓이고 테스트 실행 명령이 한 번도 나가지 않는다.
- [x] **Step 2:** 실패 확인.
- [x] **Step 3:** 구현한다. 클로저가 공유하던 `state` dict를 `ValidatedAttempt`로 옮긴다.
- [x] **Step 4:** `pytest -q tests/declarative/test_gates_split.py tests/test_gates.py tests/test_pipeline.py`가 통과한다.

### Task 4: `probe`, 설정 키, 호출 기록 산출물

**REQ-IDs:** REQ-008, REQ-011, REQ-017, REQ-027

**Files:**
- Modify: `src/agentic_bbtg/pipeline.py`(`BuildEnvironment` Protocol `:215`, `ContainerBuild` `:1714`), `src/agentic_bbtg/config/defaults.yaml`, `src/agentic_bbtg/schemas/config.json`, `src/agentic_bbtg/progress.py`(`ARTIFACTS` `:95`)
- Create: `src/agentic_bbtg/schemas/guard-calls.json`
- Test: `tests/declarative/test_probe_and_config.py`, 기존 대역(`tests/test_pipeline.py`의 `FakeBuild`, `tests/e2e/harness`의 `E2EBuild`)에 `probe` 추가

**Interfaces:**
- Produces:
  - `BuildEnvironment.probe(method: str, path: str, headers: Mapping[str, str], timeout: float) -> ProbeResponse`, `ProbeResponse(status: int, headers: dict[str, str], body: str)`. `ContainerBuild.probe`는 빌드 컨테이너에서 `curl -sS -i --max-time <timeout> -X <method> http://sut:<port><path>`를 돌리고 출력을 파싱한다. 연결 실패는 `ProbeError`.
  - 설정 `declarative.probes_per_target`(기본 5), `declarative.tool_calls_per_run`(기본 80), `declarative.session_timeout_sec`(기본 1500), `declarative.probe_timeout_sec`(기본 10). 조직 정책에서만 바꾼다. 대상당 `run` 상한은 기존 `limits.regenerate_loop`를 쓴다.
  - 실행 산출물 `guard-calls`: `{"calls": [<Task 2의 호출 기록 한 줄>, …]}`. 기존 `gates` 산출물과 같은 방식으로 저장한다.

- [x] **Step 1:** 테스트를 쓴다.
  - `test_probe_parses_status_headers_body`: `curl -i` 출력 대역(`HTTP/1.1 404 \r\nContent-Type: application/json\r\n\r\n{"a":1}`)에서 `status == 404`, 본문 `{"a":1}`.
  - `test_probe_reports_connection_failure`: 반환 코드 7이면 `ProbeError`.
  - `test_declarative_defaults_load`: 기본 설정에서 네 값이 위와 같다.
  - `test_repo_config_cannot_raise_declarative_limits`: 저장소 설정이 `tool_calls_per_run: 500`을 주면 설정 로드가 거부한다.
  - `test_guard_calls_artifact_round_trips`: 호출 2건을 저장하고 다시 읽으면 같다.
- [x] **Step 2:** 실패 확인.
- [x] **Step 3:** 구현한다.
- [x] **Step 4:** `pytest -q tests/declarative/test_probe_and_config.py tests/test_config.py tests/test_pipeline.py tests/test_progress.py`가 통과한다.

### Task 5: 가드 서버와 MCP 프록시

**REQ-IDs:** REQ-017, REQ-018, REQ-028

**Files:**
- Create: `src/agentic_bbtg/declarative/server.py`, `src/agentic_bbtg/declarative/mcp_proxy.py`
- Test: `tests/declarative/test_proxy.py`

**Interfaces:**
- Consumes: `Guard.call`, `Policy.tool_definitions()`, `FakeBackend`
- Produces:
  - `GuardServer(guard, *, on_call: Callable[[str], None] | None = None)`: `start() -> Path`(소켓 경로), `stop_accepting()`, `close()`. 요청은 한 줄 JSON `{"tool": str, "args": dict}`, 응답은 한 줄 JSON `{"outcome", "detail", "unmet"}`.
  - 소켓은 `tempfile.mkdtemp(prefix="abg-")`로 만든 0700 디렉터리 안의 `g.sock`(0600)이다. 상태 디렉터리나 스냅샷 안에 두지 않는다. `close()`가 디렉터리를 지운다.
  - `GuardServer.close()`는 진행 중인 호출이 끝날 때까지 기다린다.
  - 프록시 실행: `<python> <mcp_proxy.py의 경로> --socket <경로> --tools <도구 정의 JSON 파일>`. 표준 라이브러리만 쓰고 `agentic_bbtg`를 import하지 않는다.
  - 프록시는 MCP의 `initialize`, `notifications/initialized`, `tools/list`, `tools/call`을 처리한다. `tools/call` 결과는 `{"content": [{"type": "text", "text": <가드 응답 JSON>}], "isError": <outcome이 ok가 아니면 true>}`다.
  - `mcp_proxy.MCP_SERVER_NAME = "bbtg-guard"`

- [x] **Step 1:** `test_proxy.py`를 쓴다. 프록시를 subprocess로 띄우고 stdin/stdout으로 MCP를 말한다.
  - `test_tools_list_matches_policy`: `tools/list`의 이름 집합이 정책의 가드 도구 9개와 같다.
  - `test_tools_call_reaches_guard_and_is_recorded`: `facts` 호출이 `ok`로 돌아오고 호출 기록이 1건 늘어난다.
  - `test_rejection_is_returned_as_tool_error`: spec 없는 대상의 `render`는 `isError`가 참이고 본문에 `has_spec`이 있다.
  - `test_socket_opens_under_a_deep_state_dir`(Review Focus 3): 200자가 넘는 경로를 `state_path`로 줘도 `start()`가 성공한다.
  - `test_proxy_answers_when_guard_is_gone`(Review Focus 4): 서버를 `close()`한 뒤의 `tools/call`이 5초 안에 `isError`로 답한다.
- [x] **Step 2:** 실패 확인.
- [x] **Step 3:** 구현한다.
- [x] **Step 4:** `pytest -q tests/declarative/test_proxy.py`가 통과하고, 테스트가 띄운 프록시 프로세스가 남지 않는다(테스트 픽스처가 PID로 종료하고 확인한다).

### Task 6: 가드 프로필과 세션 모드, 대본 에이전트

**REQ-IDs:** REQ-024, REQ-025, REQ-027

**Files:**
- Modify: `src/agentic_bbtg/runners/kiro.py`(프로필 `:94`, `:125`, 명령 `:179`), `src/agentic_bbtg/runners/acp.py`
- Create: `src/agentic_bbtg/declarative/session.py`, `tests/declarative/scripted_agent.py`
- Test: `tests/declarative/test_session.py`, 기존 `tests/test_kiro_adapter.py`

**Interfaces:**
- Produces:
  - `kiro.GUARD_PROFILE_NAME = "agentic-bbtg-guard"`
  - `kiro.guard_profile(tool_names: Sequence[str], proxy_command: Sequence[str]) -> dict`: 0단계에서 확인한 형식이다. `tools`와 `allowedTools`는 `["read", "grep", "glob"] + [f"@bbtg-guard/{name}" …]`, `mcpServers`는 `{"bbtg-guard": {"command": proxy_command[0], "args": proxy_command[1:]}}`, `resources: []`, `hooks: {}`, `includeMcpJson: false`.
  - `session.run_session(*, command: Sequence[str], profile: dict, snapshot_dir: Path, prompt: str, guard_tools: Sequence[str], timeout_sec: float, on_block, on_metering=None, env=None) -> SessionResult`
  - `SessionResult(status: Literal["ended", "cancelled", "profile-mismatch", "violation"], reason: str, prompts_sent: int, credits: float | None, seconds: float, tool_calls: int)`
  - `tests/declarative/scripted_agent.py`: `kiro-cli`라는 이름으로 불릴 수 있는 가짜 에이전트. ACP 서버로 동작하고, 프로세스 작업 폴더의 `.kiro/agents/<--agent 값>.json`에서 MCP 서버 명령을 읽어 띄운 뒤 대본대로 `tools/call`을 보낸다. 대본은 환경 변수 `SCRIPTED_AGENT_SCRIPT`가 가리키는 JSON 파일이다.
    ```json
    {"mode_id": "agentic-bbtg-guard", "extra_tools": [],
     "steps": [{"call": "facts", "args": {"reason": "r", "alternatives": "a"}},
               {"acp_tool": {"kind": "execute", "title": "shell"}},
               {"hang": true}]}
    ```
    가드 도구를 부를 때마다 `session/update`의 `tool_call`과 `tool_call_update`를 낸다(`kind: "other"`, `title: "bbtg-guard/<도구>"`). 받은 `session/prompt` 수와 본문을 `SCRIPTED_AGENT_LOG`가 가리키는 파일에 적는다.

**결정 사항:**
- 세션은 프로필과 프록시를 위한 임시 프로세스 작업 폴더를 만들고 `.kiro/agents/agentic-bbtg-guard.json`을 쓴다. ACP 세션 작업 폴더는 스냅샷이다. `session/new`의 `mcpServers`는 빈 목록이다.
- 프롬프트를 보내기 전에 두 가지를 확인한다. `currentModeId == GUARD_PROFILE_NAME`, 그리고 `_kiro.dev/commands/execute`의 `/tools` 결과 이름 집합이 `{"read", "grep", "glob"} ∪ guard_tools`와 정확히 같음. 어긋나면 `status="profile-mismatch"`, `prompts_sent == 0`이고 `reason`에 기대값과 실제값의 차이가 들어간다.
- 프롬프트는 `prompt` 그대로 보낸다. 기존 `_prompt_text`의 "JSON 하나로만 답하라" 접미와 스키마를 붙이지 않는다.
- 도구 알림 판정: `read`·`search` 종류는 기존 스냅샷 경로 검사를 그대로 쓴다. 그 밖의 종류는 `title`이나 `rawInput`에서 서버 이름 `bbtg-guard`와 `guard_tools` 중 하나가 확인될 때만 허용한다. 그 밖은 위반이다. 위반이면 `on_block`을 부르고 세션을 취소하고 `status="violation"`으로 끝낸다. 실제 kiro가 MCP 호출을 어떤 모양으로 알리는지는 확인되지 않았으므로 판정을 함수 하나(`is_guard_call(update: Mapping, guard_tools) -> bool`)로 두어 실측 뒤 고치기 쉽게 한다.
- 프롬프트당 읽기 상한은 적용하지 않는다. 시간 상한은 `timeout_sec`이고, 넘으면 `session/cancel` 뒤 기존 유예 시간(5초)을 두고 프로세스 그룹을 종료한다. `status="cancelled"`.
- 기존 `AcpRunner`의 연결·취소·계량 코드를 재사용한다. 필요한 만큼만 공개하거나 인자를 더하고, 기존 `prompt()` 경로의 동작은 바꾸지 않는다.
- `kiro_command`는 `--agent agentic-bbtg-guard`도 허용한다. 설정의 `tool_profile` enum에는 넣지 않는다(이 프로필은 `run-declarative`만 쓴다).

- [x] **Step 1:** `scripted_agent.py`를 쓴다.
- [x] **Step 2:** `test_session.py`를 쓴다. 가드는 `FakeBackend`와 Task 5의 `GuardServer`를 쓴다(Task 5가 아직 없으면 테스트 안의 최소 대역 소켓 서버를 쓴다).
  - `test_guard_calls_do_not_end_the_session`: 가드 도구 3개를 부르는 대본에서 `status == "ended"`, `tool_calls == 3`.
  - `test_mode_mismatch_sends_no_prompt`: `mode_id: "kiro_default"`면 `status == "profile-mismatch"`, `prompts_sent == 0`, `reason`에 두 이름이 있다.
  - `test_extra_tool_sends_no_prompt`: `extra_tools: ["shell"]`이면 `profile-mismatch`이고 `reason`에 `shell`이 있다.
  - `test_non_guard_tool_is_a_violation`: `acp_tool` 단계에서 `status == "violation"`이고 `on_block`이 한 번 불린다.
  - `test_timeout_cancels_and_leaves_no_process`: `hang` 대본과 `timeout_sec=2`에서 `status == "cancelled"`이고 에이전트와 프록시 프로세스가 남지 않는다.
  - `test_prompt_has_no_json_suffix`: 로그에 적힌 프롬프트가 준 `prompt`와 글자 그대로 같다.
- [x] **Step 3:** 실패 확인.
- [x] **Step 4:** 구현한다.
- [x] **Step 5:** `pytest -q tests/declarative/test_session.py tests/test_kiro_adapter.py tests/test_acceptance.py`가 통과한다.

### Task 7: 끝에서 끝 수용 테스트 (실패하는 상태로)

**REQ-IDs:** REQ-002, REQ-019, REQ-020, REQ-021, REQ-022, REQ-024, REQ-025, REQ-026, REQ-028, REQ-030

**Files:**
- Create: `tests/declarative/test_at_e2e.py`, `tests/declarative/e2e_entry.py`, `tests/declarative/conftest.py`

**Interfaces:**
- Consumes: `scripted_agent.py`(Task 6), 기존 `tests/e2e/harness`(`TargetRepo.synthetic_rest`, `entry.py`가 `Services`에 빌드 대역을 끼우는 방식, `Outcome.read`), `tests/test_live.py:71-89`의 `kiro-cli` 대역 실행 파일 선례
- Produces: 픽스처 `declarative_run(script: dict, *, policy: dict | None = None, org_policy_overrides: dict | None = None, build: dict | None = None) -> Outcome`. `agentic-bbtg run-declarative`를 subprocess로 실행한다. `PATH` 맨 앞에 `scripted_agent.py`를 부르는 `kiro-cli` 실행 파일을 둔다. `build`는 대상별 `validate`/`run` 결과와 `probe` 응답을 정한다. `Outcome`은 종료 코드, 결과 JSON, 작업 브랜치의 파일 목록, 백로그, 호출 기록(`guard-calls`), 판단 기록, 보낸 프롬프트 수를 준다.

**결정 사항:**
- CLI는 `agentic-bbtg run-declarative`이고 `run`과 같은 인자에 `--policy <파일>`(선택)을 더 받는다.
- 조직 정책은 `runtime.default: kiro`, `containers.allow_host_agent: true`, `agent_image` 없음이다.
- 빌드 대역이 실패를 만들 때 surefire XML의 메시지는 `Expected status code <400> but was <404>` 형식으로 쓴다.
- 종료 코드 기대값: 정상 종료와 상한 도달 뒤 `stopped`는 0, 세션이 시간 상한으로 취소되면 5, 정책 오류는 2, 프로필 불일치와 컨테이너 모드는 4.
- REQ-025의 기대: 위반이 나면 그 세션에서 나온 것은 아무것도 커밋하지 않는다(커밋 0건). 모든 대상은 사유 `guardrail`로 백로그에 가고 종료 코드는 0이다.
- REQ-020의 프롬프트 검사: 로그의 프롬프트에 가드 도구 이름 둘 이상을 화살표나 "다음에", "then", "먼저"로 잇는 문장이 없다. 정규식 하나로 본다.
- REQ-028: 실행 중 스냅샷을 훑기 위해 대본의 `hang` 단계 동안 테스트가 스냅샷 디렉터리를 검사한다. `state`, `guard-calls`, `.sock`, 대본 파일 이름이 없어야 한다.

- [x] **Step 1:** 픽스처와 `e2e_entry.py`를 쓴다.
- [x] **Step 2:** 매트릭스의 E2E 테스트 10개를 요구사항명세의 수용기준대로 쓴다.
- [x] **Step 3:** 돌려서 전부 실패하는지 확인한다(하위 명령이 없어 종료 코드 2 또는 3).

### Task 8: 실제 도구 백엔드, `run_declarative`, CLI

**REQ-IDs:** REQ-002, REQ-013, REQ-019, REQ-020, REQ-021, REQ-022, REQ-024, REQ-025, REQ-026, REQ-028, REQ-029, REQ-030

**Files:**
- Create: `src/agentic_bbtg/declarative/pipeline_backend.py`, `src/agentic_bbtg/declarative/run.py`
- Modify: `src/agentic_bbtg/cli.py`
- Test: `tests/declarative/test_at_e2e.py`(Task 7), `tests/declarative/test_run_finalize.py`(새로)

**Interfaces:**
- Consumes: `_Run`의 메서드(조사 결과 기준 `pipeline.py`의 `seed_budget`, `config_changes`, `ensure_ledger_ref`, `make_snapshot`, `context_reuse`, `collect_context`, `get_build`, `base_coverage`, `generation_problem`, `load_gates`, `load_work_branch`, `rest_target`, `package`, `generation`, `defer`, `commit_passed`, `write_gates`, `cap_records`, `write_backlog`, `pull_request`, `write_cost`, `secret_records`, `record`), `rules.allowed_actions`, Task 2~6의 모든 Produces
- Produces: `run.run_declarative(tev, ws, cfg, *, services, state_dir, env, policy_path: Path | None) -> RunResult`, `cli`의 `run-declarative`

**결정 사항:**
- **대상 목록은 규칙 표가 정한다.** `allowed_actions`가 낸 `generate` 행동의 대상이 `facts`의 대상 목록이다. 순서나 범위는 정하지 않는다(계획기를 부르지 않는다). `r.allowed`를 채워 두어 예외 경로의 `_salvage`가 동작하게 한다.
- **`facts`가 돌려주는 것:** 트리거 종류, 대상 목록(메서드, 경로), 대상별 남은 `run`·`probe` 횟수, 남은 도구 호출 수, 슬롯 스키마(`template.yaml`의 `slots`), SUT 기본 URL. 비밀값과 가드 상태 파일 경로는 넣지 않는다.
- **`render`:** `render.render(template, spec, rest_target)`을 부르고, 생성 파일을 `secrets.check`에 통과시킨다. 파일 내용은 에이전트에게 돌려주지 않고 경로 목록만 준다.
- **`validate`/`run`:** Task 3의 `validate_attempt`, `run_attempt`를 부른다. 시도 번호는 가드의 `runs + 1`이다(구현은 다르다: 백엔드가 `gates.json`에 남긴 시도를 순서대로 세므로 실패한 `validate`도 번호를 쓰고, `max_attempts`보다 커질 수 있다. D-37). `run`의 실패 `detail`에는 게이트 이름, 사유, `failures`(기대값 대 실제값), 커버리지 게이트라면 케이스별 새 줄 수를 넣는다. 결과는 `gates_entries`에 쌓아 `gates.json`에 남는다.
- **호스트 모드 확인:** `containers.agent_image`가 있거나 `allow_host_agent`가 거짓이면 세션을 시작하지 않고 종료 코드 4, 이유는 `run-declarative supports host mode only`.
- **예산:** 세션 전체를 프롬프트 1건으로 예약한다(`budget.before_prompt`). 세션이 끝나면 `after_prompt`로 정산한다. 세션 시간 상한은 `declarative.session_timeout_sec`과 남은 실행 시간 중 작은 값이다. 예약이 거부되면 세션을 시작하지 않고 기존 상한 처리로 간다.
- **프롬프트:** 한국어 한 덩어리다. 정책의 목표·제약·선호를 그대로 싣고, "도구와 조건은 도구 목록에 있다. 어떤 순서로 쓸지는 상황을 보고 스스로 정하라. 모든 가드 도구 호출에 사유와 고르지 않은 대안을 적어라. 끝낼 때 `finish`를 호출하라"를 덧붙인다. 도구를 순서대로 나열하지 않는다.
- **마감:** 세션이 어떻게 끝났든 다음 순서로 한다. `GuardServer.stop_accepting()` → 진행 중 호출 대기 → `SessionResult.status == "violation"`이 아니면 `guard.passed_targets()`를 `commit_passed`로 커밋 → 나머지 대상은 `defer`(사유: 에이전트가 준 사유, `attempts-exhausted`, `session-ended`, `guardrail` 중 하나. 구현은 다르다: 사유는 고정 값 `agent-deferred`, `attempts-exhausted`, `guardrail`, `cap`, `failed`이고 에이전트가 준 글은 `note`에 들어간다. `session-ended`라는 값은 없고, 세션이 시간 상한으로 끊긴 대상은 `cap`, 그 밖에 통과하지 못한 대상은 `failed`다. D-22, D-34) → `guard-calls` 산출물 저장 → `write_gates`, `cap_records`, `write_backlog`, `pull_request`, `write_cost`, `secret_records`.
- **종료 코드:** `profile-mismatch`는 4, `cancelled`(시간 상한)는 5, 그 밖은 기존 `run()`의 규칙을 따른다.
- 기존 `run()`과 `run_trigger()`는 고치지 않는다. 공통 준비 부분은 `run_trigger`와 같은 순서로 부르는 새 진입 함수를 만든다.

- [x] **Step 1:** Review Focus 5의 테스트를 `test_run_finalize.py`에 쓴다. (실제 파일은 `tests/declarative/test_run_unit.py`다. `test_run_finalize.py`는 만들지 않았다.)
  - `test_session_cut_during_run_commits_nothing_half_done`: 대상 A가 통과한 뒤 대상 B의 `run`이 3초 걸리는 대역에서 세션 상한을 B의 `run` 도중에 맞춘다. 끝난 뒤 A는 커밋돼 있고, B는 커밋되지 않고 백로그에 있으며, 마감은 B의 `run`이 끝나거나 중단된 뒤에 시작됐다(호출 기록의 시각으로 확인).
- [x] **Step 2:** 실패 확인.
- [x] **Step 3:** 구현한다.
- [x] **Step 4:** `pytest -q tests/declarative`가 전부 통과한다.
- [x] **Step 5:** 요구사항명세 매트릭스의 상태를 실제 결과로 갱신한다. (Task 8에서는 하지 않았고 Task 9의 회귀 결과로 갱신했다.)

### Task 9: 문서, 회귀, 정리 확인

**REQ-IDs:** REQ-027

**Files:**
- Modify: `README.md`(새 절 "선언형 실행 (`run-declarative`)"), `docs/superpowers/requirements/2026-12-20-declarative-guard-requirements.md`(매트릭스와 Coverage 줄)
- Create: `docs/declarative/policy.md`(정책 파일 형식, 조건 이름, 도구 추가 방법)

- [x] **Step 1:** Global Constraints의 환경으로 전체를 돌린다: `pytest -q --ignore=tests/e2e`, `pytest -q tests/e2e`. Task 0의 기준과 비교해 새로 실패한 테스트가 0인지 확인하고 `docs/declarative/baseline-tests.md`에 결과를 덧붙인다.
- [x] **Step 2:** 테스트가 띄운 프로세스가 남지 않았는지 확인한다(`ps`에서 `scripted_agent.py`, `mcp_proxy.py`를 이 저장소 경로로 한정해 찾는다. 0건이어야 한다).
- [x] **Step 3:** README 절을 쓴다. 내용: 무엇이 다른가(순서를 누가 정하는가), 실행 명령, 정책 파일, 호스트 모드만 지원한다는 제한, 아직 실제 kiro에서 돌리지 않았다는 사실.
- [x] **Step 4:** 매트릭스가 대상 29개 모두 green이고 각 테스트 이름이 실제 통과한 테스트와 같은지 대조한다.

## 완료 정의

- `tests/declarative`의 수용 테스트 28개(REQ-001~022, 024~026, 028~030)가 통과하고, REQ-027은 Task 9의 회귀 비교로 확인한다.
- 요구사항명세 매트릭스가 29/29 green이다. REQ-023은 🔵로 남는다.
- 테스트가 띄운 프로세스 잔존 0.
- 규격 준수 리뷰와 코드 품질 리뷰의 지적을 모두 처리했다.

## 이 계획 밖의 것 (구현 뒤 사용자 승인으로)

- 실제 kiro 실행(REQ-023, 설계 7절 3단계). 첫 실행에서 MCP 도구 호출의 알림 모양을 확인하고 `is_guard_call`을 맞춘다.
- 에이전트 컨테이너 모드의 통로.

## 실행 결과

Task 0~9를 2026-12-20에 실행했다. 코드와 테스트는 커밋 `66cbd75`(가드 본체, 서버와 프록시, 세션 모드, 게이트 분리, 탐침), `8d5b2d5`(끝에서 끝 수용 테스트, 가드 호출 판정 강화), `85a2009`(`run-declarative` 명령과 실제 도구 백엔드, 에이전트 글 검사, 탐침 헤더 허용 목록)에 있고, Task 9의 문서 변경은 아직 커밋하지 않았다. 커밋 `85a2009`에서 `pytest -q --ignore=tests/e2e`는 3544 passed, 5 failed, 5 skipped, `pytest -q tests/e2e`는 67 passed, 1 failed, 8 skipped, 1 xfailed였고, 실패 6건은 분기 시점(`eba129f`)의 기준 실패 6건과 같아 새 실패는 0건이다(결정 D-18). `tests/declarative`는 358건이 모두 통과했고 요구사항 매트릭스는 29/29 green이다. 테스트가 띄운 프로세스와 임시 디렉터리는 남지 않았다. 계획과 다르게 된 것은 두 가지다. Review Focus 5의 테스트는 `test_run_finalize.py`가 아니라 `tests/declarative/test_run_unit.py`에 있고, Task 8 Step 5(매트릭스 갱신)는 Task 9에서 했다. 구현 중 정한 것은 `docs/declarative/decisions.md`의 D-11~D-30에, 결과 보고는 `docs/declarative/results.md`에 있다. 남은 일은 완료 정의의 마지막 항목인 규격 준수 리뷰와 코드 품질 리뷰의 지적 처리, 그리고 이 계획 밖의 실제 kiro 실행(REQ-023, 사용자 승인 뒤)이다.
