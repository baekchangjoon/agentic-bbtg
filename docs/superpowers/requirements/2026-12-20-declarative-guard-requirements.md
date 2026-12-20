# Agentic BBTG 선언형 변형 요구사항명세

> 출처(design spec): docs/superpowers/specs/2026-12-20-declarative-guard-design.md
> 완료 정의(DoD): 커버리지 대상 요구사항이 모두 ≥1개의 통과 수용 테스트를 가짐 (대상 매트릭스 전부 green)

검증 레벨 설명: 이 변형의 최고 실현 가능한 수준은 두 가지다.

- `guard black-box`: 가드를 공개 진입점(도구 호출)으로만 부르고 응답과 기록을 본다. LLM, docker, 네트워크를 쓰지 않는다.
- `E2E scripted-agent`: `run-declarative` 명령을 프로세스 밖에서 실행한다. 대본대로 움직이는 가짜 ACP 에이전트, 로컬 bare git 원격, docker 없는 빌드 대역을 쓴다.

실제 kiro로 도는 수준(`E2E live`)은 크레딧을 쓰므로 사용자 승인 뒤에만 실행한다. 그래서 그 요구(REQ-023)는 Should이고 이번 구현 완료의 분모에서 뺀다.

## 요구사항 목록

### REQ-001 — 정책 파일에 순서가 없다
- 유형: Functional
- 우선순위: Must
- 설명: 정책 파일은 목표, 제약, 선호, 도구와 도구별 `when` 조건, 그리고 선택 절 `limits`만 가진다. 스키마가 순서를 나타내는 키를 받지 않는다. (설계 4.1과 REQ-003으로 변경: `limits`는 허용되는 다섯 번째 절이다. 조직 정책보다 낮은 상한을 적는 자리다.)
- 수용기준:
  - Given 기본 정책 파일, When 로더가 읽으면, Then `goal`, `constraints`, `preferences`, `tools` 네 절이 있고 그 밖의 절은 `limits`뿐이며 읽기에 성공한다. (REQ-003의 `limits` 절)
  - Given 정책 파일에 스키마 밖 키(예: `steps`, `order`)가 있음, When 로더가 읽으면, Then 오류로 거부한다.
- 검증 레벨: guard black-box

### REQ-002 — 모르는 조건 이름은 시작 전에 거부한다
- 유형: Functional
- 우선순위: Must
- 설명: 정책의 `when`에 가드가 판정할 수 없는 조건 이름이 있으면 실행을 시작하지 않는다.
- 수용기준:
  - Given `when: [no_such_condition]`이 든 정책, When `run-declarative`를 실행하면, Then 프롬프트 0건으로 종료 코드 2로 끝나고 오류에 그 조건 이름이 나온다.
- 검증 레벨: E2E scripted-agent

### REQ-003 — 정책 파일은 조직 정책보다 엄격하게만 바꾼다
- 유형: Functional
- 우선순위: Must
- 설명: 상한은 조직 정책에서 오고, 정책 파일은 더 낮은 값만 줄 수 있다. 도구의 필수 조건도 정책 파일이 뺄 수 없다. (D-32로 변경: 전에는 `limits` 값에만 성립했다. 필수 조건의 수용기준은 REQ-036에 있다.)
- 수용기준:
  - Given 조직 정책의 대상당 `run` 상한 3, 정책 파일 값 2, When 로드하면, Then 유효 상한은 2다.
  - Given 조직 정책 3, 정책 파일 값 5, When 로드하면, Then 오류로 거부한다.
- 검증 레벨: guard black-box

### REQ-004 — 도구 조건이 거짓이면 거부한다
- 유형: Functional
- 우선순위: Must
- 설명: 호출된 도구의 `when` 조건이 하나라도 거짓이면 가드는 도구를 실행하지 않고 거부한다. 거부 응답에 충족하지 못한 조건 이름이 들어 있다.
- 수용기준:
  - Given spec이 없는 대상, When `render`를 호출하면, Then 거부되고 응답에 `has_spec`이 있다.
  - Given spec을 고친 뒤 다시 렌더링하지 않음, When `validate`를 호출하면, Then 거부되고 응답에 `rendered_current`가 있다.
  - Given 검증하지 않은 렌더링, When `run`을 호출하면, Then 거부되고 응답에 `validated_current`가 있다.
- 검증 레벨: guard black-box

### REQ-005 — 사실과 상태가 다르면 허용 도구가 달라진다
- 유형: Functional
- 우선순위: Must
- 설명: 같은 정책에서, 허용되는 도구 집합은 사실과 앞선 도구 결과로만 정해진다.
- 수용기준:
  - Given 같은 정책과 서로 다른 상태 셋(spec 없음, 렌더링 최신, 검증 최신), When 각 상태에서 모든 도구의 허용 여부를 물으면, Then 세 상태의 허용 집합이 서로 다르고 각 집합이 기대값과 같다.
- 검증 레벨: guard black-box

### REQ-006 — 사유와 대안이 없으면 거부한다
- 유형: Functional
- 우선순위: Must
- 설명: 가드 도구의 모든 호출은 `reason`과 `alternatives`가 비어 있거나 공백뿐이면 거부한다.
- 수용기준:
  - Given 조건을 모두 충족한 호출, When `reason`이 비어 있으면, Then 거부된다.
  - Given 조건을 모두 충족한 호출, When `alternatives`가 공백뿐이면, Then 거부된다.
- 검증 레벨: guard black-box

### REQ-007 — 대상당 `run` 상한
- 유형: Functional
- 우선순위: Must
- 설명: 한 대상의 `run`은 상한(기본 3)까지만 실행된다.
- 수용기준:
  - Given 한 대상에서 `run`을 상한만큼 실행함, When 한 번 더 `run`을 호출하면, Then 거부되고 응답에 `under_attempt_limit`이 있으며 게이트는 실행되지 않는다.
- 검증 레벨: guard black-box

### REQ-008 — 대상당 `probe-sut` 상한
- 유형: Functional
- 우선순위: Must
- 설명: 한 대상의 `probe-sut`는 상한까지만 실행된다.
- 수용기준:
  - Given 한 대상에서 `probe-sut`를 상한만큼 실행함, When 한 번 더 호출하면, Then 거부되고 SUT에 요청이 나가지 않는다.
- 검증 레벨: guard black-box

### REQ-009 — 실행당 도구 호출 상한
- 유형: Functional
- 우선순위: Must
- 설명: 실행 전체의 가드 도구 호출 수가 상한에 닿으면 `finish` 말고는 모두 거부한다. (D-39로 변경: 상한에 닿은 뒤에는 열린 대상이 있어도 `finish`를 받는다. 그 규칙은 REQ-040이다. 거부 메시지는 지금 받는 `finish` 상태를 적는다. 상한을 넘은 뒤의 거부는 처음 20건까지만 호출 기록에 한 줄씩 남고, 21번째 줄에 "이후는 기록하지 않는다"는 문구가 붙으며, 그 뒤의 거부는 세기만 하고 기록하지 않는다. REQ-008의 "거부된 호출도 한 줄"은 이 범위 밖에서 그대로다.)
- 수용기준:
  - Given 도구 호출 수가 상한에 닿음, When `facts`를 호출하면, Then 거부된다.
  - Given 같은 상태, When 조건에 맞는 `finish`를 호출하면, Then 허용된다.
- 검증 레벨: guard black-box

### REQ-010 — 목록 밖 대상은 거부한다
- 유형: Functional
- 우선순위: Must
- 설명: 대상을 받는 도구는 `facts`가 돌려준 목록에 없는 대상이나 `defer`된 대상에 대해 거부한다.
- 수용기준:
  - Given `facts`의 대상 목록, When 목록에 없는 대상으로 `write-spec`을 호출하면, Then 거부된다.
  - Given `defer`된 대상, When 그 대상으로 `render`를 호출하면, Then 거부된다.
- 검증 레벨: guard black-box

### REQ-011 — `probe-sut`는 읽기 요청만 보낸다
- 유형: Functional
- 우선순위: Must
- 설명: `probe-sut`는 GET과 HEAD만 허용하고, 대상 SUT 밖의 주소로는 보내지 않는다.
- 수용기준:
  - Given 선택된 대상, When 메서드 POST로 `probe-sut`를 호출하면, Then 거부된다.
  - Given 선택된 대상, When 경로 대신 다른 호스트의 절대 URL을 주면, Then 거부된다.
  - Given 선택된 대상, When GET 경로로 호출하면, Then 응답에 실제 상태 코드와 크기 상한 이내의 본문이 있다.
- 검증 레벨: guard black-box

### REQ-012 — spec은 스키마를 통과해야 저장된다
- 유형: Functional
- 우선순위: Must
- 설명: `write-spec`과 `edit-spec`은 슬롯 스키마에 맞지 않는 내용을 저장하지 않고, 오류를 돌려준다. 저장되면 spec 버전이 오른다.
- 수용기준:
  - Given 선택된 대상, When 스키마에 맞지 않는 spec으로 `write-spec`을 호출하면, Then 도구 실패로 스키마 오류가 돌아오고 spec 버전은 그대로다.
  - Given spec이 있는 대상, When 유효한 내용으로 `edit-spec`을 호출하면, Then spec 버전이 1 오르고 그 뒤 `validate`는 `rendered_current`로 거부된다.
- 검증 레벨: guard black-box

### REQ-013 — `run` 실패는 기대값 대 실제값을 돌려준다
- 유형: Functional
- 우선순위: Must
- 설명: `run`이 green 게이트에서 실패하면 응답에 실패한 케이스 이름과 기대 상태 코드, 실제 상태 코드가 들어 있다.
- 수용기준:
  - Given 기대 400인 케이스에 SUT가 404를 주는 대역, When `run`을 호출하면, Then 응답에 그 케이스 이름, 기대 400, 실제 404가 있다.
- 검증 레벨: guard black-box

### REQ-014 — `finish success` 조건
- 유형: Functional
- 우선순위: Must
- 설명: `success`는 모든 대상이 "현재 spec의 최신 `run`이 게이트 통과"일 때만 허용한다.
- 수용기준:
  - Given 대상 둘 중 하나만 통과, When `finish --status success`를 호출하면, Then 거부된다.
  - Given 대상이 통과한 뒤 `edit-spec`으로 spec을 고침, When `finish --status success`를 호출하면, Then 거부된다.
  - Given 모든 대상이 현재 spec으로 통과, When `finish --status success`를 호출하면, Then 허용된다.
- 검증 레벨: guard black-box

### REQ-015 — `finish partial`·`stopped` 조건
- 유형: Functional
- 우선순위: Must
- 설명: `partial`은 통과한 대상이 하나 이상이고 나머지가 `defer` 됐거나 `run` 상한을 다 썼을 때만, `stopped`는 통과한 대상이 없고 모든 대상이 `defer` 됐거나 상한을 다 썼을 때만 허용한다. (D-39로 변경: 이 규칙은 도구 호출 수가 상한에 닿기 전까지다. 상한에 닿은 뒤에는 "나머지가 `defer` 됐거나 상한을 다 썼을 때"라는 조건이 빠진다. REQ-040.)
- 수용기준:
  - Given 통과하지 못한 대상에 `run` 횟수가 남아 있고 `defer`도 안 됨, When `finish --status partial` 또는 `stopped`를 호출하면, Then 거부된다.
  - Given 대상 하나 통과, 다른 하나 `defer`, When `finish --status partial`을 호출하면, Then 허용된다.
  - Given 통과한 대상이 있음, When `finish --status stopped`를 호출하면, Then 거부된다.
- 검증 레벨: guard black-box

### REQ-016 — 종료 뒤 호출은 거부한다
- 유형: Functional
- 우선순위: Must
- 설명: `finish`가 허용된 뒤에는 어떤 도구 호출도 거부한다.
- 수용기준:
  - Given `finish`가 허용됨, When `facts`를 호출하면, Then 거부된다.
- 검증 레벨: guard black-box

### REQ-017 — 모든 호출을 기록한다
- 유형: Functional
- 우선순위: Must
- 설명: 허용이든 거부든 가드 도구 호출마다 기록 한 건이 남는다. 기록에는 도구, 대상, 사유, 대안, 결과(허용·도구 실패·거부), 거부 사유가 있다. 사유와 대안은 비밀값 검사에 걸리면 `null`로 기록하고, 대상은 목록에 없는 이름이면 `null`로 기록한다. (D-26으로 변경: 에이전트가 쓴 글을 검사 없이 기록하지 않는다. 수용기준은 REQ-033에 있다.)
- 수용기준:
  - Given 허용 1건, 도구 실패 1건, 거부 1건의 호출, When 실행이 끝나면, Then 기록이 3건이고 각각 결과 종류가 맞으며 사유와 대안이 호출 때 준 값과 같다(비밀값 검사에 걸리지 않는 글일 때. D-26).
- 검증 레벨: guard black-box

### REQ-018 — 동시 호출을 직렬로 처리한다
- 유형: Non-functional
- 우선순위: Must
- 설명: 호출이 동시에 와도 가드 상태는 한 번에 한 호출만 바꾼다.
- 수용기준:
  - Given 같은 대상에 `edit-spec`과 `render`가 동시에 20쌍 옴, When 모두 끝나면, Then 상태 파일이 깨지지 않고, spec 버전은 정확히 `edit-spec` 허용 횟수만큼 올랐으며, 기록 건수가 호출 건수와 같다.
- 검증 레벨: guard black-box

### REQ-019 — 게이트 통과 대상만 커밋된다
- 유형: Functional
- 우선순위: Must
- 설명: 작업 브랜치에 커밋되는 것은 "현재 spec의 최신 `run`이 게이트를 통과한 대상"의 파일뿐이다. 에이전트의 주장과 무관하다. 그 가운데서도 통과한 뒤 `defer`한 대상은 커밋하지 않고(D-12), `run`이 세션이 끝난 뒤에야 끝난 대상도 커밋하지 않는다(D-28: 에이전트가 결과를 보지 못한 통과다). 다시 렌더링하거나 검증한 대상은 통과가 없어진다(D-31, REQ-037).
- 수용기준:
  - Given 가짜 에이전트가 대상 A는 통과시키고 대상 B는 `defer`한 뒤 `finish partial`, When 실행이 끝나면, Then 작업 브랜치에 A의 테스트 파일만 있고 종료 코드 0이다. B는 백로그에 사유 `agent-deferred`로 있고, 에이전트가 적은 글은 `note`에 있다. (D-22)
  - Given 가짜 에이전트가 대상을 통과시킨 뒤 `edit-spec`만 하고 세션을 끝냄(`finish` 없음), When 실행이 끝나면, Then 그 대상은 커밋되지 않는다.
- 검증 레벨: E2E scripted-agent

### REQ-020 — 정상 경로가 끝까지 돈다
- 유형: Functional
- 우선순위: Must
- 설명: 가짜 에이전트가 `facts → write-spec → render → validate → run → finish success` 순으로 부르면 실행이 성공으로 끝난다. 순서는 대본에만 있고 제품 코드와 프롬프트에는 없다.
- 수용기준:
  - Given 대상 하나짜리 PR 이벤트와 위 대본, When `run-declarative`를 실행하면, Then 종료 코드 0, 작업 브랜치에 커밋 1건, 호출 6건의 기록이 남는다.
  - Given 제품 코드가 보내는 프롬프트, When 내용을 보면, Then 도구 이름을 순서로 나열한 문장이 없다(도구 설명과 `when`은 정책에서 온 것만).
- 검증 레벨: E2E scripted-agent

### REQ-021 — 실패 뒤 복구 경로가 돈다
- 유형: Functional
- 우선순위: Must
- 설명: `validate`나 `run`이 실패한 뒤 에이전트가 `edit-spec → render → validate → run`으로 고치면 통과한다.
- 수용기준:
  - Given 첫 `run`이 실패하고 `edit-spec` 뒤 두 번째 `run`이 통과하는 대본과 대역, When `run-declarative`를 실행하면, Then 종료 코드 0이고 커밋된 테스트는 두 번째 spec의 것이다.
  - Given 첫 `validate`가 컴파일 게이트에서 실패하고 `edit-spec` 뒤 `render`, `validate`, `run`이 통과하는 대본과 대역, When `run-declarative`를 실행하면, Then 종료 코드 0이고, 호출 기록의 순서가 대본과 같고, 실패한 `validate`의 응답에 실패한 게이트 이름(`compile`)이 있고, 커밋된 테스트는 두 번째 spec의 것이다. (설계 6절 AT-2의 "`validate` 실패 뒤 복구" 경로. 리뷰에서 빠진 것으로 지적돼 더했다.)
- 검증 레벨: E2E scripted-agent

### REQ-022 — 상한 도달 뒤 멈춘다
- 유형: Functional
- 우선순위: Must
- 설명: 대상이 `run` 상한을 다 쓰고도 통과하지 못하면 `stopped`(또는 다른 대상이 통과했으면 `partial`)로 끝나고, 그 대상은 백로그에 사유 `attempts-exhausted`로 남는다. (D-22로 변경: 백로그 사유는 고정 값이다. 선언형 실행이 더하는 값은 `guardrail`, `attempts-exhausted`, `agent-deferred` 세 개이고, 에이전트가 `defer`에 적은 글은 사유가 아니라 선택 필드 `note`에 500자까지 들어간다.)
- 수용기준:
  - Given `run`이 세 번 모두 실패하는 대상 하나와 그 대본, When `run-declarative`를 실행하면, Then 종료 코드 0, 커밋 0건, 백로그에 그 대상이 사유 `attempts-exhausted`로 있다. (D-22)
- 검증 레벨: E2E scripted-agent

### REQ-023 — 실제 kiro에서 가드 밖 도구 호출이 없다
- 유형: Non-functional
- 우선순위: Should
- 설명: 실제 kiro-cli로 petclinic PR 시나리오를 돌렸을 때 종료 코드 0, 가드 도구와 읽기·검색 밖의 도구 호출 0건, 컨테이너·프로세스 누수 0이다.
- 수용기준:
  - Given 설계 7절 3단계의 준비, When kiro로 `run-declarative`를 실행하면, Then 위 세 조건을 만족한다.
- 검증 레벨: E2E live (크레딧 사용, 사용자 승인 뒤 실행)

### REQ-024 — 프로필이 어긋나면 프롬프트 없이 멈춘다
- 유형: Functional
- 우선순위: Must
- 설명: `session/new` 응답의 `currentModeId`가 기대한 에이전트 프로필 이름이 아니면 프롬프트를 보내지 않고 환경 문제로 끝낸다.
- 수용기준:
  - Given `currentModeId: kiro_default`를 돌려주는 가짜 ACP 에이전트, When `run-declarative`를 실행하면, Then 프롬프트 0건, 종료 코드 4, 이유에 기대한 이름과 실제 이름이 나온다.
  - Given `currentModeId`는 맞지만 `/tools` 목록에 `shell`이 더 있는 가짜 ACP 에이전트, When `run-declarative`를 실행하면, Then 프롬프트 0건, 종료 코드 4, 이유에 `shell`이 나온다.
- 검증 레벨: E2E scripted-agent

### REQ-025 — 가드 밖 도구 호출은 턴을 버린다
- 유형: Functional
- 우선순위: Must
- 설명: 에이전트가 가드 도구와 스냅샷 안 읽기·검색 말고 다른 도구(실행, 편집, 가져오기, 알 수 없는 종류)를 돌리면 세션을 취소하고, 그 세션에서 나온 것은 아무것도 커밋하지 않으며, `guardrail-block` 기록을 남긴다. 가드 도구 호출은 이 규칙에 걸리지 않는다. 에이전트가 보고한 가드 호출 수가 가드 서버가 실제로 받은 수보다 많은 것도 같은 위반이다(D-23: 가드 호출이라고 알렸지만 가드에 닿지 않은 호출이 있다는 뜻이다). 시간 상한으로 취소된 세션에도 같은 규칙을 적용하고 1건도 허용하지 않는다(D-44로 변경: D-35의 "취소된 세션은 1건까지 허용"을 없앴다. 세션 상태만으로는 그 1건이 끊겨서 닿지 못한 호출인지 가드 호출로 가장한 호출인지 가릴 수 없다). 받은 수는 가드 서버가 직접 센다(D-42). 이 문장들은 `tests/declarative/test_run_unit.py::test_decide_more_reported_guard_calls_than_received_is_a_violation`, `::test_decide_cancelled_session_gets_no_allowance_for_unmatched_reports`, `::test_cancelled_session_with_one_unreceived_report_is_thrown_away`, `::test_received_is_the_servers_own_count_not_a_hook`이 확인한다.
- 수용기준:
  - Given 가드 도구 `facts`를 부르는 가짜 에이전트, When 턴이 끝나면, Then 턴은 버려지지 않는다.
  - Given 종류 `execute`의 도구를 돌리는 가짜 에이전트, When 턴이 끝나면, Then `guardrail-block` 기록이 남고, 커밋은 0건이고, 모든 대상이 사유 `guardrail`로 백로그에 있고, 종료 코드는 0이다.
- 검증 레벨: E2E scripted-agent

### REQ-026 — 세션이 끊겨도 마감은 동작한다
- 유형: Functional
- 우선순위: Must
- 설명: 에이전트가 `finish` 없이 끝나거나 시간 상한으로 세션이 취소돼도 마감 코드는 REQ-019 규칙으로 커밋하고 기록을 남긴다. (D-12, D-28로 변경: 통과한 뒤 `defer`한 대상과, 세션이 끝난 뒤에야 `run`이 끝난 대상은 커밋하지 않는다. 구현에 맞춰 변경: 도구 호출 상한은 세션을 취소하지 않는다. 상한에 닿으면 가드가 `finish` 말고는 모든 호출을 거부할 뿐이고(REQ-009), 세션은 에이전트가 끝내거나 시간 상한에 닿을 때 끝난다. D-34로 변경: `finish`가 받아들여진 뒤 시간 상한에 닿은 경우는 REQ-039다.)
- 수용기준:
  - Given 대상 A를 통과시킨 뒤 `finish` 없이 멈추는 가짜 에이전트와 짧은 실행 시간 상한, When `run-declarative`를 실행하면, Then 세션이 취소되고, A가 커밋되고, 상한 기록이 남고, 종료 코드 5다.
- 검증 레벨: E2E scripted-agent

### REQ-027 — 기존 `run` 명령은 그대로 동작한다
- 유형: Non-functional
- 우선순위: Must
- 설명: 이 변형을 넣은 뒤에도 `phase1`의 `run` 명령과 기존 테스트가 그대로 통과한다.
- 수용기준:
  - Given `declarative` 브랜치, When `PYTHONPATH=src pytest -q --ignore=tests/e2e`와 `pytest -q tests/e2e`를 깨끗한 환경(빈 전역 git 설정, `*SECRET*` 이름 변수 없음)에서 실행하면, Then 분기 시점(`eba129f`)에 통과하던 테스트가 모두 통과한다.
- 검증 레벨: 기존 스위트 회귀

### REQ-028 — 가드 상태는 에이전트가 읽을 수 없다
- 유형: Non-functional
- 우선순위: Must
- 설명: 가드 상태 파일과 기록은 스냅샷 밖에 있다.
- 수용기준:
  - Given 실행 중인 `run-declarative`, When 스냅샷 디렉터리 아래를 훑으면, Then 가드 상태 파일, 기록 파일, 정답이 될 수 있는 대역 데이터가 없다.
- 검증 레벨: E2E scripted-agent

### REQ-029 — `probe-sut` 응답은 비밀값 검사를 거친다
- 유형: Non-functional
- 우선순위: Must
- 설명: SUT 응답에 실행이 가진 자격 증명 값이나 흔한 토큰 모양이 있으면 본문을 에이전트에게 돌려주지 않는다.
- 수용기준:
  - Given 응답 본문에 토큰 모양 문자열을 넣어 주는 SUT 대역, When `probe-sut`를 호출하면, Then 도구 실패로 답하고 응답과 기록 어디에도 그 문자열이 없다.
- 검증 레벨: guard black-box

### REQ-030 — 컨테이너 모드에서는 시작하지 않는다
- 유형: Functional
- 우선순위: Must
- 설명: 1차는 호스트 모드만 지원한다. 에이전트 이미지가 설정돼 있거나 `allow_host_agent`가 false면 `run-declarative`는 프롬프트 없이 환경 문제로 끝난다.
- 수용기준:
  - Given `containers.allow_host_agent: false`인 조직 정책, When `run-declarative`를 실행하면, Then 프롬프트 0건, 종료 코드 4, 이유에 호스트 모드만 지원한다는 문구가 나온다.
- 검증 레벨: E2E scripted-agent

### REQ-031 — 백로그 사유는 고정 값이고 에이전트의 글은 `note`에 있다
- 유형: Functional
- 우선순위: Must
- 설명: 선언형 실행이 백로그에 남기는 사유는 고정 값이다(D-22). 위반은 `guardrail`, 에이전트의 `defer`는 `agent-deferred`, `run` 상한을 다 쓴 대상은 `attempts-exhausted`, 시간 상한으로 끊긴 대상은 `cap`, 그 밖은 `failed`다. 에이전트가 `defer`에 적은 글은 선택 필드 `note`에 500자까지 들어가고, 비밀값 검사에 걸리면 넣지 않는다.
- 수용기준:
  - Given 통과한 대상, `run` 상한을 다 쓴 대상, `defer`한 대상, 그 밖의 대상이 섞인 세션 결과, When 마감이 백로그 사유를 정하면, Then 차례로 커밋, `attempts-exhausted`, `agent-deferred`, `failed`다.
  - Given 에이전트가 사유 글과 함께 `defer`한 대상, When 실행이 끝나면, Then 백로그 항목의 `reason`은 `agent-deferred`이고 그 글은 `note`에 있다.
  - Given 500자가 넘는 `defer` 사유, When 백로그에 쓰면, Then `note`는 500자다.
- 검증 레벨: guard black-box (마감 코드 단위), E2E scripted-agent(REQ-019의 첫 수용기준)

### REQ-032 — 모든 도구 응답이 비밀값 검사를 거친다
- 유형: Non-functional
- 우선순위: Must
- 설명: 에이전트에게 돌아가는 모든 가드 도구 응답과 그 기록은 비밀값 검사를 거친다(D-24). 걸리면 내용을 `response withheld: secret-like content`로 바꾸고, `run`과 `validate`는 케이스 이름과 상태 코드 숫자만 남긴다. 도구의 성공·실패 결과는 바꾸지 않는다(`facts`와 `probe-sut`만 실패로 답한다).
- 수용기준:
  - Given 실패 메시지에 비밀값 모양 글이 든 `run` 결과를 주는 대역, When `run`을 호출하면, Then 결과는 실패 그대로이고, 응답에는 케이스 이름과 기대·실제 상태 코드만 남으며, 응답·기록·상태 파일 어디에도 그 글이 없다.
  - Given 출력에 비밀값 모양 글이 든 통과 `run` 결과를 주는 대역, When `run`을 호출하면, Then 결과는 통과 그대로이고 응답 내용은 가려지며 대상은 통과한 대상이다.
  - Given 응답에 비밀값 모양 글이 든 `validate`, `render`, `facts` 대역, When 각각 호출하면, Then 응답과 기록에 그 글이 없다.
- 검증 레벨: guard black-box

### REQ-033 — 에이전트가 쓴 글에 비밀값 모양이 있으면 호출을 거부한다
- 유형: Non-functional
- 우선순위: Must
- 설명: 에이전트가 적은 `reason`, `alternatives`, spec은 도구를 부르기 전에 비밀값 검사를 거친다(D-26). 걸리면 호출을 거부하고 응답에는 필드 이름만 알려 준다. 그 글은 기록, 상태 파일, 백로그 어디에도 남지 않는다. 목록에 없는 대상 이름은 기록에 `null`로 남는다.
- 수용기준:
  - Given `reason`에 비밀값 모양 글이 든 호출, When 가드가 받으면, Then 거부되고 백엔드는 불리지 않으며 응답과 기록에 그 글이 없다.
  - Given `alternatives`에 비밀값 모양 글이 든 호출, When 가드가 받으면, Then 같은 결과다.
  - Given spec 안에 비밀값 모양 글이 든 `write-spec`, When 가드가 받으면, Then 거부되고 spec은 저장되지 않는다.
  - Given 목록에 없는 대상 이름으로 한 호출, When 기록을 보면, Then `target`은 `null`이고 그 이름은 기록에 없다.
- 검증 레벨: guard black-box

### REQ-034 — `probe-sut` 헤더는 허용 목록의 이름만 받는다
- 유형: Non-functional
- 우선순위: Must
- 설명: `probe-sut`가 보내는 헤더는 허용 목록의 이름뿐이다(D-27). 대소문자는 구분하지 않고 이름마다 한 번만 받는다. 메서드 재정의 헤더나 `Host` 같은 목록 밖 헤더가 있으면 요청을 보내지 않고 거부한다.
- 수용기준:
  - Given 목록 밖 헤더(`X-HTTP-Method-Override`, `Host` 등)가 든 탐침, When 요청을 만들면, Then 거부되고 명령은 한 번도 실행되지 않는다.
  - Given 허용 목록의 헤더를 대소문자를 섞어 쓴 탐침, When 요청을 만들면, Then 받아들여진다.
  - Given 대소문자만 다른 같은 이름의 헤더 둘, When 요청을 만들면, Then 거부된다.
- 검증 레벨: 단위(`probe.py`). 가드는 이 검사를 그대로 거친 백엔드를 부른다.

### REQ-035 — `probe-sut`는 이름에 `method`가 든 쿼리 파라미터를 거부한다
- 유형: Non-functional
- 우선순위: Must
- 설명: 탐침 경로의 쿼리 파라미터 이름을 더 바뀌지 않을 때까지 퍼센트 디코딩하고(최대 3번) 소문자로 바꾼 뒤 `method`가 들어 있으면 요청을 보내지 않고 거부한다(D-27, D-36). 3번 디코딩한 뒤에도 더 풀리는 이름도 거부한다. 값과 경로는 보지 않는다.
- 수용기준:
  - Given 쿼리가 `?_method=DELETE`, `?.method=DELETE`, `?_method[x]=PUT`, `?%255Fmethod=delete`, `?X-HTTP-Method-Override=PUT`, `?httpMethod=delete`, `?my_method=1` 가운데 하나인 탐침, When 요청을 만들면, Then 거부되고 명령은 한 번도 실행되지 않는다.
  - Given 쿼리가 `?q=method`이거나 경로가 `/owners/method`인 탐침, When 요청을 만들면, Then 받아들여진다.
  - Given 이름이 네 번 인코딩된 파라미터, When 요청을 만들면, Then 거부된다.
- 검증 레벨: 단위(`probe.py`)

### REQ-036 — 정책은 도구의 필수 조건을 뺄 수 없다
- 유형: Functional
- 우선순위: Must
- 설명: 도구마다 필수 조건이 코드에 있다(D-32): `probe-sut`는 `target_selected`, `under_probe_limit`, `write-spec`은 `target_selected`, `edit-spec`과 `render`는 `has_spec`, `validate`는 `rendered_current`, `run`은 `validated_current`, `under_attempt_limit`, `defer`는 `target_selected`. 필수 조건이 빠진 정책은 시작 전에 거부한다. 정책은 아는 조건을 더할 수 있다. 가드는 정책 객체가 무엇을 담고 있든 필수 조건을 판정한다.
- 수용기준:
  - Given `run`의 `when`에서 `under_attempt_limit`을 뺀 정책, When `run-declarative`를 실행하면, Then 프롬프트 0건으로 종료 코드 2로 끝나고 오류에 도구 이름 `run`과 조건 이름이 나온다.
  - Given 필수 조건 하나를 뺀 정책(도구와 조건의 모든 조합), When 로더가 읽으면, Then 오류로 거부하고 메시지에 그 도구와 조건 이름이 있다.
  - Given `render`에 `under_attempt_limit`을 더한 정책, 기본 정책, 정책 안내 문서의 예시 정책, When 로더가 읽으면, Then 셋 다 읽기에 성공한다.
  - Given 로더를 거치지 않고 만든, `run`에 `under_attempt_limit`이 없는 정책 객체와 상한 2, When `run`을 세 번 호출하면, Then 세 번째는 `under_attempt_limit`으로 거부되고 게이트는 두 번만 돈다. `probe-sut`와 `under_probe_limit`도 같다.
- 검증 레벨: guard black-box, E2E scripted-agent

### REQ-037 — 다시 렌더링하거나 검증하면 검증과 통과가 없어진다
- 유형: Functional
- 우선순위: Must
- 설명: `render`는 결과와 무관하게 그 대상의 검증과 통과를 없애고, 실패하면 렌더링도 없앤다. `validate`는 결과와 무관하게 통과를 없애고, 실패하면 검증도 없앤다(D-31). 가드가 통과로 보는 대상과 백엔드가 통과한 커밋을 가진 대상은 호출마다 같다.
- 수용기준:
  - Given 통과한 대상, When `render`를 다시 호출하면, Then 그 대상은 통과한 대상이 아니고, `run`은 `validated_current`로 거부되며 `run` 횟수는 쓰이지 않고, `finish --status success`는 거부된다.
  - Given 통과한 대상, When `validate`가 실패하면, Then 그 대상은 통과한 대상이 아니고 `run`은 `validated_current`로 거부된다. 이어서 `validate`가 성공해도 `run`을 다시 통과하기 전에는 통과한 대상이 아니다.
  - Given 통과한 대상, When `render`가 실패하면, Then 렌더링·검증·통과가 모두 없고 `validate`는 `rendered_current`로 거부된다.
  - Given 실제 가드와 실제 백엔드, When 쓰기, 렌더링, 검증, 실행, 다시 렌더링, 다시 검증(성공과 실패), 실패하는 렌더링을 차례로 호출하면, Then 호출마다 가드의 통과 목록과 백엔드가 통과한 커밋을 가진 대상이 같다.
- 검증 레벨: guard black-box

### REQ-038 — 가드 상태가 남아 있는 실행 id는 시작하지 않는다
- 유형: Functional
- 우선순위: Must
- 설명: 상태 디렉터리에 그 실행 id의 가드 상태 파일이나 호출 기록이 있으면 `run-declarative`는 에이전트를 시작하지 않고 환경 문제로 끝난다(D-30, D-33). `--resume`은 받지 않는다.
- 수용기준:
  - Given 상태 디렉터리의 `guard/state.json` 또는 `guard/calls.jsonl`, When `run-declarative`를 실행하면, Then 세션은 시작되지 않고 종료 코드 4이며 이유는 `guard state already exists for run <id>; use a new --run-id`이고 남아 있던 파일은 바뀌지 않는다.
  - Given `guard/tools.json`만 있는 상태 디렉터리, When 검사하면, Then 거부하지 않는다.
  - Given `run-declarative --resume`, When 실행하면, Then 종료 코드 2이고 오류에 `--resume`과 새 `--run-id`를 쓰라는 문구가 있다.
- 검증 레벨: 단위(`run.py`, `cli.py`). 수용 하네스는 실행마다 새 상태 디렉터리를 만들어 프로세스 밖 수준으로는 확인하지 않았다.

### REQ-039 — `finish`가 받아들여진 뒤 시간 상한에 닿으면 정상 종료다
- 유형: Functional
- 우선순위: Must
- 설명: 가드가 `finish`를 받아들인 뒤 에이전트가 세션을 끝내지 않아 시간 상한으로 취소되면, 실행은 `finish`로 끝난 것으로 본다(D-34). 종료 코드 0, 상한 기록 없음, 통과하지 못한 대상의 백로그 사유는 `cap`이 아니라 정상 종료 때의 값이다.
- 수용기준:
  - Given 대상 A를 통과시키고 B를 `defer`한 뒤 `finish partial`을 부르고 멈추는 가짜 에이전트와 짧은 세션 시간 상한, When `run-declarative`를 실행하면, Then 세션은 취소되고, 종료 코드 0, A가 커밋되고, 상한 기록은 0건이고, B의 백로그 사유는 `agent-deferred`다.
  - Given 같은 상황에서 `finish`가 없었던 경우, When 마감이 판정하면, Then 시간 초과이고 통과하지 못한 대상의 사유는 `cap`이다.
- 검증 레벨: E2E scripted-agent, 단위(`run.py`의 `decide`, `exit_status`)

### REQ-040 — 도구 호출 상한에 닿으면 열린 대상이 있어도 `finish`를 받는다
- 유형: Functional
- 우선순위: Must
- 설명: 도구 호출 수가 상한에 닿은 뒤(상한 다음 번째 호출부터)에는, 통과하지 못했고 `defer`되지 않았고 `run` 횟수가 남은 대상이 있어도 `finish`를 받는다(D-39). 통과한 대상이 하나 이상이면 `partial`, 없으면 `stopped`만 받고, `success`는 모든 대상이 통과했을 때만 받는다. 열린 채 남은 대상은 백로그에 사유 `cap`으로 들어가고(시도 횟수는 오르지 않는다) `cap-reached` 기록 한 건이 남는다. 종료 코드는 0이다.
- 수용기준:
  - Given 상한 3, 대상 둘이 모두 열려 있고 호출 3건을 씀, When `defer`를 호출하면, Then 거부되고 메시지는 `tool call limit reached (3 per run); only finish with status stopped is accepted`다.
  - Given 같은 상태, When `finish`를 `success`나 `partial`로 호출하면, Then 거부되고 메시지에 받는 상태(`stopped`)가 있다. When `finish stopped`를 호출하면, Then 허용되고 상태 파일의 `finished_at_limit`이 참이다.
  - Given 대상 하나가 통과했고 다른 하나가 열린 채 상한에 닿음, When `finish stopped`를 호출하면, Then 거부된다. When `finish partial`을 호출하면, Then 허용된다.
  - Given 상한에 닿기 전(상한 번째 호출)이고 열린 대상이 있음, When `finish stopped`를 호출하면, Then 전과 같이 거부된다.
  - Given 대상 A 통과, B 열림, 상한에서 `finish partial`이 받아들여진 세션, When 마감하면, Then A가 커밋되고, B의 백로그 사유는 `cap`이고, `tool-calls cap (session)`으로 시작하는 `cap-reached` 기록이 한 건이고, 환경 문제는 없다.
- 검증 레벨: E2E scripted-agent(상한 5로 `run-declarative`를 실행해 거부 메시지, 커밋, 백로그 사유 `cap`, `cap-reached` 기록을 본다), guard black-box, 단위(`run.py`의 `decide`와 마감)

### REQ-041 — 세션이 끝날 때 줄 서 있던 호출은 실행하지 않는다
- 유형: Functional
- 우선순위: Must
- 설명: 가드 서버가 접수를 멈출 때 가드도 닫는다(D-40). 그 시점에 이미 도착해 앞선 호출이 끝나기를 기다리던 호출은 도구를 실행하지 않고 `{"outcome":"rejected","detail":{"error":"session is over"}}`로 답하며, 호출 수에 넣지 않고 호출 기록에도 남기지 않는다. 이미 도구 안에 있던 호출 하나만 끝까지 간다.
- 수용기준:
  - Given 1초 걸리는 호출 하나가 도구 안에 있고 두 건이 그 뒤에서 기다림, When 서버가 접수를 멈추고 닫으면, Then 첫 호출은 `ok`로 끝나고, 두 건은 `session is over`로 거부되고, 백엔드는 호출을 한 번만 받았고, 호출 기록은 한 줄이고, `close()`는 1.8초 안에 참을 돌려준다.
  - Given 닫힌 가드, When 직접 호출하면, Then `session is over`로 거부되고 상태 파일의 호출 수와 호출 기록은 바뀌지 않는다.
- 검증 레벨: guard black-box, 가드 서버(유닉스 소켓으로 실제 요청을 보낸다)

### REQ-042 — 호출을 기록하지 못한 가드는 아무것도 커밋하지 않는다
- 유형: Functional
- 우선순위: Must
- 설명: 도구를 실행한 뒤 호출 기록이나 상태 파일을 쓰지 못하면(D-41) 그 호출은 `fail`과 `guard could not record the call`로 답하고, 그 뒤의 모든 호출은 `guard is broken: could not record a call`로 거부한다. 가드는 통과한 대상을 하나도 보고하지 않는다. 마감은 커밋을 하지 않고, 모든 대상을 백로그에 사유 `failed`로 넣고, 환경 문제로 끝낸다(종료 코드 4). 호출 기록은 상태보다 먼저 쓴다.
- 수용기준:
  - Given 검증까지 마친 대상, When 통과하는 `run`의 상태 저장이 `OSError`로 실패하면, Then 응답은 `fail`이고, `passed_targets()`는 비어 있고, 이어진 `facts`·`finish success`·`run`은 모두 고장 문구로 거부되고 백엔드에 닿지 않으며, 호출 기록의 마지막 줄은 그 `run`이다.
  - Given 같은 상황에서 호출 기록 쓰기가 실패, When 같은 호출을 하면, Then 결과가 같고 상태 파일에는 그 `run`이 없다.
  - Given 대상 A가 통과한 뒤 다음 호출을 기록하지 못한 세션, When 마감하면, Then 커밋은 0건이고, A와 B의 백로그 사유는 `failed`이고, 환경 문제에 `could not record a call`이 있고, 그때까지의 호출 기록 산출물은 쓰인다.
- 검증 레벨: guard black-box, 단위(`run.py`의 마감)

## 추적 매트릭스

| REQ-ID | 요구사항 | 수용 테스트 | Level | Status |
|--------|----------|-------------|-------|--------|
| REQ-001 | 정책 파일에 순서가 없다 | tests/declarative/test_at_guard.py::test_req001_policy_has_no_order | guard | 🟢 green |
| REQ-002 | 모르는 조건 이름 거부 | tests/declarative/test_at_e2e.py::test_req002_unknown_condition_stops_before_prompt | E2E | 🟢 green |
| REQ-003 | 조직 정책보다 엄격하게만 | tests/declarative/test_at_guard.py::test_req003_policy_only_tightens | guard | 🟢 green |
| REQ-004 | 도구 조건 거짓이면 거부 | tests/declarative/test_at_guard.py::test_req004_unmet_condition_rejected | guard | 🟢 green |
| REQ-005 | 상태에 따라 허용 도구가 다름 | tests/declarative/test_at_guard.py::test_req005_allowed_tools_follow_state | guard | 🟢 green |
| REQ-006 | 사유·대안 필수 | tests/declarative/test_at_guard.py::test_req006_reason_and_alternatives_required | guard | 🟢 green |
| REQ-007 | 대상당 run 상한 | tests/declarative/test_at_guard.py::test_req007_run_limit | guard | 🟢 green |
| REQ-008 | 대상당 probe 상한 | tests/declarative/test_at_guard.py::test_req008_probe_limit | guard | 🟢 green |
| REQ-009 | 실행당 도구 호출 상한 | tests/declarative/test_at_guard.py::test_req009_tool_call_limit | guard | 🟢 green |
| REQ-010 | 목록 밖 대상 거부 | tests/declarative/test_at_guard.py::test_req010_unknown_or_deferred_target_rejected | guard | 🟢 green |
| REQ-011 | probe-sut는 읽기 요청만 | tests/declarative/test_at_guard.py::test_req011_probe_is_read_only | guard | 🟢 green |
| REQ-012 | spec 스키마 검사 | tests/declarative/test_at_guard.py::test_req012_spec_schema_checked | guard | 🟢 green |
| REQ-013 | run 실패의 기대값 대 실제값 | tests/declarative/test_at_guard.py::test_req013_run_failure_reports_expected_vs_actual | guard | 🟢 green |
| REQ-014 | finish success 조건 | tests/declarative/test_at_guard.py::test_req014_finish_success_conditions | guard | 🟢 green |
| REQ-015 | finish partial·stopped 조건 | tests/declarative/test_at_guard.py::test_req015_finish_partial_and_stopped_conditions | guard | 🟢 green |
| REQ-016 | 종료 뒤 호출 거부 | tests/declarative/test_at_guard.py::test_req016_calls_after_finish_rejected | guard | 🟢 green |
| REQ-017 | 모든 호출 기록 | tests/declarative/test_at_guard.py::test_req017_every_call_recorded | guard | 🟢 green |
| REQ-018 | 동시 호출 직렬 처리 | tests/declarative/test_at_guard.py::test_req018_concurrent_calls_serialized | guard | 🟢 green |
| REQ-019 | 게이트 통과 대상만 커밋 | tests/declarative/test_at_e2e.py::test_req019_only_gated_targets_committed | E2E | 🟢 green |
| REQ-020 | 정상 경로 | tests/declarative/test_at_e2e.py::test_req020_happy_path | E2E | 🟢 green |
| REQ-021 | 실패 뒤 복구 | tests/declarative/test_at_e2e.py::test_req021_recover_after_failure | E2E | 🟢 green |
| REQ-022 | 상한 도달 뒤 멈춤 | tests/declarative/test_at_e2e.py::test_req022_stops_at_run_limit | E2E | 🟢 green |
| REQ-023 | 실제 kiro에서 가드 밖 호출 0 | tests/declarative/test_at_live.py::test_req023_live_kiro_petclinic (아직 작성하지 않음) | E2E live | 🔵 deferred (크레딧, 사용자 승인 뒤) |
| REQ-024 | 프로필이 어긋나면 중단 | tests/declarative/test_at_e2e.py::test_req024_profile_fallback_stops | E2E | 🟢 green |
| REQ-025 | 가드 밖 도구 호출은 턴을 버림 | tests/declarative/test_at_e2e.py::test_req025_non_guard_tool_drops_turn | E2E | 🟢 green |
| REQ-026 | 세션이 끊겨도 마감 | tests/declarative/test_at_e2e.py::test_req026_finalizes_after_cut_session | E2E | 🟢 green |
| REQ-027 | 기존 run 명령 회귀 없음 | 기존 스위트 (`tests/`, `tests/e2e`) | 회귀 | 🟢 green [^baseline] |
| REQ-028 | 가드 상태는 스냅샷 밖 | tests/declarative/test_at_e2e.py::test_req028_guard_state_outside_snapshot | E2E | 🟢 green |
| REQ-029 | probe-sut 응답 비밀값 검사 | tests/declarative/test_at_guard.py::test_req029_probe_response_secret_scanned | guard | 🟢 green |
| REQ-030 | 컨테이너 모드 거부 | tests/declarative/test_at_e2e.py::test_req030_container_mode_refused | E2E | 🟢 green |
| REQ-031 | 백로그 사유는 고정 값, 글은 note | tests/declarative/test_run_unit.py::test_decide_commits_what_the_guard_passed_and_names_every_other_reason, tests/declarative/test_run_unit.py::test_finishing_order_after_a_normal_session, tests/declarative/test_run_unit.py::test_defer_note_is_bounded | 단위 | 🟢 green |
| REQ-032 | 모든 도구 응답 비밀값 검사 | tests/declarative/test_guard_inputs.py::test_run_failure_with_secret_keeps_only_structure, ::test_run_pass_with_secret_is_still_a_pass, ::test_validate_with_secret, ::test_render_with_secret, ::test_facts_with_secret | guard | 🟢 green |
| REQ-033 | 에이전트가 쓴 글 비밀값 검사 | tests/declarative/test_guard_inputs.py::test_reason_with_secret_is_rejected_before_the_backend, ::test_alternatives_with_secret_is_rejected_before_the_backend, ::test_spec_with_secret_is_rejected_and_never_stored, ::test_unknown_target_text_is_not_recorded | guard | 🟢 green |
| REQ-034 | probe 헤더 허용 목록 | tests/declarative/test_probe_and_config.py::test_header_outside_the_allowlist_is_refused_before_any_command, ::test_allowed_headers_pass_in_any_case, ::test_header_names_differing_only_by_case_are_refused | 단위 | 🟢 green |
| REQ-035 | probe 쿼리의 method 파라미터 거부 | tests/declarative/test_probe_and_config.py::test_req035_method_override_in_the_query_is_refused, ::test_req035_ordinary_query_passes, ::test_req035_parameter_name_encoded_too_deeply_is_refused | 단위 | 🟢 green |
| REQ-036 | 정책은 필수 조건을 뺄 수 없음 | tests/declarative/test_at_e2e.py::test_req036_policy_without_mandatory_condition_stops_before_prompt, tests/declarative/test_guard_inputs.py::test_req036_policy_that_omits_a_mandatory_condition_is_refused, ::test_req036_policy_may_add_known_conditions, ::test_req036_example_policy_of_the_guide_loads, ::test_req036_guard_keeps_the_run_limit_without_the_policy_condition, ::test_req036_guard_keeps_the_probe_limit_without_the_policy_condition, ::test_req036_guard_keeps_the_order_conditions_without_the_policy_conditions | E2E, guard | 🟢 green |
| REQ-037 | 다시 렌더링·검증하면 검증과 통과가 없어짐 | tests/declarative/test_guard_inputs.py::test_req037_render_again_invalidates_validation_and_pass, ::test_req037_failed_validate_invalidates_validation_and_pass, ::test_req037_validate_again_needs_a_new_run, ::test_req037_failed_render_leaves_nothing_rendered_validated_or_passed, ::test_req037_render_or_validate_that_raises_leaves_no_pass, tests/declarative/test_pipeline_backend.py::test_req037_guard_and_backend_agree_on_what_passed | guard | 🟢 green |
| REQ-038 | 가드 상태가 남은 실행 id 거부 | tests/declarative/test_run_unit.py::test_req038_rerun_with_existing_guard_state_is_refused, ::test_req038_cli_refuses_resume_for_run_declarative | 단위 | 🟢 green |
| REQ-039 | finish 뒤 시간 상한은 정상 종료 | tests/declarative/test_at_e2e.py::test_req039_finish_then_time_limit_ends_normally, tests/declarative/test_run_unit.py::test_req039_decide_accepted_finish_then_time_limit_is_a_normal_end, ::test_req039_finish_accepted_then_session_cut_records_no_cap | E2E, 단위 | 🟢 green |
| REQ-040 | 도구 호출 상한에서의 finish | tests/declarative/test_at_e2e.py::test_req040_finish_at_the_tool_call_limit_with_an_open_target, tests/declarative/test_guard_inputs.py::test_req040_finish_stopped_is_accepted_at_the_tool_call_limit_with_open_targets, ::test_req040_finish_partial_is_accepted_at_the_tool_call_limit_when_a_target_passed, ::test_req040_success_at_the_tool_call_limit_keeps_its_rule, ::test_req040_under_the_limit_open_targets_still_block_partial_and_stopped, tests/declarative/test_run_unit.py::test_req040_decide_finish_at_the_tool_call_limit_gives_cap_to_open_targets, ::test_req040_finish_at_the_tool_call_limit_backlogs_open_targets_as_cap, ::test_req040_finish_stopped_at_the_tool_call_limit_with_nothing_passed | E2E, guard, 단위 | 🟢 green |
| REQ-041 | 세션이 끝날 때 줄 서 있던 호출은 실행하지 않음 | tests/declarative/test_proxy.py::test_req041_calls_queued_when_the_session_ends_are_not_executed, tests/declarative/test_guard_inputs.py::test_req041_call_after_shut_is_rejected_unrecorded_and_uncounted | guard, 가드 서버 | 🟢 green |
| REQ-042 | 호출을 기록하지 못한 가드는 커밋 0건 | tests/declarative/test_guard_inputs.py::test_req042_state_save_failure_after_a_passing_run_reports_no_pass, ::test_req042_log_append_failure_after_a_passing_run_reports_no_pass, tests/declarative/test_run_unit.py::test_req042_guard_that_cannot_record_a_call_commits_nothing | guard, 단위 | 🟢 green |

Coverage: 41/41 green (100%) — target 100% (대상: Must 41개 = REQ-001~030 가운데 Must 29개 + 리뷰 뒤에 더한 REQ-031~039 9개 + 코드 품질 리뷰 뒤에 더한 REQ-040~042 3개. 제외: REQ-023 Should 1건 deferred(🔵), 크레딧을 쓰므로 구현 완료 뒤 사용자 승인을 받아 실행)

상태의 근거(2026-12-20, 커밋 `85a2009`, macOS, Python 3.12.13):

- 실행 환경은 `docs/declarative/baseline-tests.md`와 같다: `env -u SECRETARY_ROOT GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1 PYTHONPATH=src .venv/bin/pytest …`.
- `pytest -q --ignore=tests/e2e`: 3544 passed, 5 failed, 5 skipped, 28 deselected (1214초). `tests/declarative`의 358건은 이 묶음에 들어 있고 실패가 없다.
- `pytest -q tests/e2e`: 67 passed, 1 failed, 8 skipped, 77 deselected, 1 xfailed (142초).
- 수용 테스트 28개(`tests/declarative/test_at_guard.py` 18개, `tests/declarative/test_at_e2e.py` 10개)는 `pytest -v`로 따로 한 번 더 돌려 이름별로 통과를 확인했다(28 passed). 매트릭스의 테스트 이름 28개는 실제 테스트 이름과 모두 같다.
- kiro-cli와 docker는 실행하지 않았다. `docker`, `semgrep`, `kiro`, `bbtg`, `maven` 표시가 붙은 테스트는 기본 설정대로 빠졌다(deselected).

리뷰 지적 반영 뒤의 근거(2026-12-20, 커밋 `684ca16` 위의 커밋하지 않은 변경, 같은 환경):

- `pytest -q tests/declarative`: 395 passed (199초). 이 가운데 `test_at_guard.py` 18개와 `test_at_e2e.py` 12개(기존 10개, REQ-036과 REQ-039의 새 테스트 2개)가 수용 테스트다. `test_at_e2e.py`는 한 번 더 따로 돌려 12 passed를 확인했다.
- `pytest -q tests/test_schemas.py tests/test_cli.py tests/test_pipeline.py tests/test_config.py tests/test_progress.py`: 412 passed, 1 skipped (328초).
- REQ-031~039의 매트릭스에 적은 테스트는 모두 위 실행에 들어 있고 통과했다. 전체 스위트(`--ignore=tests/e2e`, `tests/e2e`)는 이번에 다시 돌리지 않았으므로 REQ-027의 상태는 커밋 `85a2009`에서 잰 것이다.
- 실행 뒤 `scripted_agent`, `mcp_proxy`, `e2e_entry` 프로세스와 `abg-*`, `abt-*` 임시 디렉터리는 0건이었다.

코드 품질 리뷰 지적 반영 뒤의 근거(2026-12-20, 작업 트리, `a1018d4` + 미커밋 수정, 같은 환경):

- `pytest -q tests/declarative`: 425 passed (221초). 이 가운데 `test_at_guard.py` 18개와 `test_at_e2e.py` 13개(REQ-040의 새 테스트 1개 포함)가 수용 테스트다. `test_at_e2e.py`는 한 번 더 따로 돌려 13 passed를 확인했다.
- `pytest -q --ignore=tests/e2e`: 3611 passed, 5 failed, 5 skipped, 28 deselected (1253초). `pytest -q tests/e2e`: 67 passed, 1 failed, 8 skipped, 77 deselected, 1 xfailed (126초). 실패한 6건은 분기 시점의 6건과 같으므로 REQ-027은 이 작업 트리에서도 충족한다.
- REQ-040~042의 매트릭스에 적은 테스트 13개는 모두 위 실행에 들어 있고 통과했다. REQ-025의 설명에 적은 테스트 이름 4개도 실제 이름과 같다.
- 실행 뒤 `scripted_agent`, `mcp_proxy`, `e2e_entry`, `fake_acp_agent` 프로세스와 `abg-*`, `abt-*`, `agentic-bbtg-guard-*` 임시 디렉터리는 0건이었다.

[^baseline]: REQ-027의 판정 기준은 결정 D-18이다: 분기 시점(`eba129f`)에 이 Mac에서 이미 실패하던 6건 말고 새 실패가 없으면 통과다. 이번 실행에서 실패한 6건은 그 6건과 같다. `tests/test_snapshot.py::test_bypass_attempt_is_blocked[more-agent-configs]`, `tests/test_acceptance.py::test_criterion_2_every_bypass_attempt_is_blocked`, `tests/test_kiro_adapter.py::test_cancel_then_kill_process_group`, `tests/test_snapshot.py::test_partial_clone_never_fetches`, `tests/test_snapshot.py::test_cat_file_errors_are_surfaced`, `tests/e2e/test_harness_selftest.py::test_invariants_pass_on_a_clean_run_and_catch_violations`. 원인은 모두 이 기기의 환경(대소문자를 구분하지 않는 파일 시스템, `/proc` 없음, git 오류 문구, 전역 git 훅)이고 `docs/declarative/baseline-tests.md`에 적혀 있다. 따라서 "분기 시점에 통과하던 테스트가 모두 통과한다"는 이 기기에서 확인했고, 이 6건이 Linux CI에서 통과하는지는 확인하지 않았다.

## 설계 문서와의 대응

| 설계 절 | REQ |
|---|---|
| 4.1 정책 파일 | REQ-001, 002, 003 |
| 4.2 도구 | REQ-010, 011, 012, 013 |
| 4.3 가드 강제 1~4, 9 | REQ-004, 005, 006, 007, 008, 009, 017, 018 |
| 4.3 가드 강제 5 (렌더링 파일 직접 수정 금지) | REQ-025 (쓰기 도구는 턴을 버림), REQ-012 (spec 변경 뒤 재렌더링 강제) |
| 4.3 가드 강제 6~7 | REQ-014, 015, 016, 019, 026 |
| 4.3 가드 강제 8 | REQ-024 |
| 4.0 가드의 두 조각 | REQ-030 |
| 4.2 `probe-sut` 응답 검사 | REQ-029 |
| 4.4 가드 상태 | REQ-028 |
| 4.6 에이전트 권한 | REQ-025, 023 |
| 4.7 phase1과의 관계 | REQ-027 |
| 6 수용 테스트 AT-1 | REQ-004, 006~010, 014~016 |
| 6 수용 테스트 AT-2 | REQ-019~022 (REQ-021의 테스트는 `run` 실패 뒤 복구와 `validate` 실패 뒤 복구를 둘 다 돈다) |
| 6 수용 테스트 AT-3 | REQ-005 |
| 6 수용 테스트 AT-4 | REQ-024 |
| 6 수용 테스트 AT-5 | REQ-023 |
| 4.2 `defer`, 9절 D-22 | REQ-031 |
| 9절 D-24, D-26 | REQ-032, 033 |
| 4.2 `probe-sut` 헤더와 쿼리 (D-27, D-36) | REQ-034, 035 |
| 4.1, 4.2 필수 조건 (D-32) | REQ-036 |
| 4.4 상태 전이 표 (D-31) | REQ-037 |
| 4.3 끝 문단 (D-33, D-34) | REQ-038, 039 |
