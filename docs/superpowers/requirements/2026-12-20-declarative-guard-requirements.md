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
- 설명: 정책 파일은 목표, 제약, 선호, 도구와 도구별 `when` 조건만 가진다. 스키마가 순서를 나타내는 키를 받지 않는다.
- 수용기준:
  - Given 기본 정책 파일, When 로더가 읽으면, Then `goal`, `constraints`, `preferences`, `tools` 네 절만 있고 읽기에 성공한다.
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
- 설명: 상한은 조직 정책에서 오고, 정책 파일은 더 낮은 값만 줄 수 있다.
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
- 설명: 실행 전체의 가드 도구 호출 수가 상한에 닿으면 `finish` 말고는 모두 거부한다.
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
- 설명: `partial`은 통과한 대상이 하나 이상이고 나머지가 `defer` 됐거나 `run` 상한을 다 썼을 때만, `stopped`는 통과한 대상이 없고 모든 대상이 `defer` 됐거나 상한을 다 썼을 때만 허용한다.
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
- 설명: 허용이든 거부든 가드 도구 호출마다 기록 한 건이 남는다. 기록에는 도구, 대상, 사유, 대안, 결과(허용·도구 실패·거부), 거부 사유가 있다.
- 수용기준:
  - Given 허용 1건, 도구 실패 1건, 거부 1건의 호출, When 실행이 끝나면, Then 기록이 3건이고 각각 결과 종류가 맞으며 사유와 대안이 호출 때 준 값과 같다.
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
- 설명: 작업 브랜치에 커밋되는 것은 "현재 spec의 최신 `run`이 게이트를 통과한 대상"의 파일뿐이다. 에이전트의 주장과 무관하다.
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
- 설명: 에이전트가 가드 도구와 스냅샷 안 읽기·검색 말고 다른 도구(실행, 편집, 가져오기, 알 수 없는 종류)를 돌리면 세션을 취소하고, 그 세션에서 나온 것은 아무것도 커밋하지 않으며, `guardrail-block` 기록을 남긴다. 가드 도구 호출은 이 규칙에 걸리지 않는다.
- 수용기준:
  - Given 가드 도구 `facts`를 부르는 가짜 에이전트, When 턴이 끝나면, Then 턴은 버려지지 않는다.
  - Given 종류 `execute`의 도구를 돌리는 가짜 에이전트, When 턴이 끝나면, Then `guardrail-block` 기록이 남고, 커밋은 0건이고, 모든 대상이 사유 `guardrail`로 백로그에 있고, 종료 코드는 0이다.
- 검증 레벨: E2E scripted-agent

### REQ-026 — 세션이 끊겨도 마감은 동작한다
- 유형: Functional
- 우선순위: Must
- 설명: 에이전트가 `finish` 없이 끝나거나, 시간·도구 호출 상한으로 세션이 취소돼도 마감 코드는 REQ-019 규칙으로 커밋하고 기록을 남긴다.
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

Coverage: 29/29 green (100%) — target 100% (대상: Must 29개. 제외: REQ-023 Should 1건 deferred(🔵), 크레딧을 쓰므로 구현 완료 뒤 사용자 승인을 받아 실행)

상태의 근거(2026-12-20, 커밋 `85a2009`, macOS, Python 3.12.13):

- 실행 환경은 `docs/declarative/baseline-tests.md`와 같다: `env -u SECRETARY_ROOT GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1 PYTHONPATH=src .venv/bin/pytest …`.
- `pytest -q --ignore=tests/e2e`: 3544 passed, 5 failed, 5 skipped, 28 deselected (1214초). `tests/declarative`의 358건은 이 묶음에 들어 있고 실패가 없다.
- `pytest -q tests/e2e`: 67 passed, 1 failed, 8 skipped, 77 deselected, 1 xfailed (142초).
- 수용 테스트 28개(`tests/declarative/test_at_guard.py` 18개, `tests/declarative/test_at_e2e.py` 10개)는 `pytest -v`로 따로 한 번 더 돌려 이름별로 통과를 확인했다(28 passed). 매트릭스의 테스트 이름 28개는 실제 테스트 이름과 모두 같다.
- kiro-cli와 docker는 실행하지 않았다. `docker`, `semgrep`, `kiro`, `bbtg`, `maven` 표시가 붙은 테스트는 기본 설정대로 빠졌다(deselected).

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
| 6 수용 테스트 AT-2 | REQ-019~022 |
| 6 수용 테스트 AT-3 | REQ-005 |
| 6 수용 테스트 AT-4 | REQ-024 |
| 6 수용 테스트 AT-5 | REQ-023 |
