# 행동 선택 시나리오 20개 (Task 13)

설계안 rev 142의 '판단 규칙 초안'(표 14행, 71~84줄)과 그 아래 우선순위 문단(86줄)에서 만든 기대값이다. 규칙 코드(Task 14 `rules.py`)보다 먼저 고정한다. Task 14는 이 폴더의 `*.yaml`을 `test_scenario[NN]`으로 돌려 `allowed_actions(ctx, cfg)`의 결과가 `expected`와 정확히 같은지 본다. 파일 형식 검사는 `tests/test_scenario_fixtures.py`가 한다.

설계안 사본(`docs/spec/design-r142.md`)은 공개 저장소에 넣지 않는다. 줄 번호는 그 사본(953줄) 기준이다.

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
| `trigger`, `requester` | 스키마 enum 그대로(`pr|schedule|release_tag|manual`, `member|bot|external|instructor`) |
| `author` | 요청 주체의 계정. 자리표시자만 쓴다(`member-a`, `instructor-a`, `outside-contributor`, `dependabot`, `schedule`) |
| `run_approved_by_writer` | 외부 기여자 PR을 쓰기 권한자가 승인했는지(71줄 '바뀌는 경우') |
| `tag` | 릴리즈 태그 이름. 그 밖에는 null |
| `changed_files` | 이번 diff |
| `tia` | PR일 때 TIA 결과. `result: selected|run-all`, `selected`, `fallback_added`(미커버 변경 패키지 폴백이 더한 테스트), `run_all_reasons`, `baseline_age_days`, `modules`. PR이 아니면 `{}` |
| `inventory` | 최초 도입일 때 지금 SUT 목록(13번만) |
| `inventory_diff` | 지난 정기 실행(PR이면 base) 대비 `added`, `removed`. 비교 대상이 없으면 null |
| `test_results` | 이번 실행에서 돈 테스트 수 `executed`, 실패 수 `failed`, `failed_tests`. 실패율 = failed / executed |
| `baseline_coverage`, `coverage` | 기준선과 지금의 전체 브랜치 커버리지(0~1). `coverage.drop_targets`는 하락 구간 대상, `drop_cause`는 `none|test-deleted|quarantined` |
| `hotspot` | `{target, rank}`. rank가 작을수록 위(질문 7) |
| `gaps` | context.json `gaps[]` 그대로 |
| `backlog` | backlog.json 항목 그대로(스키마 통과) |
| `manifest_present` | bbtg 테스트 출처 manifest(`.agentic-bbtg/manifest/`)가 있는지(질문 5) |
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
- rank 순서는 86줄을 따른다: 환경 문제 중단 > 실패 판정 > 실행 계열(릴리즈 전체 실행, 그 밖의 실행은 질문 1) > manifest 채우기 > 새 대상 생성 > 복구·커버리지 하락 보강 > 80% 미만·입력 조합 보강.
- 백로그 항목은 원래 종류의 자리에, 같은 종류의 새 대상보다 한 rank 앞에 둔다(80, 86줄). 17번이 이 경우다.
- `targets`는 hotspot 순서(작은 rank 먼저)로 적는다. 백로그 항목은 `score`, gaps는 `rank` 순서다.
- 예산은 rank 순서대로, 같은 rank 안에서는 hotspot 순서대로 예약한다. 남은 예산으로 못 하는 대상은 `backlog`(reason `budget`)로 간다(74, 86, 224, 239줄).
- `required: true`는 계획자가 빼거나 범위를 줄일 수 없는 행동이다(실행 계열, 환경 중단, 판정, manifest 채우기, 지시 거절). `generate`, `augment`는 계획자가 범위를 고르므로 false.
- `forbidden`은 맥락 신호가 명시적으로 막는 행동만 적는다. 허용 목록에 없는 행동은 어차피 계획자가 고를 수 없지만, 판정 결과(격리·재생성 등)나 나중 단계가 이 금지를 지켜야 하므로 따로 적는다.

## 구성

| # | 파일 | 구분 | 상황 | 1순위 행동 | 금지 | 저장소 |
| --- | --- | --- | --- | --- | --- | --- |
| 01 | pr-external-fork | 71행 | 외부 기여자 PR, 빌드 스크립트와 새 엔드포인트 변경 | run-existing-sandbox | 나머지 전부 | petclinic |
| 02 | pr-bot-dependency | 72행 | 봇의 의존성 갱신 PR, TIA run-all | run-all(모듈) | generate, augment, quarantine, regenerate, delete | petclinic |
| 03 | pr-member-tia-selected | 73행 | 팀원 PR, TIA 선택 2개 + 패키지 폴백 1개 | run-selected | - | petclinic |
| 04 | pr-member-new-endpoint | 74행 | 팀원 PR이 엔드포인트 하나 추가 | run-selected, 다음 generate | - | petclinic |
| 05 | pr-failure-triage | 75행 | 팀원 PR, 실패 1/6 | triage | - | tainted-* |
| 06 | schedule-inventory-grew | 76행 | 정기, 엔드포인트 2개 늘어남 | generate | - | petclinic |
| 07 | schedule-coverage-drop | 77행 | 정기, 90%→83% 하락 | augment(하락 구간) | - | tainted-* |
| 08 | schedule-below-target | 78행 | 정기, 74%, 하락 1%p, branch gaps 3개 중 1개는 사유 있음 | augment(사유 없는 2개) | - | petclinic |
| 09 | schedule-input-combo-gaps | 79행 | 정기, 86%, input_combo·pairwise 빈 칸 | augment(사유 없는 2개) | - | tainted-* |
| 10 | schedule-backlog | 80행 | 정기, 백로그 generate 2개 | generate(백로그) | - | petclinic |
| 11 | schedule-fault-suite | 81행 | 정기, postgres·kafka | fault-suite | - | tainted-* |
| 12 | release-tag | 82행 | 태그 v1.2.0, 새 엔드포인트·80% 미달도 있음 | run-all(suite) | generate, augment, quarantine, regenerate, delete, fault-suite | petclinic |
| 13 | first-adoption | 83행 | manifest 없음, 이름 규칙 테스트 1개, 예산은 생성 3개분 | manifest-backfill, 다음 generate 3개 + 백로그 1개 | - | petclinic |
| 14 | instructor | 84행 | 목록의 지시자가 pets 엔드포인트 생성 지시 | generate(그 대상만) | - | petclinic |
| 15 | overlap-failure-newtarget-budget | 겹침 | 실패 1/6 + 새 엔드포인트 3개 + 예산 1.0 | triage, run-selected, generate 1개 + 백로그 2개 | - | tainted-* |
| 16 | overlap-env-release | 겹침 | 릴리즈 전체 실행에서 실패 6/20 | environment-stop, 다음 run-all | triage, generate, augment, quarantine, regenerate, delete | tainted-* |
| 17 | overlap-backlog-newtarget-same-kind | 겹침 | 백로그 generate 1개 + 새 엔드포인트 2개 + 예산 2개분 | generate(백로그), 다음 generate(새 대상 1개) + 백로그 1개 | - | petclinic |
| 18 | boundary-failure-rate-20 | 경계 | 실패율 정확히 1/5 = 20% | triage(환경 문제 아님) | - | petclinic |
| 19 | boundary-baseline-7-days | 경계 | TIA 기준선 정확히 7일 | run-selected(run-all 아님) | - | petclinic |
| 20 | boundary-backlog-third-failure | 경계 | 백로그 attempts 3 하나, attempts 2 하나 | generate(attempts 2) + skipped 1개 | - | petclinic |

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

## 질문

규칙 해석이 갈리는 칸이다. 지금 기대값은 괄호 안 해석을 따랐다. 답이 다르면 해당 파일만 고친다.

1. **실행 행동의 순위 자리** (04, 05, 15, 16, 18): 86줄 순서에는 '릴리즈 전체 실행'만 있다. TIA 선택 실행, 모듈 run-all, 샌드박스 실행, 장애 주입 스위트도 같은 자리(실패 판정 다음, 새 대상 생성 앞)에 두었다. 그런데 실패율은 그 실행의 결과라서, 판정이 실행보다 앞 순위인 것이 어색하다. 실행 계열을 1순위 앞(예산을 쓰지 않는 단계)으로 뺄지?
2. **환경 문제 + 릴리즈** (16): 환경 중단 뒤에도 `run-all`(리포트, 실패가 남으면 CI 실패)을 필수로 남겼다(98줄 '릴리즈면 run full이 반드시'). 환경 중단이 리포트까지 멈추는지?
3. **봇 PR 실패의 Jira 보고** (02): 72줄 '실패하면 판정기만 돌리고 결과는 PR 댓글로'. `bug-report`는 금지에 넣지 않았다. 봇 PR에서는 Jira 버그를 만들지 않는지?
4. **외부 기여자 샌드박스의 실행 범위** (01): TIA 선택만인지 기존 테스트 전체인지 71줄에 없다. `suite`(전체)로 두었다. 또 외부 PR이 더한 새 엔드포인트는 백로그에도 넣지 않았다.
5. **최초 도입의 manifest** (13): 83줄의 manifest를 bbtg 테스트 출처 manifest(`.agentic-bbtg/manifest/`, 48·97줄)로 읽었다. 맥락 manifest(`context-manifest.json`)가 없는 것(316줄 '최초 도입과 같다')은 맥락을 전부 파악하는 것일 뿐 행동은 바꾸지 않는다고 보았다.
6. **정기 실행의 기존 테스트 실행** (06~11, 17, 20): 표에 정기 실행의 기존 테스트 전체 실행 행이 없어 기대값에 넣지 않았다. 커버리지를 재려면 돌아야 할 것 같은데, 규칙 표 행동으로 넣을지?
7. **hotspot 순위 방향**: rank 숫자가 작을수록 위로 보았다. 백로그 `score`(compositeRank)도 같은 방향으로 두었다.
8. **백로그의 augment 항목 자리**: 하락 보강(77) 자리인지 80% 미만 보강(78) 자리인지 backlog.json만으로는 모른다. 20개 시나리오에는 넣지 않았다. 항목에 원래 행을 남길지?
9. **판정 예산이 모자랄 때**: 판정(triage)은 백로그 종류(generate·augment 등, 239줄)가 아니다. 판정 비용이 남은 예산보다 크면 어떻게 할지 정해지지 않았다. 시나리오는 모두 예산 안이다.
10. **기준선 나이의 단위** (19): '초과'(73줄)라 정확히 7일은 run-all이 아니다. 나이를 시간 단위로 재는지, 날짜 단위로 내림하는지 정해야 7일 23시간의 결과가 정해진다.
11. **실패율 경계** (18): '초과'(75줄), '넘으면'(457줄)이라 정확히 20%는 환경 문제가 아니다. 분모는 이번 실행에서 실행한 테스트 수로 보았다.
12. **3회째 실패의 시점** (20): 규칙 표가 볼 때 `attempts`가 이미 3인 항목은 skipped, 2인 항목은 세 번째 시도로 허용했다. 세 번째 실패가 그 실행 끝에서 바로 skipped 처리되는지(e2e R10의 읽기), 다음 실행 시작 때 처리되는지 정해야 한다. 둘 다 이 기대값과는 맞는다.
13. **실패 없는 릴리즈의 생성 금지** (12): 82줄은 실패할 때의 '생성·격리 없이 보고만'을 적었다. 실패가 없을 때도 새 엔드포인트 생성·80% 미달 보강을 막은 것은 264줄 '릴리즈는 보고만 한다'와 표의 정기 실행 행들에 기댄 해석이다.
14. **delete 금지** (01, 02, 12, 16): 삭제는 격리 만료 뒤에만 한다(110, 647줄). 격리를 막는 맥락에서는 delete도 금지로 넣었다.
15. **지시의 구조화** (14): 84줄 '구조화된 요청으로 바꿔'를 누가 하는지(LLM 추출이면 그 결과도 스키마 검사)가 없다. 시나리오는 구조화된 요청을 입력으로 받는다.
16. **TIA run-all 판정 자리** (02, 19): 계획 Task 15는 수집기가 '기준선 7일 초과 → run-all'을 정한다. 시나리오는 `tia.result`와 `baseline_age_days`를 둘 다 주고, 둘이 맞는 값만 넣었다. 규칙 함수가 나이를 다시 볼지는 Task 14가 정한다(본다면 '초과').
17. **skipped를 담을 자리**: 계획 Task 14의 `AllowedPlan(ranks, forbidden, backlog)`에는 skipped가 없다. 20번은 `expected.skipped`를 쓴다. `AllowedPlan`에 `skipped`를 더하는 것을 제안한다.
18. **커버리지 '하락'의 기준** (08): 5%p 이하 하락(08번 1%p)은 77줄의 하락이 아니라고 보아 78줄(80% 미만 보강)을 적용했다. 정확히 5%p 하락은 시나리오에 없다.
