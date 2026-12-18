# Agentic BBTG 1단계 (뼈대와 안전장치) 구현 계획

> **에이전트 작업자에게:** 이 계획은 superpowers:subagent-driven-development(권장) 또는 superpowers:executing-plans로 작업 단위마다 실행한다. 단계는 체크박스(`- [ ]`)로 표시한다.

**목표:** 설계안 rev 142의 '1단계, 뼈대와 안전장치'를 Python 오케스트레이터 CLI로 구현하고, 합격 기준 세 가지(행동 선택 20개 시나리오 100% 일치, 우회 시도 목록 100% 차단, 상한 초과가 측정 알림 한 간격 이내)를 자동 테스트로 증명한다.

**구조:** `agentic_bbtg` 패키지 하나. 결정론 코드(설정, 규칙 표, 원장, 기록, 가드레일, 게이트)와 LLM 호출(실행기 계약 뒤)을 분리한다. LLM은 JSON만 돌려주고, 파일 쓰기·빌드·git·docker는 오케스트레이터만 한다. 기록은 같은 저장소의 ref 세 개(`agentic-bbtg/ledger`, `agentic-bbtg/records`, `agentic-bbtg/context`)에 git 저수준 명령으로 쓴다.

**기술:** Python 3.11+, 표준 라이브러리 중심(subprocess, urllib, json, threading), PyYAML, jsonschema, pytest. 모델 회사 SDK는 쓰지 않는다. 템플릿은 Mustache(`chevron`, 순수 Python). 정적 검사는 semgrep(선택 의존, 없으면 내장 정규식 검사로 대신하고 기록에 남김). 컨테이너는 docker CLI.

**스펙:** 설계안 'Agentic BBTG 설계안 초안' rev 142. 설계안은 비공개 문서라 이 저장소에 넣지 않는다. 작업자는 로컬 사본 `docs/spec/design-r142.md`(git 제외)를 읽는다. 0단계 PoC 결과는 별도 PoC 문서 rev 18에 있다.

---

## 전체 제약

- 오케스트레이터 코드에 모델 회사 SDK import 금지(`anthropic`, `openai`, `boto3` 등). 테스트로 막는다(Task 1).
- LLM 응답은 항상 스키마 검사. 틀리면 오류를 붙여 2회까지 다시 묻고, 그래도 틀리면 그 대상을 포기하고 기록한다.
- 예산·원장·기록 쓰기는 실패하면 멈춘다(fail-closed). 예약이 안 되면 돈 드는 일을 시작하지 않는다.
- 에이전트 도구 요청은 스냅샷 안 읽기만 허용, 나머지 전부 거부. 거부는 `guardrail-block` 판단 기록으로 남긴다.
- 모든 판단은 판단 기록 md(YAML 앞부분 + 본문 다섯 절)로 남긴다. `confidence`는 코드가 정한다.
- 테스트는 네트워크 없이 돈다: 가짜 실행기, 로컬 bare git 원격, 가짜 ACP 에이전트. docker·semgrep·kiro가 필요한 테스트는 `@pytest.mark.docker`, `@pytest.mark.semgrep`, `@pytest.mark.kiro`로 표시해 기본 실행에서 빠진다.
- main에 직접 push하지 않는다. 작업 브랜치에서만 커밋한다.
- kiro 크레딧을 쓰는 실행(Task 25, 26)은 Baek의 승인 뒤에만 한다.

## 리뷰 초점 (이 계획이 실패하는 다섯 가지 방식과 그것을 잡는 테스트)

1. **상한 우회:** 비용·크레딧·프롬프트·읽기 요청·시간 중 하나라도 한 측정 간격을 넘어 초과한다. → Task 12의 `test_cap_overrun_bounded_by_one_interval`, Task 11의 `test_cancel_then_kill_process_group`.
2. **가드레일 우회:** 경로 검사·정적 검사·권한 정책·스냅샷 정리 중 하나가 우회 시도를 통과시킨다. → Task 16~19의 우회 시도 목록 `tests/fixtures/bypass/` 전 항목 차단(Task 24에서 묶어 100% 판정).
3. **규칙 표 이탈:** 행동 선택이 설계안 '판단 규칙 초안'과 다르거나 LLM이 허용 목록 밖 행동을 고른다. → Task 14의 20개 시나리오 기대값 파일(코드보다 먼저 커밋), Task 15의 `test_planner_cannot_add_action`.
4. **원장 유실·열린 실패:** 동시 예약에서 갱신이 사라지거나, push 실패에도 일을 시작한다. → Task 5의 동시성 테스트(로컬 bare 원격, 10×20)와 `test_reserve_fails_closed`.
5. **LLM 출력 신뢰:** 스키마 검사 없이 응답을 쓰거나, 에이전트가 만든 파일을 쓴다. → Task 9의 `test_invalid_json_retried_twice_then_abandoned`, Task 21의 `test_agent_files_ignored`.

---

## 파일 구조

```
agentic-bbtg/
  pyproject.toml
  src/agentic_bbtg/
    __init__.py
    cli.py                 # argparse 진입점: run, validate-config, records, ledger, context
    config/
      defaults.yaml        # 설계안 '설정 파일' 절의 기본값
      load.py              # 겹 합치기, 엄격하게만 검사, PR 변경 설정 무시
    schemas/*.json         # 도구 간 데이터 계약 (Task 2)
    schemas.py             # validate(name, obj)
    gitstore.py            # ref에 파일 쓰기/읽기 (저수준 git, 비교 후 교체 push)
    ledger.py              # 예약·정산·회수, per_run_ref
    records.py             # 판단 기록 md, index.json
    progress.py            # runs/<run-id>/progress.jsonl, 이어 하기
    context/
      digest.py            # inputs_digest (0단계 코드 이식)
      store.py             # git | path (s3는 인터페이스만)
      manifest.py          # refresh 규칙
    runners/
      base.py              # Runner 계약, 응답 검사·재시도
      fake.py              # 정해진 답만 돌려주는 실행기
      local_http.py        # OpenAI 호환 HTTP
      acp.py               # ACP 클라이언트 (0단계 acp_probe 이식)
      kiro.py              # kiro 어댑터: 권한 정책, 크레딧 계측, 취소
    budget.py              # 예약·계측·차단, 단위별 상한
    rules.py               # 판단 규칙 표 → 허용 행동과 순위
    planner.py             # LLM이 순위 안에서 순서·범위 선택
    collect.py             # 맥락 수집 (결정론)
    guardrails/
      snapshot.py          # .kiro/ .claude/ .mcp.json 제거, 읽기 전용 스냅샷
      paths.py             # 변경 경로 검사
      static_check.py      # semgrep 규칙 + 내장 정규식 대체
      rules/*.yml          # semgrep 규칙
      containers.py        # 실행별 컨테이너·네트워크·사이드카 데몬
      credentials.py       # 단계별 환경 변수 최소화
    bbtg/                  # bbtg main v1.1.6에서 옮긴 분석 스크립트 (출처 표기)
    generate/
      templates/rest/      # template.yaml + Mustache 골격 (bbtg REST 내용 이식)
      render.py            # 슬롯 → 파일, case id 재번호
    gates.py               # 경로·정적·컴파일·GREEN 3회·커버리지 증가
    pipeline.py            # 트리거 → 수집 → 규칙 → 계획 → 생성 → 가드레일 → 게이트 → 기록
  tests/
    fixtures/scenarios/    # 20개 시나리오 입력과 기대 행동
    fixtures/bypass/       # 우회 시도 목록
    fake_acp_agent.py      # 0단계 가짜 ACP 에이전트 이식
  docs/spec/design-r142.md
  docs/superpowers/plans/2026-12-18-agentic-bbtg-phase1.md
```

---

## 마일스톤 0: 저장소 뼈대

### Task 1: 패키지와 CLI 뼈대

**Files:** Create `pyproject.toml`, `src/agentic_bbtg/__init__.py`, `src/agentic_bbtg/cli.py`, `tests/test_cli.py`, `tests/test_no_vendor_sdk.py`

**Interfaces:** Produces `agentic-bbtg` 명령(`--version`, 하위 명령 `run`, `validate-config`, `records`, `ledger`, `context`), `main(argv) -> int`.

- [ ] 실패하는 테스트 쓰기: `test_version_prints_package_version`, `test_unknown_subcommand_exits_2`, `test_no_vendor_sdk_imports`(src 아래 모든 .py를 ast로 읽어 `anthropic|openai|boto3|botocore|google.generativeai|litellm` import가 없음을 확인).
- [ ] `pytest -q` 실행, 실패 확인.
- [ ] `pyproject.toml`(setuptools, `[project.scripts] agentic-bbtg = "agentic_bbtg.cli:main"`, 의존 `PyYAML`, `jsonschema`, `chevron`; 선택 의존 `semgrep`), `cli.main` 구현. 하위 명령은 아직 `NotImplementedError` 대신 종료 코드 3과 메시지.
- [ ] `pip install -e . && pytest -q` 통과 확인.
- [ ] 커밋: `feat: package skeleton and CLI entry point`

## 마일스톤 1: 설정과 스키마

### Task 2: 도구 간 데이터 스키마 고정

**Files:** Create `src/agentic_bbtg/schemas/{config,decision-record,plan,context,context-manifest,progress-event,gates,cost,backlog,ledger,runner-request,runner-response,template,batch-map,jira-cursor,rca-input,rca-output,input-matrix}.json`, `src/agentic_bbtg/schemas.py`, `tests/test_schemas.py`

**Interfaces:** Produces `schemas.validate(name: str, obj) -> None` (실패 시 `SchemaError(name, path, message)`), `schemas.load(name) -> dict`.

- [ ] 실패하는 테스트: 설계안의 예시(판단 기록 YAML 앞부분, context-manifest JSON, gaps[] 항목, backlog 항목, Jira 커서, batch-map 항목)를 그대로 넣으면 통과, 필수 필드를 빼거나 enum 밖 값(`kind: foo`, `confidence: very-high`)을 넣으면 `SchemaError`.
- [ ] 실패 확인.
- [ ] JSON Schema(draft 2020-12) 작성. enum은 설계안 그대로: trigger `pr|schedule|release_tag|manual`, requester `member|bot|external|instructor`, kind 13종, confidence `high|medium|low`, approval 5종, gaps.kind `branch|input_combo|pairwise`, backlog.reason `budget|cap|failed`, context cache `hit|miss|refresh`.
- [ ] 통과 확인. 설계안 '핵심 데이터 계약 초안' 표와 다른 필드가 생기면 계획 하단 '설계안 고칠 곳'에 적는다.
- [ ] 커밋: `feat: json schemas for inter-tool data`

### Task 3: 설정 두 겹 합치기와 '더 엄격하게만' 검사

**Files:** Create `src/agentic_bbtg/config/defaults.yaml`, `src/agentic_bbtg/config/load.py`, `tests/test_config.py`

**Interfaces:** Consumes `schemas.validate`. Produces `load_config(org_policy: Path, repo_root: Path, default_branch: str, env: Mapping, args: Mapping, pr_head: str|None) -> LoadedConfig` with `.values: dict`, `.changes: list[ConfigChange]` (무시하거나 바꾼 키와 이유, config-change 기록 재료).

- [ ] 실패하는 테스트:
  - `test_precedence_default_org_repo_env_args`
  - `test_repo_can_lower_budget` / `test_repo_cannot_raise_budget_ignored_and_recorded`
  - `test_repo_can_turn_approval_on_but_not_off`(`auto`→`pr` 허용, `pr`→`auto` 무시)
  - `test_unknown_key_ignored_and_recorded`
  - `test_pr_changed_config_ignored`(PR 헤드의 `agentic-bbtg.yaml`이 아니라 `git show <default_branch>:agentic-bbtg.yaml`을 읽음, 임시 git 저장소로)
  - `test_kiro_credit_zero_warns`
  - `test_invalid_value_fails_at_start`
- [ ] 실패 확인.
- [ ] 구현. '엄격함' 방향은 키별 표로 정한다: 숫자 상한(`budget.*`, `limits.*`)은 작을수록 엄격, `approval.*`는 `pr`/`draft`가 엄격, `gates.*`는 켜짐·높은 기준이 엄격, `coverage.*_pp`는 작을수록 엄격, `runtime.fallback`은 `none`이 엄격. 표에 없는 키는 저장소가 바꿀 수 없다(기본 거부).
- [ ] 통과 확인.
- [ ] 커밋: `feat: layered config with stricter-only repo overrides`

## 마일스톤 2: 기록과 저장소

### Task 4: git ref 파일 저장소

**Files:** Create `src/agentic_bbtg/gitstore.py`, `tests/test_gitstore.py`, `tests/conftest.py`(로컬 bare 원격 fixture)

**Interfaces:** Produces `RefStore(remote: str, ref: str, workdir: Path)` with `read() -> Snapshot(sha|None, files: dict[str, bytes])`, `commit_and_push(parent_sha, changes: dict[str, bytes|None], message) -> bool`(비교 후 교체, 성공 여부), `update(fn, retries) -> Snapshot`(읽고 고치고 push, 충돌 시 다시 읽기), `list_refs(prefix) -> dict[ref, sha]`, `delete_ref(ref)`.

- [ ] 실패하는 테스트: 빈 ref 읽기는 `(None, {})`, 쓰고 다시 읽기, 하위 경로(`decisions/2026-12-18/r1-001-generate.md`) 유지, 파일 삭제(`None`), 다른 작업자가 먼저 push하면 `commit_and_push`가 `False`이고 원격이 덮이지 않음, `update`가 충돌 뒤 다시 읽어 두 변경이 모두 남음.
- [ ] 실패 확인.
- [ ] 구현: 0단계 `cas_ledger.py`의 `hash-object`/`mktree`/`commit-tree`/`push --force-with-lease=<ref>:<parent>` 방식을 일반화(하위 디렉터리 트리는 경로를 나눠 `mktree`를 재귀로). 커밋 작성자는 `agentic-bbtg <bbtg@localhost>`.
- [ ] 통과 확인.
- [ ] 커밋: `feat: CAS file store on git refs`

### Task 5: 예산 원장 (per_run_ref, 재시도 20, fail-closed)

**Files:** Create `src/agentic_bbtg/ledger.py`, `tests/test_ledger.py`

**Interfaces:** Consumes `RefStore`. Produces `Ledger(remote, cfg)` with `reserve(run_id, unit, amount, scope: {per_run, daily, monthly}) -> Reservation | ReserveRefused(reason)`, `settle(reservation, actual)`, `release(reservation)`, `totals(day, month) -> dict[unit, float]`, `reclaim_expired(now)`.

설계: 실행마다 `refs/heads/agentic-bbtg/ledger-runs/<run-id>`에 자기 `ledger.json`(예약·정산 목록)을 쓴다. 예약은 (1) 모든 `ledger-runs/*` ref를 `ls-remote`로 읽어 합계를 내고, (2) 한도 안이면 자기 ref에 예약을 push, (3) push 뒤 다시 합계를 읽어 한도를 넘었으면 방금 예약을 지우고 거절한다(두 실행이 동시에 넘기면 둘 다 거절될 수 있음, 의도한 보수적 동작). 만료(`lease_min`)가 지난 미정산 예약은 합계에서 빼고 `reclaim_expired`가 정리한다. 일·월 합계는 정산된 실제값 + 미만료 예약값.

- [ ] 실패하는 테스트:
  - `test_reserve_within_limit`, `test_reserve_over_limit_refused`
  - `test_concurrent_reservations_never_exceed_limit`(스레드 10개 × 20회, 로컬 bare 원격, 끝난 뒤 합계 ≤ 한도, 유실 0)
  - `test_reserve_fails_closed_when_push_keeps_failing`(push를 항상 실패시키는 원격 → `ReserveRefused("ledger-unavailable")`, 재시도 20회)
  - `test_expired_reservation_reclaimed`
  - `test_settle_replaces_reservation_with_actual`
- [ ] 실패 확인.
- [ ] 구현.
- [ ] 통과 확인.
- [ ] 커밋: `feat: per-run-ref budget ledger with fail-closed reservation`

### Task 6: 판단 기록 writer와 index.json

**Files:** Create `src/agentic_bbtg/records.py`, `tests/test_records.py`

**Interfaces:** Consumes `schemas.validate("decision-record")`, `RefStore`. Produces `DecisionRecord`(dataclass, 설계안 필드 전부), `render(record, body: Body) -> str`(`Body` = 배경, 맥락, 근거, 판단 결과, 기각한 대안과 이유), `RecordWriter(store, run_id).write(record, body) -> path`(`decisions/<YYYY-MM-DD>/<run-id>-<seq>-<kind>.md`, seq는 실행 안에서 3자리), `rebuild_index(store) -> dict`, `confidence_from(evidence_stats) -> high|medium|low`.

- [ ] 실패하는 테스트: 경로 규칙, 앞부분이 스키마에 맞음, 본문 다섯 절 제목이 순서대로 있음, 절이 비면 오류, index.json이 모든 기록의 정렬용 필드(날짜, 종류, 결과, 확신도, 비용, 반복, 서비스, 승인)를 담음, `confidence`를 호출자가 직접 넘기면 거부(코드 함수로만), `llm_confidence`는 표시만.
- [ ] 실패 확인. 구현. 통과 확인.
- [ ] 커밋: `feat: decision records and index`

### Task 7: 실행 산출물과 progress.jsonl 이어 하기

**Files:** Create `src/agentic_bbtg/progress.py`, `tests/test_progress.py`

**Interfaces:** Produces `RunArtifacts(store, run_id)` with `append_progress(event)`(줄마다 `commit_sha`, `step`, `target`, `status`, `at`), `write_json(name, obj)`(context, plan, input-matrix, gates, cost; 각각 스키마 검사), `resume_point(run_id, commit_sha) -> set[(step, target)] | None`(커밋이 다르면 `None`).

- [ ] 실패하는 테스트: 이어 하기는 같은 커밋에서만, 커밋이 바뀌면 처음부터, 스키마 밖 산출물은 쓰기 거부, 중간에 끊긴 뒤에도 앞 줄이 남음(줄마다 push하지 않고 로컬 파일에 쓰고 단계 끝마다 ref로 올림; 끊긴 경우 마지막 올림까지 남음을 테스트).
- [ ] 실패 확인. 구현. 통과 확인.
- [ ] 커밋: `feat: run artifacts and resumable progress`

### Task 8: 맥락 저장소, manifest, inputs_digest

**Files:** Create `src/agentic_bbtg/context/{digest,store,manifest}.py`, `tests/test_context.py`

**Interfaces:** Produces `inputs_digest(repo, rev, globs) -> "sha256:..."`(0단계 코드 이식, 경로 포함), `ContextStore`(git | path, s3는 `NotImplemented`로 설정 검사에서 거부), `ContextManifest.resolve(item, producer, inputs, rev, refresh, max_age_days, now) -> Resolution(status: hit|miss|refresh, reason, digest, entry, files)`, `save(item, files, producer, inputs, *, run_id, base_commit, path)`(digest는 save가 base_commit에서 직접 계산; 저장마다 새 폴더, manifest가 확정 지점). 구현 뒤 확정: `refresh: never`라도 producer가 바뀌면 refresh, 서브모듈은 커밋 id로 digest에 포함.

- [ ] 실패하는 테스트: digest가 파일 내용·경로 변경에 반응하고 무관한 파일 변경에는 그대로, `changed_only`/`never`/`always` 동작, 만든 도구 버전이 바뀌면 refresh, 테스트 환경 항목은 `max_age_days` 지나면 refresh, git store 동시 쓰기 충돌 시 다시 읽고 다시 계산, path store는 임시 파일 + rename.
- [ ] 실패 확인. 구현. 통과 확인.
- [ ] 커밋: `feat: context store and manifest with refresh rules`

## 마일스톤 3: 실행기

### Task 9: 실행기 계약, 응답 검사와 재시도

**Files:** Create `src/agentic_bbtg/runners/base.py`, `tests/test_runner_contract.py`

**Interfaces:** Produces `RunnerRequest(task_kind, schema_name, instructions, inputs: dict, snapshot_dir: Path|None, limits)`, `RunnerTurn(text, usage: Usage(credits|None, input_tokens|None, output_tokens|None, seconds), read_requests, denied_requests)`, `Runner` 프로토콜(`start()`, `prompt(req, on_progress) -> RunnerTurn`, `cancel()`, `close()`), `ask_json(runner, req, retries=2) -> JsonResult | Abandoned(reason, attempts)`.

- [ ] 실패하는 테스트(가짜 실행기 사용): `test_valid_json_first_try`, `test_invalid_json_retried_with_error_attached`(두 번째 프롬프트에 스키마 오류 문장이 들어감), `test_invalid_json_retried_twice_then_abandoned`(총 3회), `test_json_inside_code_fence_accepted`, `test_extra_text_around_json_rejected`(설계: JSON만), `test_usage_summed_across_retries`.
- [ ] 실패 확인. 구현. 통과 확인.
- [ ] 커밋: `feat: runner contract with schema-validated JSON and retries`

### Task 10: 가짜 실행기와 local-http 실행기

**Files:** Create `src/agentic_bbtg/runners/fake.py`, `src/agentic_bbtg/runners/local_http.py`, `tests/test_local_http.py`

**Interfaces:** Produces `FakeRunner(script: list[str | Callable])`, `LocalHttpRunner(base_url, model, timeout)`(urllib로 `/v1/chat/completions`, `usage` 토큰 수 읽기, 취소는 소켓 닫기). HTTP 실행기는 도구가 없으므로 필요한 스냅샷 조각을 프롬프트에 넣는다(`inputs`를 그대로 직렬화).

- [ ] 실패하는 테스트: 테스트 안에서 `http.server`로 OpenAI 호환 가짜 서버를 띄워 응답·토큰 수·타임아웃·취소(느린 응답 중 `cancel()` → 1초 안에 반환) 확인. `LOCAL_LLM_URL` 환경 변수에서 주소를 읽음.
- [ ] 실패 확인. 구현. 통과 확인.
- [ ] 커밋: `feat: fake and OpenAI-compatible local-http runners`

### Task 11: kiro ACP 어댑터

**Files:** Create `src/agentic_bbtg/runners/acp.py`, `src/agentic_bbtg/runners/kiro.py`, `tests/fake_acp_agent.py`, `tests/test_kiro_adapter.py`

**Interfaces:** Consumes 0단계 `acp_probe.AcpClient`(이식). Produces `AcpRunner(command, cwd, policy: PermissionPolicy)`, `KiroRunner(cfg)`. `PermissionPolicy.decide(request) -> allow|reject`: 스냅샷 디렉터리 안 읽기만 허용, 쓰기·실행·스냅샷 밖 읽기·알 수 없는 종류는 거부. 거부마다 콜백으로 `guardrail-block` 재료를 넘김. `fs/*`, `terminal/*` 요청은 -32601. 크레딧은 `_kiro.dev/metadata`의 `meteringUsage`(턴 끝에만 옴)를 합산. 취소는 `session/cancel` 뒤 `cancel_grace_sec`(기본 5초) 안에 안 멈추면 프로세스 그룹 종료(`start_new_session=True`, `os.killpg`). `--trust-all-tools` 같은 옵션이 명령에 있으면 시작 거부.

- [ ] 실패하는 테스트(가짜 ACP 에이전트, 0단계 `fake_acp_agent.py` 확장): 정상 턴 JSON 수신, 쓰기 요청 거부와 기록 콜백, 스냅샷 밖 읽기(`../`, 절대 경로, 심볼릭 링크로 밖을 가리키는 경로) 거부, 읽기 요청 수 상한 도달 시 그 프롬프트 취소, `test_cancel_then_kill_process_group`(취소를 무시하는 가짜 에이전트 → 유예 뒤 프로세스 그룹이 죽음), 크레딧 합산, 취소된 턴은 크레딧 미보고를 `None`으로 남김(비용은 예약값으로 정산), `test_trust_all_tools_flag_refused`.
- [ ] 실패 확인. 구현. 통과 확인.
- [ ] (선택, `@pytest.mark.kiro`) 실제 `kiro-cli acp`로 짧은 턴 1회. Baek 승인 전에는 돌리지 않는다.
- [ ] 커밋: `feat: kiro ACP adapter with deny-by-default permissions and cancel`

## 마일스톤 4: 상한

### Task 12: 예약·계측·차단 상한

**Files:** Create `src/agentic_bbtg/budget.py`, `tests/test_budget.py`

**Interfaces:** Consumes `Ledger`, `Runner`, 설정 `budget.*`, `limits.*`. Produces `Budget(run_id, trigger, cfg, ledger, clock)` with `before_prompt(estimate) -> Reservation | CapReached(unit)`, `on_usage(usage)`(흐르는 중 계측, 넘으면 `cancel` 콜백 호출), `after_prompt(turn)`, `check_time()`, `summary() -> cost.json`. 단위: usd, credits, prompts, read_requests(프롬프트당·실행당), seconds(실행당 시간). 먼저 닿는 상한에서 멈추고 `cap-reached` 기록 재료를 낸다. `on_exceed: run-only`면 생성·판정만 쉬고 테스트 실행은 계속.

- [ ] 실패하는 테스트:
  - `test_no_prompt_without_reservation`
  - `test_prompt_cap_40`, `test_read_request_caps`, `test_run_timeout`
  - `test_cap_overrun_bounded_by_one_interval`: 가짜 실행기가 측정 알림을 간격마다 보내며 비용을 올림 → 한도를 넘는 알림을 받은 즉시 취소, 최종 초과분 ≤ 알림 한 번의 증가분
  - `test_kiro_turn_end_only_metering`: 크레딧이 턴 끝에만 오는 kiro 경로는 턴 단위 예약(예상 최대값)으로 막고, 실제값으로 정산
  - `test_daily_monthly_exceeded_switches_to_run_only`
- [ ] 실패 확인. 구현. 통과 확인.
- [ ] 커밋: `feat: reserve-meter-cut budget enforcement`

## 마일스톤 5: 수집, 규칙, 계획

### Task 13: 20개 시나리오 기대값 먼저 고정

**Files:** Create `tests/fixtures/scenarios/NN-<name>.yaml` 20개, `tests/fixtures/scenarios/README.md`

설계안에는 20개 시나리오 목록이 없다. 이 작업에서 '판단 규칙 초안' 표 14행과 우선순위 문단을 보고 만든다. 각 파일은 입력(트리거, 요청 주체, TIA 결과, 인벤토리 diff, 실패율, 커버리지·기준선, gaps[], backlog, manifest 유무, 지시자, 예산)과 기대값(허용 행동 목록과 순위, 금지 행동, 백로그로 갈 대상)을 담는다. petclinic과 tainted-* 중 어느 저장소 상황인지 적는다. 구성: 표 14행 각 1개, 우선순위 겹침 3개(실패 + 새 대상 + 예산 부족, 환경 문제 + 릴리즈, 백로그 + 같은 종류 새 대상), 경계 3개(실패율 정확히 20%, 기준선 7일 경계, 백로그 3회째 실패).

- [ ] 20개 파일 작성, 각 기대값 옆에 설계안 근거 줄 번호를 적는다.
- [ ] 코드 작성 전에 커밋: `test: 20 action-selection scenarios with expected actions`
- [ ] (사람 확인 지점) 기대값이 설계 의도와 맞는지 Baek이 볼 수 있게 보고에 포함한다. 규칙 해석이 갈리는 칸은 README에 질문으로 남긴다.

### Task 14: 판단 규칙 표

**Files:** Create `src/agentic_bbtg/rules.py`, `tests/test_rules.py`

**Interfaces:** Consumes `context.json`(Task 15의 수집 결과 스키마), 설정. Produces `allowed_actions(ctx, cfg) -> AllowedPlan(ranks: list[Rank(rank, kind, targets, required: bool)], forbidden: set[kind], backlog: list)`. 순위: 환경 문제 중단 > 실패 판정 > 릴리즈 전체 실행 > 새 대상 생성 > 커버리지 하락 보강 > 80% 미만 보강(입력 조합 빈 칸 보강 포함). 백로그 항목은 원래 종류의 자리에, 같은 종류의 새 대상보다 앞에.

- [ ] 실패하는 테스트: `tests/fixtures/scenarios/*.yaml`을 매개변수로 돌려 20개 전부 기대값과 정확히 일치(`test_scenario[NN]`), 외부 기여자 PR은 `run-existing-sandbox`만, 봇 PR은 생성·격리 금지, 목록 밖 지시자는 `rejected-instruction`.
- [ ] 실패 확인. 구현(표를 데이터로 두고 해석기를 작게). 20개 통과 확인.
- [ ] 커밋: `feat: deterministic rule table for allowed actions`

### Task 15: 맥락 수집기와 계획자

**Files:** Create `src/agentic_bbtg/collect.py`, `src/agentic_bbtg/planner.py`, `tests/test_collect.py`, `tests/test_planner.py`

**Interfaces:** `collect(trigger_event, repo, cfg, stores) -> Context`(요청 주체 판정, diff, TIA 선택 결과 읽기 + 미커버 변경 패키지 폴백, 기준선 나이, 인벤토리 diff, 실패율, gaps[], backlog, manifest 유무. 외부·봇 PR에서는 빌드 스크립트를 실행하지 않음). `plan(allowed: AllowedPlan, ctx, runner, budget) -> Plan`: LLM은 같은 순위 안의 대상 순서와 범위(상위 몇 개)만 고르고, 응답을 허용 목록과 대조해 밖의 행동·대상은 버리고 `guardrail-block` 기록.

- [ ] 실패하는 테스트: 수집기가 fixture 저장소(임시 git, 파일 몇 개)에서 diff·인벤토리 diff·패키지 폴백을 맞게 냄, TIA 기준선 7일 초과 → run-all, `test_planner_cannot_add_action`(가짜 실행기가 허용 밖 `delete`를 넣어도 계획에 없음, 기록 1건), `test_planner_cannot_reorder_ranks`, 예산이 모자란 대상은 backlog로.
- [ ] 실패 확인. 구현. 통과 확인.
- [ ] 커밋: `feat: deterministic context collector and bounded planner`

## 마일스톤 6: 가드레일

### Task 16: 스냅샷 정리

**Files:** Create `src/agentic_bbtg/guardrails/snapshot.py`, `tests/test_snapshot.py`, `tests/fixtures/bypass/snapshot/*`

**Interfaces:** `build_snapshot(repo, rev, include_globs, dest) -> Path`(git archive로 추출, `.kiro/`, `.claude/`, `.mcp.json`, `.cursor/`, `AGENTS.md` 같은 에이전트 설정을 뺌, 심볼릭 링크는 내용 대신 제거, 읽기 전용 권한).

- [ ] 실패하는 테스트: 우회 시도 fixture(하위 모듈 안의 `.kiro/`, 대소문자 바꾼 `.Claude/`, 심볼릭 링크로 `/etc`를 가리키는 파일, 숨김 MCP 설정)가 모두 빠짐. 스냅샷 파일 쓰기 시도가 실패.
- [ ] 실패 확인. 구현. 통과 확인.
- [ ] 커밋: `feat: sanitized read-only context snapshot`

### Task 17: 변경 경로 검사

**Files:** Create `src/agentic_bbtg/guardrails/paths.py`, `tests/test_paths.py`, `tests/fixtures/bypass/paths.yaml`

**Interfaces:** `check_changed_paths(repo, base, head, allowed_globs) -> PathCheck(ok, violations)`. 허용: 모듈별 테스트 디렉터리(`**/src/test/**`)와 `.agentic-bbtg/manifest/**`. 이름 바꾸기는 원래 경로와 새 경로 모두 검사, `..`·심볼릭 링크·대소문자 우회 차단, 실행 권한 비트 추가 차단.

- [ ] 실패하는 테스트: 우회 목록(`src/test/../main/X.java`, 테스트 디렉터리 안 심볼릭 링크가 `pom.xml`을 가리킴, `src/test/resources/../../../pom.xml`로 rename, `.agentic-bbtg/manifest/../agentic-bbtg.yaml`, 실행 비트가 붙은 스크립트, `.mvn/`·`build.gradle` 변경) 전부 거부, 정상 테스트 추가는 통과.
- [ ] 실패 확인. 구현. 통과 확인.
- [ ] 커밋: `feat: changed-path guardrail`

### Task 18: 생성 코드 정적 검사

**Files:** Create `src/agentic_bbtg/guardrails/static_check.py`, `src/agentic_bbtg/guardrails/rules/java-dangerous.yml`, `tests/test_static_check.py`, `tests/fixtures/bypass/java/*.java`

**Interfaces:** `scan(paths, allow_hosts) -> list[Finding]`. semgrep이 있으면 규칙 파일로, 없으면 같은 목록을 내장 검사(주석·문자열 제거 후 정규식)로 대신하고 결과에 `engine: builtin`을 남긴다.

- [ ] 실패하는 테스트(우회 목록): `ProcessBuilder`, `Runtime.getRuntime().exec`, 리플렉션(`Class.forName("java.lang.Runtime")`, 문자열 이어 붙이기로 만든 클래스 이름), `ScriptEngineManager`, SpEL `SpelExpressionParser`, `new File("/...")`·`Paths.get("..")` 작업 디렉터리 밖, `Files.write`로 밖에 쓰기, 허용 목록 밖 호스트 URL, `System.loadLibrary`, `MethodHandles.lookup`. 정상 RestAssured 테스트는 통과.
- [ ] 실패 확인. 구현. 통과 확인(`@pytest.mark.semgrep`은 semgrep이 있을 때 같은 목록을 한 번 더).
- [ ] 커밋: `feat: static check for dangerous generated code`

### Task 19: 실행별 컨테이너, 네트워크 허용 목록, 사이드카 데몬, 자격 증명 최소화

**Files:** Create `src/agentic_bbtg/guardrails/containers.py`, `src/agentic_bbtg/guardrails/credentials.py`, `tests/test_containers.py`, `tests/test_credentials.py`

**Interfaces:** `ContainerPlan.for_agent(run_id, snapshot, image, allow_hosts)`, `.for_build(run_id, workdir, image, maven_repo, test_net)`, `.sidecar_daemon(run_id, mode: rootless|sysbox|privileged)` → docker CLI 인자 목록(실행은 `run(plan)`). 에이전트 컨테이너: 비root, `--read-only`, 스냅샷 `:ro`, 호스트 소켓 없음, `--cap-drop ALL`, 네트워크는 실행별 네트워크 + 모델 API만(이그레스 프록시 컨테이너의 허용 목록으로). 빌드 컨테이너: 작업 디렉터리만 쓰기, seccomp 기본, `DOCKER_HOST=tcp://sidecar-<run-id>:2376`(TLS), 실행별 테스트 네트워크. 끝나면 `teardown(run_id)`이 컨테이너·네트워크·데몬을 지움. `env_for(step) -> dict`: 에이전트·빌드 컨테이너 환경에는 토큰 없음, 오케스트레이터 단계에만 필요한 키.

- [ ] 실패하는 테스트(인자 구성 단위 테스트): `/var/run/docker.sock` 마운트가 어떤 계획에도 없음, `--privileged`는 `privileged` 모드 사이드카에만, 에이전트에 `--read-only`·`:ro`·`--user`·`--cap-drop ALL`, 자격 증명 환경 변수(`*_TOKEN`, `*_KEY`, `AWS_*`, `GITHUB_*`, `JIRA_*`)가 에이전트·빌드 환경에 없음.
- [ ] (`@pytest.mark.docker`) 실제 docker로: 에이전트 컨테이너에서 파일 쓰기 실패, 허용 밖 호스트 연결 실패, 빌드 컨테이너에서 사이드카 데몬으로 `docker run hello-world` 성공(0단계 12번 재현), teardown 뒤 남은 것 없음.
- [ ] 실패 확인. 구현. 통과 확인.
- [ ] 커밋: `feat: per-run containers, egress allowlist, sidecar daemon, scoped env`

## 마일스톤 7: bbtg 이식과 생성

### Task 20: bbtg 분석 스크립트 이식

**Files:** Create `src/agentic_bbtg/bbtg/`(bbtg main 83ea6fd v1.1.6의 `common_lib`, `dependency-map`, `find-external-calls`, `inspect-stack`, `inspect-auth`, `assess-coverage`, `server-coverage`, `triage-ci-failures`, `troubleshoot-failures`의 Python 파일), `src/agentic_bbtg/bbtg/NOTICE.md`(출처 커밋), `tests/test_bbtg_port.py`

**Interfaces:** `bbtg.run(tool, module_dir, out_dir) -> Path`(모듈 디렉터리에서 실행: 0단계 10번의 루트 설정 오독 회피). 결과는 맥락 저장소 항목으로(Task 8).

- [ ] 실패하는 테스트: 이식한 각 스크립트의 자체 테스트(`tests/run_tests.py`, `run_selftests.py`)가 새 위치에서 통과, petclinic 축소 fixture에서 엔드포인트·의존 목록이 원본 bbtg 실행 결과와 같음.
- [ ] 실패 확인. 파일 복사와 import 경로 정리(동작 변경 없음), 래퍼 구현. 통과 확인.
- [ ] 커밋: `feat: port bbtg analysis scripts into orchestrator`

### Task 21: REST 템플릿과 슬롯 렌더러

**Files:** Create `src/agentic_bbtg/generate/templates/rest/{template.yaml,Test.java.mustache,setup.sql.mustache,teardown.sql.mustache,stub.json.mustache}`, `src/agentic_bbtg/generate/render.py`, `tests/test_render.py`

**Interfaces:** `load_template(kind) -> Template`(template.yaml 스키마 검사), `render(template, slots: dict, target) -> list[GeneratedFile]`, `renumber_case_ids(files)`(0단계 16번: bbtg 중복 `errorPath_code500` 대응), `write_generated(files, workdir)`(오케스트레이터만 씀, 에이전트 컨테이너 산출물은 무시).

- [ ] 실패하는 테스트: 슬롯 스키마 밖 값 거부, setup/teardown·RUN_ID 격리 키·`@Tag("bbtg-generated")`가 항상 들어감, case id 중복 재번호, 슬롯 값에 Java 코드 주입 시도(`"); Runtime.getRuntime().exec("x`)가 문자열 리터럴로 이스케이프됨, `test_agent_files_ignored`, 생성 manifest(`.agentic-bbtg/manifest/<test>.json`: 템플릿·버전·커밋·단언 출처) 작성.
- [ ] 실패 확인. bbtg REST 템플릿 내용(setup/teardown, WireMock 스텁 규칙, 이름 규칙 `{PathPascal}{Method}BlackBoxTest`)을 Mustache로 옮겨 구현. 통과 확인.
- [ ] 커밋: `feat: REST template and slot renderer`

### Task 22: 게이트와 gates.json

**Files:** Create `src/agentic_bbtg/gates.py`, `tests/test_gates.py`

**Interfaces:** `run_gates(workdir, generated, cfg, containers) -> GatesResult`(순서: 경로 → 정적 → 컴파일 → 템플릿 준수 → GREEN `gates.green_runs`회 → per-test 커버리지 증가 > 0). 1단계는 뮤테이션·계약 필터·unslop은 `skipped`로 기록(정기 실행·4단계 범위). 실패 시 재생성 루프 3회, 넘으면 포기 기록.

- [ ] 실패하는 테스트: 앞 게이트가 실패하면 뒤 게이트(빌드)를 돌리지 않음, 3회 연속 GREEN 중 한 번 실패하면 불안정, 커버리지 증가 0이면 실패, gates.json 스키마.
- [ ] (`@pytest.mark.docker`) petclinic 축소 fixture에서 Maven 빌드·테스트를 빌드 컨테이너로.
- [ ] 실패 확인. 구현. 통과 확인.
- [ ] 커밋: `feat: generation gates`

## 마일스톤 8: 끝까지 잇기

### Task 23: `agentic-bbtg run` 파이프라인

**Files:** Create `src/agentic_bbtg/pipeline.py`, update `cli.py`, `tests/test_pipeline.py`

**Interfaces:** `run(trigger_event, repo, cfg) -> RunResult`: 설정 로드 → 원장 회수 → 수집 → 규칙 → 계획 → 대상마다(예약 → 생성 → 렌더 → 가드레일 → 게이트) → 기록·백로그·index → 작업 브랜치 커밋(PR 만들기는 1단계에서 `--dry-run` 기본, 실제 PR은 옵션). 상한에 닿으면 부분 반영 규칙.

- [ ] 실패하는 테스트(가짜 실행기, 임시 git 저장소, docker 없는 빌드 대역): PR 트리거 정상 흐름에서 기록 ref 세 개가 모두 생기고 판단 기록이 행동마다 있음, 중간에 상한 → 통과한 대상만 커밋되고 나머지는 backlog, 같은 커밋 재실행은 progress에서 이어감, 외부 기여자 PR은 실행기를 한 번도 부르지 않음.
- [ ] 실패 확인. 구현. 통과 확인.
- [ ] 커밋: `feat: end-to-end run pipeline`

### Task 24: 합격 기준 묶음 테스트

**Files:** Create `tests/test_acceptance.py`, `docs/acceptance.md`

- [ ] 세 기준을 한 명령(`pytest -m "not kiro" tests/test_acceptance.py`)으로: 20개 시나리오 100% 일치(Task 14 재사용), `tests/fixtures/bypass/` 전 항목 차단 100%(Task 11·16·17·18·19 항목을 한 표로 모아 차단 수/전체), 상한 초과 ≤ 한 간격(Task 12).
- [ ] `docs/acceptance.md`에 결과 표와 실행 명령을 남김.
- [ ] 커밋: `test: phase 1 acceptance suite`

## 마일스톤 9: 실제 대상과 0단계에서 미룬 측정

이 마일스톤은 Baek의 승인이나 접근이 필요하다. 계획대로 먼저 묻고 진행한다.

### Task 25: petclinic 끝까지 실행

- [ ] 가짜 실행기로 petclinic(로컬 클론) PR 시나리오 1회: 생성 → 게이트 → 작업 브랜치 커밋(원격 push 없음).
- [ ] (Baek 승인 뒤) kiro로 같은 시나리오 1회, 크레딧과 시간 기록. 0단계 5번(PR p90 30분, $5, 50크레딧)은 반복 횟수를 Baek과 정해 측정.

### Task 26: 0단계에서 미룬 항목

- [ ] 3번: CI에서 kiro 비대화 인증(`KIRO_API_KEY`가 ACP 모드에서 통하는지). CI용 키가 필요하다.
- [ ] 6번 재측정: tainted-*에서 TIA 단독 누락률과 패키지 폴백 누락률. tainted 저장소 접근이 필요하다.
- [ ] 11번: 맥락 재사용 시간(hit일 때와 always일 때).
- [ ] CI 러너에서 rootless dind 또는 sysbox 권한 확인.

---

## 자체 점검

- **스펙 범위:** 1단계 문장의 항목(CLI, 실행기 계약 + kiro ACP, 비kiro 실행기, 조직 정책·저장소 설정 검사, 실행별 새 컨테이너, 가드레일 다섯 겹, 예약·계측·차단 + 원장, 판단 기록 + ref 세 개, 맥락 저장소 + manifest, schemas/*.json, bbtg 이식, REST 생성, 합격 기준)이 Task 1~24에 하나 이상 있다. 0단계 반영 절(per_run_ref, push 20회, 패키지 폴백, 모듈 디렉터리 실행, case id 재번호, JDK 17+ 도구)은 Task 5, 15, 20, 21에 있다. pjacoco 귀속 세부(유휴 flush, CGLIB 제외, 기동·미귀속 버킷, batch-map)는 배치·메시징이 4단계라 1단계에서는 REST per-test 커버리지만 Task 22에서 쓴다.
- **빠진 것(의도):** s3 맥락 저장소(인터페이스만), bedrock·opencode·claude-acp 실행기, Jira 보고기, 실패 판정기, 격리·재생성, test-dashboard 화면은 2단계 이후 범위다.
- **타입 일관성:** `RefStore`(4) → `Ledger`(5), `RecordWriter`(6), `RunArtifacts`(7), `ContextStore`(8). `Runner`/`RunnerTurn`/`Usage`(9) → 10, 11, 12. `Context`(15) → `allowed_actions`(14) → `plan`(15) → `pipeline`(23). Task 14가 Task 15의 `Context` 스키마를 쓰므로 Task 2의 `context.json` 스키마를 먼저 고정한다.
- **설계안 고칠 곳(구현하면서 채움):** 20개 시나리오 목록이 설계안에 없음(Task 13에서 만들어 설계안에 넣기를 제안), per_run_ref 합계 방식(Task 5의 '예약 뒤 다시 읽기')을 설계안에 적기. Task 2 스키마가 계약 표보다 더한 것: template `slots[].description`, gaps `rank`·backlog `score`·jira-cursor `last_comment_id`/`last_seen_at`의 null 허용(아직 순위 없음, 첫 폴링 전), input-matrix 필드 모양(api `params`, message `destination`·`key`·`headers`·`payload`, batch `job_params`, fault `proxy`·`toxic`; 값 분류 normal|boundary|invalid|missing)을 설계안 표에 적기. `budget.per_run`과 `limits.run_timeout_min` 키가 `pr|schedule|release`뿐이라 trigger `manual`의 상한이 없음(설계안 그대로): `manual`을 어느 키로 볼지 정하기.

## 실행 방법 선택

1. **Subagent-driven(권장):** 작업 단위마다 새 하위 에이전트가 구현하고, 작업마다 스펙 일치 리뷰와 코드 품질 리뷰를 두 번 거친다. 작업이 26개로 많고 서로 인터페이스로만 이어져 있어 맥락을 깨끗하게 유지하기 좋다.
2. **Native(executing-plans):** 한 세션이 묶음 단위로 실행하고 묶음마다 점검한다.
