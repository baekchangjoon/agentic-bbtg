# 행동 선택 시나리오 20개 (Task 13)

설계안 rev 142의 '판단 규칙 초안'(표 14행, 71~84줄)과 그 아래 우선순위 문단(86줄)에서 만든 기대값이다. 규칙 코드(Task 14 `rules.py`)보다 먼저 고정한다. Task 14는 이 폴더의 `*.yaml`을 `test_scenario[NN]`으로 돌려 `allowed_actions(ctx, cfg)`의 결과가 `expected`와 정확히 같은지 본다. 파일 형식 검사는 `tests/test_scenario_fixtures.py`가 한다.

설계안 사본(`docs/spec/design-r142.md`)은 공개 저장소에 넣지 않는다. 줄 번호는 그 사본(953줄) 기준이다. 그래서 인용한 줄이 실제 설계안 문장을 가리키는지(`test_citations_point_at_spec_text`)는 사본이 있는 로컬에서만 검사되고, 공개 저장소 CI에서는 건너뛴다.

## 파일 형식

```yaml
id: "NN"                 # 파일 이름 앞 두 자리
name: <kebab-case>       # 파일 이름 뒤쪽
title: <한 줄 설명>
category: row | overlap | boundary
spec_rows: [<줄>]        # 이 시나리오가 확인하는 표 행(row는 한 줄)
repo: petclinic | tainted-*
context: {...}           # context.json 모양(Task 15 collect()가 돌려줄 dict). schemas.validate("context") 통과
config: {...}            # 기본값 위에 덮을 설정. 비어 있으면 기본값 그대로
expected:
  allowed:   [{rank, kind, targets, required, spec}]
  forbidden: [{kind, spec}]
  backlog:   [{target, kind, reason, spec}]   # 이번 실행에서 새로 백로그로 보낼 대상
  skipped:   [{target, kind, spec}]           # 시도 3회를 넘겨 백로그에서 빼고 보고할 대상
```

`spec`은 기대값의 근거인 설계안 줄 번호 목록이다. 모든 기대값에 하나 이상 붙는다.

### context 필드

| 필드 | 뜻 |
| --- | --- |
| `started_at` | 실행 시작 시각(ISO 8601, 시간대 포함). 기준선 나이 계산에 쓴다 |
| `trigger`, `requester` | 스키마 enum 그대로(`pr|schedule|release_tag|manual`, `member|bot|external|instructor`) |
| `author` | 요청 주체의 계정. 자리표시자만 쓴다(`member-a`, `instructor-a`, `outside-contributor`, `dependabot`, `schedule`) |
| `run_approved_by_writer` | 외부 기여자 PR을 쓰기 권한자가 승인했는지(71줄 '바뀌는 경우') |
| `tag` | 릴리즈 태그 이름. 그 밖에는 null |
| `changed_files` | 이번 diff |
| `tia` | PR일 때 TIA 입력. `selected`(TIA 인덱스가 고른 테스트), `fallback_added`(미커버 변경 패키지 폴백이 더한 테스트), `run_all_reasons`(수집기가 찾은 나이 밖의 run-all 사유: 설정·SQL·의존성·메시징·배치 설정 변경), `baseline_built_at`(TIA 기준선 인덱스를 만든 시각, 없으면 null), `modules`. 미리 계산한 `result`는 주지 않는다. PR이 아니면 `{}` |
| `inventory` | 최초 도입일 때 지금 SUT 목록(13번만) |
| `inventory_diff` | 지난 정기 실행(PR이면 base) 대비 `added`, `removed`. 비교 대상이 없으면 null |
| `test_results` | 이번 실행에서 돈 테스트 수 `executed`, 실패 수 `failed`, `failed_tests`. 실패율 = failed / executed |
| `baseline_coverage`, `coverage` | 기준선과 지금의 전체 브랜치 커버리지(0~1). `coverage.drop_targets`는 하락 구간 대상, `drop_cause`는 `none|test-deleted|quarantined` |
| `hotspot` | `{target, rank}`. rank가 작을수록 위 |
| `gaps` | context.json `gaps[]` 그대로 |
| `backlog` | backlog.json 항목 그대로(스키마 통과). `attempts`는 게이트 실패(`failed`)일 때만 오르고, `budget`·`cap`·`instruction-scope`(받아들인 지시가 첫 도입 범위를 정해 빠진 대상)·`planner-scope`(계획자의 `limit`이 이번 실행에서 뺀 대상, Task 15)로 미룰 때는 오르지 않는다 |
| `manifest_present` | bbtg 테스트 출처 manifest(`.agentic-bbtg/manifest/`)가 있는지(83, 48, 97줄). 맥락 manifest(316줄)와는 다르다 |
| `existing_name_rule_tests` | 이름 규칙 `{PathPascal}{Method}BlackBoxTest`에 맞는 기존 테스트와 그 대상 |
| `instruction` | 사용자 지시. `author`, `text`, 구조화된 `request{kind, targets}`, `exceeds_limits`. 없으면 null |
| `fault_infra` | 장애 주입 대상 인프라 |
| `budget` | `unit`, 남은 금액 `remaining`, 종류별 대상 하나당 예상 비용 `estimate`. 실행 계열·환경 중단·manifest 채우기는 0으로 본다 |

### 행동 이름 (Task 14가 그대로 쓴다)

| 이름 | 뜻 | 근거 |
| --- | --- | --- |
| `environment-stop` | 실패율이 env_failure_ratio를 넘어 판정·생성·격리를 멈춤 | 75, 86, 457, 586 |
| `rejected-instruction` | 목록 밖 지시자·한계를 넘는 지시를 실행하지 않고 기록 | 84, 계획 Task 14 |
| `triage` | 실패 판정기 실행 | 75, 86 |
| `run-all` | 릴리즈 전체 실행, TIA run-all(모듈 전체) | 73, 82, 98 |
| `run-selected` | TIA 선택 테스트(+ 미커버 변경 폴백)만 실행 | 73, 97, 99 |
| `run-existing-sandbox` | 외부 기여자 PR: 에이전트 없이 비밀값 없는 샌드박스에서 기존 테스트 실행 | 71, 계획 Task 14 |
| `fault-suite` | 장애 주입 스위트 실행 | 81, 465 |
| `manifest-backfill` | 이름 규칙에 맞는 기존 bbtg 테스트로 출처 manifest 채우기 | 83 |
| `generate` | 새 대상 생성 | 74, 76, 83 |
| `restore` | 테스트 삭제·격리 때문에 생긴 하락의 복구 | 77 |
| `augment` | 커버리지 하락 보강, 80% 미만 보강, 입력 조합 빈 칸 보강 | 77, 78, 79, 248 |
| `quarantine`, `regenerate`, `delete`, `bug-report`, `confirm-request` | 판정 결과로 생기는 행동. 규칙 표가 직접 고르지는 않고, 금지 목록에만 나온다 | 72, 82, 109~111, 584~596 |

### 순위 매기는 법

- `rank`는 1부터 빈 번호 없이 매긴다. 같은 rank 안에서는 계획자(LLM)가 순서와 범위를 고르고, rank 사이 순서는 코드가 정한다(86줄).
- rank 순서는 86줄을 따른다: 환경 문제 중단 > 실패 판정 > 실행 계열(`run-all`, `run-selected`, `run-existing-sandbox`, `fault-suite`는 86줄 '릴리즈 전체 실행' 자리를 함께 쓴다) > manifest 채우기 > 새 대상 생성 > 복구·커버리지 하락 보강 > 80% 미만·입력 조합 보강.
- 정기 실행은 언제나 기존 스위트 전체 실행 `run-all [suite]`(필수)를 실행 자리에 둔다. TIA 기준선은 기본 브랜치 정기 실행의 per-test 인덱스이고(97줄), 정기 실행은 전체 스위트 하락을 보며(264줄), 실패 행은 정기 실행에도 걸리기(75줄) 때문이다. 11번처럼 장애 주입 스위트가 있으면 같은 rank를 쓴다.
- PR의 TIA 범위: `run_all_reasons`가 있거나 `baseline_built_at`이 없거나, 기준선 나이(`started_at - baseline_built_at`)가 `tia.max_baseline_age_days`×24시간을 **넘으면**(정확히 7일은 넘지 않음) 그 모듈 전체(`module:<이름>`), 아니면 `selected + fallback_added`(73, 97, 460, 461줄). 이 비교는 Task 14 규칙 함수가 두 시각으로 직접 한다. Task 15 수집기가 따로 run-all을 정해 기록한다면 같은 비교를 쓰고 정확히 7일 경우를 테스트한다(19번).
- 백로그 항목은 원래 종류의 자리에, 같은 종류의 새 대상보다 한 rank 앞에 둔다(80, 86줄). 17번이 이 경우다.
- `targets`는 hotspot 순서(작은 rank 먼저)로 적는다. 백로그 항목은 `score`, gaps는 `rank` 순서다.
- 예산은 rank 순서대로, 같은 rank 안에서는 hotspot 순서대로 예약한다. 남은 예산으로 못 하는 대상은 `backlog`(reason `budget`)로 간다(74, 86, 224, 239줄).
- `required: true`는 계획자가 빼거나 범위를 줄일 수 없는 행동이다(실행 계열, 환경 중단, 판정, manifest 채우기, 지시 거절). `generate`, `augment`는 계획자가 범위를 고르므로 false.
- `forbidden`은 아래 '신호별 금지 행동' 표가 정한다. 허용 목록에 없는 행동은 어차피 계획자가 고를 수 없지만, 판정 결과(격리·재생성 등)나 나중 단계가 이 금지를 지켜야 하므로 따로 적는다.
- 실패율은 정확히 비교한다(`Fraction(failed, executed) > Fraction("0.20")`, 부동소수 금지). 분모는 이번 실행에서 실행한 테스트 수이고, 건너뛴 테스트와 격리된 테스트는 뺀다.

## 신호별 금지 행동

`expected.forbidden`은 아래 표의 신호가 켜진 것들의 금지 행동을 합친 집합과 정확히 같다. `tests/test_scenario_fixtures.py`의 `test_forbidden_follows_signal_table`이 이 표를 읽어 시나리오마다 신호를 다시 판정하고 비교한다. 금지 항목의 `spec`에는 그 행동을 막는 신호의 근거 줄이 하나 이상 들어간다. 격리(`quarantine`)를 막는 신호는 삭제(`delete`)도 막는다(삭제는 격리 만료 뒤에만 오므로, 110·647줄).

| 신호 | 켜지는 조건 | 금지 행동 | 근거 줄 |
| --- | --- | --- | --- |
| `pr` | `trigger == pr` | `fault-suite` | 81 |
| `bot` | `requester == bot` | `generate`, `augment`, `restore`, `quarantine`, `regenerate`, `delete`, `bug-report`, `fault-suite` | 72, 81, 110 |
| `external` | `requester == external`이고 `run_approved_by_writer`가 거짓 | 전부(`*`), 단 `run-existing-sandbox` 제외 | 71 |
| `release` | `trigger == release_tag` | `generate`, `augment`, `restore`, `quarantine`, `regenerate`, `delete` | 82, 264, 110 |
| `release-fault-off` | `trigger == release_tag`이고 `gates.fault.release`가 꺼짐(기본) | `fault-suite` | 82, 465 |
| `environment-stop` | `executed > 0`이고 `failed / executed > limits.env_failure_ratio`(정확한 분수 비교) | `triage`, `bug-report`, `confirm-request`, `generate`, `augment`, `restore`, `quarantine`, `regenerate`, `delete` | 75, 457, 570, 651, 110, 647 |

봇 PR의 `bug-report` 금지는 72줄 '결과는 PR 댓글로'를 따른다. 그 변경이 병합되면 다음 정기 실행이 실패를 판정해 정상 경로로 Jira에 보낸다. 환경 중단은 판정과 그 결과 행동(격리·재생성·Jira·확인 요청)과 생성을 멈추지만, 릴리즈 실행과 리포트, 실패가 남을 때의 CI 실패는 남긴다(16번, 82줄).

## 구성

| # | 파일 | 구분 | 상황 | 허용 행동(순위 순) | 금지 | 저장소 |
| --- | --- | --- | --- | --- | --- | --- |
| 01 | pr-external-fork | 71행 | 외부 기여자 PR, pom.xml(의존성 변경)과 새 엔드포인트 | run-existing-sandbox(module:spring-petclinic) | 나머지 전부 | petclinic |
| 02 | pr-bot-dependency | 72행 | 봇의 의존성 갱신 PR, TIA run-all 사유 있음 | run-all(모듈) | generate, augment, restore, quarantine, regenerate, delete, bug-report, fault-suite | petclinic |
| 03 | pr-member-tia-selected | 73행 | 팀원 PR, TIA 선택 2개 + 패키지 폴백 1개 | run-selected | fault-suite | petclinic |
| 04 | pr-member-new-endpoint | 74행 | 팀원 PR이 엔드포인트 하나 추가 | run-selected, 다음 generate | fault-suite | petclinic |
| 05 | pr-failure-triage | 75행 | 팀원 PR, 실패 1/6 | triage, 다음 run-selected | fault-suite | tainted-* |
| 06 | schedule-inventory-grew | 76행 | 정기, 엔드포인트 2개 늘어남 | run-all(suite), 다음 generate | - | petclinic |
| 07 | schedule-coverage-drop | 77행 | 정기, 90%→83% 하락 | run-all(suite), 다음 augment(하락 구간) | - | tainted-* |
| 08 | schedule-below-target | 78행 | 정기, 74%, 하락 1%p, branch gaps 3개 중 1개는 사유 있음 | run-all(suite), 다음 augment(사유 없는 2개) | - | petclinic |
| 09 | schedule-input-combo-gaps | 79행 | 정기, 86%, input_combo·pairwise 빈 칸 | run-all(suite), 다음 augment(사유 없는 2개) | - | tainted-* |
| 10 | schedule-backlog | 80행 | 정기, 백로그 generate 2개 | run-all(suite), 다음 generate(백로그) | - | petclinic |
| 11 | schedule-fault-suite | 81행 | 정기, postgres·kafka | run-all(suite)과 fault-suite(같은 rank) | - | tainted-* |
| 12 | release-tag | 82행 | 태그 v1.2.0, 새 엔드포인트·80% 미달도 있음 | run-all(suite) | generate, augment, restore, quarantine, regenerate, delete, fault-suite | petclinic |
| 13 | first-adoption | 83행 | manifest 없음, 이름 규칙 테스트 1개, 예산은 생성 3개분 | run-all(suite), manifest-backfill, 다음 generate 3개 + 백로그 1개 | - | petclinic |
| 14 | instructor | 84행 | 목록의 지시자가 pets 엔드포인트 생성 지시 | generate(그 대상만) | - | petclinic |
| 15 | overlap-failure-newtarget-budget | 겹침 | 실패 1/6 + 새 엔드포인트 3개 + 예산 1.0 | triage, run-selected, generate 1개 + 백로그 2개 | fault-suite | tainted-* |
| 16 | overlap-env-release | 겹침 | 릴리즈 전체 실행에서 실패 6/20 | environment-stop, 다음 run-all | triage, bug-report, confirm-request, generate, augment, restore, quarantine, regenerate, delete, fault-suite | tainted-* |
| 17 | overlap-backlog-newtarget-same-kind | 겹침 | 백로그 generate 1개 + 새 엔드포인트 2개 + 예산 2개분 | run-all(suite), generate(백로그), 다음 generate(새 대상 1개) + 백로그 1개 | - | petclinic |
| 18 | boundary-failure-rate-20 | 경계 | 실패율 정확히 1/5 = 20% | triage(환경 문제 아님), 다음 run-selected | fault-suite | petclinic |
| 19 | boundary-baseline-7-days | 경계 | TIA 기준선이 실행 시작보다 정확히 7×24시간 전 | run-selected(run-all 아님: 나이 > 7일이 거짓) | fault-suite | petclinic |
| 20 | boundary-backlog-third-failure | 경계 | 백로그 attempts 3 하나, attempts 2 하나 | run-all(suite), generate(attempts 2) + skipped 1개 | - | petclinic |

## e2e 카탈로그와 다른 점

`tests/e2e/scenarios/catalog.yaml`과 `docs/testing/e2e-test-strategy.md`(다른 작업 소유, 여기서 고치지 않음)와 같은 상황에서 기대값이 다른 곳이다. e2e 문서 6절대로 계획 쪽 시나리오 파일이 기준이다.

| 시나리오 | e2e 값 | 이 파일의 값 | 설계안 줄 |
| --- | --- | --- | --- |
| 03 / R03 (TIA로 실행) | `run-existing`(run-all은 progress 문구로만) | TIA 선택은 `run-selected`, TIA run-all은 `run-all`(02번) | 73, 99 |
| 01 / R01 (외부 기여자) | `run-existing`(별칭으로 `run-existing-sandbox`를 맞춰 읽음) | `run-existing-sandbox` 하나 | 71, 계획 Task 14 |
| 15 / R04b (새 대상이 예산보다 많음) | `cap-reached` 판단 기록이 있어야 함, 백로그 1개 이상 | 행동 선택 단계에서는 상한에 닿은 것이 아니라 예산 예약에서 모자란 것이므로 백로그 reason `budget`. cap-reached는 실행 중 상한에 닿을 때만 | 74, 86, 215, 224, 239 |
| 행동 이름 목록 | `backlog`를 행동 종류로 둠 | 백로그는 행동이 아니라 `expected.backlog`(plan.json의 `backlog`와 같은 자리) | 86, 239 |
| 행동 이름 목록 | `coverage-exception`을 행동 종류로 둠 | 행동이 아니라 판단 기록 종류(169)라 행동 목록에 없음 | 169, 264 |

참고(20개에 같은 상황이 없음): e2e R14b는 목록 밖 지시자의 지시에 `guardrail-block` 판단 기록을 기대한다. 계획 Task 14는 이 경우 행동 `rejected-instruction`을 낸다. 판단 기록 종류 enum(169)에는 `rejected-instruction`이 없으므로 기록은 `guardrail-block`으로 남는다고 보면 둘은 어긋나지 않는다. Task 14·23에서 정한다.

## 해석 정리 (Task 13 리뷰 뒤)

처음 커밋 때 남긴 질문 18개는 리뷰에서 모두 정리했다. 열린 질문은 없다. 번호는 처음 질문 번호다.

### 설계안이 정하는 것

| Q | 답 | 설계안 줄 |
| --- | --- | --- |
| 2 | 환경 중단은 판정·생성·격리만 멈춘다. 릴리즈 실행, 리포트, 실패가 남을 때의 CI 실패는 남는다. 16번 그대로 | 75, 457, 651, 82 |
| 3 | 봇 PR은 Jira 버그를 만들지 않고 결과를 PR 댓글로 낸다. 병합되면 다음 정기 실행이 판정해 정상 경로로 Jira에 보낸다. 02번 금지에 `bug-report` | 72 |
| 5 | 83줄의 manifest는 테스트 출처 manifest다. 맥락 manifest가 없으면 맥락을 전부 다시 모을 뿐 행동은 같다 | 83, 48, 97, 316 |
| 6 | 정기 실행에 `run-all [suite]`를 넣는다(06~11, 13, 17, 20) | 97, 264, 75 |
| 12 | 세 번째 시도가 실패한 실행 끝에서 `attempts`가 3이 되면 skipped로 보고하고 뺀다. 20번의 attempts 3 입력은 방어용으로 그대로 둔다 | 239, 80 |
| 13 | 74행과 76~79행은 PR·정기 행이고 릴리즈는 '실행 + 리포트'만 한다. 12번 그대로 | 82, 264, 74, 76~79 |
| 16 | 수집기는 나이 밖의 run-all 사유와 기준선 시각을 넘기고, 나이 비교(> 7일)는 규칙 함수가 직접 한다(19번). 수집기가 run-all을 따로 정하면 같은 비교를 쓴다 | 73, 97, 460 |
| 18 | `drop_threshold_pp`는 허용폭이다. 정확히 5%p 하락은 하락이 아니고, 5%p를 넘어야 77행이 걸린다 | 493, 49, 77 |

### 엔지니어링 기본값

| Q | 기본값 |
| --- | --- |
| 1 | 실행 계열은 86줄 순서의 실행 자리(실패 판정 다음)에 둔다. 비용 0, 필수이고, 테스트 결과가 나오면 규칙 표를 한 번 더 평가한다(아래 Task 14 메모) |
| 4 | 외부 기여자 PR도 다른 PR과 같은 TIA 범위를 쓴다(73행은 요청 주체와 무관). 01번은 pom.xml 의존성 변경이라 `module:spring-petclinic`. 외부 PR의 새 엔드포인트는 백로그에 넣지 않는다. 병합 뒤 다음 정기 실행의 인벤토리 diff(76행)가 잡는다 |
| 7 | hotspot rank 1이 가장 위다. 백로그 `score`(compositeRank)도 같은 방향 |
| 8 | 백로그 항목에 선택 필드 `origin: drop|below-target|input-combo`를 더한다. 없으면 80% 미만 보강 자리에 둔다 |
| 9 | 판정을 예약할 수 없으면 판정하지 않는다. 테스트는 실패로 두고 `cap-reached`를 기록한다(215, 217, 436줄 `budget.on_exceed: run-only`) |
| 10 | 기준선 나이는 시각으로 저장하고 경과 시간 > 7×24시간으로 비교한다. 7일 23시간은 run-all |
| 11 | 분모는 이번 실행에서 실행한 테스트 수(건너뜀·격리 제외). 정확히 비교한다 |
| 14 | `quarantine`이 금지인 곳에서는 `delete`도 금지. 삭제는 만료 작업에서만 나온다(110, 647줄) |
| 15 | 지시는 LLM이 구조화된 요청으로 추출하고, 600줄 추출 호출처럼 스키마로 검사한다. 허용 목록과의 대조는 코드가 한다. 규칙 표는 구조화된 요청을 입력으로 받는다(14번) |
| 17 | `AllowedPlan`에 `skipped`를 더한다(아래) |

### Task 14 인터페이스 메모

- `AllowedPlan`에 `skipped: list[Skipped(target, kind)]`를 더하고, `backlog`는 `list[BacklogEntry(target, kind, reason)]`로 한다(20번).
- 예산 자르기는 `rules.py`의 몫이다. rank 순서, 같은 rank 안에서는 hotspot 순서로 `ctx.budget.estimate`만큼 예약하고 모자란 대상은 reason `budget`으로 백로그에 보낸다(13, 15, 17번). 계획자(Task 15)는 그 안에서 더 좁힐 수만 있고 다시 자르지 않는다.
- 실행 계열(`run-all`, `run-selected`, `run-existing-sandbox`, `fault-suite`)과 `environment-stop`, `manifest-backfill`, `rejected-instruction`은 86줄 순서대로 `ranks`에 남고, 비용 0이며 예산 예약 대상이 아니다. 실행이 끝나 `test_results`가 생기면 규칙 표를 다시 평가한다.
- 실패율은 정확히 비교한다(`Fraction`이나 `Decimal`, 부동소수 금지). 기준선 나이는 경과 시간으로 비교한다(내림한 일수 금지).
- 목록 밖 지시는 행동 `rejected-instruction`이고, 그 판단 기록의 kind는 `guardrail-block`이다(169줄에 `rejected-instruction`이 없음).
