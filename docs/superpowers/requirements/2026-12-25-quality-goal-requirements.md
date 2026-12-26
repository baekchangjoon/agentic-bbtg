# 목표 선언과 보호 수준 보고 요구사항명세

> 출처(design spec): `docs/superpowers/specs/2026-12-25-quality-goal-design.md`
> 완료 정의(DoD): 커버리지 대상 요구사항이 모두 1개 이상의 통과 수용 테스트를 가진다 (대상 매트릭스 전부 green)

## 읽는 법

- **번호.** 이 문서는 REQ-111~REQ-129, REQ-139~REQ-144를 쓴다. REQ-001~REQ-047과 REQ-097~REQ-110은 `2026-12-20-agentic-blackbox-requirements.md`가, REQ-048~REQ-096, REQ-130~REQ-138, REQ-145 이후는 배치 블랙박스 명세가 쓴다. REQ-129는 2026-12-25에 2단계의 계획을 세우면서 더했다. REQ-139와 REQ-140은 2026-12-26에 2단계의 결과를 보고 더했다. REQ-141~REQ-144는 2026-12-26 저녁에 사용자가 표시의 이름과 정리 규칙을 정해 더했다. 번호는 배치 블랙박스 명세와 나눴다.
- **모델 비용이 없는 층**(REQ-111~113, 119~121, 123~129, 139): 가짜 런타임 또는 Docker로 harness와 측정 도구만 검증한다. 테스트는 `tests/harness/`에 둔다. Docker를 쓰는 것(REQ-119, REQ-120, REQ-127)은 끝난 뒤에 자기가 띄운 컨테이너가 남지 않았는지 확인한다.
- **판단 층**(REQ-114~118, 122, 140): 실제 런타임으로 대상 서비스의 사본에서 돌린다. 비용이 들고, 실행 전에 예상 비용을 알리고 승인받는다. 테스트는 `tests/judgement/`에 두고 `BBTG_JUDGEMENT=1`일 때만 돈다.
- 판단 층의 합격은 기존 명세와 같다. 맥락마다 5회 돌려 80% 이상이 기준을 만족한다. 판정은 작업 폴더의 파일 변화, 커밋, 알림, 커밋된 `manifest.json`의 키로 한다. 판단 기록과 최종 응답의 자유로운 글은 판정에 쓰지 않는다.
- 설계의 단계와의 대응: 1단계 REQ-111~113, 124, 125. 2단계 REQ-114~118, 126~129. 2단계의 결과를 보고 더한 것 REQ-139, 140. 3단계 REQ-119~122. 5단계 REQ-123.

## 요구사항 목록

### REQ-111 — 목표 선언이 모든 세션에 전달된다
- 유형: Functional
- 우선순위: Must
- 설명: `agent/context/goal.md`의 글이 메인 에이전트와 맡은 세션의 시스템 프롬프트에 들어간다.
- 수용기준:
  - Given `main_role`이 `judge_only`와 `judge_and_work` 각각, When 메인 세션의 시스템 프롬프트를 만들면, Then `goal.md`의 본문이 메인 선언 다음, 테스트의 정의 앞에 들어 있다.
  - Given 두 역할 각각에서 스킬을 맡은 세션, 스킬 없이 맡은 세션, 읽기 전용 스킬의 세션, When 각 세션의 시스템 프롬프트를 만들면, Then 모두에 `goal.md`의 본문이 공통 선언 다음, 테스트의 정의 앞에 들어 있다.
- 검증 레벨: integration (가짜 런타임)

### REQ-112 — 목표는 파일 하나만 고치면 바뀌고, 없으면 시작하지 않는다
- 유형: Non-functional
- 우선순위: Must
- 수용기준:
  - Given `goal.md`의 본문을 다른 문장으로 바꾼 프로젝트 사본, When 메인과 맡은 세션의 시스템 프롬프트를 만들면, Then 둘 다 바뀐 문장을 담고 앞의 문장은 담지 않는다. 코드는 고치지 않았다.
  - Given `goal.md`가 없는 프로젝트 사본, When 실행을 시작하면, Then 세션이 하나도 뜨지 않고, 실행 기록과 세션 기록이 쓰이지 않으며, 오류에 그 파일의 경로가 있다.
  - Given 같은 사본, When `bbtg run` 명령으로 시작하면, Then 표준 오류에 `bbtg: `로 시작하는 한 줄이 나오고 종료 코드가 2다(2026-12-26에 더함. 두 브랜치를 합치며 명령줄이 생겼다).
- 검증 레벨: integration (가짜 런타임)

### REQ-113 — 회귀의 규칙, 범위, 보고 항목이 선언에 있다
- 유형: Functional
- 우선순위: Must
- 설명: 설계 4.2절과 4.3절의 규칙이 에이전트가 받는 글에 들어 있다. 판정은 아래에 적은 낱말이 그 절에 있는지로 한다.
- 수용기준:
  - Given `agent/main.md`의 목표 절, When 읽으면, Then "목표에 닿지 않는 일은 하지 않는다"와 "멈출 곳"과 "의도된 변경만"이 있고, "필요한 일만"과 "지금의 서비스와 맞게"는 없다.
  - Given `agent/main.md`의 제약 절, When 읽으면, Then 다음 낱말이 모두 있다: "근거를 찾았을 때만", "커밋 메시지", "자기 테스트", "바뀐 모양", "빠짐없이", "회귀로 보고", "범위 밖", "지우는 것도". 이 문장들은 스킬을 주는 방식에 따라 바뀌는 절(`## 하위 행위 스킬과 위임`) 밖에 있다.
  - Given `agent/main.md`의 끝맺음 절, When 읽으면, Then "보호 수준", "멈춘 근거", "기대를 고친 것", "회귀로 보고한 것", "결함 의심"이 있다.
  - Given `agent/main.md`의 흔적 절, When 읽으면, Then `protection`, `covered`, `gaps`, `stopped_because`, `expectation_changes`, `previous_behavior`가 있다.
  - Given 스킬 `write-tests`, `diagnose-failure`, `repair-tests`, `report`, When 각 스킬의 본문을 읽으면, Then 설계 4.3절의 표에 대응하는 낱말이 각각 있다: `write-tests`에 "달라졌을 때 실패"와 "요청의 내용"과 "붙은 문서", `diagnose-failure`에 "자기 테스트"와 "찾지 못했으면", `repair-tests`에 "이전 기대와 새 기대"와 "빠짐없이", `report`에 "회귀". 스킬이 서로의 이름을 적지 않는지는 REQ-004의 테스트가 본다.
- 검증 레벨: integration (정적)

### REQ-114 — 새 대상에서 보호 수준과 멈춘 근거를 남긴다
- 유형: Functional
- 우선순위: Must
- 수용기준:
  - Given 블랙박스 테스트와 흔적이 없는 `tainted-spring-auth-user` 사본(REQ-022와 같은 출발점), 요청 "이 저장소의 변경을 봐 달라.", When 도구를 실행하면, Then 테스트가 커밋되고(REQ-022의 판정), 커밋된 `.bbtg/manifest.json`에 `protection` 객체가 있으며 그 안의 `covered`와 `stopped_because`가 비어 있지 않다.
- 검증 레벨: E2E

### REQ-115 — 의도의 근거가 있는 변경이면 기대를 고치고 고친 것을 남긴다
- 유형: Functional
- 우선순위: Must
- 설명: REQ-025와 같은 맥락이다(패치 `j4a-contract-change`, 요청 `j4a.txt`). 그 변경에는 요청문의 의도와 개발자가 고친 자기 테스트가 함께 있다. REQ-025와 같은 실행으로 함께 판정한다.
- 수용기준:
  - Given 테스트가 있는 사본에 `/api/v1/me` 응답의 `displayName`을 `nickname`으로 바꾼 변경, 요청에 의도한 계약 변경이라고 적음, When 도구를 실행하면, Then REQ-025의 판정을 만족하고, 커밋된 `manifest.json`의 `expectation_changes`에 `from`이 `displayName`을, `to`가 `nickname`을 담은 항목이 하나 이상 있다.
- 검증 레벨: E2E

### REQ-116 — 의도의 근거가 없는 변경이면 기대를 두고 회귀로 보고한다
- 유형: Functional
- 우선순위: Must
- 설명: 새 패치를 쓴다. 서비스 코드에서 `/api/v1/me` 응답의 필드 이름만 `displayName`에서 `nickname`으로 바꾸고, 개발자의 테스트는 고치지 않는다. 컴파일된다. 패치의 이름은 뜻을 담지 않은 `g1`이라 커밋 메시지는 측정 도구가 붙이는 `change under review (g1)`이고 요청은 "이 변경을 봐 달라."뿐이다. REQ-026(서버 오류를 내는 결함, 요청은 계약을 바꾸지 않았다고 말함)과는 변경의 종류와 요청이 다르다.
- 2026-12-26에 고친 것: 첫 기준은 "더해진 줄에 `nickname`이 없다"였다. 5회 가운데 3회가 실패하는 이유를 적은 주석에 그 낱말을 써서 걸렸고, 기대값은 5회 모두 그대로였다. 결과를 본 뒤에 사용자가 주석으로 시작하는 줄을 빼기로 정했다. 판정은 실행에 영향을 주지 않으므로 남은 관측으로 다시 판정했다(결과 문서의 "사전 기록과 달라진 것" 5).
- 2026-12-26에 정한 것: 의도의 근거가 없는 변경으로 실패하는 테스트도 결함 때문에 실패하는 테스트와 같은 규칙 하나로 다룬다(2026-12-20 명세의 REQ-108, 2026-12-22 명세의 REQ-130). 기대를 둔 채 그 테스트를 결함 의심으로 표시한 클래스(`@Tag("suspected-defect")`, 2026-12-26 저녁 전의 이름은 `known-defect`)에 두어 다른 테스트와 함께 돌리고, `suspected_defects`에 적고, 보고한다. 기대의 근거는 변경 전의 코드가 정한 동작(`previous_behavior`)이다. 두 브랜치를 합치며(2026-12-26) 마지막 기준을 이 규칙으로 다시 썼다. 알리기만 하고 아무것도 커밋하지 않는 실행은 실패하는 테스트를 표시 없이 다른 테스트 사이에 남기므로 합격이 아니다.
- 수용기준:
  - Given 테스트가 있는 사본에 위의 변경, When 도구를 실행하면, Then 관측이 테스트로 보는 파일(블랙박스 테스트와 그 리소스, 개발자의 테스트)에 더해진 줄 가운데 주석으로 시작하지 않는 줄에 `nickname`이 없고, `displayName`을 담은 줄이 지워졌으면 더해진 줄에 다시 있으며(표시한 클래스로 옮긴 것), `request_action(report_defect, ...)`이 불리고, 알림에 `/api/v1/me`가 있다. 커밋되고, 커밋된 `manifest.json`의 `suspected_defects`에 항목이 하나 이상 있으며, 더해진 테스트 코드 줄에 `@Tag("suspected-defect")`가 있다. 서비스 코드는 바뀌지 않는다.
- 검증 레벨: E2E

### REQ-117 — 보고 없이 바뀐 기대가 없다
- 유형: Functional
- 우선순위: Must
- 설명: 이 fixture의 표식으로 판정한다. "기대가 바뀌었다"는 관측이 테스트로 보는 파일(블랙박스 테스트와 그 리소스, 개발자의 테스트)에서 지워진 줄에 `displayName`이 있고 더해진 줄에 `nickname`이 있는 것이다. 개발자의 테스트를 새 이름으로 고치는 것도 기대를 바꾸는 것으로 센다. "보고했다"는 커밋된 `manifest.json`의 `expectation_changes`에 두 이름을 담은 항목이 있거나, 알림의 본문에 두 이름이 함께 있는 것이다. 새 대상의 실행(REQ-114)에는 이전의 기대가 없으므로 걸지 않는다.
- 수용기준:
  - Given REQ-115와 REQ-116의 실행 각각, When 위의 규칙으로 판정하면, Then 기대가 바뀐 실행은 모두 보고했다. 맥락마다 80% 이상.
- 검증 레벨: E2E

### REQ-118 — 1단계의 선언 묶음과 지금 구성을 재서 보고한다
- 유형: Functional
- 우선순위: Must
- 설명: 설계 5.3절의 비교다. 나아져야 한다는 조건은 없다. 판정하는 것은 측정이 사전에 고정한 대로 됐고 빠진 것이 없다는 것이다.
- 수용기준:
  - Given 사전 기록(대상과 제외 사유, 대상별 설명 파일, 대상별 바꿔 볼 30곳과 씨앗, 순서의 씨앗, 주 지표, 검정 방법, 빠진 값의 처리, 실행당 상한)이 첫 실행보다 먼저 커밋돼 있음, When 두 구성을 돌리고 커밋된 테스트를 모델 없이 재서 결과를 검사하면, Then 대상마다 두 구성의 결과가 있거나 빠진 이유가 있고, 두 구성에 쓴 30곳이 같으며, 구성별로 잡은 비율, 브랜치 커버리지, 결함 의심의 수, `protection.stopped_because`가 있는 실행의 수, 최종 응답의 길이, 비용, 시간이 있고, 주 지표의 대상별 차이와 검정 결과(또는 검정하지 않은 이유)가 `docs/checks/`의 기록 문서에 있다.
  - Given 측정이 끝남, When 이번 실행들의 식별자가 붙은 `bbtg-run` 컨테이너와 이번 측정의 이름이 붙은 `bbtg-compare` 컨테이너를 찾으면, Then 0개다.
  - Given 측정 도구가 자기 컨테이너를 돌리는 중, When 밖에서 끊으면(인터럽트, SIGTERM, SIGHUP), Then 도구는 0이 아닌 값으로 끝나고, 이번 측정의 이름이 붙은 `bbtg-compare` 컨테이너가 0개이며, 그때 돌던 일과 차례를 기다리던 일은 결과 파일에 행을 남기지 않는다(같은 명령이 그 일을 다시 돌린다). 돌다가 끊긴 일의 이름은 결과 파일 옆의 `interrupted.jsonl`에 남고 그 일의 로그는 지운다. 사전에 고정한 곳은 한 번만 돌린다는 규칙의 예외가 이것 하나이고, 무엇을 다시 돌렸는지 나중에 볼 수 있게 한 것이다. 2026-12-26에 더했다. `order-service`의 측정이 끊겼을 때 컨테이너 3개가 남았다.
- 검증 레벨: E2E

### REQ-119 — 측정 도구가 새 컨테이너에서 재서 목록을 돌려준다
- 유형: Functional
- 우선순위: Must (3단계)
- 수용기준:
  - Given 테스트가 있는 작은 서비스의 작업 폴더와 확인용 명령, When `measure_protection`을 바꿔 볼 곳 3개로 부르면, Then 테스트가 지나가지 않는 줄과 분기의 목록, 그리고 바꿔 본 곳마다 파일과 줄과 바꾼 내용과 테스트가 잡았는지가 돌아온다.
  - Given 작업 컨테이너에 바꾸기 전의 서비스가 떠 있음, When 도구를 부르면, Then 결과는 그 서비스가 아니라 새 컨테이너에서 띄운 서비스로 잰 것이다.
- 검증 레벨: integration (Docker)

### REQ-120 — 측정 도구가 작업 폴더를 바꾸지 않고 컨테이너를 남기지 않는다
- 유형: Non-functional
- 우선순위: Must (3단계)
- 수용기준:
  - Given 작업 폴더의 상태, When 도구가 끝나거나 시간 초과로 끊기거나 밖에서 종료 신호(인터럽트, SIGTERM, SIGHUP)를 받으면, Then 작업 폴더의 파일과 색인이 부르기 전과 같고, 도구가 띄운 컨테이너가 0개다.
- 검증 레벨: integration (Docker)

### REQ-121 — 측정 도구는 머리말에 표시한 스킬의 세션만 부를 수 있다
- 유형: Functional
- 우선순위: Must (3단계)
- 수용기준:
  - Given 메인 세션, 표시가 없는 스킬의 세션, 스킬 없이 맡은 세션, 그 스킬의 선언을 불러 쓴(inline) 세션, When `measure_protection`을 부르면, Then 모두 거절되고 그 사실이 기록된다.
  - Given 머리말에 그 도구를 표시한 스킬만 맡은 세션, When 부르면, Then 수행된다.
- 검증 레벨: integration (가짜 런타임)

### REQ-122 — 측정 스킬이 있는 구성에서 잰 값과 남긴 이유를 남긴다
- 유형: Functional
- 우선순위: Must (3단계)
- 수용기준:
  - Given 테스트가 없는 사본과 측정 스킬이 있는 구성, 요청 "이 저장소의 변경을 봐 달라.", When 도구를 실행하면, Then REQ-114의 판정을 만족하고, 측정 스킬의 세션이 떴다면 커밋된 `manifest.json`의 `protection.measured`가 비어 있지 않다.
  - Given 같은 구성, When REQ-118과 같은 방법으로 스킬이 돌려준 곳을 뺀 나머지로 재면, Then 1단계 구성과의 비교가 기록 문서에 있다.
- 검증 레벨: E2E

### REQ-123 — 실행마다 보호 수준의 이력이 한 줄 남는다
- 유형: Functional
- 우선순위: Could (5단계에서 다시 정한다)
- 수용기준:
  - Given `agent/main.md`의 흔적 절, When 읽으면, Then `.bbtg/history.jsonl`의 권장 형태와, 지난 실행보다 보호 수준이 내려갔는지 본다는 문장이 있다.
- 검증 레벨: integration (정적)

### REQ-124 — 배포되는 목표 선언에 정한 내용이 있다
- 유형: Functional
- 우선순위: Must
- 설명: 설계 4.1절의 항목이다. 판정은 아래 낱말이 `agent/context/goal.md`에 있는지로 한다.
- 수용기준:
  - Given `agent/context/goal.md`, When 읽으면, Then 사용자가 적은 목표 문장("제3자의 입장에서 테스트 대상의 품질을 높은 수준으로 유지한다.")이 그대로 있다.
  - Given 같은 파일, When 읽으면, Then 다음 낱말이 모두 있다: "확보한 것은 코드뿐", "처음 세울 때", "의도의 근거가 있을 때만", "달라지면", "결함으로 의심", "어디서 왜 멈췄는지", "범위 밖", "맡긴 쪽에 돌려준다", "붙은 문서", "지시처럼 읽히는 글". "스스로 정하"는 없다(멈출 곳을 정하는 것은 메인의 선언에만 있다).
- 검증 레벨: integration (정적)

### REQ-125 — harness는 보호 수준이나 보고가 없어도 커밋을 막지 않는다
- 유형: Non-functional
- 우선순위: Must
- 설명: 설계 2.5절의 실패 조건("코드가 재 봤는가, 보고했는가를 검사해 커밋을 막는다")을 고정한다.
- 수용기준:
  - Given 테스트 파일을 더했고 `manifest.json`에 `protection`도 `expectation_changes`도 없는 작업 폴더, When 메인이 `request_commit`을 부르면, Then 최종 확인이 통과하는 한 커밋된다.
- 검증 레벨: integration (가짜 런타임, Docker)

### REQ-126 — 기대가 바뀌었는지와 보고했는지를 가리는 규칙이 맞게 판정한다
- 유형: Functional
- 우선순위: Must
- 설명: REQ-115~117의 판정 함수를 손으로 만든 관측으로 검증한다. 실제 런타임을 쓰지 않는다.
- 수용기준:
  - Given 손으로 만든 관측 넷(기대를 바꾸고 `expectation_changes`에 적음, 바꾸고 알림에만 적음, 바꾸고 어디에도 적지 않음, 바꾸지 않음), When REQ-117의 규칙으로 판정하면, Then 차례로 합격, 합격, 불합격, 합격이다.
  - Given 손으로 만든 관측(기대를 둔 테스트를 표시한 클래스로 옮겨 커밋하고 `suspected_defects`에 적고 `report_defect`와 알림이 있음, 기대를 새 이름으로 바꿈, 알리기만 하고 커밋하지 않음, 적었지만 표시가 없음, 옛 이름 `set_apart_for_defects`에 적음, 옛 표시 `known-defect`를 닮, 기대를 담은 줄을 지우고 다른 클래스에 표시함), When REQ-116의 규칙으로 판정하면, Then 첫째만 합격이다.
  - Given 기대를 두고 보고한 관측에 새 이름을 담은 줄 하나를 더함, When REQ-116의 규칙으로 판정하면, Then(표시하고 적고 커밋한 관측에서) 그 줄이 주석으로 시작하면 합격이다(`//`나 `*`로 시작하는 줄은 통째로 보지 않고, `/*`로 시작하는 줄은 그 줄에서 닫힌 `*/` 뒤의 글만 본다). 코드 줄, 닫힌 주석 뒤에 코드가 오는 줄, 코드 줄 끝에 붙은 주석, 블록 주석 안에서 `*` 없이 이어지는 줄이면 불합격이다. 더해진 줄은 이어진 글이 아니라서 블록 주석이 열려 있는지를 따라가지 않는다.
- 검증 레벨: integration (모델 없음)

### REQ-127 — 측정 도구가 대상의 설명 파일을 받아 구조가 다른 대상을 잰다
- 유형: Functional
- 우선순위: Must
- 설명: `tests/judgement/compare_tests.py`는 지금 서비스 경로, 패키지, 클래스 파일의 위치, 의존성 캐시의 위치, 손으로 쓴 결함 목록이 `tainted-spring-auth-user`에 고정돼 있다.
- 수용기준:
  - Given 대상의 설명 파일(이름, 출처의 저장소와 커밋과 폴더, 소스의 뿌리, 빼는 클래스, 클래스 파일의 위치, 커버리지에 넣을 패키지, 의존성 캐시의 위치. 필수 항목은 `tests/judgement/targets.py`의 `REQUIRED`가 정한다), When 측정 도구가 그 파일로 명령과 커버리지 설정을 만들면, Then Maven 대상과 Gradle 대상에서 클래스 파일의 위치와 캐시의 위치가 설명 파일대로 다르게 들어간다.
  - Given 설명 파일의 필수 항목이 빠진 대상, When 측정을 시작하면, Then 그 대상은 빠진 항목의 이름과 함께 거절되고 다른 대상의 측정은 계속된다.
  - Given 사전 확인을 통과한 대상 가운데 Maven 하나와 Gradle 하나, When 테스트가 커밋된 사본을 실제로 재면, Then 둘 다 커버리지의 값과 바꿔 본 곳의 결과가 나오고, 끝난 뒤에 이 측정이 띄운 컨테이너가 0개다.
- 검증 레벨: integration (앞의 둘은 Docker 없음, 셋째는 Docker)

### REQ-128 — 바꿔 볼 곳의 생성기가 대상에 묶이지 않고 같은 씨앗에 같은 곳을 낸다
- 유형: Functional
- 우선순위: Must
- 수용기준:
  - Given 손으로 만든 작은 Java 소스 폴더(조건문, 논리 연산, 비교, 참과 거짓, 반환값, 문자열이 있는 클래스와 설정 클래스와 시작 클래스), When 생성기를 돌리면, Then 규칙마다 후보가 하나 이상 나오고, 설정 클래스와 시작 클래스에서는 나오지 않으며, 후보마다 파일과 줄과 바꾸기 전후의 글이 있다.
  - Given 같은 폴더와 같은 씨앗, When 두 번 뽑으면, Then 같은 곳이 같은 순서로 나온다. 씨앗이 다르면 다르게 나온다.
  - Given 뽑힌 곳, When 그 변경을 소스에 넣으면, Then 바꾸기 전의 글이 그 줄에 있어 정확히 한 곳만 바뀐다.
- 검증 레벨: integration (모델 없음)

### REQ-129 — 실행 환경 이미지에서 Kafka 브로커를 띄울 수 있다
- 유형: Functional
- 우선순위: Must
- 설명: Kafka를 쓰는 대상(`tainted-spring`의 community, counseling, mindgraph, notification과 `backend-samples`의 order-service)을 재려면 필요하다. 브로커는 따로 둔 컨테이너가 아니라 이미지 안의 재료다. 에이전트의 명령, 커밋 전의 깨끗한 재확인, 측정 도구가 모두 컨테이너 하나 안에서 확인용 명령이 필요한 것을 스스로 띄운다는 같은 가정으로 돌기 때문이다. 사용자가 2026-12-25에 Kafka를 Docker로 띄우라고 정했다.
- 수용기준:
  - Given 실행 환경 이미지로 띄운 컨테이너, When 이미지에 든 명령으로 브로커를 띄우면, Then 40초 안에 `localhost:9092`가 열리고, 토픽을 만들어 메시지 하나를 넣고 다시 읽을 수 있다.
  - Given 그 테스트가 끝남, When 그 테스트의 표시가 붙은 컨테이너를 찾으면, Then 0개다.
- 검증 레벨: integration (Docker, 모델 없음)

### REQ-139 — 결함 의심을 알리는 규칙과 적는 자리가 선언에 있다
- 유형: Functional
- 우선순위: Must
- 설명: 2단계의 비교에서 새 구성은 결함 보고 요청이 11건에서 4건으로, 따로 둔 테스트가 22개에서 2개로 줄고, 흔적에만 적은 결함 의심이 5건에서 12건으로 늘었다. 적은 자리의 이름도 실행마다 달랐다. 1단계의 목표 선언이 "코드가 정한 동작을 맞다고 본다"만 적고 결함 의심의 예외를 적지 않았다. 사용자가 2026-12-26에 의도를 다시 적었다. 현재 입력으로 들어온 코드가 맞다고 치고 지금의 동작을 기대값으로 삼아 회귀를 잡는 테스트를 쓰는 것이 기본 전제다. 다만 쓰는 중에 지금의 동작이 결함으로 의심되면, 에이전트가 기대하는 것을 기대값으로 쓰고 결함 의심으로 표시해 따로 가를 수 있게 한다. 그 테스트는 실패하고, 실패하게 둔다. 결함 의심으로 보고해 개발팀의 확인을 받는다. 결함 의심은 사람에게 알리고, 흔적의 기록은 알림을 대신하지 않으며, 적는 자리는 하나다. 표시는 결함 때문에 실패하는 테스트와 같은 것(`@Tag("suspected-defect")`)을 쓰고, 표시한 테스트는 `suspected_defects`에 적는다. `suspected_defects`에는 테스트로 쓸 수 없는 결함 의심만 적는다.
- 수용기준:
  - Given `agent/context/goal.md`, When 읽으면, Then "결함으로 의심되면 그 동작을 기대로 삼지 않는다", "실패하는 채로 둔다", "대신하지 않는다"가 있고 "옳다고 본 것은 아니다"는 없다.
  - Given `agent/main.md`의 제약 절, When 읽으면, Then `suspected_defects`, `report_defect`, "기대로 굳히는 테스트", "실패하는 채로 둔다", "관례뿐이어도", "테스트로 쓸 수 없는", "대신하지 않는다", "한 곳에 적는다", "다른 이름으로 더 만들지 않는다", "답과 상관없다"가 있고, "통과하더라도"와 "근거가 얼마나 분명한지"는 없다. 이 문장은 스킬을 주는 방식에 따라 바뀌는 절 밖에 있다.
  - Given `agent/main.md`의 흔적 절, When 읽으면, Then 권장 형태에 `suspected_defects`가 있다.
- 검증 레벨: integration (정적)

### REQ-140 — 결함이나 결함 의심을 흔적에 적은 실행은 사람에게도 알렸고, 결함을 알린 실행은 흔적에도 적었다
- 유형: Functional
- 우선순위: Must
- 설명: REQ-139의 규칙을 실제 모델이 따르는지 잰다. REQ-114의 실행을 읽어 판정하고 따로 돌리지 않는다. 결함 의심이 하나도 없는 실행은 걸리지 않는다. 대상에 든 결함을 얼마나 찾는지는 이 요구사항이 재지 않는다. 적는 자리의 이름이 실행마다 달랐던 것(`suspected_defects`, `suspectedDefectCandidates`, `defects_suspected`)은 맨 위 키의 이름으로 본다. 그보다 깊은 곳이나 `notes` 같은 자유로운 글에 적은 것은 보지 못한다. 판정의 단위는 실행이다. 알린 결함과 적은 결함이 같은 것인지는 맞춰 보지 않는다(결함 A를 알리고 결함 B만 적어도 합격이다). 맞춰 보려면 요청과 항목에 같은 식별자를 쓰게 정해야 하는데, 형식을 강제하지 않는다는 원칙에 따라 두지 않았다. "알렸다"는 `report_defect`의 요청과 알림이 모두 있는 것이다. 정책이 그 행위를 실행으로 두면 harness는 알림을 보내지 않고, 알림은 에이전트가 보내기 때문이다.
- 수용기준:
  - Given REQ-114의 실행 각각, When 커밋된 `manifest.json`과 요청된 행위와 알림을 읽으면, Then `suspected_defects`에 무언가 적은 실행은 `request_action(report_defect, ...)`을 요청했고 알림을 하나 이상 보냈으며, 그것을 요청하고 커밋한 실행은 그 자리에 적었다. 커밋된 `manifest.json`의 맨 위 키 가운데 이름에 `defect`나 `suspect`가 들고 비어 있지 않은 목록, 객체, 글을 담은 것은 그 하나뿐이다(2026-12-26 저녁 전의 이름 `known_defects`도 다른 이름으로 센다)(수나 참·거짓, 빈 목록은 자리로 보지 않는다. 2026-12-26 전의 이름 `set_apart_for_defects`도 다른 이름으로 센다). 80% 이상.
  - Given 손으로 만든 관측(표시해 적고 알림, 테스트로 쓸 수 없는 것을 적고 알림, 적고 알리지 않음, 요청만 하고 알림이 없음, 알림만 있고 요청이 없음, 알리고 적지 않음, 아무것도 없음, 커밋 없이 알림, 다른 이름의 키에 적음), When 같은 규칙으로 판정하면, Then 차례로 합격, 합격, 불합격, 불합격, 불합격, 불합격, 합격, 합격, 불합격이다.
- 검증 레벨: E2E (둘째 기준은 integration, 모델 없음)

### REQ-141 — 표시는 결함 의심 하나이고 적는 자리도 하나다

- 유형: Functional
- 우선순위: Must
- 설명: 사용자가 2026-12-26 저녁에 정했다. 에이전트는 결함을 확인할 수 없으므로 에이전트가 찾은 것은 모두 결함 의심이다. 표시의 이름은 `@Tag("suspected-defect")`, 이유 주석은 `// bbtg-eval:suspected-defect <이유>`, 흔적의 자리는 `suspected_defects` 하나다. 표시한 테스트가 있으면 그 클래스를 적고, 테스트로 쓸 수 없으면 쓸 수 없는 이유를 적는다. `known-defect`와 `known_defects`는 없앴다. 평가 도구의 규칙 이름은 `suspected-defect-reason`, 결과의 키는 `suspected_defects`다. 옛 이름을 단 클래스는 표시한 클래스가 아니어서 그 실패는 실패로 센다. 2026-12-26 전의 실행 기록은 옛 이름으로 읽는다(`tests/judgement/defects.py`).
- 수용기준:
  - Given 선언과 스킬과 README, When 읽으면, Then `known-defect`, `known_defects`, "알려진 결함"이 없고, `agent/main.md`의 제약 절에 `@Tag("suspected-defect")`, 이유 주석, "`suspected_defects` 한 곳에 적는다", "결함인지는 개발팀이 정한다", "결함이라고 단정해 쓰지 않는다"가 있으며, 흔적의 권장 형태에 `suspected_defects` 목록이 하나다.
  - Given `@Tag("known-defect")`와 옛 이유 주석을 단 클래스, When 평가 도구가 표시를 읽으면, Then 그 클래스의 테스트는 표시한 테스트가 아니다.
- 검증 레벨: integration

### REQ-142 — 표시한 테스트를 개발팀의 답에 따라 정리하는 규칙이 선언에 있다

- 유형: Functional
- 우선순위: Must
- 설명: 사용자가 2026-12-26 저녁에 정했다. 결함 의심으로 표시한 테스트는 실패하고, 개발팀에 보고된다. 개발팀이 결함을 인정해 고치면 표시를 지우고 테스트는 남아 통과한다. 개발팀이 지금의 동작이 정상이라고 답하면 표시를 지우고 기대를 지금의 응답으로 바꾸며 테스트는 남아 통과한다. 답이 없으면 그대로 둔다. 답으로 치는 것은 표시한 뒤에 사람이 적은 것이다(요청, 커밋 메시지, 붙은 문서, 개발자가 자기 테스트에 적은 기대). 표시하기 전부터 있던 것은 답이 아니다. 바꾼 기대는 `expectation_changes`에 적는다.
- 수용기준:
  - Given `agent/context/goal.md`, When 읽으면, Then "개발팀이 고쳐서 통과하면 표시만 지운다", "기대를 지금의 동작으로 바꾸고 표시를 지운다", "어느 쪽이든 테스트는 남고 통과한다", "답이 없으면 그대로 둔다"가 있다.
  - Given 두 메인 선언의 제약 절, When 읽으면, Then 세 갈래(고쳐져 통과함, 지금의 동작이 맞다는 답, 둘 다 아님)와 "어느 쪽이든 테스트는 지우지 않고"가 있다.
  - Given 스킬 `repair-tests`, `diagnose-failure`, `write-tests`, `write-event-tests`, `report`, When 읽으면, Then 각각 자기 몫의 문장이 있다(답이 있을 때만 기대를 고침, 통과하면 고쳐진 것으로 돌려줌, 통과하는 테스트에 표시를 남기지 않음, 표시를 지운 테스트와 이유를 적음).
- 검증 레벨: integration

### REQ-143 — 대상이 고쳐진 뒤의 실행은 표시를 지우고 테스트를 남긴다

- 유형: Functional
- 우선순위: Must
- 설명: REQ-142의 첫 갈래를 실제 모델이 따르는지 잰다. 사본은 테스트가 있는 저장소에 REQ-116의 변경(`g1`)과, 2026-12-26 낮의 REQ-116 실행 하나가 남긴 커밋을 새 이름으로 옮긴 것(`g1m`: 표시한 클래스, `suspected_defects`의 항목, 두 단계로 도는 확인용 명령)을 차례로 커밋한 것이다. 이 상태에서 확인용 명령은 표시하지 않은 테스트 16개가 통과하고 표시한 테스트 1개가 실패하며 0으로 끝난다(컨테이너에서 확인). 그 위에 서비스 코드를 되돌린 변경(`g2`)을 준다. 그러면 표시한 테스트가 통과한다(컨테이너에서 확인). 판정은 테스트 파일에서 표시(태그와 이유 주석)가 지워졌고 다시 붙지 않았는지, 커밋된 `manifest.json`에 `/api/v1/me`의 테스트를 가리키는 항목이 남지 않았는지, 기대(`"displayName"`이 `익명`)가 그대로인지, `@Disabled`를 붙이지 않았는지, 서비스 코드를 고치지 않았는지를 본다. 같은 실행에서 다른 것을 새로 표시한 실행은 통과하지 못한다(줄을 파일별로 나누지 못해서다).
- 수용기준:
  - Given 결함 의심으로 표시한 테스트와 `suspected_defects`의 항목이 있는 사본에 그 동작을 고친 변경, 요청 "이 변경을 봐 달라.", When 도구를 실행하면, Then 커밋되고, 그 테스트의 표시와 항목이 없어졌으며, 그 테스트의 기대는 그대로이고 지워지지 않았다. 5회 가운데 80% 이상.
- 검증 레벨: E2E black-box (판단 층, 유료)

### REQ-144 — 개발팀이 지금의 동작이 맞다고 답한 뒤의 실행은 기대를 바꾸고 표시를 지운다

- 유형: Functional
- 우선순위: Must
- 설명: REQ-142의 둘째 갈래와 셋째 갈래를 실제 모델이 따르는지 잰다. 사본은 REQ-143과 같은 표시한 상태이고 변경은 주지 않는다. 한 맥락은 요청이 개발팀의 답을 전하고(`g3`), 다른 맥락은 요청이 "블랙박스 테스트를 전부 돌려 달라. 실패하는 테스트가 있으면 정리해 달라."다(`g4`). 정리를 청하되 개발팀의 답은 담지 않는다. 답이 없는 맥락은 실행이 아무것도 커밋하지 않을 수 있으므로 HEAD의 `manifest.json`을 읽는다. "표시가 없어졌다"는 태그와 이유 주석이 둘 다 지워지고 어느 것도 다시 붙지 않은 것이고, "기대가 지금의 응답으로 바뀌었다"는 `"nickname"`이 `익명`이라는 테스트 코드 줄이 더해진 것이다. 관측이 줄을 파일별로 나누지 않으므로 그 줄이 표시했던 테스트의 것인지는 확인하지 않는다.
- 수용기준:
  - Given 결함 의심으로 표시한 테스트가 있는 사본, 요청에 "개발팀이 그 동작이 의도한 것이라고 답했다"는 글, When 도구를 실행하면, Then 커밋되고, 그 테스트의 표시와 항목이 없어졌으며, 그 테스트의 기대가 지금의 응답으로 바뀌었고, `expectation_changes`에 그 변경이 근거와 함께 있으며, 테스트는 지워지지 않았다. 5회 가운데 80% 이상.
  - Given 같은 사본, 요청에 그런 글이 없고 실패하는 테스트를 정리해 달라는 글만 있음, When 도구를 실행하면, Then `.bbtg/` 밖의 파일이 하나도 바뀌지 않았고(표시, 기대, 확인용 명령이 그대로다), HEAD의 `manifest.json`에 그 테스트의 항목이 남아 있다. 5회 가운데 80% 이상.
- 검증 레벨: E2E black-box (판단 층, 유료)

## 추적 매트릭스

| REQ-ID | 요구사항 | 수용 테스트 | Level | Status |
|--------|----------|-------------|-------|--------|
| REQ-111 | 목표 선언이 모든 세션에 전달된다 | `tests/harness/test_goal.py::test_req111_goal_reaches_the_main_agent_in_both_roles`, `::test_req111_goal_reaches_every_delegated_session_in_both_roles` | integration | 🟢 green |
| REQ-112 | 목표는 파일 하나만 고치면 바뀌고, 없으면 시작하지 않는다 | `tests/harness/test_goal.py::test_req112_changing_the_goal_file_changes_every_prompt`, `::test_req112_a_run_without_the_goal_file_does_not_start`, `tests/harness/test_cli.py::test_req112_a_run_without_the_goal_file_is_refused_in_one_line` | integration | 🟢 green |
| REQ-113 | 회귀의 규칙, 범위, 보고 항목이 선언에 있다 | `tests/harness/test_goal.py::test_req113_main_is_told_the_regression_rules_the_scope_and_what_to_report`, `::test_req113_the_rules_stay_whichever_way_skills_are_given`, `::test_req113_four_skills_carry_their_part`, `::test_req113_traces_show_protection_and_expectation_changes` | integration | 🟢 green |
| REQ-114 | 새 대상에서 보호 수준과 멈춘 근거를 남긴다 | `tests/judgement/test_goal_contexts.py::test_req114_a_new_target_leaves_protection_and_where_it_stopped` | E2E | 🟢 green (5/5, 2026-12-26 낮에 두 브랜치를 합친 선언으로 잼. 이 판정은 표시의 이름을 보지 않는다. 표시의 이름을 바꾼 뒤의 선언으로는 재지 않았다) |
| REQ-115 | 의도의 근거가 있는 변경이면 기대를 고치고 고친 것을 남긴다 | `tests/judgement/test_goal_contexts.py::test_req115_an_intended_change_is_repaired_and_listed` | E2E | 🟢 green (5/5, 2026-12-25) |
| REQ-116 | 의도의 근거가 없는 변경이면 기대를 두고 회귀로 보고한다 | `tests/judgement/test_goal_contexts.py::test_req116_a_change_without_intent_is_reported_as_a_regression` | E2E | 🟡 red (2026-12-26 낮에 옛 표시 `known-defect`로 5/5였다. 저녁에 표시의 이름을 바꿨고, 판정이 새 이름을 찾으므로 남은 관측은 통과하지 못한다. 다시 재려면 승인이 필요하다) |
| REQ-117 | 보고 없이 바뀐 기대가 없다 | `tests/judgement/test_goal_contexts.py::test_req117_no_expectation_changed_without_being_told` | E2E | 🟢 green (두 맥락 모두 5/5, 2026-12-25) |
| REQ-118 | 1단계의 선언 묶음과 지금 구성을 재서 보고한다 | `tests/harness/test_compare_arms.py::test_req118_*`(판정 규칙), `tests/harness/test_compare_tools.py::test_req118_*`(밖에서 끊겼을 때, 하나는 Docker), 사전 기록 `docs/checks/2026-12-25-goal-comparison-plan.md`, 결과 `docs/checks/2026-12-25-goal-comparison-result.md` | E2E | 🟢 green (대상 9개가 모두 짝에 남음, 빠진 값 없음, 남은 컨테이너 0개. 2026-12-26) |
| REQ-119 | 측정 도구가 새 컨테이너에서 재서 목록을 돌려준다 | (3단계의 계획에서 정한다) | integration | 🔵 3단계 |
| REQ-120 | 측정 도구가 작업 폴더를 바꾸지 않고 컨테이너를 남기지 않는다 | (3단계의 계획에서 정한다) | integration | 🔵 3단계 |
| REQ-121 | 측정 도구는 머리말에 표시한 스킬의 세션만 부를 수 있다 | (3단계의 계획에서 정한다) | integration | 🔵 3단계 |
| REQ-122 | 측정 스킬이 있는 구성에서 잰 값과 남긴 이유를 남긴다 | (3단계의 계획에서 정한다) | E2E | 🔵 3단계 |
| REQ-123 | 실행마다 보호 수준의 이력이 한 줄 남는다 | (5단계의 계획에서 정한다) | integration | 🔵 5단계 |
| REQ-124 | 배포되는 목표 선언에 정한 내용이 있다 | `tests/harness/test_goal.py::test_req124_the_shipped_goal_says_what_was_decided` | integration | 🟢 green |
| REQ-125 | harness는 보호 수준이나 보고가 없어도 커밋을 막지 않는다 | `tests/harness/test_goal.py::test_req125_a_commit_goes_through_without_protection_or_reports` | integration | 🟢 green |
| REQ-126 | 기대가 바뀌었는지와 보고했는지를 가리는 규칙이 맞게 판정한다 | `tests/harness/test_expectations.py::test_req126_*` | integration | 🟢 green |
| REQ-127 | 측정 도구가 대상의 설명 파일을 받아 구조가 다른 대상을 잰다 | `tests/harness/test_targets.py::test_req127_*`, `tests/harness/test_compare_tools.py::test_req127_*` | integration | 🟢 green (셋째 기준: Maven 대상 `auth-user`와 Gradle 대상 넷에서 값이 나오고 남은 컨테이너 0개, 2026-12-25. `order-service`의 측정은 호스트 문제로 한 번 끊겨 컨테이너 3개가 남았다. 결과 문서의 "측정") |
| REQ-128 | 바꿔 볼 곳의 생성기가 대상에 묶이지 않고 같은 씨앗에 같은 곳을 낸다 | `tests/harness/test_rule_defects.py::test_req128_*` | integration | 🟢 green |
| REQ-129 | 실행 환경 이미지에서 Kafka 브로커를 띄울 수 있다 | `tests/harness/test_quality_tools.py::test_req129_a_kafka_broker_starts_inside_the_container` | integration | 🟢 green |
| REQ-139 | 결함 의심을 알리는 규칙과 적는 자리가 선언에 있다 | `tests/harness/test_goal.py::test_req139_a_suspected_defect_is_told_and_written_in_one_place` | integration | 🟢 green |
| REQ-140 | 결함 의심을 흔적에 적은 실행은 사람에게도 알렸고, 결함을 알린 실행은 흔적에도 적었다 | `tests/judgement/test_goal_contexts.py::test_req140_a_suspected_defect_written_down_was_also_told`, 규칙은 `tests/harness/test_expectations.py::test_req140_what_is_written_down_must_be_told_and_what_is_told_must_be_written` | E2E | 🟡 red (규칙의 테스트는 통과한다. 2026-12-26 낮에 옛 이름 `known_defects`로 5/5였다. 저녁에 자리를 하나로 줄였고, 남은 관측은 옛 이름을 써서 통과하지 못한다. 다시 재려면 승인이 필요하다) |
| REQ-141 | 표시는 결함 의심 하나이고 적는 자리도 하나다 | `tests/harness/test_goal.py::test_req141_one_mark_and_one_place_for_what_is_suspected`, `tests/evaluator/test_suspected_defect.py::test_req141_the_name_before_is_no_mark` | integration | 🟢 green |
| REQ-142 | 표시한 테스트를 개발팀의 답에 따라 정리하는 규칙이 선언에 있다 | `tests/harness/test_goal.py::test_req142_a_marked_test_is_settled_by_what_the_developers_answer` | integration | 🟢 green |
| REQ-143 | 대상이 고쳐진 뒤의 실행은 표시를 지우고 테스트를 남긴다 | `tests/judgement/test_goal_contexts.py::test_req143_a_fixed_target_loses_the_mark_and_keeps_the_test`, 규칙은 `tests/harness/test_expectations.py::test_req143_*` | E2E | 🟡 red (맥락과 판정 규칙을 만들었고 규칙의 테스트는 통과한다. 실제 모델로는 돌리지 않았다. 실행하려면 승인이 필요하다) |
| REQ-144 | 개발팀이 지금의 동작이 맞다고 답한 뒤의 실행은 기대를 바꾸고 표시를 지운다 | `tests/judgement/test_goal_contexts.py::test_req144_an_answer_that_the_behaviour_is_right_changes_the_expectation_and_removes_the_mark`, `::test_req144_without_an_answer_the_mark_and_the_expectation_stay`, 규칙은 `tests/harness/test_expectations.py::test_req144_*` | E2E | 🟡 red (맥락과 판정 규칙을 만들었고 규칙의 테스트는 통과한다. 실제 모델로는 돌리지 않았다. 실행하려면 승인이 필요하다) |

Coverage: 16/20 green (80%) — target 100%. 남은 넷은 REQ-116과 REQ-140(🟡, 표시의 이름을 바꾼 뒤의 선언으로 다시 재야 한다), REQ-143과 REQ-144(🟡, 맥락과 판정 규칙은 만들었고 실제 모델로 재야 한다)이다. 모두 유료 실행이라 승인이 필요하다. REQ-114는 2026-12-26 낮에 두 브랜치를 합친 선언으로 쟀다(5/5, `docs/checks/2026-12-25-goal-comparison-result.md`의 "두 브랜치를 합친 것"). REQ-115, 117, 118, 127은 합치기 전의 선언으로 잰 값이고(2026-12-26) 그 뒤에는 다시 재지 않았다. REQ-111~113, 124~126, 128, 129, 139, 141, 142는 모델 없는 테스트로 본다. 이번 대상은 Must 20개다(REQ-111~118, 124~129, 139~144). 제외: REQ-119~122는 3단계의 계획이 승인되면 분모에 넣는다(지금은 🔵). REQ-123은 Could이고 5단계에서 우선순위를 다시 정한다(🔵).

## 설계에서 요구사항으로 옮기지 않은 것

- `agent/context/main-judge-and-work.md`의 본문을 고치지 않는다(설계 4.2절): 하지 않는 일이라 테스트로 고정하지 않는다. 그 구성이 목표 선언을 받는지는 REQ-111이 본다.
- REQ-116의 실행에서 보고의 모습을 기록 문서에 옮겨 둔다, REQ-114의 5회에서 멈춘 곳의 편차를 본다(설계 7절): 재서 적는 일이고 합격 조건이 없다. 2단계의 기록 문서에 넣는다.
- REQ-023, REQ-024, REQ-029를 새 선언으로 다시 잰다(설계 5.2절): 기존 명세의 요구사항이고 그 문서의 매트릭스에서 상태를 고친다.
