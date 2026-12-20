# 선언형 변형 구현 결과 (2026-12-20)

`declarative` 브랜치(커밋 `85a2009`, 분기 시점 `eba129f`)에 `agentic-bbtg run-declarative` 명령을 만든 결과를 적는다. 숫자는 모두 이 문서를 쓰면서 직접 잰 값이다. 재지 않은 값은 "재지 않음"으로 적었다.

## 요약

- `run-declarative` 명령이 가짜 에이전트로 끝까지 돈다. 정상 경로, 실패 뒤 복구, 상한 도달, 위반, 시간 상한 취소, 프로필 불일치, 컨테이너 모드 거부를 수용 테스트로 확인했다.
- 요구사항 커버리지는 29/29다(Must 29개). REQ-023(실제 kiro 실행)은 연기 상태로 분모에서 빠져 있다.
- 기존 테스트에서 새로 실패한 것은 0건이다. 분기 시점에 이 Mac에서 이미 실패하던 6건은 그대로 실패한다.
- 실제 kiro, 실제 `curl`과 빌드 컨테이너, 컨테이너 모드로는 한 번도 돌리지 않았다. 통과율, 크레딧, 시간의 실측값은 없다.
- 코드 리뷰(규격 준수, 코드 품질)의 지적 처리는 아직 남아 있다.

## 만든 것

새 파일. 줄 수는 `wc -l`이다.

| 파일 | 줄 | 역할 |
|---|---|---|
| `src/agentic_bbtg/declarative/policy.yaml` | 59 | 기본 정책. 목표, 제약, 선호, 도구 9개와 도구별 `when` |
| `src/agentic_bbtg/schemas/declarative-policy.json` | 108 | 정책 스키마. 모르는 키를 모든 수준에서 거부한다 |
| `src/agentic_bbtg/declarative/policy.py` | 176 | 정책 읽기, 조직 상한과 병합, 조건 이름 검사, 도구 인자 표 |
| `src/agentic_bbtg/declarative/conditions.py` | 55 | `when` 조건 6개의 판정 함수 |
| `src/agentic_bbtg/declarative/state.py` | 74 | 가드 상태(대상별 버전·횟수)와 저장 |
| `src/agentic_bbtg/declarative/guard.py` | 484 | 가드 본체. 호출 검사, 도구 실행, 비밀값 검사, 호출 기록 |
| `src/agentic_bbtg/declarative/backend.py` | 48 | 도구 백엔드의 인터페이스와 결과 타입 |
| `src/agentic_bbtg/declarative/pipeline_backend.py` | 321 | 실제 도구. 렌더러, 게이트, SUT 탐침, `defer` |
| `src/agentic_bbtg/declarative/probe.py` | 230 | SUT에 읽기 요청 1건을 보내는 `curl` 명령 조립과 응답 파싱 |
| `src/agentic_bbtg/declarative/server.py` | 297 | 가드 본체를 유닉스 소켓으로 내놓는 서버 |
| `src/agentic_bbtg/declarative/mcp_proxy.py` | 214 | kiro가 띄우는 MCP 서버. 호출을 소켓으로 가드에 넘긴다. 표준 라이브러리만 쓴다 |
| `src/agentic_bbtg/declarative/session.py` | 455 | 에이전트 세션 한 번. 프로필 확인, 프롬프트 1건, 도구 호출 감시, 취소 |
| `src/agentic_bbtg/declarative/run.py` | 771 | `run_declarative`. 준비, 세션, 마감(커밋 대상 결정, 백로그, 산출물) |
| `src/agentic_bbtg/schemas/guard-calls.json` | 86 | 호출 기록 산출물 `runs/<run-id>/guard-calls.json`의 스키마 |

고친 기존 파일. 숫자는 `git diff --numstat eba129f..85a2009`의 추가/삭제 줄이다.

| 파일 | 추가 | 삭제 | 바꾼 것 |
|---|---|---|---|
| `src/agentic_bbtg/gates.py` | 229 | 81 | 게이트를 검증 단계와 실행 단계로 나눔. surefire 실패 메시지에서 기대·실제 상태 코드 읽기 |
| `src/agentic_bbtg/runners/acp.py` | 138 | 6 | 세션 모드(프롬프트 한 건으로 도구 호출을 이어 가는 방식) |
| `src/agentic_bbtg/runners/kiro.py` | 87 | 4 | 가드 프로필 `agentic-bbtg-guard` |
| `src/agentic_bbtg/cli.py` | 38 | 14 | 하위 명령 `run-declarative`와 `--policy` |
| `src/agentic_bbtg/pipeline.py` | 26 | 1 | 빌드 환경의 `probe`, 백로그 `note`와 시도 횟수 규칙 |
| `src/agentic_bbtg/progress.py` | 26 | 2 | `guard-calls` 산출물 |
| `src/agentic_bbtg/schemas/config.json` | 11 | 0 | 설정 절 `declarative` |
| `src/agentic_bbtg/schemas/backlog.json` | 8 | 2 | 사유 `guardrail`, `attempts-exhausted`, `agent-deferred`와 필드 `note` |
| `src/agentic_bbtg/config/defaults.yaml` | 5 | 0 | `declarative.*` 기본값 |

제품 코드 합계(`git diff --stat eba129f..85a2009 -- src`): 파일 24개, 3946줄 추가, 110줄 삭제. 이 가운데 `src/agentic_bbtg/declarative/` 아래가 3184줄이고, 기존 파일과 스키마에 더한 것이 762줄이다.

테스트 코드(`tests/declarative/`): 파일 13개, 5787줄. 기존 테스트 파일은 3개를 고쳤다(`tests/e2e/harness/entry.py` +8, `tests/test_pipeline.py` +7, `tests/test_schemas.py` +2. 빌드 대역에 `probe`를 더하고 새 스키마를 등록한 것이다).

문서: `README.md`의 "선언형 실행" 절, `docs/declarative/policy.md`(정책 쓰는 법), `docs/declarative/decisions.md`(결정 D-01~D-30), `docs/declarative/baseline-tests.md`(분기 시점 기준과 구현 뒤 비교).

## 테스트 결과

2026-12-20, 커밋 `85a2009`, macOS, Python 3.12.13에서 돌렸다. 명령은 다음과 같다.

```sh
cd /Users/changjoonbaek/agentic-bbtg-declarative

env -u SECRETARY_ROOT GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1 PYTHONPATH=src \
  .venv/bin/pytest -q --ignore=tests/e2e

env -u SECRETARY_ROOT GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1 PYTHONPATH=src \
  .venv/bin/pytest -q tests/e2e
```

| 묶음 | passed | failed | skipped | deselected | xfailed | 걸린 시간 |
|---|---|---|---|---|---|---|
| `--ignore=tests/e2e` | 3544 | 5 | 5 | 28 | 0 | 1214초 (20분 14초) |
| `tests/e2e` | 67 | 1 | 8 | 77 | 1 | 142초 (2분 22초) |
| 합계 | 3611 | 6 | 13 | 105 | 1 | 약 22분 36초 |

층별로 나누면 다음과 같다.

| 층 | 테스트 수 | 결과 | 쓰는 것 |
|---|---|---|---|
| 가드 수용 테스트 (`tests/declarative/test_at_guard.py`) | 18 | 18 통과 | 가드를 도구 호출로만 부른다. LLM, docker, 네트워크 없음 |
| 끝에서 끝 수용 테스트 (`tests/declarative/test_at_e2e.py`) | 10 | 10 통과 | `agentic-bbtg run-declarative`를 별도 프로세스로 실행. 가짜 에이전트, 로컬 bare git 원격, docker 없는 빌드 대역 |
| 선언형 단위·통합 테스트 (`tests/declarative/`의 나머지 7개 파일) | 330 | 330 통과 | 정책, 가드 입력, 게이트 분리, 탐침과 설정, 서버와 프록시, 세션, 마감 |
| 기존 단위·통합 테스트 (`tests/`, e2e와 declarative 제외) | 3196 | 3186 통과, 5 실패, 5 건너뜀 | 분기 시점과 같은 테스트에 스키마 파라미터 2건이 늘었다 |
| 기존 e2e 테스트 (`tests/e2e`) | 77 | 67 통과, 1 실패, 8 건너뜀, 1 xfail | 분기 시점과 같은 테스트에 스키마 파라미터 2건이 늘었다 |

`tests/declarative`의 330건 가운데 파일별 수: `test_probe_and_config.py` 134, `test_session.py` 74, `test_proxy.py` 36, `test_run_unit.py` 36, `test_guard_inputs.py` 19, `test_pipeline_backend.py` 16, `test_gates_split.py` 15.

`docker`, `semgrep`, `kiro`, `bbtg`, `maven` 표시가 붙은 테스트 105건은 기본 설정대로 빠졌다. kiro-cli와 docker는 실행하지 않았다.

### 요구사항 커버리지

29/29 green (100%). 대상은 Must 29개다. REQ-023(실제 kiro에서 가드 밖 도구 호출 0건)은 Should이고 연기 상태라 분모에 없다. 이 요구의 테스트(`tests/declarative/test_at_live.py`)는 아직 작성하지 않았다.

매트릭스는 `docs/superpowers/requirements/2026-12-20-declarative-guard-requirements.md`에 있다. 매트릭스의 수용 테스트 이름 28개는 실제 테스트 이름과 모두 같고, `pytest -v`로 이름별 통과를 확인했다. REQ-027(기존 `run` 명령 회귀 없음)은 아래 기준 비교로 판정했다.

### 분기 시점과의 비교

판정 기준은 결정 D-18이다: 분기 시점(`eba129f`)에 이 Mac에서 이미 실패하던 6건 말고 새 실패가 없어야 한다.

| | 분기 시점 `eba129f` | 구현 뒤 `85a2009` |
|---|---|---|
| `--ignore=tests/e2e` passed / failed | 3184 / 5 | 3544 / 5 |
| `tests/e2e` passed / failed | 65 / 1 | 67 / 1 |
| 실패한 테스트 id | 6건 | 같은 6건 |
| 새로 실패한 테스트 | | 0건 |

실패한 6건은 다음과 같고 원인은 모두 이 기기의 환경이다(`docs/declarative/baseline-tests.md`).

1. `tests/test_snapshot.py::test_bypass_attempt_is_blocked[more-agent-configs]` (대소문자를 구분하지 않는 파일 시스템)
2. `tests/test_acceptance.py::test_criterion_2_every_bypass_attempt_is_blocked` (1번과 같은 픽스처)
3. `tests/test_kiro_adapter.py::test_cancel_then_kill_process_group` (macOS에 `/proc` 없음)
4. `tests/test_snapshot.py::test_partial_clone_never_fetches` (git 오류 문구)
5. `tests/test_snapshot.py::test_cat_file_errors_are_surfaced` (git 오류 문구)
6. `tests/e2e/test_harness_selftest.py::test_invariants_pass_on_a_clean_run_and_catch_violations` (전역 git 훅)

이 6건이 Linux CI에서 통과하는지는 확인하지 않았다.

### 남은 프로세스와 임시 파일

두 묶음이 끝난 뒤 확인했다.

- `ps`에서 `scripted_agent`, `mcp_proxy`, `e2e_entry`, `fake_acp_agent`: 0건.
- `/tmp`, `/private/tmp`, `$TMPDIR` 바로 아래의 `abg-*`(가드 소켓 디렉터리), `abt-*`(테스트 임시 디렉터리), `agentic-bbtg-guard-*`(에이전트 프로필 디렉터리): 0건.
- docker 컨테이너는 띄우지 않았다.

## `phase1`과의 구조 비교

| | `phase1` (`run`) | 선언형 (`run-declarative`) |
|---|---|---|
| 순서를 정하는 쪽 | `pipeline.py`의 코드. 대상마다 슬롯 값 묻기 → 렌더링 → 게이트를 코드가 돈다 | 에이전트. 도구 결과를 읽고 다음 호출을 고른다 |
| 대상 목록을 정하는 쪽 | 규칙 표(`rules.py`). 계획기(LLM)가 순서와 범위를 고른다 | 규칙 표. 계획기는 부르지 않는다 |
| 제약이 있는 곳 | 파이프라인의 제어 흐름과 게이트, 러너의 스냅샷 경로 검사 | 가드(`guard.py`)의 호출 검사, 정책의 `when`, 게이트, 도구를 제한한 kiro 프로필 |
| 순서가 적힌 곳 | `pipeline.py`, `rules.py` | 없음. 정책에도 프롬프트에도 제품 코드에도 적지 않았다. 테스트의 대본에만 있다 |
| 에이전트가 도구 결과를 보는가 | 재시도 때 실패했다는 사실만 본다 | 본다. `run` 실패의 케이스별 기대·실제 상태 코드, 탐침의 실제 응답 |
| 모델 호출 단위 | 계획기와 대상마다 프롬프트를 따로 보낸다 | 실행 전체에 세션 하나, 프롬프트 한 건 |
| 에이전트 실행 위치 | 컨테이너 또는 호스트(`allow_host_agent`) | 호스트만 |
| 더한 제품 코드 | 기준 | 3946줄 추가, 110줄 삭제 (`git diff --stat eba129f..85a2009 -- src`, 파일 24개) |
| 대상 통과 (petclinic PR 시나리오) | 2개 중 1개 | 재지 않음 |
| 실행당 크레딧 | 약 1.4 | 재지 않음 |
| 실행 시간 | 약 270초 | 재지 않음 |
| 가드가 거부한 호출 수 | 해당 없음 | 재지 않음 |

`phase1`의 세 숫자는 설계 문서 2절에 적힌 실측 기준선이고 이 문서를 쓰면서 다시 재지 않았다. 선언형의 숫자는 실제 kiro로 돌려야 나온다.

## 확인하지 않은 것

- **실제 kiro.** 프롬프트를 한 건도 보내지 않았다. 확인한 것은 프롬프트 없이 본 세션의 도구 목록(가드 프로필을 쓰면 `read`, `grep`, `glob`과 가드 도구만 나온다)까지다. 다음은 모른다.
  - kiro가 MCP 도구 호출을 알릴 때 쓰는 종류(`kind`)와 제목(`title`)의 형식. 코드는 종류가 실행·편집·삭제·이동·가져오기가 아니고, 제목 전체가 `bbtg-guard/<도구>` 꼴의 참조 하나라고 가정한다(`@`나 `mcp:` 접두, 구분자 `/`, `___`, `__`, `::`, `:`, `.`은 받는다). 가정이 틀리면 가드 호출이 모두 위반으로 판정돼 첫 실행이 커밋 0건으로 끝난다.
  - 가드 도구가 권한 요청 없이 실행되는지. 요청이 오면 거부하고 세션을 잇게 돼 있어 통과가 0이 된다(D-20).
  - kiro가 세션 끝에 가드 밖 도구를 부르는지. 부르면 세션 전체를 버린다(D-05).
  - 에이전트가 이 정책과 도구로 실제로 대상을 통과시키는지, 몇 번의 호출과 얼마의 크레딧이 드는지.
- **실제 `curl`과 빌드 컨테이너의 `probe-sut`.** 러너 대역으로만 확인했다. 빌드 이미지에 `curl`이 있는지, 응답을 빌드 루트의 임시 파일로 받는 방식이 컨테이너 마운트에서 되는지 모른다(D-15).
- **실제 docker, 실제 Maven 프로젝트.** `phase1`과 같다. 이 변형의 테스트는 docker 없는 빌드 대역을 쓴다.
- **컨테이너 모드.** 지원하지 않고, 부르면 종료 코드 4로 거부하는 것만 확인했다.
- **Linux.** 이 Mac에서만 돌렸다.
- **같은 실행 id로 다시 돌리기.** 지원하지 않는다(D-30). 리뷰 뒤에 가드 상태가 남은 실행 id를 시작 전에 거부하게 했다(D-33, 종료 코드 4).
- **코드 리뷰.** 규격 준수 리뷰와 코드 품질 리뷰의 지적 처리가 남아 있다.

문서를 쓰면서 코드에서 확인한 것 하나는 리뷰에서 고쳤다. 대상당 `run` 상한과 `probe-sut` 상한이 정책의 `when`에 `under_attempt_limit`, `under_probe_limit`이 있을 때만 걸렸다(상한 2인 정책에서 `run` 5회, 상한 5에서 `probe-sut` 7회가 허용됐다). 지금은 도구의 필수 조건이 코드에 있고, 필수 조건을 뺀 정책은 읽을 때 거부하며, 가드는 정책과 무관하게 필수 조건을 판정한다(D-32).

## 다음 단계 제안

실제 kiro로 petclinic PR 시나리오를 한 번 돌린다(REQ-023, 설계 7절 3단계). kiro 크레딧을 쓰므로 사용자 승인이 필요하다.

준비:

- 조직 정책: `runtime.default: kiro`, `containers.allow_host_agent: true`, `agent_image` 없음. `phase1` 실측 때 쓴 petclinic 조직 정책에서 이 부분만 맞춘다.
- 크레딧 상한: `budget.credits.per_run.pr`를 낮게 둔다. 설계는 3회 측정에 합계 20을 잡았다. 첫 실행은 한 번만 돌리고 상한을 5로 두는 것을 제안한다(`phase1` 실측이 실행당 약 1.4였다). 이 상한은 세션을 시작할지를 정할 뿐이고, 시작한 세션 도중에는 크레딧으로 끊지 못한다. 도중에 끊는 것은 `declarative.tool_calls_per_run`(기본 80)과 `declarative.session_timeout_sec`(기본 1500초)다. 첫 실행에서는 이 둘도 낮춰 둘 수 있다.
- 빌드 이미지에 `curl`이 있는지 확인한다.
- 새 `--run-id`와 `--state-dir`을 준다. 상태 디렉터리는 실행 뒤에 열어 봐야 하므로 임시 디렉터리 말고 남는 곳을 쓴다.

끝난 뒤 먼저 볼 것:

1. `<state-dir>/guard/acp-tool-updates.jsonl`. kiro가 가드 도구 호출을 어떤 `kind`와 `title`로 알렸는지가 여기 있다. 실행이 커밋 0건, 모든 대상 `guardrail`로 끝났다면 이 형식이 가정과 다른 것이다. 그때는 `src/agentic_bbtg/declarative/session.py`의 `is_guard_call`을 실제 형식에 맞추고 다시 돌린다. 이 경우 첫 실행의 크레딧은 형식을 알아내는 데 쓴 것이 된다.
2. 결과 JSON의 `exit`과 `notes`. 종료 코드 4이고 `profile mismatch`가 있으면 프롬프트는 나가지 않았고 세션의 도구 목록이 기대와 달랐던 것이다.
3. `runs/<run-id>/guard-calls.json`. 호출 순서, 거부된 호출과 거부 사유(`rejection`), 에이전트가 적은 사유와 대안.
4. `runs/<run-id>/gates.json`, 백로그, `cost.json`. 통과한 대상 수, 백로그 사유, 크레딧과 시간.
5. 끝난 뒤 남은 프로세스(`kiro-cli`, `mcp_proxy.py`)와 컨테이너.

형식이 맞는 것을 확인한 뒤에 3회 측정과 `phase1` 기준선 비교(통과율, 크레딧, 시간, 가드 거부 수)로 넘어간다.

## 리뷰 지적 반영 (2026-12-20, 커밋 `684ca16` 위의 커밋하지 않은 변경)

위 본문은 커밋 `85a2009` 시점의 결과다. 그 뒤 리뷰 지적 여덟 묶음을 반영했다. 결정은 [decisions.md](decisions.md)의 D-31~D-38에 있다.

| 고친 것 | 결정 |
|---|---|
| 다시 렌더링하거나 검증하면 검증과 통과가 없어진다. 가드와 백엔드의 통과 목록이 호출마다 같다 | D-31 |
| 도구의 필수 조건은 정책이 뺄 수 없다. 로더가 거부하고 가드도 따로 판정한다 | D-32 |
| 가드 상태가 남아 있는 실행 id는 시작하지 않는다(종료 코드 4). `--resume`은 종료 코드 2 | D-33 |
| `finish`가 받아들여진 뒤 세션이 시간 상한에 닿으면 종료 코드 0, 상한 기록 없음 | D-34 |
| 취소된 세션은 보고된 가드 호출이 받은 것보다 1건 많아도 위반이 아니다 | D-35 |
| 탐침 쿼리는 이름에 `method`가 든 파라미터를 모두 거부한다 | D-36 |
| `validate` 실패 뒤 복구하는 끝에서 끝 경로를 REQ-021의 테스트에 더했다 | 없음 |
| 요구사항명세에 REQ-031~039를 더하고 바뀐 문장을 고쳤다 | D-37, D-38은 기록만 |

테스트 결과(같은 환경):

| 명령 | 결과 |
|---|---|
| `pytest -q tests/declarative` | 395 passed (199초) |
| `pytest -q tests/declarative/test_at_e2e.py` (두 번째) | 12 passed (150초) |
| `pytest -q tests/test_schemas.py tests/test_cli.py tests/test_pipeline.py tests/test_config.py tests/test_progress.py` | 412 passed, 1 skipped (328초) |

요구사항 커버리지는 38/38이다(Must 38개, REQ-023은 연기). 전체 스위트(`--ignore=tests/e2e`, `tests/e2e`)는 이번에 다시 돌리지 않았다. 실행 뒤 남은 프로세스와 임시 디렉터리는 0건이다.

넣지 않은 것: `finish`가 받아들여지는 즉시 세션을 끝내는 것(D-34). 같은 실행 id 거부의 프로세스 밖 테스트(수용 하네스가 실행마다 새 상태 디렉터리를 만든다).

## 코드 품질 리뷰 지적 반영 (2026-12-20, 작업 트리, `a1018d4` + 미커밋 수정)

커밋 `a1018d4`에 대한 코드 품질 리뷰와 보안 검토의 지적 아홉 묶음을 반영했다. 결정은 [decisions.md](decisions.md)의 D-39~D-46에 있다. 묶음마다 실패하는 테스트를 먼저 쓰고, 실패를 본 뒤에 고쳤다.

| 리뷰가 찾은 것 | 고친 것 | 결정 |
|---|---|---|
| 도구 호출 상한에 닿았을 때 열린 대상이 있으면 `finish`의 세 상태와 `defer`가 모두 거부돼, 세션 시간 상한까지 아무것도 할 수 없었다 | 상한에 닿은 뒤에는 열린 대상이 있어도 `finish partial`(통과한 대상 있음) 또는 `stopped`(없음)를 받는다. 남은 대상은 백로그 사유 `cap`, `cap-reached` 기록 한 건. 거부 메시지가 지금 받는 상태를 적는다. 상한을 넘은 뒤의 거부는 20건까지만 기록한다 | D-39 |
| 서버가 비워지지 않으면 마감이 가드의 잠금을 끝없이 기다렸고, 실행 중인 호출의 빌드 트리를 지웠다 | 그 경우 마감은 가드에 묻지 않는다. 커밋 0건, 모든 대상 `failed`, 빌드 트리는 남기고 경로를 환경 문제로 적는다. `passed_targets`에 시간 상한을 뒀다 | D-40 |
| 접수를 멈춘 뒤에도, 그 전에 도착해 줄 서 있던 호출이 모두 실행됐다 | 접수를 멈출 때 가드도 닫는다. 줄 서 있던 호출은 `session is over`로 거부하고 실행·기록·집계하지 않는다 | D-40 |
| 호출 기록이나 상태 저장이 실패해도 메모리의 상태는 통과로 남아, 근거 없이 커밋될 수 있었다 | 기록을 먼저 쓰고 상태를 쓴다. 실패하면 가드는 그 뒤의 호출을 모두 거부하고 통과 목록을 비운다. 마감은 커밋 0건, 종료 코드 4 | D-41 |
| 가드 서버 `close()`의 대기 중 인터럽트가 소켓과 임시 디렉터리를 남겼다 | 대기가 어떻게 끝나든 정리하고, 다시 부른 `close()`가 남은 정리를 마친다 | D-43 |
| 받은 호출 수를 실패를 무시하는 훅에서 세어, 훅이 실패하면 위반이 아닌 세션이 위반으로 버려질 수 있었다. `MAX_BODY_CHARS`가 두 곳에 있었다 | 서버가 훅보다 먼저 직접 센다(`received`). `hook_failures`는 지웠다. 상수는 `probe.py` 한 곳에 둔다 | D-42 |
| 취소된 세션은 가드에 닿지 않은 보고 1건을 세션 상태만 보고 허용했다(보안 검토) | 허용을 없앴다. 모든 세션 상태에서 보고된 수가 받은 수보다 많으면 위반이다. D-35를 대체한다 | D-44 |
| 기존 `run` 경로의 `gates.json`에 실패 메시지가 들어가, 메시지가 비밀값 모양의 글을 인용하면 기록 쓰기가 거부되고 실행이 환경 문제로 끝났다(테스트로 재현) | 메시지와 케이스 이름을 만들 때 실행의 비밀값 검사기에 통과시키고, 걸리면 `[withheld: secret-like content]`로 바꾼다. 상태 코드는 남는다 | D-45 |
| 마감 때 상태 파일을 읽을 수 없으면 상태 없이 계속했다. MCP 프록시가 표준 입력이 닫힌 뒤에도 남을 수 있었다 | 읽을 수 없으면 환경 문제(커밋 0건, 모든 대상 `failed`). 프록시의 호출 스레드는 데몬이고 표준 입력이 닫히면 끝난다 | D-43 |
| 불안정한 실패 뒤 같은 시도를 다시 `run`하면 운으로 통과할 수 있다 | 코드 변경 없음. 대상당 `run` 상한으로 묶여 있고 모든 `run`이 기록된다는 것을 결정으로 남겼다 | D-46 |

바뀐 양(`git diff --stat`, 커밋 `a1018d4` 대비): 파일 17개에 문서를 더한 것. 제품 코드는 383줄 추가, 119줄 삭제다(`git diff --numstat -- src`).

테스트 결과(같은 환경, 출력은 측정한 기기의 임시 폴더에 남겼다):

| 명령 | 결과 |
|---|---|
| `pytest -q tests/declarative` | 425 passed (221초) |
| `pytest -q tests/declarative/test_at_e2e.py` (두 번째) | 13 passed (158초) |
| `pytest -q --ignore=tests/e2e` | 3611 passed, 5 failed, 5 skipped, 28 deselected (1253초) |
| `pytest -q tests/e2e` | 67 passed, 1 failed, 8 skipped, 77 deselected, 1 xfailed (126초) |

`tests/declarative`는 395건에서 425건이 됐다(새 테스트 30건, 고쳐 쓴 테스트 2건). 파일별 수: `test_probe_and_config.py` 149, `test_session.py` 74, `test_run_unit.py` 55, `test_guard_inputs.py` 41, `test_proxy.py` 41, `test_at_guard.py` 18, `test_gates_split.py` 17, `test_pipeline_backend.py` 17, `test_at_e2e.py` 13.

실패한 6건은 분기 시점의 6건과 id가 모두 같다. 새로 실패한 테스트는 0건이다(D-18).

요구사항 커버리지는 41/41이다(Must 41개, REQ-023은 연기). REQ-040(도구 호출 상한에서의 `finish`), REQ-041(줄 서 있던 호출은 실행하지 않음), REQ-042(기록하지 못한 가드는 커밋 0건)를 더했다.

실행 뒤 `scripted_agent`, `mcp_proxy`, `e2e_entry`, `fake_acp_agent` 프로세스와 `abg-*`, `abt-*`, `agentic-bbtg-guard-*` 임시 디렉터리는 0건이다. kiro-cli와 docker는 실행하지 않았다.

넣지 않은 것과 남은 것:

- 도구 호출 상한에 닿은 뒤 `finish` 없이 세션이 끝나면 열린 대상은 전과 같이 `failed`다(D-39).
- 환경 문제로 끝난 실행의 대상은 `failed`로 들어가 시도 횟수가 오른다. 백로그에 환경 문제용 사유가 없다(D-41).
- 시간 상한으로 끊긴 세션이 경계에서 호출 1건이 어긋나면 그 실행의 결과를 버린다(D-44). 실제 kiro의 알림 형식을 확인한 뒤 다시 본다.
- 이 변경에 대한 코드 리뷰는 아직 받지 않았다.


## 실제 kiro 실행 (2026-12-21)

조건은 `phase1` 측정과 같은 petclinic PR 시나리오(통계 엔드포인트 2개 추가), 같은 조직 정책과 이미지, 호스트 모드, kiro-cli 2.37.1이다. 실행당 크레딧 상한만 20으로 낮췄다. 작업 폴더는 `~/agentic-bbtg-declarative-live/work`이고 원격은 로컬 bare 저장소다(결정 D-47).

| 실행 | 커밋 | 결과 | 시간 | 크레딧 | 비고 |
|---|---|---|---|---|---|
| `decl-live-1` | `e609013` | 환경 오류 | 4.5초 | 0 | 상태 폴더 권한이 755였다(0700 필요). 프롬프트가 나가지 않았다 |
| `decl-live-2` | `e609013` | 통과 0/2 | 79초 | 0.08 | 가드 호출 제목 형식이 추측과 달라 첫 호출이 위반 판정(D-48) |
| `decl-live-3` | `1342aee` | 통과 0/2 | 33초 | 0.23 | 읽기 입력의 `__tool_use_purpose` 키가 위반 판정(D-49) |
| `decl-live-4` | `642218e` | 통과 2/2 | 222초 | 1.61 | 가드 호출 13건, 거부 0건 |

합계는 약 1.92 크레딧이다.

### `decl-live-4`에서 에이전트가 한 일

호출은 `facts` 1, `probe-sut` 3, `write-spec` 2, `render` 2, `validate` 2, `run` 2, `finish` 1이다. 두 대상을 번갈아 다뤘다. 대상마다 `run`은 1회였고 첫 시도에 통과했다. `finish`는 `success`였다.

- `probe-sut`로 정상 응답 2건과 없는 소유자의 응답(404, 빈 본문)을 먼저 확인하고 그 값으로 spec을 썼다.
- 호출 사유에 "코드로는 이렇게 예상되지만 실제 응답으로 확인한다"는 판단이 적혀 있다.
- 작업 브랜치 `agentic-bbtg/work/decl-live-4`에 대상당 커밋 1건, 파일 8개 518줄이 생겼다.
- 실행 뒤 남은 컨테이너, 프록시 프로세스, 소켓 폴더는 없었다.

### `phase1` 기준선과의 비교

| 항목 | `phase1` (profile-check-eba129f) | 선언형 (`decl-live-4`) |
|---|---|---|
| 통과한 대상 | 2개 중 1개 | 2개 중 2개 |
| 크레딧 | 약 1.4 | 1.61 |
| 시간 | 약 270초 | 222초 |

이 비교는 각 1회 실행이다. 실행 간 편차를 재지 않았으므로 "선언형이 더 잘 통과한다"고 결론 낼 수 없다. `phase1`에서 같은 대상이 반복 실패한 원인 하나는 기대 상태 코드를 추측한 것이었고(I-10), 이번 실행에서 에이전트는 그 값을 `probe-sut`로 확인했다. 통과가 늘어난 이유가 이것이라는 설명은 호출 기록과 맞지만 한 번의 관찰이다.

### 확인된 것과 남은 것

- 확인: MCP 통로로 가드 호출이 닿는다. 프로필로 도구가 가드와 읽기·검색으로 제한된다. 권한 요청은 오지 않는다. 실제 빌드 컨테이너에서 `probe-sut`의 curl이 동작한다. 크레딧은 세션 끝에 한 번 보고된다.
- 남음: 반복 실행으로 편차 재기. 실패 뒤 복구 경로(`run` 실패 뒤 spec 수정)는 실제 실행에서 한 번도 지나지 않았다. 쓰기 엔드포인트가 있는 PR. 컨테이너 모드.
- REQ-023은 자동화된 테스트(`test_at_live.py`)가 아니라 수동 실행으로 확인했다. 추적 매트릭스에는 연기(🔵) 상태를 유지하고 이 절을 근거로 한다.
- 생성된 테스트는 SUT의 기존 시드 데이터(소유자 1, 6)에 기대고 있다. 시드가 바뀌면 깨진다.

## 반복 실행 (2026-12-21, 같은 조건 4회)

`decl-live-4`와 같은 커밋(`642218e`), 같은 조건으로 3회를 더 돌렸다. kiro 실행은 하나씩 순차로 돌렸다. 요약 스크립트는 `~/agentic-bbtg-declarative-live/work/summarize.py`다.

| 실행 | 통과 | 커밋 | 시간 | 크레딧 | 가드 호출 | 거부 | 대상당 `run` | 생성된 케이스 수 (소유자별 / 수의사) |
|---|---|---|---|---|---|---|---|---|
| `decl-live-4` | 2/2 | 2 | 222초 | 1.613 | 13 | 0 | 1, 1 | 3 / 1 |
| `decl-live-5` | 2/2 | 2 | 193초 | 1.624 | 13 | 0 | 1, 1 | 2 / 1 |
| `decl-live-6` | 2/2 | 2 | 195초 | 1.840 | 13 | 0 | 1, 1 | 2 / 1 |
| `decl-live-7` | 2/2 | 2 | 198초 | 1.659 | 13 | 0 | 1, 1 | 3 / 1 |

- 통과: 4회 모두 2/2 (대상 8개 가운데 8개).
- 시간: 평균 202초, 범위 193~222초.
- 크레딧: 평균 1.68, 범위 1.61~1.84. 형식 확인에 쓴 두 실행까지 합치면 이 날 쓴 크레딧은 약 7.05다.
- 실행 뒤 남은 컨테이너와 프록시 프로세스는 없었다.

### 관찰

1. **호출 순서가 4회 모두 같았다.** `facts` 1 → `probe-sut` 3 → `write-spec` 2 → `render` 2 → `validate` 2 → `run` 2 → `finish` 1. 순서는 어디에도 적혀 있지 않은데 같은 순서로 수렴했다. 이 시나리오에서는 에이전트가 고른 순서가 고정 순서와 달라서 얻은 이득을 보여 주는 증거가 없다.
2. **탐침은 4회 모두 썼다.** 정상 응답과 없는 소유자의 응답(404)을 spec을 쓰기 전에 확인했다.
3. **케이스 구성은 실행마다 달랐다.** 소유자별 통계 대상에서 케이스가 2개인 실행과 3개인 실행이 있다. 모든 실행이 404 케이스를 넣었다.
4. **실패와 복구는 한 번도 일어나지 않았다.** 거부된 호출 0건, 실패한 `validate`·`run` 0건. 가드의 조건, 상한, 복구 경로는 실제 실행에서 시험되지 않았다.

### `phase1`과의 비교에서 말할 수 있는 것

| 항목 | `phase1` (1회) | 선언형 (4회) |
|---|---|---|
| 통과한 대상 | 2개 중 1개 | 8개 중 8개 |
| 크레딧 | 약 1.4 | 평균 1.68 |
| 시간 | 약 270초 | 평균 202초 |

- 선언형 쪽 편차는 작다. `phase1` 쪽은 같은 조건의 반복 측정이 없어 편차를 모른다. 따라서 통과율 차이가 우연이 아니라고 말하려면 `phase1`도 같은 횟수로 돌려야 한다.
- 통과가 늘어난 원인은 가르지 못했다. 후보는 둘이다. (가) 에이전트가 순서를 정한다는 구조, (나) 기대 상태 코드를 실제 응답으로 확인하는 `probe-sut` 도구. 관찰 1과 2는 (나) 쪽 설명과 더 잘 맞는다. 순서는 매번 같았고 탐침은 매번 쓰였기 때문이다. 이것은 추정이며, `phase1`에 탐침만 더한 대조 실험으로 확인할 수 있다.
- 이 시나리오는 읽기 엔드포인트 2개뿐이라 쉽다. 어려운 대상에서의 차이는 재지 않았다.

## 대조 실험 (2026-12-21)

결정 D-50에 따라 같은 petclinic PR 시나리오로 두 조건을 3회씩 더 돌렸다. kiro 실행은 순차로 돌렸다.

### `phase1` 반복 (`eba129f`, 3회)

| 실행 | 통과 | 시간 | 크레딧 | 프롬프트 | 실패한 대상의 시도 1 / 2 / 3 |
|---|---|---|---|---|---|
| `p1-rep-1` | 1/2 | 267초 | 1.097 | 5 | 테스트 실패 / 커버리지 / 테스트 실패 |
| `p1-rep-2` | 1/2 | 305초 | 1.170 | 7 | 커버리지 / 커버리지 / 커버리지 |
| `p1-rep-3` | 1/2 | 282초 | 1.586 | 6 | 커버리지 / 커버리지 / 테스트 실패 |

- 실패한 대상은 3회 모두 `GET /stats/owners/{ownerId}/pets`다. 이전 측정(`kiro-pc1`)까지 4회가 같다.
- 실패한 시도 9번 가운데 6번은 커버리지 게이트였다. 매번 `non_numeric_owner_id` 케이스가 새 코드를 한 줄도 지나지 않아 걸렸다. 이 케이스 이름은 `phase1` 소스에 없다. 왜 세 실행이 모두 이 케이스를 만들었는지는 확인하지 못했다.
- 나머지 3번은 기대값이 실제 응답과 달라서 테스트가 실패했다.

### 탐침을 뺀 선언형 (`policy-noprobe.yaml`, 3회)

| 실행 | 통과 | 시간 | 크레딧 | 가드 호출 | 거부 | 대상당 `run` |
|---|---|---|---|---|---|---|
| `decl-noprobe-1` | 2/2 | 191초 | 1.443 | 10 | 0 | 1, 1 |
| `decl-noprobe-2` | 2/2 | 188초 | 1.307 | 10 | 0 | 1, 1 |
| `decl-noprobe-3` | 2/2 | 231초 | 1.979 | 15 | 1 | 2, 1 |

`decl-noprobe-3`에서 실패 뒤 복구 경로를 실제 실행으로는 처음 지났다.

1. `write-spec`에 spec을 배열로 보내 가드가 거부했다("must satisfy type: object"). 에이전트가 사유를 읽고 객체로 고쳐 다시 보냈다.
2. `run`이 실패했다. 소유자 1의 반려동물 수를 3으로 추측했는데 실제는 1이었다.
3. 에이전트가 실패 메시지(기대 3, 실제 1)와 `data.sql`을 다시 확인하고 `edit-spec` → `render` → `validate` → `run`으로 통과시켰다. 그 사이 다른 대상의 `run`을 먼저 처리했다.

### 세 조건 비교

| 조건 | 실행 수 | 통과한 대상 | 평균 시간 | 평균 크레딧 |
|---|---|---|---|---|
| `phase1` (이전 1회 포함) | 4 | 8개 중 4개 | 약 281초 | 약 1.31 |
| 선언형 | 4 | 8개 중 8개 | 202초 | 1.68 |
| 선언형, 탐침 없음 | 3 | 6개 중 6개 | 203초 | 1.58 |

`phase1` 평균에서 이전 1회는 약 270초, 약 1.4 크레딧으로 넣었다. 이 날 쓴 크레딧 합계는 약 15.6이다(형식 확인 0.31, 선언형 4회 6.74, `phase1` 3회 3.85, 탐침 없음 3회 4.73).

### 결론

1. **"통과가 늘어난 원인은 탐침"이라는 앞의 추정은 틀렸다.** 탐침 없이도 6개 중 6개가 통과했다.
2. **`phase1`의 실패는 재현된다.** 같은 대상이 4회 모두 실패했다. 선언형과의 차이는 우연으로 보기 어렵다. 다만 표본은 한 시나리오, 조건당 3~4회다.
3. **차이가 어디서 오는지는 아직 가르지 못했다.** 남은 후보는 다음과 같다.
   - 한 세션에서 이어 간다. 선언형은 프롬프트 1건 안에서 실패 결과를 보고 고친다. `phase1`은 시도마다 프롬프트를 새로 보낸다(5~7건).
   - 실패 정보가 다르게 전달된다. 선언형의 `run`은 케이스별 기대값 대 실제값을 돌려준다. `decl-noprobe-3`의 복구는 이 정보로 이뤄졌다.
   - 프롬프트가 다르다. `phase1`에서는 새 코드를 지나지 않는 케이스가 3회 모두 나왔고 선언형 7회에서는 한 번도 나오지 않았다. 프롬프트 문구 차이일 수 있다.
   - 이 가운데 어느 것도 "에이전트가 순서를 정한다"는 구조 자체의 효과라는 증거는 아니다. `phase1`의 프롬프트와 실패 전달 방식만 고쳐도 같은 결과가 나올 가능성이 남아 있다.
4. **탐침의 효과는 이 시나리오에서 작다.** 탐침이 있으면 첫 시도 통과가 8개 중 8개, 없으면 6개 중 5개였다. 탐침은 호출 3건과 약 0.1 크레딧을 더 쓴다.

### 주의할 점

- `decl-noprobe-3`의 복구는 기대값을 관찰된 값으로 바꾼 것이다. 이번에는 에이전트가 `data.sql`로 그 값이 옳은지 다시 확인했다. 그러나 이 방식은 SUT에 결함이 있을 때 결함을 그대로 기대값으로 굳힐 수 있다. 탐침으로 기대값을 정하는 것도 같은 위험이 있다. 가드는 이것을 막지 않는다.
- 복구 경로는 1회 관찰이다.
