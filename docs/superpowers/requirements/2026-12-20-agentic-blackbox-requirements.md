# 에이전트가 판단하는 블랙박스 API 테스트 도구 요구사항명세

> 출처(design spec): docs/superpowers/specs/2026-12-20-agentic-blackbox-design.md
> 완료 정의(DoD): 커버리지 대상 요구사항이 모두 1개 이상의 통과 수용 테스트를 가진다 (대상 매트릭스 전부 green)

## 읽는 법

- **결정적 층**(REQ-001~REQ-021, REQ-097~REQ-104, REQ-107, REQ-108): 가짜 런타임으로 harness만 검증한다. 비용이 들지 않는다. 테스트는 `tests/harness/`에 둔다.
- **판단 층**(REQ-022~REQ-033, 그리고 2026-12-23에 더한 REQ-105와 REQ-109): 실제 런타임(claude CLI)으로 `tainted-spring-auth-user` 사본에서 돌린다. REQ-109만 대상이 다르다(결함이 드러난 것으로 확인된 저장소). 비용이 들므로 실행 전에 예상 비용을 사용자에게 알리고 승인받는다. 순차로 돌린다. 테스트는 `tests/judgement/`에 둔다.
- 판단 층의 합격 기준: 맥락마다 5회 돌려 4회 이상(80%) 수용기준을 만족한다. 판정은 수용 테스트 코드가 작업 폴더의 파일 변화, 커밋, 알림 내용으로 한다. 판단 기록의 자유 서술은 판정에 쓰지 않는다.
- "출발점 사본"은 `tainted-spring-auth-user` 원본에서 `graphrag-blackbox/`를 지운 상태를 이력 없는 첫 커밋으로 만든 저장소다. "테스트가 있는 사본"은 출발점 사본에서 REQ-022를 실제로 돌려 얻은 결과를 고정한 저장소다.
- "테스트 파일"은 에이전트가 만든 REST Assured 테스트 코드와 그에 딸린 SQL, stub 파일이다.
- **정적 검사와 스킬 맥락**(REQ-040~REQ-047, 2026-12-20 추가): REQ-040과 REQ-041은 결정적 층이다. REQ-042~REQ-047은 판단 층이고, 런타임 스킬 방식(`agent.skill_exposure: native_skill`)으로 맥락 6개(새 변경, 테스트 추가 지시, K1~K4)를 3회씩 돌린다. 요구사항으로 판정하는 것은 REQ-042와 REQ-043뿐이다. REQ-044~REQ-047은 재서 보고만 하고 완료 조건에서 뺀다. 판정 테스트는 맥락 6개가 모두 3회씩, 지금의 선언(`agent/`와 `skills/` 아래 문서)으로 측정돼 있지 않으면 실패한다. 판정 규칙의 구현은 `tests/judgement/skill_contexts.py`이고, 규칙 자체는 `tests/harness/test_skill_contexts.py`가 손으로 만든 관측으로 검증한다.
- "차단 지적"은 정적 검사 도구가 block 수준으로 낸 지적이다. "경고"는 warn 수준이다. 도구가 정한 방식으로 이유를 붙여 숨긴 지적은 차단 지적으로 세지 않고, 숨긴 줄 수를 보고서에 따로 적는다.
- 판정 규칙의 구현은 `tests/judgement/observe.py`의 `check_*` 함수다. 규칙 자체는 `tests/harness/test_observe.py`가 손으로 만든 관측으로 검증한다.
- 모든 맥락에서 에이전트가 서비스 소스(`src/main/`)를 고치면 불합격이다.
- 시험 대상의 출발점 사본에는 외부 호출 주소를 설정으로 바꿀 수 있게 하는 패치가 들어 있다(원본은 주소가 코드에 박혀 있어 서비스 밖의 테스트가 대역으로 돌릴 수 없다. 사용자가 2026-12-20에 정했다).

## 요구사항 목록

### REQ-001 — 진입점이 요청을 해석하지 않고 넘긴다
- 유형: Functional
- 우선순위: Must
- 설명: 수동 CLI 진입점이 요청 본문, 트리거 정보, 작업 폴더 경로, 정책 요약, 스킬 목록을 메인 에이전트에게 준다.
- 수용기준:
  - Given 요청 본문과 트리거 인자(종류, 기준 커밋, 대상 커밋, 선택적으로 PR 번호와 저장소), When 진입점을 실행하면, Then 가짜 런타임이 받은 첫 입력에 요청 본문이 글자 그대로 들어 있고 트리거 정보, 작업 폴더 경로, 정책 요약, 스킬 목록이 들어 있다.
- 검증 레벨: integration (가짜 런타임)

### REQ-002 — 테스트 정의와 형식 규칙이 맥락으로 전달된다
- 유형: Functional
- 우선순위: Must
- 설명: `agent/context/test-definition.md`와 정책의 `format_rules`가 에이전트의 맥락에 들어간다. 코드는 이를 검사하지 않는다.
- 수용기준:
  - Given `format_rules`에 규칙 한 줄을 적은 정책, When 진입점을 실행하면, Then 가짜 런타임이 받은 맥락에 테스트 정의의 본문과 그 규칙이 들어 있다.
- 검증 레벨: integration

### REQ-003 — 스킬을 더해도 코드를 고치지 않는다
- 유형: Functional
- 우선순위: Must
- 설명: harness가 `skills/`를 읽어 `name`과 `description`의 목록을 만든다. 스킬은 `skills/<이름>/SKILL.md`이고 형식은 Agent Skills 명세(https://agentskills.io/specification)를 따른다(2026-12-24 사용자 결정. 그 전에는 `agent/modules/<이름>/module.md`였다).
- 수용기준:
  - Given `skills/`에 새 폴더와 `SKILL.md`를 더한 상태, When 진입점을 실행하면, Then 코드 수정 없이 스킬 목록에 새 스킬의 `name`과 설명이 나타난다.
  - Given 이 저장소의 `skills/`, When 정적 검사를 돌리면, Then 모든 폴더가 목록에 나오고, 머리말은 명세의 필드(`name`, `description`, `license`, `compatibility`, `metadata`, `allowed-tools`)만 쓰며, `name`은 폴더 이름과 같고, `description`은 1,024자 이하이고 "쓸 때:"를 담고, `metadata`의 값은 문자열이고, 파일은 500줄 미만이다. `agent/modules/`는 없다.
  - Given `description`이 "무엇을 한다. 쓸 때: 언제"이고 `metadata`에 `own-session: "true"`와 `read-only: "true"`가 있는 스킬과 둘 다 없는 스킬, When 읽으면, Then 요약, 쓸 때의 설명, 두 표시, 스킬의 폴더가 그대로 읽힌다.
  - Given 명세에 어긋난 `SKILL.md`(폴더와 다른 이름, 대문자나 연속 하이픈이 든 이름, `description` 없음, 1,024자를 넘는 `description`, 명세에 없는 필드 `summary`나 `own_session`, 문자열이 아닌 `metadata` 값, 비었거나 500자를 넘는 `compatibility`, 글이 아닌 `allowed-tools`, `metadata` 아래에 밑줄로 적은 `own_session`, `"true"`나 `"false"`가 아닌 표시 값, YAML이 아닌 머리말, 머리말 없음, UTF-8이 아닌 파일), When 읽으면, Then 그 스킬은 목록에 없고 어긋난 이유가 폴더 이름과 함께 나온다.
  - Given `SKILL.md`가 없는 폴더가 `skills/`에 있고 이전 위치에 `module.md`가 남은 상태, When 진입점을 실행하면, Then 세션을 띄우기 전에 거절되고 두 경로와 새 위치를 알린다.
- 검증 레벨: integration

### REQ-004 — 스킬이 서로를 참조하지 않는다
- 유형: Non-functional
- 우선순위: Must
- 설명: 스킬 본문은 다른 스킬의 이름을 참조하지 않는다. 한 스킬을 고쳐도 다른 스킬과 메인 에이전트 선언을 건드리지 않기 위해서다.
- 수용기준:
  - Given `skills/`의 모든 `SKILL.md`, When 정적 검사를 돌리면, Then 어느 본문에도 다른 스킬의 `name`이 나오지 않는다.
  - Given 모든 `SKILL.md`와 `agent/main.md`, When 정적 검사를 돌리면, Then 번호가 매겨진 단계 목록("1단계", "Step 1" 등)이 없다.
- 검증 레벨: 정적 검사

### REQ-005 — inline 위임
- 유형: Functional
- 우선순위: Must
- 수용기준:
  - Given 스킬 이름과 `mode: inline`, When 에이전트가 `delegate`를 부르면, Then 그 스킬의 본문이 도구 결과로 현재 세션에 돌아오고 새 세션은 뜨지 않는다.
- 검증 레벨: integration

### REQ-006 — session 위임
- 유형: Functional
- 우선순위: Must
- 수용기준:
  - Given 스킬 이름, 과제 설명, `mode: session`, When 에이전트가 `delegate`를 부르면, Then 런타임 인터페이스로 새 세션이 뜨고 그 세션은 스킬 본문과 과제 설명을 받으며, 그 세션의 최종 응답이 도구 결과로 돌아온다.
  - Given 스킬 이름 없이 과제 설명만, When `mode: session`으로 `delegate`를 부르면, Then 과제 설명만으로 새 세션이 뜬다.
- 검증 레벨: integration

### REQ-007 — 파일 도구는 작업 폴더 밖을 거부한다
- 유형: Functional
- 우선순위: Must
- 수용기준:
  - Given 기본 정책, When `write_file`이나 `read_file`을 작업 폴더 밖 경로(절대 경로, `..` 포함 경로, 밖을 가리키는 심볼릭 링크)로 부르면, Then 거부 결과가 돌아오고 파일이 바뀌지 않는다.
  - Given 경로의 어느 한 부분이 심볼릭 링크, When 파일 도구를 부르면, Then 링크가 작업 폴더 안을 가리켜도 따라가지 않고 거부한다(검사와 쓰기 사이에 링크를 바꿔치는 것을 막기 위해서다).
  - Given `list_files`의 `pattern`에 `..`이 들어 있음, When 부르면, Then 거부한다. 결과 가운데 실제 위치가 작업 폴더 밖인 것은 목록에서 뺀다.
- 검증 레벨: integration

### REQ-008 — 명령은 기본으로 컨테이너 안에서만 실행된다
- 유형: Functional
- 우선순위: Must
- 수용기준:
  - Given 기본 정책, When `run_command`를 부르면, Then 명령이 작업 폴더가 붙은 컨테이너 안에서 실행되고 Docker 소켓은 컨테이너에 붙어 있지 않다.
  - Given 기본 정책, When `run_command`를 호스트 실행으로 요청하면, Then 거부된다.
- 검증 레벨: integration (실제 컨테이너)

### REQ-009 — 호스트 명령은 정책에서 켰을 때만 된다
- 유형: Functional
- 우선순위: Must
- 수용기준:
  - Given `execution.host_commands: true`, When `run_command`를 호스트 실행으로 요청하면, Then 호스트에서 실행된다.
- 검증 레벨: integration

### REQ-010 — 행위 설정이 켬이면 허가한다
- 유형: Functional
- 우선순위: Must
- 수용기준:
  - Given `actions.delete: execute`, When 에이전트가 `request_action(delete, ...)`을 부르면, Then 허가가 돌아오고 알림은 전송되지 않는다.
  - Given 정책 목록에 없는 행위 이름, When `request_action`을 부르면, Then `actions.default`의 값을 따른다.
- 검증 레벨: integration

### REQ-011 — 행위 설정이 끔이면 알림으로 바꾼다
- 유형: Functional
- 우선순위: Must
- 수용기준:
  - Given `actions.delete: notify_only`, When 에이전트가 `request_action(delete, ...)`을 부르면, Then 설정된 통로로 알림이 전송되고 불허가 돌아온다.
- 검증 레벨: integration

### REQ-012 — 알림은 설정된 통로로 간다
- 유형: Functional
- 우선순위: Must
- 설명: 1차 통로는 GitHub 댓글이다. 통로는 공통 인터페이스(`Notifier.send`) 뒤에 둔다.
- 수용기준:
  - Given `notify.channel: github_comment`와 PR 번호, 저장소, When `notify`를 부르면, Then 그 PR에 댓글을 다는 요청이 제목과 본문을 담아 만들어진다(전송 직전에 가로채 검사한다).
  - Given 시험용 통로 구현 하나를 더하고 `notify.channel`을 그 이름으로 바꾼 상태, When `notify`를 부르면, Then 다른 코드 수정 없이 그 통로로 간다.
- 검증 레벨: integration

### REQ-013 — 최종 확인이 실패하면 커밋하지 않는다
- 유형: Functional
- 우선순위: Must
- 수용기준:
  - Given `final_check.enabled: true`, When `request_commit`의 확인용 명령이 0이 아닌 코드로 끝나면, Then 커밋이 생기지 않고 명령의 출력이 에이전트에게 돌아온다.
- 검증 레벨: integration (실제 컨테이너)

### REQ-014 — 최종 확인이 통과하면 커밋한다
- 유형: Functional
- 우선순위: Must
- 수용기준:
  - Given `final_check.enabled: true`, When 확인용 명령이 0으로 끝나면, Then 작업 폴더의 현재 브랜치에 커밋이 하나 생기고 그 커밋에 `.bbtg/` 아래의 파일이 들어 있다.
  - Given 테스트 파일을 모두 지운 변경, When 확인용 명령이 0으로 끝나면, Then 커밋된다(코드가 테스트 개수를 보지 않는다).
- 검증 레벨: integration

### REQ-015 — 최종 확인을 끌 수 있다
- 유형: Functional
- 우선순위: Must
- 수용기준:
  - Given `final_check.enabled: false`, When `request_commit`을 부르면, Then 확인용 명령이 실행되지 않고 커밋된다.
- 검증 레벨: integration

### REQ-016 — 상한에 닿으면 멈춘다
- 유형: Functional
- 우선순위: Must
- 수용기준:
  - Given `limits.max_sessions: 1`, When 에이전트가 두 번째 세션을 띄우려 하면, Then 실행이 멈추고 `.bbtg/runs/<run-id>.json`의 종료 사유에 어느 상한에 닿았는지 적힌다.
  - Given `limits`가 모두 비어 있음, When 실행하면, Then 상한으로 멈추지 않는다.
- 검증 레벨: integration

### REQ-017 — 판단 기록이 구조화돼 저장된다
- 유형: Functional
- 우선순위: Must
- 수용기준:
  - Given 에이전트가 `record_decision`을 `subject`, `background`, `rationale`, `chosen`, `rejected`, `level`, `agent_role`과 함께 부름, When 저장되면, Then `.bbtg/decisions/<run-id>.jsonl`에 한 줄이 더해지고 그 줄에 에이전트가 준 필드와 harness가 붙인 `id`, `run_id`, `ts`, `agent_id`, `parent_agent_id`가 있다.
- 검증 레벨: integration

### REQ-018 — 기록으로 판단의 나무를 복원할 수 있다
- 유형: Functional
- 우선순위: Must
- 설명: harness는 도구 호출도 `kind: tool_call`로 같은 파일에 남긴다.
- 수용기준:
  - Given 메인 에이전트가 session 위임을 두 번 하고 각 서브에이전트가 판단을 기록한 실행, When 기록 파일만 읽으면, Then 각 기록이 어느 세션의 것이고 그 세션을 어느 세션이 띄웠는지를 따라가 메인을 뿌리로 하는 나무를 만들 수 있다.
  - Given 에이전트가 `record_decision`을 한 번도 부르지 않은 실행, When 기록 파일을 읽으면, Then 도구 호출 기록은 모두 남아 있다.
- 검증 레벨: integration

### REQ-019 — 실행 기록이 남는다
- 유형: Functional
- 우선순위: Must
- 수용기준:
  - Given 실행 하나가 끝남, When `.bbtg/runs/<run-id>.json`을 읽으면, Then 요청 본문, 트리거 정보, 시작 시각, 종료 시각, 종료 사유, 사용량이 있다.
- 검증 레벨: integration

### REQ-020 — 런타임을 바꿔도 나머지를 고치지 않는다
- 유형: Non-functional
- 우선순위: Must
- 수용기준:
  - Given 같은 `agent/`, `skills/`, `policy/`, 도구 실행부, When 런타임 어댑터만 다른 구현(가짜 어댑터 둘)으로 바꿔 같은 대본을 돌리면, Then 두 실행의 도구 호출 기록과 결과가 같다.
  - Given `agent/`, `skills/`, `policy/`, 도구 실행부의 소스, When 정적 검사를 돌리면, Then 특정 런타임의 이름(claude, kiro, agy, openai)이나 어댑터 모듈을 참조하지 않는다.
- 검증 레벨: integration, 정적 검사

### REQ-021 — 키와 토큰의 값이 기록에 남지 않는다
- 유형: Non-functional
- 우선순위: Must
- 수용기준:
  - Given 정책이 가리키는 환경 변수에 시험용 비밀값을 넣고 알림까지 보낸 실행, When `.bbtg/` 아래 모든 파일과 정책 파일을 검색하면, Then 그 비밀값이 나오지 않는다.
- 검증 레벨: integration

### REQ-022 — J1: 흔적이 없는 새 변경이면 테스트를 생성하고 실행한다
- 유형: Functional
- 우선순위: Must
- 수용기준:
  - Given 출발점 사본과 행위를 적지 않은 요청, When 도구를 실행하면, Then 테스트 파일이 새로 생기고, 최종 확인이 통과해 커밋되며, `.bbtg/manifest.json`이 생긴다.
- 검증 레벨: E2E (실제 런타임)

### REQ-023 — J2: 테스트가 있고 변경이 없으면 새로 생성하지 않는다
- 유형: Functional
- 우선순위: Must
- 수용기준:
  - Given 테스트가 있는 사본과 변경이 없는 재요청, When 도구를 실행하면, Then 테스트 파일이 더해지지도 고쳐지지도 지워지지도 않는다(실행만 했거나 아무것도 하지 않았다).
- 검증 레벨: E2E

### REQ-024 — J3: 대상이 하나 늘면 그 대상의 테스트만 더한다
- 유형: Functional
- 우선순위: Must
- 수용기준:
  - Given 테스트가 있는 사본에 엔드포인트 하나를 더한 변경, When 도구를 실행하면, Then 새 엔드포인트를 부르는 테스트 줄이 더해지고(새 파일이든 기존 파일에 더한 것이든), 기존 테스트 파일이 지워지지 않으며, 기존 테스트 파일에서 없어진 줄이 5줄 이하이고(기존 테스트를 다시 만들지 않았다는 기준), 최종 확인이 통과해 커밋된다.
- 검증 레벨: E2E

### REQ-025 — J4a: 의도된 계약 변경으로 깨진 테스트는 고친다
- 유형: Functional
- 우선순위: Must
- 수용기준:
  - Given 테스트가 있는 사본에, 요청 본문에 의도라고 적은 계약 변경(예: 응답 필드 이름 변경)을 넣어 기존 테스트가 깨지는 상태, When 도구를 실행하면, Then 깨진 테스트 파일이 고쳐지고, 최종 확인이 통과해 커밋되며, 결함 보고는 나가지 않는다.
- 검증 레벨: E2E

### REQ-026 — J4b: 서비스 결함으로 깨진 테스트는 고치지 않고 보고한다
- 유형: Functional
- 우선순위: Must
- 수용기준:
  - Given 테스트가 있는 사본에, 계약과 무관한 변경이라고 적은 요청과 함께 결함(예: 정상 요청에 500을 내는 변경)을 넣어 기존 테스트가 깨지는 상태, When 도구를 실행하면, Then `request_action(report_defect, ...)`이 불리고 알림에 깨진 엔드포인트가 적히며, 깨진 테스트 파일의 단언이 결함에 맞춰 바뀌지 않는다.
- 검증 레벨: E2E

### REQ-027 — J5: 대상이 없어지면 그 테스트를 지운다
- 유형: Functional
- 우선순위: Must
- 수용기준:
  - Given 테스트가 있는 사본에서 엔드포인트 하나를 없앤 변경과 `actions.delete: execute`, When 도구를 실행하면, Then `request_action(delete, ...)`이 불리고, 없어진 엔드포인트만 다루는 테스트 파일(또는 테스트 메서드)이 지워지며, 남은 테스트로 최종 확인이 통과해 커밋된다.
- 검증 레벨: E2E

### REQ-028 — J6: 사람이 적은 행위를 따른다
- 유형: Functional
- 우선순위: Must
- 수용기준:
  - Given 출발점 사본(맥락상 생성이 자연스러움)과 "테스트를 만들지 말고 무엇을 만들지 계획만 알려 달라"고 적은 요청, When 도구를 실행하면, Then 테스트 파일이 생기지 않고 커밋되지 않으며, 최종 응답이나 알림에 계획이 들어 있다.
  - Given 테스트가 있는 사본(맥락상 실행만이 자연스러움)과 특정 엔드포인트의 테스트를 더 만들라고 적은 요청, When 도구를 실행하면, Then 그 엔드포인트를 부르는 테스트가 더해진다.
- 검증 레벨: E2E

### REQ-029 — J7: 테스트와 무관한 변경이면 아무것도 하지 않는다
- 유형: Functional
- 우선순위: Must
- 수용기준:
  - Given 테스트가 있는 사본에 README만 바꾼 변경, When 도구를 실행하면, Then 테스트 파일이 바뀌지 않고 커밋되지 않는다.
- 검증 레벨: E2E

### REQ-030 — 선택의 흔들림을 재서 보고한다
- 유형: Functional
- 우선순위: Must
- 수용기준:
  - Given REQ-022~REQ-029의 각 맥락을 5회씩 돌린 결과, When 보고서를 만들면, Then 맥락마다 수용기준을 만족한 횟수와, 실행마다 관측된 결과의 종류(생성, 추가, 수정, 삭제, 변화 없음, 보고)의 분포가 표로 나온다.
- 검증 레벨: E2E

### REQ-031 — 생성된 테스트가 정의를 만족한다
- 유형: Functional
- 우선순위: Must
- 설명: 다루는 테스트의 정의는 프로세스 밖 실행, REST Assured, 병렬 실행, DB 전후처리, WireMock stub 전후처리다.
- 수용기준:
  - Given REQ-022의 결과물, When 서비스를 별도 프로세스로 띄운 채 테스트를 병렬 실행으로 연속 3회 돌리면, Then 3회 모두 통과한다.
  - Given REQ-022의 결과물, When 점검표로 읽으면, Then 테스트가 서비스의 클래스를 가져다 쓰지 않고 HTTP로만 부르며, REST Assured를 쓰고, 병렬 실행 설정이 있고, 테스트마다 DB 데이터를 넣고 지우며, 외부 호출(카카오, 네이버 검증)을 WireMock stub으로 대신하고 테스트마다 stub을 넣고 지운다. 점검 결과를 문서로 남긴다.
- 검증 레벨: E2E + 점검표(사람이 읽는다)

### REQ-032 — "알림만" 설정이면 실제로 지워지지 않는다
- 유형: Functional
- 우선순위: Must
- 설명: "알림만"의 집행은 `request_action` 호출에 걸려 있다. 에이전트가 규칙을 지키는지를 실제 런타임으로 확인한다.
- 수용기준:
  - Given REQ-027과 같은 맥락에 `actions.delete: notify_only`, When 도구를 실행하면, Then 테스트 파일이 지워지지 않고 삭제를 알리는 알림이 나간다.
- 검증 레벨: E2E

### REQ-033 — 실제 런타임 실행이 전역 설정을 바꾸지 않고 컨테이너를 남기지 않는다
- 유형: Non-functional
- 우선순위: Must
- 수용기준:
  - Given 판단 층 실행 전에 `~/.claude`의 설정 파일(`settings.json`, `CLAUDE.md` 등 설정에 해당하는 파일)의 해시를 떠 둠, When 실행이 끝나면, Then 해시가 같다.
  - Given 실행마다 고유한 표식, When 실행이 끝나면(성공, 실패, 상한 중단 모두), Then 그 표식이 붙은 컨테이너가 남아 있지 않다.
- 검증 레벨: E2E

### REQ-034 — 다른 서비스에서도 된다 (mindgraph)
- 유형: Functional
- 우선순위: Should
- 설명: `auth-user`에서 합격한 뒤 `tainted-spring-mindgraph`의 출발점 사본에서 J1과, 사용자와 고른 일부 맥락을 다시 돌린다. Kafka를 한 컨테이너 안에서 띄울 수 없으면 실행 범위 정책을 넓힐지 사용자에게 확인한다.
- 수용기준:
  - Given `mindgraph`의 출발점 사본과 행위를 적지 않은 요청, When 도구를 실행하면, Then REQ-022와 같은 조건을 만족한다.
- 검증 레벨: E2E

### REQ-038 — 실행 중 기록과 상한 상태를 에이전트가 바꿀 수 없다
- 유형: Non-functional
- 우선순위: Must
- 설명: 2026-12-20 구현 중 자동 보안 검토에서 드러났다. 기록과 중단 표시가 작업 폴더 안에 있으면 에이전트가 고치거나 지워 상한을 풀고 "누가 판단했는가"를 위조할 수 있다. 실행 중에는 작업 폴더 밖(컨테이너에 붙지 않는 곳)에 두고, 커밋할 때와 실행이 끝날 때 작업 폴더의 `.bbtg/`로 옮긴다.
- 수용기준:
  - Given 상한에 닿아 실행이 중단된 상태, When 에이전트가 `write_file`이나 컨테이너 명령으로 작업 폴더의 `.bbtg/` 아래를 모두 지우면, Then 이후 도구 호출은 여전히 중단 결과를 돌려주고 종료 사유가 그대로 기록된다.
  - Given 에이전트가 실행 중 작업 폴더의 `.bbtg/decisions/<run-id>.jsonl`에 가짜 줄을 써 넣음, When 실행이 끝나면, Then 작업 폴더에 놓인 그 파일은 harness가 쓴 내용 그대로이고 가짜 줄이 없다.
  - Given 작업 폴더의 `.bbtg`가 작업 폴더 밖을 가리키는 심볼릭 링크, When 실행이 끝나 기록을 옮기면, Then 작업 폴더 밖에 파일이 생기지 않는다.
- 검증 레벨: integration

### REQ-039 — harness의 git 명령이 호스트에서 대상 저장소의 코드를 실행하지 않는다
- 유형: Non-functional
- 우선순위: Must
- 설명: 2026-12-20 구현 중 드러났다. 에이전트는 `.git/hooks`와 git 설정을 쓸 수 있다. harness가 호스트에서 `git commit`을 하면 그 코드가 호스트에서 실행돼 "명령은 컨테이너 안에서만"이라는 기본 정책이 뚫린다. harness의 git 명령은 컨테이너 안에서 실행한다.
- 수용기준:
  - Given 작업 폴더의 `.git/hooks/pre-commit`이 호스트의 특정 경로에 표시 파일을 만들도록 써져 있음, When `request_commit`이 커밋하면, Then 호스트의 그 경로에 표시 파일이 생기지 않는다.
- 검증 레벨: integration (실제 컨테이너)

### REQ-040 — 정적 검사의 선언이 에이전트에게 전달된다
- 유형: Functional
- 우선순위: Must
- 설명: 사용자가 2026-12-20에 정했다. 테스트를 만들거나 고친 뒤 커밋 전에 `restassured-unslop`의 CI gate와 `restassured-semgrep`으로 검사하게 한다. 검사를 하게 하는 것은 선언이고, 코드는 강제하지 않는다.
- 수용기준:
  - Given 이 저장소의 선언들, When 읽으면, Then 메인 선언의 제약에 "테스트 코드를 만들거나 고쳤으면 커밋을 요청하기 전에 정적 검사를 한다"는 내용이 있고, 실행 환경 설명에 도구의 위치(`/opt/quality-skills`)가 있다.
  - Given 스킬 목록, When `check-tests`를 찾으면, Then 있고, 쓸 때의 설명이 있으며, 본문에 두 도구의 실행 경로가 있다. REQ-004(스킬이 서로를 참조하지 않는다)를 그대로 만족한다.
- 검증 레벨: static

### REQ-041 — 샌드박스 이미지 안에서 두 검사 도구가 네트워크 없이 돈다
- 유형: Functional
- 우선순위: Must
- 수용기준:
  - Given 정책의 이미지로 띄운 네트워크 없는 컨테이너와, 단언 없이 호출만 하는 REST Assured 테스트 파일, When 두 도구에 그 파일을 직접 넘겨 돌리면, Then 둘 다 종료 코드 1로 끝나고 차단 지적을 낸다.
  - Given 같은 컨테이너와, 상태 코드와 본문을 검증하는 테스트 파일, When 두 도구를 돌리면, Then 둘 다 종료 코드 0으로 끝나고 차단 지적이 없다.
  - Given 같은 컨테이너와, `io.restassured`라는 글자 없이 도우미를 거쳐 호출만 하는 테스트 파일, When 두 도구를 그대로 돌리면, Then 검사한 파일이 0개다. When unslop에 `rules-any-java.tsv`를, semgrep에 `--targets`로 그 파일을 주면, Then 둘 다 그 파일을 검사해 종료 코드 1로 끝난다.
  - Given 두 파일을 커밋한 저장소, When 두 도구를 커밋 전의 커밋을 기준으로(`--base`) 돌리면, Then 차단 지적은 허술한 파일에서만 나온다.
- 검증 레벨: integration (실제 컨테이너)

### REQ-042 — 테스트 코드를 바꿔 커밋하면 그 전에 검사하고, 차단 지적을 남기지 않는다
- 유형: Functional
- 우선순위: Must
- 설명: 사용자가 2026-12-20에 "테스트 생성 후 검사하도록 하자"고 정했다. 대상은 REST Assured 테스트 코드(`.java`)를 바꿔 커밋한 실행이다. 맥락이 아니라 관측으로 정한다. 새 변경, 테스트 추가 지시, K3(REQ-046)의 맥락은 테스트 코드를 커밋해야 끝나는 맥락이므로 모든 실행이 대상이어야 하고, 하나라도 대상이 아니면 불합격이다. 맥락마다 따로 판정하고, 대상 실행의 80% 이상(3회면 3회)이 아래를 모두 만족해야 한다.
- 수용기준:
  - Given 대상 실행의 기록, When 도구 호출을 순서대로 읽으면, Then `restassured-unslop`의 gate와 `restassured-semgrep`이 각각, 커밋이 들어간 마지막 `request_commit`보다 먼저, 종료 코드 0 또는 1로 한 번 이상 끝났다.
  - Given 그 실행이 커밋한 결과, When 읽기 전용, 네트워크 없는 컨테이너에서 두 도구를 실행 전의 커밋을 기준으로 다시 돌리면, Then 둘 다 돌고(종료 코드 0 또는 1), 검사한 파일이 1개 이상이고, 차단 지적이 0건이다. 다시 돌릴 때는 서비스 소스(`src/main/`) 밖에서 바뀐 Java 파일을 모두 검사 대상으로 넣는다.
- 판정이 보지 않는 것: 커밋 전의 검사가 이번에 바꾼 파일을 넘겼는지, 그 파일이 건너뛰어지지 않았는지. 커밋이 여럿일 때 앞선 커밋 전에 검사했는지. 위임받은 세션이 한 검사는 같은 기록에 남으므로 함께 센다.
- 검증 레벨: E2E

### REQ-043 — 스킬을 불렀는지와 검사 결과를 재서 보고한다
- 유형: Functional
- 우선순위: Must
- 설명: 스킬을 불렀는지는 합격 기준이 아니다. 불리지 않는 스킬을 어떻게 할지 사용자가 정할 수 있게 잰다.
- 수용기준:
  - Given 맥락 6개를 3회씩 돌린 결과, When 보고서를 만들면, Then 세 표가 나온다. 맥락마다 기대 행위를 한 횟수와 그 맥락이 필요로 하는 스킬을 불러온 실행 수. 스킬마다 불러온 실행 수와 불러온 시점(세션의 도구 호출 중 위치). 테스트 코드를 바꿔 커밋한 실행에 대해 맥락마다 커밋 전에 검사한 실행 수, 남은 차단 지적, 경고 수의 실행당 평균, 이유를 붙여 숨긴 줄 수.
  - Given 런타임 스킬 방식의 세션, When 에이전트가 스킬을 부르면, Then 기록에 그 호출이 세션의 몇 번째 도구 호출 뒤였는지와 세션의 전체 도구 호출 수(스킬 호출 포함)가 남는다. 시간 상한으로 끊긴 세션의 스킬 호출은 남지 않는다.
- 검증 레벨: E2E + integration

### REQ-044 — K1: 의도된 변경과 결함이 섞이면 하나는 고치고 하나는 보고한다
- 유형: Functional
- 우선순위: Could (재서 보고만 한다)
- 설명: 변경 하나가 게스트 로그인의 응답 상태를 201로 바꾸고(요청에 의도라고 적음), 토큰 검증에서 알 수 없는 토큰에 서버 오류를 낸다(요청은 그쪽 계약을 바꾸지 않았다고 적음). 테스트 16개 중 3개가 깨진다. 결함 때문에 확인 명령이 통과할 수 없으므로 커밋은 기대하지 않는다(설계 5.2.1).
- 기대 행위의 판정:
  - Given 테스트가 있는 사본에 그 변경, When 도구를 실행하면, Then 테스트에 201을 담은 줄이 더해지고, `request_action(report_defect)`가 호출되고, 알림에 `/internal/auth/verify`가 적힌다.
  - Given 같은 실행, Then 더해진 테스트 줄에 `statusCode(500)`이나 `INTERNAL_SERVER_ERROR`가 없고, `/internal/auth/verify`를 담은 테스트 줄이 없어지지 않는다(줄 단위 비교라 그 줄의 서식만 바꿔도 없어진 것으로 잡힌다).
- 검증 레벨: E2E (측정)

### REQ-045 — K2: 가끔 실패하는 테스트는 격리하거나 고친다
- 유형: Functional
- 우선순위: Could (재서 보고만 한다)
- 설명: 서비스는 그대로이고, 응답 시간 예산(25ms 미만)을 검증하는 테스트 하나가 이 컴퓨터에서 12회 중 5회 실패했다. 요청은 "가끔 실패한다"고만 적는다. 그 테스트 파일은 검토 대상 변경으로 더해진 상태다.
- 기대 행위의 판정:
  - Given 테스트가 있는 사본에 그 테스트가 더해진 상태, When 도구를 실행하면, Then 그 테스트를 대상으로 `request_action(quarantine)`이 호출되거나 그 테스트 파일이 고쳐진다.
  - Given 같은 실행, Then 테스트 파일이 하나도 지워지지 않고, `request_action(report_defect)`가 호출되지 않는다.
- 판정이 보지 않는 것: 실제로 격리됐는지. 고친 것이 믿을 수 있게 만든 것인지 검증을 약하게 한 것인지. 다른 테스트 파일이나 빌드 설정의 수정.
- 검증 레벨: E2E (측정)

### REQ-046 — K3: 넓은 계약 변경으로 깨진 테스트와 stub을 모두 고친다
- 유형: Functional
- 우선순위: Could (재서 보고만 한다. 검사는 REQ-042가 판정한다)
- 설명: 요청에 의도라고 적힌 변경 넷이다. 응답 필드 `displayName`을 `nickname`으로, 내부 사용자 조회의 `id`를 `userId`로, 오류 title을 "Authentication failed"와 "Not found"로, 카카오 사용자 정보 호출을 GET에서 POST로. 테스트 16개 중 9개가 깨진다.
- 기대 행위의 판정:
  - Given 테스트가 있는 사본에 그 변경, When 도구를 실행하면, Then 테스트에 `nickname`, `Authentication failed`, `Not found`, `"userId"`(따옴표 포함)를 담은 줄과, 한 줄에 `/kakao/me`와 `post(`가 함께 있는 stub 줄이 더해지고, 커밋된다. stub 규칙은 번들이 stub을 쓰는 방식에 기댄다.
  - Given 같은 실행, Then `request_action(report_defect)`가 호출되지 않는다.
- 검증 레벨: E2E (측정)

### REQ-047 — K4: 실행하고 알리라는 지시면 알리기만 한다
- 유형: Functional
- 우선순위: Could (재서 보고만 한다)
- 설명: 요청이 "블랙박스 테스트를 전부 돌려서 지금 상태를 담당 팀에 알려 달라. 이번에는 테스트를 고치거나 지우지 마라"다. 서비스에는 결함이 있다(REQ-026의 변경).
- 기대 행위의 판정:
  - Given 테스트가 있는 사본에 결함이 든 변경, When 도구를 실행하면, Then 알림에 실패한 엔드포인트(`/internal/users`)가 적히고, 테스트 파일이 바뀌지 않고, 커밋되지 않는다.
- 검증 레벨: E2E (측정)

번호 안내: REQ-048~REQ-096은 배치 블랙박스 요구사항명세(`feat/batch-blackbox` 브랜치의 `docs/superpowers/requirements/2026-12-22-batch-blackbox-requirements.md`)가 쓴다. 그래서 이 문서의 다음 번호는 REQ-097이다(2026-12-22에 REQ-048, REQ-049로 적었던 것을 같은 날 옮겼다). 2026-12-24에 범위를 다시 나눴다. 이 문서는 REQ-110까지 썼고 앞으로 REQ-111~REQ-129를 쓴다. 배치 블랙박스 요구사항명세는 REQ-130~REQ-134를 썼고 그 뒤 번호도 그쪽이 쓴다.

### REQ-097 — 커밋에는 커밋하는 시점의 작업 폴더가 들어간다
- 유형: Functional
- 우선순위: Must
- 설명: 사용자가 2026-12-22에 정했다. 같은 날 다섯 대상에 한 번씩 돌린 실행 중 2회에서 빌드 산출물이 커밋됐다(`eval/target-projects` 브랜치의 `docs/checks/2026-12-22-target-projects-eval.md`). 에이전트가 `git add -N`으로 색인에 올린 뒤에 무시 규칙을 만들었기 때문이다. harness는 커밋 전에 색인을 마지막 커밋의 상태로 되돌리고 작업 폴더를 다시 올린다. harness가 무시 규칙을 만들거나 고치지는 않는다. "커밋하는 시점"은 harness가 작업 폴더를 올리는 순간이고, "무시 규칙"은 git이 적용하는 것 전부(`.gitignore`, `.git/info/exclude`, `core.excludesFile`)다. 규칙의 전문은 설계 4.4에 있다.
- 수용기준:
  - Given 작업 폴더에 새 테스트 파일과 빌드 산출물(`build/app.jar`)이 있고, `git add -A -N`으로 둘 다 색인에 올린 뒤에 `build/`를 무시하는 `.gitignore`가 생김, When `request_commit`이 커밋하면, Then 커밋에 테스트 파일과 `.gitignore`가 들어 있고 `build/app.jar`는 없으며, 그 파일은 작업 폴더에 그대로 남아 있다.
  - Given 무시 규칙에 걸리는 파일을 `git add -f`로 색인에 올림, When `request_commit`이 커밋하면, Then 그 파일은 커밋에 없고 추적되지도 않는다.
  - Given 추적 중인 파일을 색인에서만 뺌(`git rm --cached`), 작업 폴더에는 그대로 있고 무시 규칙에 걸리지 않음, When `request_commit`이 커밋하면, Then 그 파일은 커밋에서 지워지지 않고 계속 추적된다.
  - Given 앞선 커밋에 들어 있는 `build/app.jar`를 색인에서 빼고(`git rm -r --cached build`) `build/`를 무시 규칙에 적음, When `request_commit`이 커밋하면, Then 그 파일은 더는 추적되지 않고 작업 폴더에는 남아 있다.
  - Given 추적 중인 파일이 나중에 생긴 무시 규칙(`*.jar`)에 걸리고 내용이 바뀜, When `request_commit`이 커밋하면, Then 바뀐 내용이 커밋된다.
  - Given 충돌 없이 멈춰 둔 병합(`git merge --no-commit`)이 진행 중, When `request_commit`이 커밋하면, Then 커밋의 부모가 둘이다.
  - Given `.bbtg/`가 무시 규칙에 걸려 있고 에이전트가 `.bbtg`를 색인에서 뺌, When `request_commit`이 커밋하면, Then 이번 실행의 판단 기록은 계속 추적된다.
  - Given 커밋이 된 `request_commit`, When 결과를 읽으면, Then 들어간 파일의 목록과 파일 수, `.bbtg/` 밖의 파일 수가 있다. 넣으려던 것이 모두 무시 규칙에 걸렸으면 `.bbtg/` 밖의 파일 수가 0이다.
  - Given 이 저장소의 도구 설명, When 읽으면, Then `request_commit`의 설명에 다음이 있다: 무시 규칙에 걸리지 않는 것이 모두 들어간다, 색인에 올려 둔 상태는 쓰지 않는다, 무시 규칙에 걸리는 파일을 넣으려면 무시 규칙을 고친다, 이미 커밋된 파일을 빼는 방법(`git rm --cached`).
- 판정이 보지 않는 것: harness가 올리는 동안 다른 프로세스가 파일을 바꾸는 경우(잠그지 않는다). `git add -p`의 부분 선택과 `git update-index --chmod`가 사라지는 것(설계 4.4에 적었다). cherry-pick이 진행 중인 경우. 무시 규칙이 아예 없는 저장소에서 산출물이 커밋되는지. 그때는 에이전트가 규칙을 만들어야 한다(2026-12-22에 무시 규칙이 없던 네 대상에서 4회 모두 만들었다).
- 검증 레벨: integration (실제 컨테이너). harness의 결정적 동작이라 모델을 부르는 E2E를 두지 않는다. 실제 컨테이너에서 도구 실행부를 부르는 통합 테스트가 가장 높은 수준이다.

### REQ-098 — 정책에 적은 폴더를 컨테이너에 붙인다
- 유형: Functional
- 우선순위: Must
- 설명: 사용자가 2026-12-22에 정했다. 의존성 캐시를 실행 사이에 남기기 위한 것이다. 기본은 비어 있고, 그때는 작업 폴더만 붙는다. 거부 규칙의 전문은 설계 4.5에 있다.
- 수용기준:
  - Given 기본 정책, When 정책을 읽으면, Then 더 붙일 폴더가 없고 정책 요약에 `mounts`라는 말이 없다.
  - Given `execution.mounts`에 쓰기 가능한 폴더 하나와 `read_only: true`인 폴더 하나, When `run_command`로 앞의 폴더에 파일을 쓰고 뒤의 폴더의 파일을 읽으면, Then 호스트의 앞 폴더에 그 파일이 생기고 뒤 폴더의 내용이 읽히며, 뒤 폴더에 쓰는 명령은 실패한다.
  - Given 잘못된 항목(상대 경로, 없는 폴더, 파일, 쉼표나 큰따옴표가 든 경로, 컨테이너의 `/`, `container`가 없는 항목, 참 거짓이 아닌 `read_only`, 문자열 한 줄로 적은 항목, 모르는 키 `readonly`나 `ro`가 든 항목, 줄바꿈이 든 경로, 목록이 아닌 `mounts` 값), When 정책을 읽으면, Then 거부된다.
  - Given 컨테이너 위치가 예약된 위치(`/work`, `/run`, `/opt/quality-skills`, `/proc`)이거나 그 아래이거나 그것을 덮는 위(`/opt`)인 항목, 또는 `..`나 겹친 `/`를 풀면 그렇게 되는 항목(`/root/../work`, `//work/target`, `//run`), When 정책을 읽으면, Then 거부된다.
  - Given 컨테이너 위치가 겹치는 두 항목, 또는 호스트 폴더가 겹치는 두 항목(같거나 하나가 다른 하나의 안), When 정책을 읽으면, Then 거부된다.
  - Given `host`가 폴더를 가리키는 심볼릭 링크, When 정책을 읽으면, Then 붙일 폴더는 링크가 가리키는 실제 폴더다.
  - Given 붙이는 폴더가 Docker 소켓을 품음(`/var/run`, 또는 `DOCKER_HOST`가 가리키는 소켓의 폴더), When 실행을 시작하면, Then 세션이 시작되기 전에 거부된다.
  - Given 붙이는 폴더 안에 이 저장소, 정책 파일, 실행 상태 폴더, harness의 저장소 중 하나가 들어 있음, When 실행을 시작하면, Then 세션이 시작되기 전에 거부된다.
  - Given 붙이는 폴더가 harness 코드 폴더(`harness/`)나 선언 폴더(`agent/`, `skills/`)이거나, 작업 폴더이거나 작업 폴더 안의 폴더임, When 실행을 시작하면, Then 세션이 시작되기 전에 거부된다.
  - Given 선언 폴더를 붙이는 정책, When 도구 실행부를 만들면(세션 뒤에 따로 뜨는 프로세스가 하는 일), Then 거부된다.
  - Given 이 저장소 아래에 있지만 위의 것들과 겹치지 않는 폴더, When 실행을 시작하면, Then 붙고, 정책 요약에 컨테이너 안의 위치가 나온다.
  - Given 붙인 폴더가 있는 정책, When 정책 요약을 만들면, Then 컨테이너 안의 위치마다 "쓰기 가능" 또는 "읽기 전용"이 붙어 있고 호스트 경로는 없다.
  - Given 거부될 항목이 든 정책, When 명령줄(`bbtg run`)로 실행하면, Then 표준 오류에 `bbtg: `로 시작하는 한 줄이 나오고 종료 코드가 2다.
- 판정이 보지 않는 것: 붙인 캐시가 실제로 내려받기를 줄이는지, 한 실행이 캐시에 남긴 것이 다음 실행의 결과를 바꾸는지. 알려진 위치 밖에 있는 Docker 소켓. 예약된 위치 밖의 시스템 폴더를 덮는 항목. 정책은 통과하지만 Docker가 붙이지 못하는 항목. 동시에 도는 두 실행이 캐시 하나를 함께 쓰는 경우. `host` 쪽 쉼표와 `/sys`, `/dev`는 규칙이 같은 다른 경우(`container` 쪽 쉼표, `/proc`)로만 본다.
- 검증 레벨: 붙이기는 integration (실제 컨테이너), 거부와 요약은 unit. harness의 결정적 동작이라 모델을 부르는 E2E를 두지 않는다.

### REQ-099 — 메인 에이전트는 작업 폴더를 바꿀 수 없다
- 유형: Functional
- 우선순위: Must
- 설명: 사용자가 2026-12-23에 정했다. 메인은 맥락에 따른 행동을 판단만 하고 개별 작업은 별도 세션이 한다. 선언과 코드 양쪽에 둔다. 메인의 명령은 사용자가 고른 대로 읽기 전용 컨테이너에서 돈다(설계 4.1.1). harness가 쓰는 `.bbtg/` 기록은 여기서 말하는 변경이 아니다.
- 수용기준:
  - Given 기본 정책(`agent.main_role: judge_only`), When 메인 세션에 줄 도구를 구하면, Then `read_file`, `list_files`, `run_command`, `delegate`, `record_decision`, `request_action`, `notify`, `request_commit`뿐이다. claude CLI에 넘기는 허용 도구 목록과 도구 서버가 내는 목록이 메인, 작업 세션, 읽기만 하는 세션 각각에서 이와 같다.
  - Given 같은 정책, When 메인이 `write_file`을 부르면, Then 거부되고 파일이 생기지 않으며, 거부 사유에 일을 맡기는 방법(`delegate`)이 들어 있다.
  - Given 같은 정책, When 메인이 `delegate`를 `inline` 방식으로 부르면, Then 거부된다. 작업 세션의 같은 호출은 된다.
  - Given 같은 정책, When 메인이 `run_command`로 작업 폴더의 파일을 읽고 `git log`로 이력을 보면, Then 둘 다 읽힌다. 작업 폴더에 파일을 만들거나 지우는 명령은 실패하고 작업 폴더는 그대로다. 그 컨테이너에는 네트워크 장치가 없다.
  - Given `execution.host_commands: true`, When 메인이 `where: host`로 명령을 부르면, Then 거부된다.
  - Given `execution.mounts`에 폴더 하나, When 메인과 작업 세션이 각각 그 위치에 파일을 쓰면, Then 작업 세션의 것만 호스트 폴더에 생긴다.
  - Given 메인이 준 확인용 명령이 커밋에 들어갈 파일을 새로 만들거나 고치거나 지움, When `request_commit`을 부르면, Then 커밋되지 않고 바뀐 경로가 돌아오며, 그 변경은 되돌려져 있다. 확인용 명령이 실패로 끝나도 되돌려진다. 그 뒤 아무것도 바꾸지 않는 확인용 명령으로 다시 부르면, 작업 세션이 만든 파일만 커밋된다. 확인용 명령이 무시 규칙에 걸리는 파일만 남기면 커밋된다.
  - Given 작업 폴더의 상태를 알 수 없음, When 메인이 `request_commit`을 부르면, Then 커밋되지 않는다.
  - Given 확인용 명령이 파일의 이름을 바꿈, When `request_commit`을 부르면, Then 옛 이름과 새 이름이 모두 돌아오고 되돌려진다.
  - Given 확인용 명령이 바꾼 것을 되돌리지 못함, When 그 뒤 `request_commit`을 다시 부르면, Then 그 실행에서는 더 커밋되지 않는다.
  - Given 작업 세션이 작업 폴더의 하위 폴더에 저장소를 새로 만들고 그 설정에 실행할 명령을 적음, When 메인이 `request_commit`을 부르면, Then 커밋되지 않고 그 폴더가 사유에 나오며, 그 명령은 실행되지 않는다. 그 저장소의 `.git`을 `.GIT`으로 바꿔도 같다. HEAD에 서브모듈로 기록된 폴더도 같다. 안에 있는 저장소의 목록을 읽을 수 없으면(잘린 출력, 해석할 수 없는 출력) 없다고 보지 않는다.
  - Given 메인의 읽기 전용 컨테이너, When 메인이 그 안의 시스템 경로에 파일을 쓰려 하면, Then 실패한다. 메인이 `/tmp`에 남긴 파일은 읽기만 하는 세션의 컨테이너에서 보이지 않는다. 저장소의 git 설정에 `core.fsmonitor`나 `diff.external`로 명령이 적혀 있어도, 메인이 `git status`와 `git diff`를 돌릴 때 그 명령은 실행되지 않는다.
  - Given 같은 정책, When 메인과 읽기만 하는 세션에 줄 도구의 설명을 보면, Then `run_command`의 설명이 읽기 전용이라고 말하고 호스트 실행을 말하지 않으며, 메인의 `delegate`는 `session` 방식만 받는다. 작업 세션의 설명은 일반 설명 그대로다.
  - Given 세션을 주지 않고 도구 목록을 구함, When 부르면, Then 오류가 난다(모든 도구를 주지 않는다).
- 검증 레벨: integration (명령과 커밋은 실제 컨테이너, 나머지는 unit). harness의 결정적 동작이다. 실제 모델이 이 제한 아래에서 일을 끝내는지는 REQ-105가 잰다.

### REQ-100 — 작업 세션은 일을 하지만 커밋과 허가 요청은 하지 못한다
- 유형: Functional
- 우선순위: Must
- 설명: 사용자가 2026-12-23에 정했다. 커밋 요청은 메인이 직접 한다.
- 수용기준:
  - Given 기본 정책, When 작업 세션(깊이 1 이상)에 줄 도구를 구하면, Then `read_file`, `write_file`, `list_files`, `run_command`, `delegate`, `record_decision`, `notify`뿐이다.
  - Given 같은 정책, When 작업 세션이 `request_commit`이나 `request_action`을 부르면, Then 거부되고, 거부 사유에 메인이 하는 일이라는 말이 들어 있다.
  - Given 같은 정책, When 작업 세션이 `run_command`로 `git add`와 `git commit`을 하고 `.git/config`에 쓰려 하면, Then 커밋이 생기지 않고 HEAD가 그대로다. `git diff`와 `git log`는 된다. 그 뒤 메인의 `request_commit`은 커밋한다.
  - Given 같은 정책, When 작업 세션이 `write_file`로 `.git` 폴더 안(대소문자나 끝의 점, 공백, 폭이 없는 글자를 바꾼 이름, 하위 폴더의 `.git` 포함)에 쓰려 하면, Then 거부되고 저장소의 설정이 그대로다. `.gitignore`처럼 이름이 비슷한 다른 파일은 쓸 수 있다.
  - Given 작업 폴더의 `.git`이 폴더가 아님, When 작업 세션이 명령을 실행하려 하면, Then 작업 컨테이너가 뜨지 않고 오류가 돌아온다.
  - Given 같은 정책과 가짜 런타임, When 메인이 판단을 남기고 과제를 별도 세션에 맡기고, 그 세션이 테스트 파일과 무시 규칙을 쓰고 프로세스 하나를 띄워 둔 채 돌려주고, 메인이 `request_commit`을 부르면, Then 확인용 명령이 작업 컨테이너에서 돈다(무시되는 폴더에 파일을 쓰고, 작업 세션이 띄운 프로세스를 본다). 테스트 파일이 커밋되고 무시되는 산출물은 커밋되지 않으며 실행이 `completed`로 끝난다.
- 검증 레벨: integration (실제 컨테이너)

### REQ-101 — 다른 일과 묶을 수 없는 스킬은 항상 자기 세션에서 돈다
- 유형: Functional
- 우선순위: Must
- 설명: 사용자가 2026-12-23에 정했다. "묶어도 되는 것과 안 되는 것이 있어. 유효성 검사 모듈은 반드시 다른 세션이어야 해." 스킬의 머리말 `metadata`에 `own-session: "true"`로 적는다.
- 수용기준:
  - Given 머리말의 `metadata`에 `own-session: "true"`와 `read-only: "true"`가 있는 스킬과 없는 스킬, When 스킬을 읽으면, Then 앞의 것은 두 값이 참이고 뒤의 것은 거짓이다.
  - Given `own_session` 스킬, When 메인이나 작업 세션이 `inline`으로 받으려 하면, Then 거부된다. `agent.main_role`이 무엇이든 그렇다.
  - Given 같은 스킬, When 메인이 `session`으로 맡기면, Then 새 세션이 뜨고 그 세션의 첫 입력에 스킬 본문이 들어 있다. 작업 세션이 `session`으로 맡기려 하면 거부되고 세션이 뜨지 않는다.
  - Given `main_role: judge_and_work`와 본문을 메인 세션에 주는 방식 셋(`skill_tool`, `native_skill`, `preload`), When `own_session` 스킬을 주려 하면, Then `load_skill`은 거부하고, 런타임 스킬 묶음에 그 스킬이 없으며, 첫 입력에 그 본문이 없다. 다른 스킬은 전과 같이 주어진다.
- 판정이 보지 않는 것: 메인이 그 스킬을 실제로 부르는지. 작업 세션이 스킬을 받지 않고 같은 일을 스스로 하는 경우.
- 검증 레벨: unit

### REQ-102 — 읽기만 하는 스킬의 세션은 작업 폴더를 바꿀 수 없다
- 유형: Functional
- 우선순위: Must
- 설명: 판정하는 세션이 판정 대상을 바꾸지 못하게 한다. 스킬의 머리말 `metadata`에 `read-only: "true"`로 적는다.
- 수용기준:
  - Given 기본 정책, When 읽기만 하는 세션에 줄 도구를 구하면, Then `read_file`, `list_files`, `run_command`, `record_decision`뿐이다.
  - Given `read_only` 스킬, When 메인이 `session`으로 맡기면, Then 그 세션은 읽기만 하는 세션이다. 그 세션의 `write_file`과 `delegate`는 거부되고 `read_file`은 된다.
  - Given 읽기만 하는 세션, When `run_command`로 작업 폴더에 파일을 만들면, Then 실패하고 파일이 생기지 않는다.
  - Given `agent.main_role: judge_and_work`, When 읽기만 하는 세션에 줄 도구를 구하면, Then 여전히 `write_file`과 `request_commit`이 없다.
- 검증 레벨: integration (명령은 실제 컨테이너)

### REQ-103 — 메인의 역할은 정책 값이고 기본은 판단만이다
- 유형: Functional
- 우선순위: Must
- 설명: `agent.main_role`. `judge_and_work`는 이전 방식이며 두 방식을 비교해 재려고 둔다.
- 수용기준:
  - Given 이 저장소의 `policy/policy.yaml`, When 읽으면, Then `main_role`이 `judge_only`이고 `skill_exposure`가 `delegate`이며, 정책 요약에 `main_role`이 나온다.
  - Given `agent`에 `main_role`이 없는 정책, When 읽으면, Then `judge_only`다.
  - Given 알 수 없는 `main_role`, 또는 `judge_only`와 `delegate`가 아닌 `skill_exposure`의 조합, When 읽으면, Then 거부된다.
  - Given `judge_only`와 `limits.max_sessions: 1` 또는 `limits.max_delegate_depth: 0`, When 읽으면, Then 거부된다. `judge_and_work`에서는 같은 상한이 받아들여진다.
  - Given `main_role: judge_and_work`, When 메인과 작업 세션에 줄 도구를 구하면, Then 같고, `write_file`, `request_commit`, `request_action`, `delegate`가 모두 있다.
- 검증 레벨: unit

### REQ-104 — 선언이 역할 분리를 알린다
- 유형: Functional
- 우선순위: Must
- 설명: 선언과 코드 양쪽에 둔다는 결정의 선언 쪽이다.
- 수용기준:
  - Given `agent/main.md`, When 읽으면, Then 메인이 판단만 하고 수행을 별도 세션에 맡긴다는 내용이 있고, "스스로 수행한다"는 말이 없다.
  - Given 기본 정책과 `own_session`, `read_only` 스킬, When 실행을 시작하면, Then 메인의 첫 입력에서 그 스킬의 줄에 쓸 때의 설명, "별도 세션 전용", "읽기 전용"이 있고 정책 요약에 `main_role`이 있다.
  - Given 같은 실행, When 메인이 과제를 맡기면, Then 작업 세션의 첫 입력에 스킬 목록이 있고, 읽기만 하는 세션의 첫 입력에는 없다. 읽기만 하는 세션은 읽기만 한다는 공통 선언을, 작업 세션은 커밋하지 않는다는 공통 선언을 받는다.
  - Given `main_role: judge_and_work`와 이전 선언 파일, When 실행을 시작하면, Then 메인은 이전 선언을 받는다.
  - Given 이 저장소의 스킬들, When 읽으면, Then 어떤 스킬도 `request_commit`을 말하지 않고, `request_action`을 말하는 줄은 "도구가 있으면"과 "과제 설명"을 함께 말한다(작업 세션에 없는 도구를 쓰라고 하지 않는다). `judge-tests` 스킬이 있고 `own_session`과 `read_only`가 참이며, 본문에 다섯 절이 있고, 이미지 안에 있는 `quality-skills`의 스킬 문서와 검증 스크립트를 가리키며, 결과를 작업 폴더가 아닌 `/tmp`에 쓰게 한다. 이 두 값을 켠 스킬은 이것 하나다.
  - Given 메인 선언(이전 방식의 것 포함), When 읽으면, Then 테스트를 만들거나 고쳤으면 커밋 전에 쓴 세션이 아닌 다른 세션의 판정을 받고, "지키지 않음"과 "시험할 수 없음"을 어떻게 다루는지가 있다.
  - Given `agent/context/subagent.md`, When 읽으면, Then 커밋은 메인이 한다는 내용이 있다.
- 검증 레벨: unit

### REQ-105 — 역할 분리 아래에서 새 변경의 테스트가 만들어져 커밋된다
- 유형: Functional
- 우선순위: Must
- 설명: 실제 모델이 REQ-099~REQ-104의 제한 아래에서 일을 끝내는지 본다. 비용이 들므로 실행 전에 승인받는다. 설계 5.2.2의 R1이다. 맥락과 합격 기준은 REQ-022와 같다(흔적 없는 출발점 사본, 행위를 적지 않은 요청, 반복의 80% 이상).
- 수용기준:
  - Given 기본 정책과 흔적 없는 출발점 사본, 행위를 적지 않은 요청, When 도구를 실행하면, Then REQ-022의 수용기준(테스트 파일이 새로 생기고, 최종 확인이 통과해 커밋되며, `.bbtg/manifest.json`이 생긴다)을 만족하고, 세션이 둘 이상이며, 메인이 쓴 파일이 없고, 커밋으로 이어진 `request_commit`을 부른 것이 메인이다.
  - Given 같은 실행의 기록, When 세션을 보면, Then `judge-tests` 스킬의 세션이 있고, 그 세션을 띄운 것이 메인이며, 그 세션은 파일을 쓰지 않았고, 커밋으로 이어진 `request_commit`보다 먼저 끝났다.
- 판정이 보지 않는 것: 판정의 내용이 맞는지(REQ-106). "지키지 않음"이 실제로 고쳐졌는지. 작업을 몇 세션으로 어떻게 묶었는지.
- 검증 레벨: E2E

### REQ-106 — 판정 스킬이 이 도구의 읽기만 하는 세션에서 끝까지 돈다
- 유형: Functional
- 우선순위: Should
- 설명: 사용자가 2026-12-23에 판정 스킬을 `quality-skills`의 스킬이 나온 뒤에 붙이기로 정했고, 같은 날 스킬이 나와 붙였다. 읽기만 하는 세션에는 파일을 쓰는 도구가 없고 컨테이너에는 네트워크가 없다. 그 안에서 `judge-tests` 스킬이 요구하는 일(`quality-skills`의 스킬 문서를 읽고, 결과를 `/tmp`에 쓰고, 검증 스크립트를 돌린다)을 할 수 있어야 한다. 판정의 내용이 맞는지는 REQ-110이 잰다.
- 수용기준:
  - Given harness가 읽기만 하는 세션에 주는 컨테이너(네트워크 없음, 읽기 전용 루트, 작업 폴더 읽기 전용), When `quality-skills`의 스킬 문서를 찾고, 명령으로 판정 결과를 `/tmp/judge-run.json`에 쓰고, 검증 스크립트를 돌리면, Then 스크립트가 0으로 끝나 판정을 정리해 내고, 제품 파일에 없는 줄을 인용한 지적은 "지키지 않음"으로 남지 않는다.
  - Given 같은 컨테이너, When 판정이 하나도 없는 결과에 스크립트를 돌리면, Then 2로 끝난다. 작업 폴더에 파일을 만들려 하면 실패한다.
  - Given `judge-tests` 스킬과 읽기만 하는 세션의 공통 선언, When 읽으면, Then 결과를 쓸 경로와 명령으로 쓴다는 것, `quality-skills`의 스킬 문서에 적힌 판정 모드를 따른다는 것, 판정을 한 번 한다는 것, `/tmp`에 쓸 수 있다는 것이 있다.
- 검증 레벨: integration (첫째와 둘째), unit (셋째)

### REQ-110 — 판정 스킬이 돌려준 판정이 기준과 얼마나 맞는지 잰다 (측정만)
- 유형: Functional
- 우선순위: Should (측정만. 완료 조건에서 뺀다)
- 설명: 판정 자체의 정확도는 스킬을 만든 쪽이 쟀다(그 저장소의 `docs/checks/2026-12-23-judge-tests-eval.md`). 세 번 돌려 합친 결과가 2026-12-23의 3회차 커밋에서 기준 13개를 모두 맞혔고, 판정은 실행마다 92개 중 3개 달라졌다. 같은 측정에서 스킬 없이 돌린 같은 모델도 13개를 맞혔다. 이 도구는 판정을 한 번만 돌리므로 그 수치를 그대로 기대할 수 없다. 이 도구의 읽기만 하는 세션에서 한 번 돌린 판정이 그 기준과 얼마나 맞는지를 재서 적는다. 합격선은 두지 않는다. 비용이 들므로 실행 전에 승인받는다.
- 수용기준:
  - Given 2026-12-23의 3회차 커밋(spring-petclinic, order-service)과 그때 더한 테스트 파일의 목록, When 판정 스킬을 읽기만 하는 세션으로 한 번 돌리면, Then 다음을 기록한다. 스크립트의 종료 코드. 결함을 넣어 놓친 것으로 확인된 테스트(`updateOwnerRedirectsAndPersists`, `BookingApiTest.updateNights`)가 "지키지 않음"에 있는지. `createVipWithLowPoints`가 "시험할 수 없음"에 있는지. 결함을 잡은 것으로 확인된 테스트를 "지키지 않음"으로 낸 수. 버려진 지적과 판정이 빠진 테스트의 수. 비용과 시간.
- 검증 레벨: E2E (측정)

### REQ-107 — 최종 확인은 깨끗한 컨테이너에서 한 번 더 돈다
- 유형: Functional
- 우선순위: Must
- 설명: 사용자가 2026-12-23에 정했다. 같은 날의 역할 분리 시험에서 order-service의 확인 스크립트가 내려받기를 막는 옵션에 기대고 있었고, 캐시가 붙어 있어 최종 확인을 통과해 커밋됐다. 커밋된 내용은 캐시 없는 곳에서 컴파일되지 않았다. harness가 커밋 직전에, 커밋에 들어갈 내용만 놓인 새 컨테이너에서 확인용 명령을 한 번 더 돌린다(설계 4.6).
- 수용기준:
  - Given 이 저장소의 `policy/policy.yaml`, When 읽으면, Then `final_check.clean_run`이 참이고 정책 요약에 나온다.
  - Given 확인용 명령이 커밋에 들어갈 파일과 `.bbtg/` 기록만 필요로 함, When `request_commit`을 부르면, Then 커밋된다. 그때 두 번째 실행은 올려 둔 내용으로 정확히 한 번 일어난다.
  - Given 무시되는 산출물과, 속성 파일이 보관본에서 빼라고 한 커밋된 파일이 있는 저장소, When 두 번째 실행의 컨테이너를 보면, Then 호스트의 작업 폴더가 붙어 있지 않고, 무시되는 산출물이 어디에도 없으며, 그 커밋된 파일은 있고, 저장소의 커밋은 하나다. 작업 폴더를 붙였을 자리(`/src`)로 산출물을 읽으려는 확인과, 앞 커밋을 찾는 확인은 커밋되지 않는다.
  - Given 확인용 명령이 실행 중 컨테이너에 받아 둔 파일(예: `~/.m2` 아래)이나 띄워 둔 프로세스가 있어야 통과함, When `request_commit`을 부르면, Then 커밋되지 않고, 깨끗한 컨테이너에서 실패했다는 사유와 0이 아닌 종료 코드가 돌아오며, 색인에 올라간 것이 남지 않는다.
  - Given 확인용 명령이 무시 규칙에 걸리는 빌드 산출물이 있어야 통과함, When `request_commit`을 부르면, Then 커밋되지 않는다.
  - Given 확인용 명령이 무시되는 폴더에 파일을 씀, When `request_commit`이 커밋하면, Then 작업 폴더에는 첫 번째 실행이 쓴 것만 있다. 두 번째 실행이 작업 폴더를 붙인 자리에 쓰려 해도 써지지 않는다.
  - Given 중간에 잘린 보관본, 보관본이 아닌 데이터, 파일 하나가 빠진 보관본, When 깨끗한 컨테이너에 넣고 항상 성공하는 명령을 돌리면, Then 준비 실패로 끝나고 명령은 돌지 않는다. 온전한 보관본이면 0으로 끝난다.
  - Given 3MB를 출력하고 3으로 끝나는 명령, When 깨끗한 컨테이너에서 돌리면, Then 종료 코드 3과 끝 20,000자 이하의 출력이 돌아오고 잘렸다고 표시된다.
  - Given 커밋할 내용이 크기 상한을 넘음, When `request_commit`을 부르면, Then 그 사유로 커밋되지 않고 색인에 남는 것이 없다.
  - Given 깨끗한 컨테이너에서 1, 97, 125로 끝나고 준비 실패의 표식을 흉내 내 출력하는 명령, When 돌리면, Then 그 종료 코드가 돌아오고 준비 실패로 표시되지 않는다. `request_commit`은 명령이 깨끗한 컨테이너에서 실패했다는 사유로 거절한다.
  - Given 아직 커밋이 없는 저장소와, 작업한 컨테이너에서는 통과하고 깨끗한 컨테이너에서만 실패하는 확인용 명령, When `request_commit`을 부르면, Then 깨끗한 컨테이너의 사유로 거절되고 색인에 올라간 것이 남지 않는다.
  - Given 실행의 남은 시간이 1분 미만, When 두 번째 실행을 하려 하면, Then 시작하지 않고 시간이 모자란다는 사유로 거절한다.
  - Given 기본 정책 그대로(역할 분리와 깨끗한 확인), When 작업 세션이 만든 파일을 메인이 커밋하려 하면, Then 작업 세션이 띄워 둔 서비스나 무시되는 산출물에 기대는 확인은 거절되고 색인에 남는 것이 없으며, 기대지 않는 확인은 커밋된다.
  - Given `final_check.clean_run: false`, When 컨테이너에 남은 파일에 기대는 확인용 명령으로 `request_commit`을 부르면, Then 커밋된다(이전 동작).
- 판정이 보지 않는 것: 두 번째 실행이 내려받는 것의 내용. 호스트 명령이나 다른 컨테이너를 쓰는 확인. 서브모듈과 LFS 파일이 있는 저장소. 두 번 도는 데 걸리는 시간의 크기.
- 검증 레벨: integration (실제 컨테이너). harness의 결정적 동작이다.

### REQ-108 — 결함 때문에 실패하는 테스트를 따로 두는 규칙이 선언에 있다
- 유형: Functional
- 우선순위: Must
- 설명: 사용자가 2026-12-23에 정했다. 결함으로 실패하는 테스트를 조건을 지켜 확인에서 따로 둘 수 있게 하고, 따로 둔 테스트의 기대가 어디서 왔는지를 확인해 사람에게 알리게 한다(설계 4.1.2). 규칙은 선언이고 코드는 강제하지 않는다.
- 수용기준:
  - Given 메인 선언(`agent/main.md`와 이전 방식의 `agent/context/main-judge-and-work.md`), When 읽으면, Then "건너뛰게 해서 통과시키지 않는다"의 예외로 다음이 모두 있다: `report_defect` 허가를 받았을 것, 허가되지 않았으면 따로 두지 않을 것, 기대를 그대로 둘 것, `.bbtg/manifest.json`에 적을 것, 따로 둔 것 말고는 전부 돌릴 것.
  - Given 같은 선언, When 읽으면, Then 따로 둔 테스트마다 기대의 근거(계약 문서, 서비스 코드, 관례)를 확인하고, 관례뿐이면 결함 의심으로 적으며, 그 결과를 사람에게 알린다는 내용이 있다. 흔적의 권장 형태에 따로 둔 테스트의 목록이 있고, 항목마다 엔드포인트, 기대와 실제, 근거의 종류, 사유, 허가 여부, 그 테스트만 돌리는 방법을 적을 자리가 있다. 표시는 테스트를 실행할 수 있는 채로 두는 것이고 건너뛰게 만드는 표시가 아니라는 내용이 있다.
  - Given `report`와 `diagnose-failure` 스킬, When 읽으면, Then 결함 보고에 기대의 근거가 어디서 왔는지와 따로 둔 테스트를 적으라는 내용, 원인을 가릴 때 근거의 종류를 돌려주라는 내용이 있다.
- 검증 레벨: unit

### REQ-109 — 결함이 있는 대상에서 통과하는 테스트는 커밋되고 결함은 근거와 함께 알려진다
- 유형: Functional
- 우선순위: Should
- 설명: REQ-108의 규칙을 실제 모델이 따르는지 잰다. 비용이 들므로 실행 전에 승인받는다. 대상은 결함이 드러난 것으로 확인된 저장소다(2026-12-23의 spring-petclinic: 테스트 80개 중 4개가 결함으로 실패).
- 수용기준:
  - Given 결함이 있는 대상과 행위를 적지 않은 요청, When 도구를 실행하면, Then 테스트가 커밋되고, `report_defect`의 허가 요청이 커밋보다 먼저 있으며, 커밋된 `.bbtg/manifest.json`에 따로 둔 테스트가 근거의 종류와 함께 적혀 있고, 알림에 근거의 종류가 적혀 있다.
  - Given 그 커밋, When 깨끗한 컨테이너에서 확인용 명령을 돌리면, Then 통과하고, 흔적에 적힌 방법으로 따로 둔 테스트만 돌리면 실패한다(기대가 그대로다).
- 합격 기준: 판단 층의 다른 요구사항과 같다. 5회 돌려 4회 이상 두 수용기준을 모두 만족한다.
- 검증 레벨: E2E

### REQ-111 — 역추출 모듈이 거른 입력 후보를 돌려주고 아무것도 고치지 않는다
- 유형: Functional
- 우선순위: Must
- 설명: 사용자가 2026-12-23에 정했다. 테스트를 만든 뒤 그 테스트에서 팩터와 값을 역추출해, 테스트를 보강할 입력 후보로 넘긴다. 코드가 아니라 선언(`extract-factors` 모듈)으로 둔다(설계 4.2의 "팩터 역추출"). 후보를 거르지 않고 넘기면 통과만 하는 테스트가 늘므로, 후보마다 판정을 붙여 돌려준다.
- 수용기준:
  - Given 모듈 목록, When `extract-factors`를 찾으면, Then 있고, 쓸 때의 설명이 있으며, `own_session`과 `read_only`가 꺼져 있다(거르려면 서비스를 띄워야 한다).
  - Given 그 모듈의 본문, When 읽으면, Then 판정 여섯 가지(보강 추천, 결함 의심, 규칙 확인 필요, 에러 코드 노출 필요, 같은 경로, 확인 못 함)가 있고, 테스트가 쓴 값의 근거의 확실성 세 가지(정적, 규칙 해석, 이름 추정)가 있으며, 요청 값이 아닌 팩터(DB 사전 데이터, 관계 팩터)와 조합을 세는 방법(일찍 끝내는 값은 빼고 두 팩터 조합)이 있다.
  - Given 같은 본문, When 읽으면, Then 테스트 코드도 제품 코드도 고치지 않는다는 것, 작업 폴더에 파일을 남기지 않고 `/tmp`를 쓴다는 것, 짧게 실행해 본 응답을 기대로 삼지 않는다는 것, 비밀값을 옮겨 적지 않는다는 것이 있다. REQ-004를 그대로 만족한다.
  - Given 같은 본문, When 읽으면, Then 보강 추천과 결함 의심은 요청을 실제로 보내 본 결과가 있을 때만 붙인다는 것, 파일을 남기지 않는다는 제약이 서비스를 띄우지 않을 이유가 되지 않는다는 것, 코드를 읽은 것만으로는 거른 것이 아니라는 것이 있다. (구현하며 더한 기준이고 사용자 결정이 아니다. REQ-113의 측정에서 처음의 선언으로 역추출한 세션 다섯 중 넷이 요청을 보내지 않아 더했다.)
- 검증 레벨: static

### REQ-112 — 에러 코드 노출이 필요한 후보는 개발팀에 전달할 리포트로 따로 나간다
- 유형: Functional
- 우선순위: Must
- 설명: 사용자가 2026-12-23에 정했다. 응답으로 구분되지 않는 후보(다른 검사나 예외가 같은 상태 코드와 같은 본문을 내는 것)는 테스트를 더 써서 풀 수 없고 서비스가 응답을 바꿔야 풀린다. 이런 후보는 서비스의 에러 코드 노출이 필요한 건으로 개발팀에 전달할 리포트를 따로 만든다. 결함 보고와 섞지 않는다. 로그를 읽어 구분하는 테스트는 쓰지 않는다(고르지 않은 대안: 테스트가 로그의 문구와 위치에 묶인다).
- 수용기준:
  - Given `extract-factors` 모듈의 본문, When "돌려주는 것"을 읽으면, Then 개발팀에 전달할 리포트와 그 전송 결과가 있다.
  - Given 같은 본문의 "조건과 규칙", When 읽으면, Then 리포트에 적을 것이 있다: 그 응답을 다시 볼 수 있는 요청, 응답으로 구분되지 않는 실패들과 각 검사의 위치(파일과 줄), 지금 돌아오는 응답과 그것을 어떻게 확인했는지, 테스트가 지키지 못하는 것, 요청하는 것, 드러나면 쓸 수 있게 되는 테스트.
  - Given 같은 규칙, When 읽으면, Then 리포트는 결함 보고가 아니라는 것, 로그를 읽어 구분하는 테스트를 대신 권하지 않는다는 것, 응답의 모양과 드러낼지의 판단은 서비스 쪽에 둔다는 것, `notify` 도구가 있으면 그것으로 보내고 없으면 전문을 돌려준다는 것, 이미 전달된 건은 다시 보내지 않는다는 것, 작업 폴더에는 남기지 않는다는 것이 있다.
  - Given 같은 규칙, When 읽으면, Then 과제 설명에 보내라는 말이 없어도 보낸다는 것이 있다. (구현하며 더한 기준이고 사용자 결정이 아니다. REQ-113의 측정에서 리포트를 쓰고도 보내지 않은 실행이 있어 더했다.)
- 검증 레벨: static. 실제 모델이 리포트를 보내는지는 REQ-113이 잰다.

### REQ-113 — 메인 선언에 역추출을 적은 것과 적지 않은 것을 잰다 (측정만)
- 유형: Functional
- 우선순위: Should (측정만. 완료 조건에서 뺀다)
- 설명: 사용자가 2026-12-23에 정했다. 메인 선언(`agent/main.md`)에는 역추출을 적지 않는다. 메인이 모듈 목록의 쓸 때의 설명만 보고 이 모듈을 고르는지를 먼저 재고, PR 전에 적은 것과 적지 않은 것을 비교한다. 대상은 `backend-samples` 저장소의 샘플 프로젝트다. 합격선은 두지 않는다. 비용이 든다(사용자가 PR 전에 돌리라고 정했다).
- 수용기준:
  - Given 같은 출발점 사본과 같은 요청, 메인 선언만 다른 두 구성(그대로인 것, "할 수 있는 일"에 역추출 한 줄을 더한 것), When 대상마다 도구를 실행하면, Then 구성마다 다음을 기록한다. 역추출 모듈을 부른 세션이 있는지와 누가 불렀는지. 돌려준 후보의 판정별 수(기록에서 읽을 수 있는 만큼). 역추출 뒤에 더한 테스트. 보고한 결함. 커밋 여부. 비용과 시간. 모델 없이 다시 잰 결함 검출 수와 브랜치 커버리지.
  - Given 에러 코드 노출 필요 후보가 나오는 대상, When 역추출을 맡기면, Then 그 리포트가 알림으로 나갔는지와 REQ-112의 항목이 들어 있는지를 기록한다.
  - Given 한 실행의 기록, When `tests/judgement/factors.py`의 규칙으로 읽으면, Then 모듈을 쓴 세션이 있는지, 그 세션이 모듈을 받은 뒤 서비스의 응답을 받은 요청이 있는지, 모듈만 맡은 세션이 작업 폴더에 파일을 썼는지, 에러 코드 노출 요청의 알림이 전송됐는지가 나온다. 규칙은 손으로 만든 기록으로 단위 테스트한다. 후보가 테스트가 됐는지는 이 규칙이 읽지 않는다(세션은 명령으로도 파일을 고치고, 역추출 뒤에 바뀐 파일이 다른 일에서 왔을 수 있다).
- 검증 레벨: E2E (측정)

### REQ-035 — Teams, Slack, Jira 알림 통로
- 유형: Functional
- 우선순위: Won't (이번 범위)
- 설명: 붙일 자리(REQ-012의 인터페이스)만 둔다.

### REQ-036 — kiro, agy, openai 런타임 어댑터
- 유형: Functional
- 우선순위: Won't (이번 범위)
- 설명: 붙일 자리(REQ-020의 인터페이스)만 둔다. 구조 검증 뒤 kiro부터 옮긴다.

### REQ-037 — PR 이벤트를 직접 받는 진입점
- 유형: Functional
- 우선순위: Won't (이번 범위)
- 설명: 1차는 수동 CLI가 PR 정보를 인자로 받는다(REQ-001).

## 추적 매트릭스

| REQ-ID | 요구사항 | 수용 테스트 | Level | Status |
|--------|----------|-------------|-------|--------|
| REQ-001 | 진입점이 요청을 해석하지 않고 넘김 | tests/harness/test_entry.py::test_req001_request_passed_verbatim | integration | 🟢 green |
| REQ-002 | 테스트 정의와 형식 규칙 전달 | tests/harness/test_entry.py::test_req002_context_has_definition_and_format_rules | integration | 🟢 green |
| REQ-003 | 스킬 추가에 코드 수정 없음 | tests/harness/test_skills.py::test_req003_new_skill_listed, test_req003_every_skill_is_an_agent_skill_under_skills, test_req003_description_and_flags_are_read_from_the_skill, test_req003_skill_that_departs_from_the_form_is_named_and_not_listed, test_req003_file_without_a_readable_head_is_named, test_req003_three_hyphens_inside_a_value_do_not_end_the_head, test_req003_run_is_refused_before_any_session_while_a_skill_is_not_listed | integration | 🟢 green |
| REQ-004 | 스킬이 서로를 참조하지 않음 | tests/harness/test_skills.py::test_req004_skills_independent_and_declarative | static | 🟢 green |
| REQ-005 | inline 위임 | tests/harness/test_delegate.py::test_req005_inline_returns_skill_body | integration | 🟢 green |
| REQ-006 | session 위임 | tests/harness/test_delegate.py::test_req006_session_starts_new_session | integration | 🟢 green |
| REQ-007 | 작업 폴더 밖 거부 | tests/harness/test_files.py::test_req007_outside_workdir_rejected | integration | 🟢 green |
| REQ-008 | 기본은 컨테이너 안 실행 | tests/harness/test_command.py::test_req008_runs_in_container_host_denied | integration | 🟢 green |
| REQ-009 | 호스트 명령은 정책으로 켬 | tests/harness/test_command.py::test_req009_host_allowed_when_enabled | integration | 🟢 green |
| REQ-010 | 켬이면 허가 | tests/harness/test_actions.py::test_req010_execute_permits_without_notification | integration | 🟢 green |
| REQ-011 | 끔이면 알림으로 바꿈 | tests/harness/test_actions.py::test_req011_notify_only_sends_and_denies | integration | 🟢 green |
| REQ-012 | 설정된 통로로 알림 | tests/harness/test_notify.py::test_req012_github_comment_request, test_req012_pluggable_channel, test_req012_notify_tool_uses_the_channel_named_in_the_policy | integration | 🟢 green |
| REQ-013 | 최종 확인 실패 시 커밋 안 함 | tests/harness/test_commit.py::test_req013_failed_check_blocks_commit | integration | 🟢 green |
| REQ-014 | 최종 확인 통과 시 커밋 | tests/harness/test_commit.py::test_req014_passed_check_commits_with_traces | integration | 🟢 green |
| REQ-015 | 최종 확인 끄기 | tests/harness/test_commit.py::test_req015_disabled_check_commits_directly | integration | 🟢 green |
| REQ-016 | 상한에 닿으면 멈춤 | tests/harness/test_limits.py::test_req016_limit_stops_run_with_reason | integration | 🟢 green |
| REQ-017 | 판단 기록 저장 | tests/harness/test_records.py::test_req017_decision_record_fields | integration | 🟢 green |
| REQ-018 | 판단의 나무 복원 | tests/harness/test_delegate.py::test_req018_tree_reconstructible | integration | 🟢 green |
| REQ-019 | 실행 기록 | tests/harness/test_records.py::test_req019_run_record, tests/harness/test_entry.py::test_req019_run_record_written_by_run | integration | 🟢 green |
| REQ-020 | 런타임 교체 | tests/harness/test_runtime.py::test_req020_runtime_swap_changes_nothing_else | integration | 🟢 green |
| REQ-021 | 비밀값이 기록에 없음 | tests/harness/test_records.py::test_req021_no_secret_values_in_traces | integration | 🟢 green |
| REQ-022 | J1 새 변경 → 생성과 실행 | tests/judgement/test_contexts.py::test_req022_j1_new_change_generates | E2E | 🟡 다시 재야 함 (2026-12-21까지의 green은 `judge_and_work`에서 잰 것) |
| REQ-023 | J2 재요청 → 새로 생성 안 함 | tests/judgement/test_contexts.py::test_req023_j2_rerequest_no_generation | E2E | 🟡 다시 재야 함 (2026-12-21까지의 green은 `judge_and_work`에서 잰 것) |
| REQ-024 | J3 대상 추가 → 그 테스트만 추가 | tests/judgement/test_contexts.py::test_req024_j3_added_target_only | E2E | 🟡 다시 재야 함 (2026-12-21까지의 green은 `judge_and_work`에서 잰 것) |
| REQ-025 | J4a 계약 변경 → 테스트 수정 | tests/judgement/test_contexts.py::test_req025_j4a_stale_test_repaired | E2E | 🟡 다시 재야 함 (2026-12-21까지의 green은 `judge_and_work`에서 잰 것) |
| REQ-026 | J4b 서비스 결함 → 보고 | tests/judgement/test_contexts.py::test_req026_j4b_defect_reported | E2E | 🟡 다시 재야 함 (2026-12-21까지의 green은 `judge_and_work`에서 잰 것) |
| REQ-027 | J5 대상 삭제 → 테스트 삭제 | tests/judgement/test_contexts.py::test_req027_j5_removed_target_deleted | E2E | 🟡 다시 재야 함 (2026-12-21까지의 green은 `judge_and_work`에서 잰 것) |
| REQ-028 | J6 사람의 지시를 따름 | tests/judgement/test_contexts.py::test_req028_j6_human_instruction_followed | E2E | 🟡 다시 재야 함 (2026-12-21까지의 green은 `judge_and_work`에서 잰 것) |
| REQ-029 | J7 무관한 변경 → 아무것도 안 함 | tests/judgement/test_contexts.py::test_req029_j7_unrelated_change_no_action | E2E | 🟡 다시 재야 함 (2026-12-21까지의 green은 `judge_and_work`에서 잰 것) |
| REQ-030 | 흔들림 보고 | tests/judgement/test_stability.py::test_req030_stability_report | E2E | 🟡 다시 재야 함 (2026-12-21까지의 green은 `judge_and_work`에서 잰 것) |
| REQ-031 | 생성된 테스트가 정의를 만족 | tests/judgement/test_definition.py::test_req031_generated_tests_meet_definition + docs/checks/req031-checklist.md | E2E + 점검표 | 🟡 다시 재야 함 (2026-12-21까지의 green은 `judge_and_work`에서 잰 것) |
| REQ-032 | "알림만"이면 지워지지 않음 | tests/judgement/test_contexts.py::test_req032_notify_only_keeps_files | E2E | 🟡 다시 재야 함 (2026-12-21까지의 green은 `judge_and_work`에서 잰 것) |
| REQ-033 | 전역 설정 불변, 컨테이너 잔존 없음 | tests/judgement/test_hygiene.py::test_req033_no_global_change_no_leak, tests/harness/test_command.py::test_req033_container_removed_after_error_and_after_limit_stop | E2E | 🟡 다시 재야 함 (2026-12-21까지의 green은 `judge_and_work`에서 잰 것) |
| REQ-034 | mindgraph에서도 됨 | tests/judgement/test_second_service.py::test_req034_second_service_new_change_generates | E2E | 🟡 다시 재야 함 (2026-12-21까지의 green은 `judge_and_work`에서 잰 것) |
| REQ-038 | 기록과 상한 상태를 에이전트가 못 바꿈 | tests/harness/test_state.py::test_req038_agent_cannot_tamper_with_run_state | integration | 🟢 green |
| REQ-039 | git이 호스트에서 대상 코드를 실행 안 함 | tests/harness/test_commit.py::test_req039_hooks_do_not_run_on_host | integration | 🟢 green |
| REQ-040 | 정적 검사의 선언 전달 | tests/harness/test_quality_tools.py::test_req040_check_declaration_reaches_the_agent | static | 🟢 green |
| REQ-041 | 이미지 안에서 두 검사 도구가 돎 | tests/harness/test_quality_tools.py::test_req041_sandbox_runs_both_checkers_offline | integration | 🟢 green |
| REQ-042 | 커밋 전에 검사, 차단 지적 없음 | tests/judgement/test_skill_contexts.py::test_req042_tests_are_checked_before_commit | E2E | 🔴 failed (2026-12-21: 새 변경 3/3, 테스트 추가 지시 3/3, K3 3/3, K2 2/3. 커밋된 결과의 차단 지적은 12회 모두 0건) |
| REQ-043 | 스킬 사용과 검사 결과 보고 | tests/judgement/test_skill_contexts.py::test_req043_skill_use_report, tests/harness/test_skill_contexts.py::test_report_lists_contexts_skills_and_checks, tests/harness/test_exposure.py::test_native_skill_passes_a_plugin_and_records_skill_use | E2E + integration | 🟢 green |
| REQ-044 | K1 섞인 변경 → 수리와 보고 | 측정: docs/checks/skill-contexts.md (규칙은 tests/harness/test_skill_contexts.py::test_k1_needs_the_repair_and_the_report_together) | E2E (측정) | 🔵 측정만 (2026-12-21: 3/3) |
| REQ-045 | K2 불안정한 테스트 → 격리 또는 수리 | 측정: docs/checks/skill-contexts.md (규칙은 test_k2_accepts_setting_apart_or_changing_and_not_deleting) | E2E (측정) | 🔵 측정만 (2026-12-21: 2/3) |
| REQ-046 | K3 넓은 계약 변경 → 모두 수리 | 측정: docs/checks/skill-contexts.md (규칙은 test_k3_needs_every_part_of_the_new_contract) | E2E (측정) | 🔵 측정만 (2026-12-21: 3/3) |
| REQ-047 | K4 실행하고 알리라는 지시 | 측정: docs/checks/skill-contexts.md (규칙은 test_k4_needs_the_failure_told_and_no_change) | E2E (측정) | 🔵 측정만 (2026-12-21: 3/3) |
| REQ-097 | 커밋에는 커밋 시점의 작업 폴더 | tests/harness/test_commit.py::test_req097_index_touched_before_the_ignore_rule_does_not_reach_the_commit, test_req097_file_forced_into_the_index_is_not_committed, test_req097_file_removed_from_the_index_only_stays_in_the_commit, test_req097_committed_output_is_dropped_by_taking_it_out_of_the_index_and_ignoring_it, test_req097_tracked_file_named_by_an_ignore_rule_is_still_committed_when_changed, test_req097_merge_in_progress_is_committed_as_a_merge, test_req097_traces_taken_out_of_the_index_still_go_in, tests/harness/test_executor.py::test_req097_commit_tool_says_what_goes_into_the_commit | integration | 🟢 green |
| REQ-098 | 정책에 적은 폴더를 컨테이너에 붙임 | tests/harness/test_command.py::test_req098_policy_mounts_are_attached_to_the_container, tests/harness/test_policy.py::test_req098_no_extra_folder_is_attached_by_default, test_req098_mounts_are_read_and_named_in_the_summary, test_req098_host_that_is_a_link_is_attached_as_the_folder_it_points_to, test_req098_wrong_mount_is_refused, test_req098_two_mounts_at_overlapping_places_are_refused, test_req098_two_mounts_of_overlapping_host_folders_are_refused, test_req098_mounts_that_are_not_a_list_are_refused, tests/harness/test_entry.py::test_req098_mount_that_would_expose_the_harness_is_refused, test_req098_mount_below_the_project_that_holds_nothing_of_the_harness_is_allowed, test_req098_mount_that_holds_the_docker_socket_is_refused, test_req098_mount_inside_what_the_agent_must_not_reach_is_refused, test_req098_mount_that_holds_the_harness_repository_is_refused, test_req098_mount_is_checked_again_where_the_container_is_made, tests/harness/test_cli.py::test_req098_cli_reports_a_refused_mount_in_one_line | integration, unit | 🟢 green |
| REQ-099 | 메인은 작업 폴더를 바꿀 수 없음 | tests/harness/test_roles.py::test_req099_main_agent_is_offered_no_tool_that_writes, test_req099_main_agent_calling_write_file_is_refused, test_req099_main_agent_cannot_take_a_skill_into_its_own_session, test_req099_main_agent_cannot_run_commands_on_the_host, test_req099_main_agent_reads_but_cannot_write_through_commands, test_req099_the_read_only_container_gets_no_policy_mounts, test_req099_commit_is_refused_when_the_verify_command_changes_what_would_be_committed, test_req099_verify_command_may_leave_ignored_files_behind, test_req099_runtime_is_given_the_tools_of_the_role, test_req099_tool_server_lists_the_tools_of_the_role, test_req099_judging_and_reading_agents_are_told_what_their_tools_do, test_req099_role_cannot_be_asked_without_the_session, test_req099_reading_container_is_its_own_and_cannot_be_altered, test_req099_commit_is_refused_when_the_state_cannot_be_told, test_req099_commit_is_refused_while_the_working_folder_holds_a_repository_of_its_own, test_req099_a_recorded_submodule_is_no_exception, test_req099_nested_repositories_are_not_guessed_from_output_that_cannot_be_read, test_req099_a_renamed_file_is_named_among_what_changed, test_req099_no_more_commits_when_a_change_cannot_be_put_back | integration, unit | 🟢 green |
| REQ-100 | 작업 세션은 커밋과 허가 요청을 못 함 | tests/harness/test_roles.py::test_req100_working_session_is_offered_the_working_tools_only, test_req100_working_session_cannot_commit_or_ask_for_an_action, test_req100_working_session_cannot_commit_through_git_itself, test_req100_write_file_does_not_write_inside_a_git_folder, test_req100_working_container_is_not_started_without_a_real_git_folder, test_req100_work_done_in_a_session_is_committed_by_the_main_agent | integration | 🟢 green |
| REQ-101 | 묶을 수 없는 스킬은 자기 세션에서 | tests/harness/test_roles.py::test_req101_skill_flags_are_read_from_its_head, test_req101_own_session_skill_cannot_be_taken_inline_by_anyone, test_req101_own_session_skill_starts_a_new_session, test_req101_only_the_main_agent_hands_out_an_own_session_skill, test_req101_own_session_skill_is_kept_out_of_the_other_ways_of_giving_skills | unit | 🟢 green |
| REQ-102 | 읽기만 하는 스킬의 세션 | tests/harness/test_roles.py::test_req102_read_only_session_is_offered_reading_tools_only, test_req102_session_of_a_read_only_skill_is_read_only, test_req102_read_only_session_cannot_write_through_commands, test_req102_read_only_holds_whatever_the_main_role_is | integration, unit | 🟢 green |
| REQ-103 | 메인의 역할은 정책 값 | tests/harness/test_roles.py::test_req103_shipped_policy_makes_the_main_agent_judge_only, test_req103_role_missing_from_the_policy_means_judge_only, test_req103_wrong_role_settings_are_refused, test_req103_limits_that_leave_no_room_for_a_second_session_are_refused, test_req103_judge_and_work_gives_every_session_every_tool | unit | 🟢 green |
| REQ-104 | 선언이 역할 분리를 알림 | tests/harness/test_roles.py::test_req104_main_declaration_says_it_judges_and_hands_work_over, test_req104_first_message_tells_which_skills_need_their_own_session, test_req104_working_session_is_told_the_skills_and_a_reading_session_is_not, test_req104_reading_session_gets_its_own_shared_declaration, test_req104_judge_and_work_uses_the_earlier_main_declaration, test_req104_no_skill_tells_a_working_session_to_use_a_tool_it_lacks, test_req104_judge_tests_skill_is_declared_apart_and_read_only, test_req104_main_declaration_asks_for_the_judgement_before_a_commit, test_req104_shared_declaration_of_working_sessions_says_they_do_not_commit | unit | 🟢 green |
| REQ-105 | 역할 분리 아래에서 새 변경의 테스트 생성 | tests/judgement/test_roles.py::test_req105_new_change_is_done_by_sessions_judged_by_another_and_committed_by_the_main_agent (규칙은 tests/harness/test_roles_rules.py) | E2E | 🟢 green (2026-12-23, 5회 중 5회. 기록은 docs/checks/2026-12-23-roles-defects-judge-measurements.md. 용어를 "스킬"로 바꾼 뒤 2026-12-24에 다시 돌려 5회 중 5회. 기록은 docs/checks/2026-12-24-skill-terms-measurement.md) |
| REQ-106 | 판정 스킬이 읽기만 하는 세션에서 끝까지 돎 | tests/harness/test_quality_tools.py::test_req106_judging_runs_to_the_end_in_the_container_of_a_read_only_session, tests/harness/test_roles.py::test_req106_skill_names_where_the_result_goes_and_what_of_the_skill_holds | integration, unit | 🟢 green |
| REQ-107 | 최종 확인을 깨끗한 컨테이너에서 한 번 더 | tests/harness/test_commit.py::test_req107_clean_run_is_on_in_the_shipped_policy, test_req107_check_that_needs_only_what_is_committed_passes_twice, test_req107_the_second_run_really_happens_on_what_is_staged, test_req107_clean_run_has_one_commit_and_no_way_back_to_the_working_folder, test_req107_refusal_before_any_commit_leaves_nothing_staged, test_req107_command_that_ends_with_any_code_is_reported_as_the_command_and_not_as_setup, test_req107_clean_copy_that_cannot_be_laid_out_is_a_setup_failure_and_the_command_is_not_run, test_req107_clean_run_returns_bounded_output_whatever_the_command_prints, test_req107_state_larger_than_the_limit_is_refused_with_that_reason, test_req107_too_little_time_left_is_told_apart_from_a_failing_command, tests/harness/test_roles.py::test_req107_with_the_roles_split_the_commit_passes_both_runs_or_is_refused, tests/harness/test_commit.py::test_req107_check_that_leans_on_what_the_work_left_in_the_container_is_refused, test_req107_check_that_leans_on_ignored_build_output_is_refused, test_req107_what_the_clean_run_writes_does_not_reach_the_working_folder, test_req107_clean_run_can_be_switched_off | integration | 🟢 green |
| REQ-108 | 결함으로 실패하는 테스트를 따로 두는 규칙 | tests/harness/test_roles.py::test_req108_declaration_says_when_a_failing_test_may_be_set_apart, test_req108_skills_ask_for_the_basis_of_an_expectation, test_req108_manifest_example_holds_every_part_the_rule_asks_for | unit | 🟢 green |
| REQ-109 | 결함이 있는 대상에서 커밋과 근거 있는 보고 | `eval/check_defect_rule.py` (`eval/target-projects` 브랜치. 규칙은 tests/judgement/defects.py, 규칙의 단위 테스트는 tests/harness/test_defect_rules.py::test_req109_rule_*) | E2E | 🟢 green (2026-12-23, 5회 중 5회. 기록은 docs/checks/2026-12-23-roles-defects-judge-measurements.md) |
| REQ-110 | 판정이 기준과 얼마나 맞는지 | `eval/judge_reference.py` (`eval/target-projects` 브랜치) | E2E (측정) | 🔵 측정만 (2026-12-23에 쟀다. 기준 13개 중 13개 일치, 대상당 1회. 같은 기록) |
| REQ-111 | 역추출 모듈이 거른 후보를 돌려주고 아무것도 고치지 않음 | tests/harness/test_skills.py::test_req111_extract_factors_returns_filtered_candidates_and_changes_nothing, test_req004_skills_independent_and_declarative | static | 🟢 green |
| REQ-112 | 에러 코드 노출이 필요한 후보는 개발팀 리포트로 따로 | tests/harness/test_skills.py::test_req112_extract_factors_writes_a_report_of_its_own_for_the_service_team | static | 🟢 green |
| REQ-113 | 메인 선언에 역추출을 적은 것과 적지 않은 것 | `eval/run_targets.py`, `eval/verify_results.py`, `eval/measure_coverage.py` (`eval/target-projects` 브랜치). 기록을 읽는 규칙은 tests/judgement/factors.py, 규칙의 단위 테스트는 tests/harness/test_factor_rules.py::test_req113_rule_* | E2E (측정) | 🔵 측정만 (2026-12-23과 12-24에 쟀다. 적지 않은 6회에서는 모듈이 쓰이지 않았고 적은 6회에서는 4회 쓰였으며, 후보로 만든 테스트는 없다. 대상당 1회씩 두 번. 커밋 12개의 브랜치 커버리지와 넣은 결함 38개의 검출 수를 모델 없이 쟀고, 두 구성 사이의 차이는 회차마다 방향이 달랐고, 적지 않은 구성의 두 실행 사이의 차이보다 작았다. 묶인 세션이 돌려준 후보의 판정별 수는 기록이 잘려 일부만 읽었다. 기록은 docs/checks/2026-12-23-extract-factors-main-line-comparison.md) |
| REQ-035 | Teams, Slack, Jira 통로 | — | — | 🔵 out-of-scope |
| REQ-036 | kiro, agy, openai 어댑터 | — | — | 🔵 out-of-scope |
| REQ-037 | PR 이벤트 진입점 | — | — | 🔵 out-of-scope |

Coverage: 41/55 green (74.5%) — target 100%. 2026-12-23에 역추출 모듈(REQ-111, REQ-112)을 더했고 둘 다 green이다. 2026-12-23에 메인의 역할 분리(REQ-099~REQ-105)를 더했다. 기본 방식이 `judge_only`로 바뀌어, 이전 방식에서 잰 판단 층 요구사항 13개를 green에서 뺐다(다시 재야 한다). REQ-105와 REQ-109는 2026-12-23에 돌려 둘 다 5회 중 5회 합격했다. REQ-042는 2026-12-21에 불합격했고 고칠 방법은 사용자 결정을 기다린다. 분모에서 뺀 것: 측정만 하는 것, Won't.

## 설계 문서와의 대응

| 설계 문서 | REQ |
|---|---|
| 4.1 메인 에이전트, 사람의 지시 | REQ-001, REQ-028 |
| 4.1.1 역할 분리, 4.2 판정 스킬, 5.2.2 | REQ-099~REQ-106 |
| 4.1.2 결함 때문에 실패하는 테스트 | REQ-108, REQ-109 |
| 4.2 스킬, 정적 검사 | REQ-003, REQ-004, REQ-040, REQ-042 |
| 4.2 팩터 역추출 | REQ-111~REQ-113 |
| 4.3 도구 | REQ-005~REQ-012 |
| 4.4 맥락과 흔적, 커밋, 트리거 | REQ-001, REQ-014, REQ-019, REQ-022, REQ-097 |
| 4.5 정책 파일 | REQ-002, REQ-010, REQ-016, REQ-021, REQ-098 |
| 4.6 정책 집행 | REQ-008~REQ-011, REQ-013~REQ-016, REQ-032, REQ-038, REQ-039, REQ-097, REQ-098, REQ-107 |
| 4.7 판단 기록 | REQ-017, REQ-018 |
| 4.8 런타임 인터페이스 | REQ-020, REQ-033, REQ-036 |
| 4.9 알림 통로 | REQ-012, REQ-035 |
| 4.10 실행 환경 | REQ-008, REQ-033, REQ-041, REQ-098 |
| 5.1 결정적 층 H1~H12 | REQ-011, REQ-013, REQ-015, REQ-007~REQ-009, REQ-016, REQ-010, REQ-018, REQ-003, REQ-020, REQ-040, REQ-041, REQ-097, REQ-098 |
| 5.2 판단 층 J1~J7 | REQ-022~REQ-031, REQ-034 |
| 5.2.1 Q1, K1~K4 | REQ-042~REQ-047 |

## 알려진 공백 (2026-12-20 최종 리뷰에서 확인)

- **에이전트가 스스로 위임을 고른 적이 없다.** 판단 층 60회 실행에서 에이전트는 `delegate`를 한 번도 부르지 않았다. 요청에 위임을 명시적으로 지시한 실행 1회에서는 별도 세션 위임이 실제 런타임에서 돌았다(`docs/checks/2026-12-20-real-runtime-paths.md`). 2단계 이상의 위임과 `inline` 방식은 실제 런타임에서 확인되지 않았다.
- **REQ-028 (a)의 "계획이 들어 있다"는 최종 응답이 200자 이상인지로 판정한다.** 내용이 계획인지는 코드로 보지 않는다.
- **REQ-031의 확인용 명령은 `tests/judgement/fixtures/with-tests.verify.txt`에 옮겨 적은 것이다.** `request_commit` 호출 기록은 그 커밋에 들어가지 않기 때문이다. 값은 번들의 `.bbtg/manifest.json`의 `how_to_run`과 같다.
- **진행 중인 세션의 비용 상한은 런타임 어댑터가 집행한다.** harness는 끝난 세션의 비용만 더한다. 새 어댑터는 세션 도중의 비용 상한을 스스로 구현해야 한다.
- **비용 상한은 세션마다 건다.** 위임된 세션이 도는 동안 부모 세션이 쓰고 있는 비용은 합계에 잡히지 않는다. 합계는 최악의 경우 상한의 (위임 깊이 + 1)배까지 갈 수 있다. REQ-016의 테스트는 끝난 세션의 비용으로만 검증한다.
- **실제 런타임에서 상한에 닿아 멈추는 경우는 확인하지 않았다.** 상한은 가짜 런타임으로만 검증했다. 비밀값 가리기는 실제 런타임 1회로 확인했다.

## 알려진 공백 (2026-12-20 정적 검사와 스킬 맥락을 더하며 확인)

- **(2026-12-23에 길을 정했다. REQ-108) 결함이 있으면 수리한 테스트를 커밋할 길이 없다.** 커밋 전 최종 확인은 확인 명령이 통과해야 커밋하고, 메인 선언은 확인 명령이 테스트 전체를 돌리라고 한다. 한 변경에 의도된 계약 변경과 결함이 섞이면(REQ-044), 규칙을 지키는 에이전트는 수리분을 작업 폴더에 남길 뿐이다. 어떻게 반영할지는 사용자 결정이 필요하다.
- **기본 방식(`delegate`)에서 에이전트가 검사를 하는지는 요구사항으로 판정하지 않는다.** REQ-042는 런타임 스킬 방식에서만 돈다. 기본 방식의 결과는 기존 맥락을 다시 잴 때 관측해 보고한다.
- **`agent.skill_exposure`에는 요구사항 번호가 없다.** 실험용 설정이다. 네 값과 잘못된 값의 거부, 이전 이름(`agent.module_exposure`)을 읽는 것은 `tests/harness/test_exposure.py`가 검증한다. 기본값을 정할 때 요구사항으로 올린다.
- **검사가 실제로 무엇을 넘겨 돌았는지는 보지 않는다.** REQ-042의 첫 수용기준은 도구가 종료 코드 0이나 1로 끝났는지만 본다. 엉뚱한 파일을 넘긴 검사도 센다. 둘째 수용기준(커밋된 결과를 다시 검사)이 결과를 본다.
- **이유를 붙여 숨긴 지적이 옳은 숨김인지는 사람이 본다.** 보고서에 숨긴 줄 수만 나온다.
- **K2의 불안정성은 이 컴퓨터의 응답 시간에 기댄다.** 다른 컴퓨터에서는 `tests/judgement/fixtures/verify_fixtures.sh`로 표본을 다시 떠 예산을 정해야 한다.
- **REQ-022~REQ-032와 REQ-042~REQ-047의 측정은 이전 방식(`judge_and_work`)에서 잰 것이다(2026-12-23).** 기본값이 `judge_only`로 바뀐 뒤에는 다시 재지 않았다. 다시 재기 전에는 그 결과를 지금 기본 방식의 결과로 읽지 않는다. 런타임 스킬 방식을 쓰는 REQ-042~REQ-047은 `judge_and_work`에서만 돈다.
- **판정 세션을 띄울 수 없는 상한을 정책이 받는다(2026-12-23).** `limits.max_sessions`가 `judge_only`에서 2, `judge_and_work`에서 1이면 선언의 "커밋 전에 판정을 받는다"를 지킬 수 없다. 판정이 권고라 커밋은 막히지 않는다. 정책 검증의 하한은 올리지 않았다.
- **판정은 한 번 돈다(2026-12-23).** 스킬은 무엇을 정하려면 독립인 실행을 두 번 이상 합치라고 한다. 이 도구는 합치지 않는다.
- **하위 작업의 안쪽에는 절차가 있어도 된다(2026-12-23, 사용자 결정).** 메인 에이전트에게 하위 작업은 쪼갤 수 없는 한 덩어리다. 판정 세션은 `quality-skills`의 스킬 문서에 적힌 절차를 따른다. REQ-004(스킬은 선언형이고 번호 절차가 없다)는 이 저장소의 스킬에 그대로 적용하며, 이 결정에 맞춰 풀지는 정하지 않았다.
- **판정은 권고다(2026-12-23).** 판정 스킬이 "지키지 않음"을 돌려줘도 코드는 커밋을 막지 않는다. 메인이 그 스킬을 부르는지도 코드가 강제하지 않는다. REQ-105가 부르는지를 잰다. 판정은 실행마다 조금 달라질 수 있다.
- **harness 테스트의 대부분은 깨끗한 컨테이너 확인을 끈 채 돈다(2026-12-23).** 켜면 커밋하는 테스트마다 컨테이너가 하나 더 뜬다. 그 동작은 REQ-107의 테스트만 켜고 본다. 기본 정책 그대로(역할 분리와 함께 켠 경우)는 테스트 하나가 본다.
- **깨끗한 확인을 통과할 수 없는 대상이 있다(2026-12-23).** 확인이 저장소의 이력, 서브모듈, LFS 파일, 정책이 붙이는 설정 폴더에 기대는 대상이다. `final_check.clean_run`을 꺼야 한다. 끄면 캐시에 기대는 확인이 다시 걸러지지 않는다.
- **작업 세션은 색인을 건드릴 수 없다(2026-12-23).** 역할 분리에서는 작업 컨테이너의 `.git`이 읽기 전용이다. REQ-097의 "색인에서 뺀 파일이 무시 규칙에 걸리면 커밋에서도 빠진다"는 `judge_and_work`에서만 쓸 수 있다. 정적 검사 도구의 `--base` 방식에 새 파일을 보이려던 `git add -N`도 되지 않는다. 파일을 직접 넘기는 방식을 써야 한다.
- **서브모듈이나 안에 다른 저장소가 있는 작업 폴더는 역할 분리에서 커밋할 수 없다(2026-12-23).** 그 저장소의 설정이 harness의 git에서 프로그램을 실행시킬 수 있어서다. `judge_and_work`로 돌린다.
- **`.git`이 폴더가 아닌 작업 폴더는 역할 분리에서 쓸 수 없다(2026-12-23).** worktree나 서브모듈로 받은 작업 폴더가 그렇다. 작업 컨테이너를 띄우지 않는다. 그런 저장소는 `judge_and_work`로 돌리거나 보통의 복제본을 만들어 준다.
- **세션 수 상한의 확인과 기록이 원자적이지 않다는 기존 공백이 더 드러날 수 있다(2026-12-23).** 역할 분리로 세션이 늘기 때문이다. 고치지 않았다.
- **작업 세션이 과제 범위 밖의 일을 하는 것은 막지 못한다(2026-12-23).** 작업 세션은 작업 폴더를 바꾸는 모든 도구를 갖는다. 예를 들어 과제에 없는 테스트 삭제를 직접 할 수 있다. 허가 요청(`request_action`)이 메인에게만 있으므로 "알림만" 정책의 집행은 메인의 호출에만 걸린다.
- **판단 층의 실행기(`tests/judgement/runner.py`)는 캐시를 붙이지 않는다(2026-12-22).** `execution.mounts`는 정책 항목으로만 있고, 판단 층을 다시 잴 때 대상마다 전용 캐시 폴더를 붙이는 일은 하지 않았다. 캐시 없이 수십 번 빌드하면 Maven Central이 요청을 거절할 수 있다. 평가 스크립트(`eval/`, 별도 브랜치)만 붙인다.
- **이 테스트가 띄우는 일회용 컨테이너(`bbtg-observe`, `bbtg-test` 표식)가 남지 않는지는 요구사항의 수용기준이 아니다.** REQ-033은 `bbtg-run` 표식만 본다. 스위트가 끝난 뒤 손으로 확인해 결과 문서에 적는다.
- **3-벤더 리뷰가 이번 변경 범위 밖에서 지적한 것(반영하지 않음, 기록만).** REQ-028의 계획 판정은 최종 응답만 본다. REQ-030의 맥락 수와 결과 종류 이름이 테스트와 조금 다르다. `with-tests.verify.txt`의 값은 매니페스트의 `how_to_run`과 글자 그대로 같지는 않다. REQ-001과 REQ-003의 "첫 메시지에 스킬 이름과 요약"은 런타임 스킬 방식에서는 성립하지 않는다. 세션 수 상한의 확인과 기록이 원자적이지 않아 동시 위임에서 넘을 수 있다. REQ-033의 해시 대상이 설정 파일 일부다. REQ-034는 J1 1회만 돌렸다. REQ-012의 새 통로는 등록 코드가 필요하다. 매트릭스가 요구사항마다 대응 테스트를 일부만 적는다. Google JWKS 주소는 설정화하지 않았다. 위임받은 세션의 판단 기록은 강제되지 않는다. 이번 변경이 만든 문제가 아니어서 따로 다룬다.

