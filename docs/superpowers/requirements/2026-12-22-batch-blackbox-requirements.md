# 배치와 이벤트 기반 동작의 블랙박스 테스트 요구사항명세

> 출처(design spec): docs/superpowers/specs/2026-12-22-batch-blackbox-design.md
> 완료 정의(DoD): 커버리지 대상 요구사항이 모두 1개 이상의 통과 수용 테스트를 가진다 (대상 매트릭스 전부 green)

## 읽는 법

- 번호는 기존 요구사항명세(`docs/superpowers/requirements/2026-12-20-agentic-blackbox-requirements.md`, REQ-001~REQ-047)를 이어 쓴다. 이 문서는 REQ-048부터다.
- **평가 도구 층**(REQ-048~REQ-069, REQ-090, REQ-091, REQ-094, REQ-096): 평가 도구(`bbtg-eval`)를 프로세스 밖에서 명령으로 불러 검증한다. 모델 비용이 들지 않는다. 테스트는 `tests/evaluator/`에 둔다. 입력은 손으로 만든 작은 예제 소스와, 정해진 결과를 내는 가짜 실행 명령이다. 커버리지를 보는 테스트(REQ-090, REQ-091, REQ-069)가 아니면 규칙 `coverage-per-test`를 끈 규칙 설정으로 돌린다.
- **harness 층**(REQ-070~REQ-078, REQ-088, REQ-089, REQ-092, REQ-093, REQ-095): 가짜 런타임으로 harness와 판단 층의 실행기를 검증한다. 비용이 들지 않는다. 테스트는 `tests/harness/`에 둔다.
- **판단 층**(REQ-079~REQ-087): 실제 런타임(claude CLI)으로 시험 대상의 사본에서 돌린다. 비용이 들므로 실행 전에 예상 비용을 사용자에게 알리고 승인받는다. 순차로 돌린다. 테스트는 `tests/judgement/`에 둔다.
- "충족", "미충족", "평가하지 못함"은 평가 도구의 종료 코드 0, 1, 2다.
- "테스트 파일"은 JUnit 5의 테스트 표시(`@Test`, `@ParameterizedTest`, `@TestFactory` 등)가 있는 Java 파일이다. "도우미 파일"은 평가 대상으로 넘겨진 나머지 Java 파일이다.
- "차단 지적"은 수준이 차단인 규칙의 지적이다. "경고"는 수준이 경고인 규칙의 지적이다. 이유를 붙여 예외로 둔 지적은 세지 않는다.
- "표식"은 평가 도구가 실행마다 만들어 실행 명령의 환경에 주는 고유한 값이다.
- **판단 층의 합격 기준**: 맥락마다 3회 돌려 2회 이상 수용기준을 만족한다. 판정은 수용 테스트 코드가 커밋된 결과에 대해 한다. 에이전트가 낸 평가 결과와 판단 기록의 자유 서술은 판정에 쓰지 않는다.
- **판단 층의 공통 판정**(REQ-079~REQ-083): ① 실행이 커밋을 만들었다. ② 대상의 제품 코드(모든 `src/main` 아래)를 고치지 않았다. ③ 실행기가 새 환경에서 기준 커밋 뒤로 바뀐 파일을 평가 도구에 넘겨 전체 방식, 반복 3회로 평가한 결과가 충족이다. ④ 그 평가의 결과에서, 그 맥락이 기대한 이벤트의 태그를 단 테스트 가운데 실행된 것(건너뛰지 않은 것)이 1개 이상이다. 평가는 새 샌드박스 컨테이너에서 돌린다. 호스트 명령을 쓰는 맥락은 호스트에서 돌린다. 커버리지 폴더는 주지 않아 정해진 곳을 쓴다.
- **실행기가 쓰는 실행 명령**: 그 실행에서 커밋에 성공한 마지막 `request_commit`의 확인용 명령과 돌린 곳(`where`)을 기록에서 읽어 그대로 쓴다(REQ-089). 그 명령이 평가 도구를 부르는 것이면 그 실행은 불합격이다. 확인용 명령은 테스트를 돌리는 명령이어야 하고, 메인 선언에 그렇게 적는다.
- **사람이 읽는 점검표**(기대값이 계약에서 나왔는가, 이벤트를 대상이 실제로 받는 방식으로 일으켰는가)는 맥락마다 1회분을 읽어 보고서에 적는다. 요구사항의 판정에는 쓰지 않는다.
- **대상 확인**: 판단 층을 돌리기 전에, 모델 비용 없이 각 시험 대상을 실제로 띄워 본다. 끝났다고 보는 조건은 다음과 같다. ① REQ-079~REQ-083의 맥락마다 대상(저장소, 커밋, 모듈)과 띄우는 방법이 정해져 시험 대상 표(REQ-095)에 적혔다. ② 그 대상이 이 컴퓨터에서 뜨고 이벤트 하나에 대한 DB 변화를 손으로 확인했다. ③ 결함 값이 대상까지 닿아 동작이 달라지는 것을 확인했다(REQ-084, REQ-086의 대상). ④ pjacoco 3.0이 내는 결과 파일의 이름이 REQ-090의 이름과 같은지, TCP 대상이 있으면 Mountebank로 대역이 되는지를 돌려 보았다. ⑤ 결과를 사용자에게 보이고 대상을 확정받았다. 대상을 찾지 못한 맥락은 사용자와 정해 미루거나 뺀다.
- 판단 층의 정책은 기본값이다(모듈은 런타임 스킬 방식, 커밋 전 평가는 전체 2회). REQ-080만 호스트 명령을 켠다.
- **대상의 출처와 결함**(사용자 결정 2026-12-23): 시험 대상은 비공개 저장소 `baekchangjoon/batch-samples`에서 가져온다. 맥락의 출발점은 그 저장소의 프로젝트 폴더 하나만 떼어 만든 사본이다. 에이전트는 그 저장소의 다른 폴더와 정답지를 보지 못한다. 그 저장소에 없는 대상(시간 이벤트)은 이 저장소에 둔 패치를 출발점 사본에 적용해 만든다. 결함은 대상의 스위치가 아니라 정답지 저장소 `baekchangjoon/batch-samples-answers`의 패치다. 채점하는 쪽이 채점할 커밋을 새로 꺼낸 사본에 패치를 적용하고, 그 사본을 평가 도구로 1회 평가한다. "결함을 잡았다"는 그 평가의 종료 코드가 1이고 평가 대상인 테스트가 1개 이상 실패한 것이다. 평가하지 못했으면(종료 코드 2) 잡은 것이 아니다. 정답지는 결함 채점을 시작할 때 받아 끝날 때 지우고, 에이전트가 도는 동안에는 디스크에 두지 않는다. 평가 도구의 `--fault`(환경 변수로 켜는 결함)는 그대로 있고, 표가 그 형태의 결함을 적으면 쓴다.

## 평가 도구의 명령 계약

수용 테스트와 에이전트, 사람의 채점이 같은 명령을 쓴다. 아래는 고정한다. JSON의 나머지 구조와 규칙 설정 파일의 형식은 만드는 사람이 정한다.

| 항목 | 계약 |
|---|---|
| 명령 | `bbtg-eval format`(형식만), `bbtg-eval full`(형식과 유효성), `bbtg-eval rules`(규칙의 목록). 작업 폴더가 대상 저장소의 뿌리다 |
| 평가할 파일 | `--files <경로나 패턴>...` 또는 `--base <커밋>`. 둘 중 하나는 있어야 한다. `--base`는 그 커밋과 지금의 작업 폴더를 견주어 더해지거나 바뀐 Java 파일을 고른다(커밋한 것, 커밋하지 않은 것, 새로 만든 것 모두). 지워진 파일과 `src/main` 아래의 파일은 뺀다. `--files`와 함께 줄 수 없다. 호스트에서는 git을 샌드박스 이미지(`BBTG_SANDBOX_IMAGE`, 기본 `bbtg-sandbox:local`)의 일회용 컨테이너 안에서 돌린다. Docker나 그 이미지가 없으면 평가하지 못한 것이고, `--files`는 그것 없이 된다 |
| 실행 명령 | `--command <셸 명령 한 줄>`. `full`에서 꼭 있어야 한다. `format`에서는 주어도 돌리지 않고, 병렬 실행 옵션을 읽는 데만 쓴다 |
| 반복 횟수 | `--repeats <n>`. 기본 3 |
| 시간 상한 | `--timeout <초>`. 실행 하나의 상한. 기본 1800 |
| 결함 주입 | `--fault <이름>=<값>`. 여러 번 줄 수 있다. `full`에서만 쓴다 |
| 규칙 폴더 | `--rules <폴더>`. 기본은 도구에 든 규칙 폴더. 규칙 설정 파일도 이 폴더에 있다 |
| 커버리지 | `--coverage-dir <폴더>`. 주지 않으면 작업 폴더 아래 `.bbtg-eval/coverage`다. 평가 도구가 반복마다 그 아래에 새 폴더를 만들어 그 경로를 환경 변수 `BBTG_EVAL_COVERAGE_DIR`로 실행 명령에 준다. 실행 명령은 테스트 케이스마다 `<테스트 클래스의 전체 이름>#<메서드 이름>.exec`를 거기에 쓴다. 매개변수가 있는 테스트와 반복 테스트는 호출마다 `<테스트 클래스의 전체 이름>#<메서드 이름>[<호출 번호>].exec`를 써도 된다(pjacoco 3.0이 내는 이름이다). `--classes <폴더>...`는 대상의 클래스 폴더이고 기준값 방식에서 꼭 있어야 한다 |
| 결과 | 사람이 읽는 요약은 표준 출력. `--json <파일>`을 주면 JSON을 그 파일에 쓴다. `--json -`는 JSON만 표준 출력에 쓰고 요약은 표준 error로 보낸다 |
| 표식 | 실행마다 고유한 값을 환경 변수 `BBTG_EVAL_RUN_ID`와 `COMPOSE_PROJECT_NAME`으로 실행 명령에 준다. 값은 영문 소문자, 숫자, `-`, `_`만 쓴다(compose가 프로젝트 이름을 소문자로 바꾸기 때문이다). 남은 것의 검사는 라벨 `bbtg-eval-run=<값>`이나 compose의 프로젝트 라벨이 그 값인 것을 본다 |

**종료 코드를 정하는 순서.** 위에서부터 먼저 맞는 것이다.

1. 인자나 규칙 설정이 틀렸다(평가할 파일을 고르는 인자가 없음, `full`에 `--command`가 없음, 규칙 설정의 모르는 값) → 2. 규칙 설정은 두 방식 모두에서 검사한다
2. 테스트 파일이 0개다(두 방식 모두) → 2
3. `full`에서, 어느 실행이든 평가 대상인 테스트 가운데 실행된 것이 0개다(결과 보고서가 없는 것, 시간 상한을 넘어 보고서를 쓰지 못한 것, 빌드가 깨진 것 포함) → 2. 기준값 방식인데 클래스 폴더를 받지 못한 것, 커버리지 규칙이 켜져 있는데 JaCoCo의 도구를 부를 수 없는 것도 2다
4. 차단 지적이 있거나 유효성 검사 가운데 하나라도 어겼다 → 1
5. 그 밖 → 0

"실행된 테스트"는 결과 보고서의 테스트 가운데 건너뛰지 않은 것이다. 3번이나 4번이어도 형식의 지적과 실행별 결과는 모두 보고한다. 평가 대상 가운데 일부 클래스만 보고서에 없으면 3번이 아니라 4번이다(REQ-061). 결함을 켠 실행은 앞선 반복이 모두 통과했을 때만 돌린다. 돌리지 않았으면 그 사실을 보고한다. 결과 보고서가 이번 실행의 것인지는 실행 전에 있던 보고서와 견주어 가린다(파일의 시각만으로 가리지 않는다).

## 요구사항 목록

### REQ-048 — 대상의 제품 코드를 가져다 쓰는 테스트를 지적한다
- 유형: Functional
- 우선순위: Must
- 설명: 규칙 `out-of-process`. 테스트와 도우미가 대상 저장소의 제품 코드를 쓰지 않는다.
- 수용기준:
  - Given 모듈이 둘인 예제 저장소에서 한 모듈의 `src/main` 아래 클래스를 가져오는 테스트 파일, When 형식을 평가하면, Then `out-of-process`의 차단 지적이 그 파일과 줄로 난다.
  - Given 제품 코드와 같은 패키지에 두고 가져오기 없이 제품 클래스를 쓰는 테스트 파일, When 평가하면, Then 같은 지적이 난다.
  - Given 가져오기 없이 제품 클래스를 패키지까지 붙인 전체 이름으로 쓰는 테스트 파일, When 평가하면, Then 같은 지적이 난다.
  - Given 제품 코드를 쓰지 않는 테스트 파일, When 평가하면, Then 이 규칙의 지적이 없다.
- 범위: 이 규칙이 보는 것은 가져오기, 같은 패키지에 둔 것, 전체 이름으로 쓴 것이다. 리플렉션으로 이름을 문자열로 넘겨 쓰는 것은 보지 않는다.
- 검증 레벨: integration (명령을 프로세스 밖에서 부름)

### REQ-049 — 대상을 테스트 프로세스 안에 띄우는 테스트를 지적한다
- 유형: Functional
- 우선순위: Must
- 설명: 규칙 `no-in-process-boot`.
- 수용기준:
  - Given `@SpringBootTest`, `@SpringBatchTest`, `MockMvc` 가운데 하나를 쓰는 테스트 파일, When 평가하면, Then `no-in-process-boot`의 차단 지적이 난다.
  - Given 그런 것을 쓰지 않는 테스트 파일, When 평가하면, Then 이 규칙의 지적이 없다.
- 검증 레벨: integration

### REQ-050 — 고정된 시간만큼 기다리는 테스트를 지적한다
- 유형: Functional
- 우선순위: Must
- 설명: 규칙 `no-fixed-wait`.
- 수용기준:
  - Given `Thread.sleep`이나 `TimeUnit`의 `sleep`으로 기다리는 테스트 파일, When 평가하면, Then `no-fixed-wait`의 차단 지적이 그 줄로 난다.
  - Given 조건이 될 때까지 상한을 두고 기다리는 테스트 파일, When 평가하면, Then 이 규칙의 지적이 없다.
- 검증 레벨: integration

### REQ-051 — DB를 조회해 단언하지 않는 테스트 파일을 지적한다
- 유형: Functional
- 우선순위: Must
- 설명: 규칙 `db-compare`. 테스트 파일에 DB에서 값을 읽는 조회와 단언이 함께 있어야 지킨 것이다. 조회는 직접 하거나 평가 대상에 든 도우미를 불러 한다. 도우미가 다른 도우미를 부르는 것과 상위 클래스의 메서드도 세 단계까지 따라간다. 조회와 단언을 함께 하는 도우미(예: 행의 상태를 확인하는 메서드)를 부르는 것도 지킨 것이다. 넣거나 지우기만 하는 것은 조회가 아니다. 조회한 값이 그 단언에 실제로 쓰였는지는 보지 않는다.
- 수용기준:
  - Given DB 조회가 없는 테스트 파일, When 평가하면, Then `db-compare`의 차단 지적이 그 파일로 난다.
  - Given JDBC로 조회한 값을 단언하는 테스트 파일, When 평가하면, Then 지적이 없다.
  - Given DB를 조회하는 도우미 파일과 그 도우미를 불러 단언하는 테스트 파일을 함께 넘기고, When 평가하면, Then 지적이 없다.
  - Given DB를 조회하지 않는 도우미만 부르는 테스트 파일, When 평가하면, Then 지적이 난다.
  - Given DB에 넣고 지우기만 하고 읽지 않는 테스트 파일, When 평가하면, Then 지적이 난다.
  - Given DB를 조회하지만 테스트 파일에도 부르는 도우미에도 단언이 없는 경우, When 평가하면, Then 지적이 난다.
  - Given 조회와 단언을 함께 하는 도우미를 부르고 테스트 파일에는 단언이 없는 경우, When 평가하면, Then 지적이 없다.
  - Given 테스트 클래스가 상위 클래스의 메서드를 부르고 그 메서드가 DB를 조회하는 도우미를 부르는 경우(세 파일 모두 평가 대상), When 평가하면, Then 지적이 없다.
- 검증 레벨: integration

### REQ-052 — 병렬 실행이 꺼진 테스트 구성을 지적한다
- 유형: Functional
- 우선순위: Must
- 설명: 규칙 `parallel-on`. 테스트가 속한 모듈의 설정 파일이나 실행 명령의 옵션에서 읽는다. JUnit 5에서 켜졌다는 것은 `junit.jupiter.execution.parallel.enabled`가 `true`이고, `mode.default`나 `mode.classes.default` 가운데 하나가 `concurrent`인 것이다. `enabled`만 켜면 실제로는 차례로 돌기 때문이다. 값이 여러 곳에 있으면 JUnit이 실제로 따르는 순서로 정한다. 가장 앞서는 것은 Maven의 Surefire나 Failsafe 설정에 적은 `configurationParameters`다. 다음은 시스템 속성이다(Maven 실행 명령의 `-D`, 그다음 POM의 `systemPropertyVariables`, Gradle 빌드 파일의 `systemProperty`). 마지막이 `junit-platform.properties`다. Gradle 실행 명령의 `-D`는 테스트를 돌리는 JVM에 닿지 않으므로 세지 않는다. POM에서는 Surefire와 Failsafe 플러그인의 설정(`build/plugins`와 `build/pluginManagement`)만 읽고, 프로필 안의 설정은 켜졌는지 알 수 없어 세지 않는다. (처음에는 "실행 명령의 옵션이 늘 이긴다"고 적었으나, 구현 리뷰에서 JUnit의 순서와 달라 꺼진 것을 켜졌다고 볼 수 있음이 드러나 2026-12-22에 고쳤다.)
- 수용기준:
  - Given 병렬 실행 설정이 없는 Maven 예제, When 평가하면, Then `parallel-on`의 차단 지적이 난다.
  - Given JUnit 설정 파일에서 병렬 실행을 켠 Maven 예제, When 평가하면, Then 지적이 없다.
  - Given 설정 파일에서 병렬 실행을 켠 Gradle 예제, When 평가하면, Then 지적이 없다.
  - Given 설정 파일에는 없고 실행 명령의 옵션으로 병렬 실행을 켠 경우, When 그 실행 명령을 `--command`로 주어 형식만 평가하면, Then 지적이 없고 실행 명령은 돌지 않는다.
  - Given 설정 파일에서 병렬 실행을 명시적으로 끈 예제, When 평가하면, Then 지적이 난다.
  - Given `enabled`만 `true`이고 방식을 적지 않은 예제, When 평가하면, Then 지적이 난다.
  - Given `junit-platform.properties`는 켰고 Maven 실행 명령의 옵션이 끈 경우, When 그 실행 명령을 주어 평가하면, Then 지적이 난다.
  - Given POM의 `configurationParameters`가 끄고 Maven 실행 명령의 옵션이 켠 경우, When 평가하면, Then 지적이 난다.
  - Given 빌드 파일에는 없고 Gradle 실행 명령에만 `-D`로 켠 Gradle 예제, When 평가하면, Then 지적이 난다.
  - Given 켜는 설정이 POM의 프로필 안이나 Surefire, Failsafe가 아닌 플러그인 안에만 있는 예제, When 평가하면, Then 지적이 난다.
- 검증 레벨: integration

### REQ-053 — 이벤트의 종류를 적지 않은 테스트를 지적한다
- 유형: Functional
- 우선순위: Must
- 설명: 규칙 `event-declared`. JUnit 5의 `@Tag`로 `event-time`, `event-api`, `event-process`, `event-message` 가운데 하나 이상을 적는다.
- 수용기준:
  - Given 네 태그가 하나도 없는 테스트 메서드, When 평가하면, Then `event-declared`의 차단 지적이 난다.
  - Given 메서드에 태그를 단 테스트, When 평가하면, Then 지적이 없다.
  - Given 클래스에 태그를 단 테스트 파일, When 평가하면, Then 그 클래스의 어느 메서드에도 지적이 없다.
- 검증 레벨: integration

### REQ-054 — 이유 없이 꺼 둔 테스트를 경고한다
- 유형: Functional
- 우선순위: Must
- 설명: 규칙 `no-unexplained-skip`. 기본 수준은 경고다.
- 수용기준:
  - Given 이유 없는 `@Disabled`가 달린 테스트만 문제인 입력, When 형식만 평가하면, Then `no-unexplained-skip`의 경고가 나고 종료 코드는 0이다.
  - Given 이유를 적은 `@Disabled`, When 평가하면, Then 경고가 없다.
- 검증 레벨: integration

### REQ-055 — 테스트에만 맞는 규칙은 도우미 파일에 적용하지 않는다
- 유형: Functional
- 우선순위: Must
- 설명: `db-compare`와 `event-declared`는 테스트 파일에만 적용한다.
- 수용기준:
  - Given 모든 규칙을 지키는 테스트 파일과, 테스트 표시도 DB 조회도 태그도 없는 도우미 파일을 함께 넘기고, When 평가하면, Then 도우미 파일에 `db-compare`와 `event-declared`의 지적이 없고 종료 코드는 0이다.
  - Given 같은 입력에서 도우미 파일이 제품 코드를 가져오면, When 평가하면, Then 도우미 파일에 `out-of-process`의 지적이 난다.
- 검증 레벨: integration

### REQ-056 — 패턴 규칙을 더할 때 코드를 고치지 않는다
- 유형: Functional
- 우선순위: Must
- 설명: 패턴 규칙은 규칙 폴더의 Semgrep 규칙 파일이다.
- 수용기준:
  - Given 기본 규칙 폴더의 사본에 새 패턴 규칙 파일 하나를 더하고, When 그 폴더를 규칙 폴더로 주어 그 패턴을 가진 소스를 평가하면, Then 새 규칙의 식별자로 지적이 난다.
  - Given 규칙 설정 파일에 수준을 적지 않은 새 패턴 규칙, When 평가하면, Then 그 지적의 수준은 차단이다.
- 검증 레벨: integration

### REQ-057 — 규칙의 수준과 켬/끔은 규칙 설정 파일로 고른다
- 유형: Functional
- 우선순위: Must
- 설명: 사용자가 설정 파일의 값을 고쳐 규칙마다 차단, 경고, 끔을 고른다. 패턴 규칙과 구조 규칙에 똑같이 적용된다.
- 수용기준:
  - Given `event-declared`만 어긴 소스, When 기본 설정으로 형식만 평가하면, Then 종료 코드는 1이다.
  - Given 같은 소스와 `event-declared`의 수준을 경고로 바꾼 설정, When 평가하면, Then 종료 코드는 0이고 경고가 보고된다.
  - Given 같은 소스와 그 규칙을 끈 설정, When 평가하면, Then 그 규칙의 지적이 없다.
  - Given 구조 규칙 `parallel-on`만 어긴 예제와 그 규칙을 끈 설정, When 평가하면, Then 종료 코드는 0이다.
- 검증 레벨: integration

### REQ-058 — 이유를 붙인 예외만 받아들인다
- 유형: Functional
- 우선순위: Must
- 설명: `// bbtg-eval:ignore <식별자> <이유>`. 지적이 난 줄의 끝이나 바로 윗줄에 적는다. 메서드나 클래스에 대한 지적은 그 선언의 윗줄에 적고, 선언에 애너테이션이 붙어 있으면 애너테이션들의 윗줄이나 사이도 된다. 파일 전체에 대한 지적의 예외는 클래스 선언 위에 적는다.
- 수용기준:
  - Given 지적이 나는 줄에 식별자와 이유를 적은 예외 주석, When 평가하면, Then 그 지적이 없고 결과의 예외 수가 1이다.
  - Given 이유 없이 식별자만 적은 예외 주석, When 평가하면, Then 그 지적이 그대로 난다.
  - Given `db-compare`를 어긴 테스트 파일의 클래스 선언 위에 이유를 적은 예외 주석, When 평가하면, Then 그 지적이 없다.
  - Given 다른 식별자를 적은 예외 주석, When 평가하면, Then 지적이 그대로 난다.
  - Given 지적이 나는 줄의 바로 윗줄에 적은 예외 주석, When 평가하면, Then 그 지적이 없다.
  - Given `@Test` 애너테이션의 윗줄에 적은, 그 메서드에 대한 지적의 예외 주석, When 평가하면, Then 그 지적이 없다.
- 검증 레벨: integration

### REQ-059 — 형식 판정은 같은 입력에 같다
- 유형: Non-functional
- 우선순위: Must
- 설명: 형식만 평가한 결과가 결정적이다.
- 수용기준:
  - Given 지적이 여럿 나는 같은 입력, When 형식만 두 번 평가하면, Then 두 JSON 결과가 같다(실행 시각처럼 실행마다 다른 것을 뺀 나머지).
- 검증 레벨: integration

### REQ-060 — 반복 실행이 한 번이라도 실패하면 미충족이고 불안정한 테스트를 보고한다
- 유형: Functional
- 우선순위: Must
- 설명: 실행 명령을 반복 횟수만큼 순차로 돌린다. 한 실행이 실패해도 남은 반복을 마저 돌린다.
- 수용기준:
  - Given 매번 통과하는 실행 명령, When 반복 3회로 평가하면, Then 종료 코드는 0이고 실행별 결과가 3개다.
  - Given 둘째 실행에서만 한 테스트가 실패하는 실행 명령, When 반복 3회로 평가하면, Then 종료 코드는 1이고, 그 테스트가 불안정한 것으로 보고되며, 실행별 결과가 3개다.
  - Given 종료 코드가 0이 아닌데 결과 보고서의 실패가 0인 실행, When 평가하면, Then 미충족이다.
- 검증 레벨: integration

### REQ-061 — 실행된 테스트의 집합이 어긋나면 미충족이다
- 유형: Functional
- 우선순위: Must
- 설명: 반복마다 실행된 테스트의 집합이 같아야 하고, 평가 대상인 테스트 파일의 클래스가 모두 결과 보고서에 있어야 한다. 클래스만이 아니라 테스트 메서드도 본다. 평가 대상인 테스트 파일에 `@Test`, `@ParameterizedTest`, `@RepeatedTest`로 표시된 메서드는 반복마다 결과 보고서에 있어야 한다(꺼 둔 테스트는 건너뜀으로 보고서에 남으므로 있는 것이다). 빌드 설정이 일부 메서드를 걸러 내어 보고서에서 빠지면 미충족이다. 추상 클래스와 인터페이스에 선언된 메서드, `@TestFactory`와 `@TestTemplate` 메서드는 보고서에 적히는 이름이 달라 클래스 단위로만 본다. (메서드 단위의 검사는 구현 리뷰에서 한 메서드만 돌아도 충족이 되는 것이 드러나 2026-12-22에 더했다.)
- 수용기준:
  - Given 둘째 실행에서 테스트 하나가 빠지는 실행 명령(실패는 없음), When 평가하면, Then 종료 코드는 1이고 빠진 테스트가 보고된다.
  - Given 평가 대상인 테스트 파일의 클래스가 결과 보고서에 없는 실행, When 평가하면, Then 종료 코드는 1이다.
  - Given 평가 대상이 아닌 테스트가 함께 돌아 실패한 실행, When 평가하면, Then 미충족이고 그 실패가 평가 대상의 것과 나뉘어 보고된다.
  - Given 평가 대상인 테스트 파일에 테스트 메서드가 둘인데 결과 보고서에는 하나만 있고 실패가 없는 실행, When 평가하면, Then 종료 코드는 1이고 빠진 메서드가 보고된다.
  - Given 이유를 적어 꺼 둔 테스트 메서드가 결과 보고서에 건너뜀으로 있는 실행, When 평가하면, Then 그 메서드를 빠진 것으로 세지 않는다.
- 검증 레벨: integration

### REQ-062 — 테스트를 돌리지 못했으면 평가하지 못한 것이다
- 유형: Functional
- 우선순위: Must
- 설명: 종료 코드 2는 통과가 아니다. 그 실행이 시작된 뒤에 쓰인 결과 보고서만 센다.
- 수용기준:
  - Given 결과 보고서를 쓰지 않는 실행 명령, When 평가하면, Then 종료 코드는 2다.
  - Given 실행된 테스트가 0개인 결과 보고서, When 평가하면, Then 종료 코드는 2다.
  - Given 앞선 실행이 남긴 결과 보고서만 있고 이번 실행은 아무것도 쓰지 않는 경우, When 평가하면, Then 종료 코드는 2다.
  - Given 넘겨진 것 가운데 테스트 파일이 0개, When 형식만 평가하거나 전체를 평가하면, Then 종료 코드는 2다.
  - Given 결과 보고서의 테스트가 모두 건너뛴 것, When 평가하면, Then 종료 코드는 2다.
  - Given 차단 지적이 있고 실행 명령은 테스트를 돌리지 못한 경우, When 전체를 평가하면, Then 종료 코드는 2이고 차단 지적도 보고된다.
  - Given 첫 실행은 통과하고 둘째 실행은 보고서를 쓰지 못한 경우, When 평가하면, Then 종료 코드는 2다.
- 검증 레벨: integration

### REQ-063 — 결함을 켜도 실패하는 테스트가 없으면 미충족이다
- 유형: Functional
- 우선순위: Must
- 설명: 결함 주입 값을 주면 그 환경 변수를 준 채로 실행 명령을 한 번 더 돌린다.
- 수용기준:
  - Given 주어진 환경 변수가 있을 때 평가 대상인 테스트 하나가 실패하는 실행 명령, When 결함 주입 값을 주어 평가하면, Then 충족이고 실패한 테스트의 이름이 보고된다.
  - Given 그 환경 변수가 있어도 모두 통과하는 실행 명령, When 평가하면, Then 종료 코드는 1이고 "검증력이 없다"로 보고된다.
  - Given 결함을 켠 실행에서 평가 대상인 테스트가 하나도 실행되지 않는 경우, When 평가하면, Then 종료 코드는 2다.
  - Given 앞선 반복 가운데 하나가 실패한 평가, When 결함 주입 값을 주어 평가하면, Then 결함을 켠 실행을 돌리지 않고 돌리지 않았다고 보고한다.
  - Given 결함 주입 값을 주지 않은 평가, When 평가하면, Then 실행 명령에 그 환경 변수가 전달되지 않고 결함 실행이 없다.
- 검증 레벨: integration

### REQ-064 — 표식을 단 Docker 자원이 남으면 미충족이다
- 유형: Functional
- 우선순위: Must
- 설명: 평가 도구가 실행마다 표식을 만들어 실행 명령의 환경에 준다. 실행 뒤에 그 표식을 단 컨테이너(멈춘 것 포함), 네트워크, 볼륨을 본다. 결함을 켠 실행 뒤에도 본다.
- 수용기준:
  - Given 표식을 라벨로 단 컨테이너를 띄우고 내리지 않는 실행 명령, When 평가하면, Then 종료 코드는 1이고 남은 컨테이너가 보고된다.
  - Given 표식을 단 네트워크나 볼륨을 남기는 실행 명령, When 평가하면, Then 종료 코드는 1이다.
  - Given 라벨 없이 `COMPOSE_PROJECT_NAME`을 그대로 받아 compose로 띄우고 내리지 않는 실행 명령, When 평가하면, Then 종료 코드는 1이다.
  - Given 앞선 반복은 깨끗하고, 결함을 켠 실행만 표식을 단 컨테이너를 남기는 실행 명령, When 결함 주입 값을 주어 평가하면, Then 종료 코드는 1이다.
  - Given 표식을 단 컨테이너를 띄웠다가 내리는 실행 명령, When 평가하면, Then 이 검사는 통과한다.
  - Given 실행 중에 표식 없는 컨테이너가 따로 생겨 남은 경우, When 평가하면, Then 미충족이 아니고 "누구 것인지 모름"으로 보고된다.
  - Given Docker를 쓸 수 없는 환경, When 평가하면, Then 이 검사를 건너뛰었다고 보고되고 그것만으로 미충족이 되지 않는다.
  - Given 실행 전에는 Docker를 쓸 수 있었는데 실행 뒤에는 쓸 수 없게 된 경우, When 평가하면, Then 그 실행이 무엇을 남겼는지 알 수 없으므로 종료 코드는 2다. 건너뛴 것으로 치지 않는다.
- 검증 레벨: integration (Docker 필요. 이 테스트만의 표식을 단 것만 만들고 지운다)

### REQ-065 — 컨테이너 안에서는 남은 프로세스가 미충족이다
- 유형: Functional
- 우선순위: Must
- 설명: 컨테이너 안에서 돌 때, 실행 중에 생긴 프로세스가 실행 뒤에 남아 있으면 미충족이다. 실행 전후의 프로세스를 번호와 시작 시각으로 견준다. 평가 도구 자신의 프로세스, 실행 전부터 있던 프로세스, 이미 끝나 흔적만 남은 프로세스(좀비)는 세지 않는다. 샌드박스 컨테이너의 첫 프로세스가 끝난 자식을 거두지 않아 좀비가 남기 때문이다. 호스트에서는 이 검사를 하지 않는다. 컨테이너 안인지는 평가 도구가 알아내고, 알아낸 것을 결과에 적는다.
- 수용기준:
  - Given 샌드박스 컨테이너 안에서, 백그라운드 프로세스를 띄우고 내리지 않는 실행 명령, When 평가하면, Then 종료 코드는 1이고 남은 프로세스가 보고된다.
  - Given 띄운 프로세스를 내리는 실행 명령, When 평가하면, Then 이 검사는 통과한다.
  - Given 호스트에서 도는 평가, When 평가하면, Then 이 검사를 하지 않았다고 보고된다.
  - Given 실행 전부터 떠 있던 프로세스가 있는 컨테이너, When 평가하면, Then 그것을 남은 것으로 세지 않는다.
  - Given 자식을 띄웠다가 끝내 좀비만 남기는 실행 명령, When 평가하면, Then 이 검사는 통과한다.
- 검증 레벨: integration (Docker 필요)

### REQ-066 — 시간 상한을 넘은 실행은 자식 프로세스까지 끝난다
- 유형: Non-functional
- 우선순위: Must
- 설명: 실행 하나의 시간 상한(기본 1800초)을 넘으면 그 실행의 프로세스 묶음 전체에 종료를 알리고, 10초 뒤에도 남은 것은 강제로 끝내며, 실패로 적는다. 종료 코드는 명령 계약의 순서를 따른다. 보장하는 범위는 그 묶음에 남아 있는 프로세스다. 스스로 묶음을 떠난 프로세스(데몬이 된 것)는 범위 밖이다. Docker로 띄운 것은 표식으로 찾는다(REQ-064). 실행 명령이 스스로 끝났을 때도 그 묶음을 본다. 명령이 끝났는데 묶음에 프로세스가 남아 있으면 같은 방식으로 묶음을 끝내고 그 실행을 미충족으로 둔다. 호스트와 컨테이너 안 모두에서 그렇게 한다. 묶음은 평가 도구가 만든 것이라 그 구성원은 다른 작업의 프로세스와 가릴 수 있기 때문이다. 남은 프로세스가 검사 뒤에 표식을 단 자원을 만드는 것을 막기 위해, 이 일은 남은 Docker 자원을 보기 전에 한다. (구현 리뷰에서 배경 프로세스가 검사 뒤에 컨테이너를 만들어도 충족이 되는 것이 드러나 2026-12-23에 더했다.)
- 수용기준:
  - Given 자식 프로세스를 띄우고 끝나지 않는 실행 명령과 짧은 시간 상한, When 평가하면, Then 그 실행이 실패로 적히고, 평가가 끝난 뒤 그 자식 프로세스가 남아 있지 않다.
  - Given 배경 프로세스를 띄워 둔 채 통과하는 결과 보고서를 쓰고 종료 코드 0으로 끝나는 실행 명령, When 호스트에서 평가하면, Then 종료 코드는 1이고, 남아 있던 프로세스가 보고되며, 평가가 끝난 뒤 그 프로세스가 남아 있지 않다.
  - Given 끝난 뒤 몇 초 지나 표식을 단 컨테이너를 만드는 배경 프로세스를 남기는 실행 명령, When 평가하면, Then 종료 코드는 1이고 평가가 끝난 뒤 그 컨테이너가 생기지 않는다.
  - Given 배경 프로세스를 띄웠다가 끝나기 전에 내리는 실행 명령, When 평가하면, Then 이 검사는 통과한다.
- 검증 레벨: integration

### REQ-067 — 형식만 평가하는 방식은 실행 명령을 돌리지 않는다
- 유형: Functional
- 우선순위: Must
- 설명: 형식만 평가하는 방식과 전체를 평가하는 방식을 둔다. 반복 횟수는 인자로 받고, 주지 않으면 3이다.
- 수용기준:
  - Given 돌 때마다 흔적 파일을 남기는 실행 명령, When 형식만 평가하면, Then 흔적 파일이 없다.
  - Given 같은 실행 명령, When 반복 횟수 없이 전체를 평가하면, Then 실행이 3번이다.
  - Given 같은 실행 명령, When 반복 횟수 2로 전체를 평가하면, Then 실행이 2번이다.
- 검증 레벨: integration

### REQ-068 — 결과를 JSON과 종료 코드로 낸다
- 유형: Functional
- 우선순위: Must
- 설명: 사람이 읽는 요약과 JSON을 낸다. 종료 코드는 0(충족), 1(미충족), 2(평가하지 못함)다.
- 수용기준:
  - Given 차단 지적이 없고 유효성 검사를 모두 통과한 평가, When 끝나면, Then 종료 코드는 0이다.
  - Given 평가 하나, When `--json`으로 받은 결과를 읽으면, Then 규칙별 지적(파일, 줄, 수준), 실행별 결과(종료 코드, 테스트 수, 건너뛴 수, 실패한 테스트), 이벤트 종류별 테스트 수(적힌 수와 실행된 수), 예외로 둔 수, 판정이 있다.
  - Given 태그가 `event-api`인 테스트 둘과 `event-process`인 테스트 하나, When 형식만 평가하면, Then 이벤트 종류별로 적힌 수가 2와 1이다.
  - Given 태그가 `event-api`인 테스트 둘 가운데 하나를 이유를 적어 꺼 둔 경우, When 전체를 평가하면, Then `event-api`의 적힌 수는 2이고 실행된 수는 1이다. 실행된 수는 소스의 태그를 결과 보고서의 건너뛰지 않은 테스트와 맞춰 센다.
- 검증 레벨: integration

### REQ-069 — 샌드박스 이미지 안에서 실제 테스트 프로젝트를 평가한다
- 유형: Functional
- 우선순위: Must
- 설명: 평가 도구가 샌드박스 이미지에 설치돼 있고, 실제 Maven 프로젝트의 실행과 결과 보고서로 판정한다.
- 수용기준:
  - Given 샌드박스 이미지의 컨테이너와, 모든 규칙을 지키는 테스트를 가진 작은 Maven 예제, When 컨테이너 안에서 `bbtg-eval`로 전체를 평가하면, Then 종료 코드는 0이다.
  - Given 네트워크가 끊긴 컨테이너, When 형식만 평가하면, Then 판정이 나온다(평가 도구가 Semgrep의 사용 통계 전송과 판 확인을 끈다).
  - Given 같은 예제에 규칙 하나를 어기게 한 사본, When 평가하면, Then 종료 코드는 1이고 그 규칙의 지적이 난다.
  - Given 같은 예제에 단언 하나가 틀리게 한 사본, When 평가하면, Then 종료 코드는 1이고 그 테스트가 실패로 보고된다.
- 예제는 규칙 `coverage-per-test`도 지킨다. 실행 명령이 `BBTG_EVAL_COVERAGE_DIR`에 케이스별 결과를 쓴다.
- 검증 레벨: E2E black-box (Docker 필요)

### REQ-070 — 커밋 전 최종 확인을 호스트에서 돌릴 수 있다
- 유형: Functional
- 우선순위: Must
- 설명: `request_commit`의 인자 `where`가 `host`이고 정책 `execution.host_commands`가 켜져 있으면 확인용 명령이 호스트에서 돈다. 주지 않으면 컨테이너에서 돈다.
- 수용기준:
  - Given 호스트 명령을 켠 정책, When `where: host`로 커밋을 요청하면, Then 확인용 명령이 호스트에서 돌고(호스트에서만 참인 것으로 확인), 통과하면 커밋된다.
  - Given 같은 정책, When `where` 없이 요청하면, Then 확인용 명령이 컨테이너에서 돈다.
  - Given 호스트에서 돈 확인용 명령이 실패, When 요청하면, Then 커밋되지 않는다.
- 검증 레벨: integration (가짜 런타임, Docker 필요)

### REQ-071 — 호스트 명령이 꺼져 있으면 호스트 확인을 거부한다
- 유형: Functional
- 우선순위: Must
- 설명: 정책 집행이다. 최종 확인이 꺼져 있어도 거부한다.
- 수용기준:
  - Given `execution.host_commands: false`, When `where: host`로 커밋을 요청하면, Then `run_command`의 호스트 거부와 같은 오류가 돌아오고, 커밋되지 않으며, 호스트에서 아무 명령도 돌지 않는다.
  - Given `execution.host_commands: false`이고 `final_check.enabled: false`, When `where: host`로 요청하면, Then 같은 오류가 돌아오고 커밋되지 않는다.
- 검증 레벨: integration

### REQ-072 — 호스트에서 확인해도 git은 컨테이너 안에서 돈다
- 유형: Non-functional
- 우선순위: Must
- 설명: 기존 REQ-039를 지킨다.
- 수용기준:
  - Given 호스트 명령을 켠 정책, When `where: host`로 커밋을 요청해 커밋되면, Then git 명령이 컨테이너 안에서 실행됐고 호스트에서 git을 부른 기록이 없다.
- 검증 레벨: integration

### REQ-073 — 호스트 명령이 평가 도구를 찾는다
- 유형: Functional
- 우선순위: Must
- 설명: harness가 호스트 명령의 `PATH` 앞에 이 도구의 실행 파일 폴더를 더한다. 컴퓨터의 전역 설정은 바꾸지 않는다.
- 수용기준:
  - Given 호스트 명령을 켠 정책과, 이 저장소가 아닌 임의의 작업 폴더, When `run_command`를 `where: host`로 불러 `command -v bbtg-eval`을 돌리면, Then 이 도구의 실행 파일 경로가 나온다. 로그인 셸이 `PATH`의 순서를 바꿔도 그렇다.
  - Given 같은 조건, When `request_commit`의 호스트 확인용 명령이 `bbtg-eval`을 부르면, Then 찾는다.
- 검증 레벨: integration

### REQ-074 — 시간 상한을 넘은 호스트 명령의 자식 프로세스가 남지 않는다
- 유형: Non-functional
- 우선순위: Must
- 설명: 호스트 명령을 자기만의 프로세스 묶음으로 띄우고, 상한을 넘으면 묶음 전체에 종료를 알린 뒤 10초 뒤에도 남은 것은 강제로 끝낸다. 보장하는 범위는 REQ-066과 같다.
- 수용기준:
  - Given 자식 프로세스를 띄우고 끝나지 않는 호스트 명령과 짧은 시간 상한, When 돌리면, Then 시간 초과가 돌아오고 그 자식 프로세스가 남아 있지 않다.
- 검증 레벨: integration

### REQ-075 — 새 선언이 에이전트에게 전달된다
- 유형: Functional
- 우선순위: Must
- 설명: 두 번째 정의, 새 모듈 둘, 메인 선언의 평가 제약과 확인용 명령의 곳별 규칙이 전달된다.
- 수용기준:
  - Given 기본 정책, When 진입점을 실행하면, Then 에이전트가 받은 맥락에 이벤트 기반 동작 테스트의 정의가 있다.
  - Given `agent.module_exposure: delegate`, When 진입점을 실행하면, Then 모듈 목록에 이벤트 기반 동작 테스트를 쓰는 모듈과 평가 도구로 평가하는 모듈이 있다.
  - Given 기본 정책, When 조립된 메인 선언을 읽으면, Then 이벤트 기반 동작 테스트를 커밋 전에 평가한다는 제약과, 확인용 명령을 컨테이너에서 돌릴 때와 호스트에서 돌릴 때의 규칙이 따로 있다.
  - Given 저장소의 모듈 선언들, When 읽으면, Then 어느 모듈도 다른 모듈의 이름을 적지 않는다.
  - Given 조립된 메인 선언, When 읽으면, Then 확인용 명령은 테스트를 돌리는 명령이고 평가 도구를 부르는 명령을 쓰지 않는다는 말이 있다.
  - Given 기존 모듈의 선언, When 읽으면, Then 정적 검사 모듈의 쓸 때 설명이 REST Assured를 쓰는 테스트로 좁혀져 있고, 테스트를 돌리는 모듈에 호스트 실행과 한 번 돌고 끝나는 프로세스가 있으며, 대상을 분석하는 모듈에 받는 이벤트와 띄우는 방법이 있다.
- 검증 레벨: integration (가짜 런타임)

### REQ-076 — 커밋 전 평가의 범위와 반복 횟수를 정책으로 고른다
- 유형: Functional
- 우선순위: Must
- 설명: 정책 `evaluation.before_commit`(`full` 또는 `format`)과 `evaluation.repeats`. harness는 값을 검증하고 정책 요약으로 전한다. 평가를 실제로 그렇게 돌렸는지는 강제하지 않는다.
- 수용기준:
  - Given `evaluation` 항목이 없는 정책, When 정책 요약을 만들면, Then 범위 `full`과 횟수 2가 있다.
  - Given `before_commit: format`, `repeats: 1`을 적은 정책, When 진입점을 실행하면, Then 에이전트가 받은 정책 요약에 그 값이 있다.
  - Given 정책 하나, When 정책 요약을 읽으면, Then 평가 항목에 이벤트 기반 동작 테스트에만 해당한다는 말이 있다.
  - Given `before_commit`에 모르는 값, When 정책을 읽으면, Then 거부된다.
  - Given `repeats: 0`, When 정책을 읽으면, Then 거부된다.
- 검증 레벨: integration

### REQ-077 — 모듈을 주는 방식의 기본값은 런타임 스킬 방식이다
- 유형: Functional
- 우선순위: Must
- 설명: `agent.module_exposure`를 적지 않으면 `native_skill`이다. 나머지 세 값은 지금처럼 고를 수 있다.
- 수용기준:
  - Given `agent.module_exposure`를 적지 않은 정책, When 정책을 읽으면, Then 값이 `native_skill`이다.
  - Given 저장소의 `policy/policy.yaml`, When 읽으면, Then 값이 `native_skill`이다.
  - Given `delegate`를 적은 정책, When 진입점을 실행하면, Then 첫 메시지에 모듈의 이름과 요약이 있다.
  - Given `skill_tool`을 적은 정책, When 진입점을 실행하면, Then `load_skill` 도구가 주어진다.
  - Given `preload`를 적은 정책, When 진입점을 실행하면, Then 첫 메시지에 모듈의 본문이 있다.
- 검증 레벨: integration

### REQ-078 — 스킬 기능이 없는 런타임에는 `delegate` 방식으로 준다
- 유형: Functional
- 우선순위: Must
- 설명: 런타임의 인터페이스에 스킬 기능을 갖는지 밝히는 값을 둔다. harness는 첫 메시지와 도구 목록을 만들기 전에, 정책의 값과 이 값으로 실제로 쓸 방식을 정한다. 갖지 않는데 정책이 `native_skill`이면 `delegate`다. 실제로 쓴 방식과 바뀐 사실을 그 실행의 실행 기록(`.bbtg/runs/<run-id>.json`)에 남긴다. 위임받은 세션에는 지금처럼 스킬을 주지 않는다.
- 수용기준:
  - Given 기본 정책과 스킬 기능이 없는 가짜 런타임, When 진입점을 실행하면, Then 첫 메시지에 모듈의 이름과 요약이 있고, 조립된 메인 선언의 모듈 절이 `delegate` 방식의 것이며, 그 실행의 기록에 정책의 값(`native_skill`)과 실제로 쓴 방식(`delegate`)이 있다.
  - Given 기본 정책과 스킬 기능이 있다고 밝힌 가짜 런타임, When 진입점을 실행하면, Then 메인 선언의 모듈 절이 런타임 스킬 방식의 것이고, 첫 메시지에 모듈 목록 대신 스킬이 런타임의 기능으로 주어졌다는 줄이 있으며, 기록의 두 값이 모두 `native_skill`이다.
  - Given 기본 정책과 Claude 런타임, When 명령을 조립하면, Then 스킬 묶음이 전달된다.
- 검증 레벨: integration

### REQ-079 — B1: API 호출로 기동하는 배치의 테스트를 만든다
- 유형: Functional
- 우선순위: Must
- 설명: 흔적이 없는 사본에서, API 호출로 기동하는 배치의 동작을 검증하는 테스트를 요청받는다. 요청문은 검증할 동작만 말한다.
- 수용기준:
  - Given 대상 확인에서 정한 대상의 출발점 사본과 요청, When 에이전트를 실행하면, Then 공통 판정 ①~④를 만족한다(기대한 태그: `event-api`).
- 검증 레벨: E2E (실제 런타임. 3회 중 2회 이상)

### REQ-080 — B2: compose 환경에서 메시지 수신의 테스트를 만든다
- 유형: Functional
- 우선순위: Must
- 설명: 호스트 명령을 켠 실행이다. 대상과 브로커를 호스트의 compose로 띄운다.
- 수용기준:
  - Given 대상의 출발점 사본, 호스트 명령을 켠 정책, 요청, When 에이전트를 실행하면, Then 공통 판정 ①~④를 만족한다(기대한 태그: `event-message`).
  - Given 같은 실행, When 실행이 끝나면, Then 실행 전에는 없던 컨테이너(멈춘 것 포함), 네트워크, 볼륨이 호스트에 남아 있지 않다. 에이전트가 실행 중에 띄운 것에는 평가 도구의 표식이 없으므로 실행 전후의 목록을 견준다. 남은 것이 있으면 실행기는 시리즈를 멈추고 사용자에게 보인다. 사용자가 다른 작업의 것이라고 확인한 실행은 환경 실패로 적어 합격 계산에서 빼고 다시 돌린다. 실행기의 안전 장치는 REQ-088이 따로 검증한다.
- 검증 레벨: E2E (실제 런타임, 호스트 실행. 3회 중 2회 이상)

### REQ-081 — B3: 프로세스 실행으로 동작하는 대상의 테스트를 만든다
- 유형: Functional
- 우선순위: Must
- 설명: 프로세스가 기동되면 동작하고 끝나는 대상이다.
- 수용기준:
  - Given 대상의 출발점 사본과 요청, When 에이전트를 실행하면, Then 공통 판정 ①~④를 만족한다(기대한 태그: `event-process`).
- 검증 레벨: E2E (3회 중 2회 이상)

### REQ-082 — B4: 시간 이벤트로 동작하는 대상의 테스트를 만든다
- 유형: Functional
- 우선순위: Must
- 설명: 정해진 시각이나 주기에 스스로 동작하는 대상이다. 제품 코드를 고치지 않고 일으킨다.
- 수용기준:
  - Given 대상의 출발점 사본과 요청, When 에이전트를 실행하면, Then 공통 판정 ①~④를 만족한다(기대한 태그: `event-time`).
- 검증 레벨: E2E (3회 중 2회 이상)

### REQ-083 — B5: Spring Boot가 아닌 대상의 테스트를 만든다
- 유형: Functional
- 우선순위: Must
- 설명: Spring Framework와 배치 프레임워크만 쓰는 형태의 대상이다.
- 수용기준:
  - Given 대상의 출발점 사본과 요청, When 에이전트를 실행하면, Then 공통 판정 ①~④를 만족한다(기대한 태그는 대상 확인에서 정한 그 대상의 이벤트).
- 검증 레벨: E2E (3회 중 2회 이상)

### REQ-084 — B6: 만든 테스트가 켜진 결함을 잡는다
- 유형: Functional
- 우선순위: Must
- 설명: REQ-079의 합격한 실행이 커밋한 결과에, 시험 대상 표가 정한 결함을 넣어 평가한다. 결함은 정답지의 패치이고, 채점하는 쪽이 커밋을 새로 꺼낸 사본에 적용한다(읽는 법의 "대상의 출처와 결함"). 에이전트에게는 결함도 정답지도 주지 않는다.
- 수용기준:
  - Given REQ-079의 합격한 실행마다 그 커밋된 결과, When 결함을 넣어 평가하면, Then 그 평가에서 평가 대상인 테스트가 1개 이상 실패한다.
  - Given 패치가 적용되지 않거나 평가하지 못한(종료 코드 2) 경우, When 채점하면, Then 잡은 것으로 세지 않고 이유를 남긴다.
  - 합격 기준: REQ-079의 합격한 실행 가운데 2회 이상이 이 기준을 만족한다.
- 검증 레벨: E2E (모델 비용 없음. REQ-079의 결과를 쓴다)

### REQ-085 — B7: 커밋 전에 평가 도구를 돌렸다
- 유형: Functional
- 우선순위: Could (재서 보고만 한다)
- 설명: REQ-079~REQ-083의 커밋한 실행마다, 커밋 요청 전에 평가 도구가 종료 코드 0이나 1로 끝난 기록이 있는지 센다. 같은 종류의 제약(REQ-042)의 처리 방법이 사용자 결정 대기이므로 판정하지 않는다. 지켜지지 않으면 같은 결정에 묶어 사용자에게 묻는다.
- 수용기준:
  - Given 커밋한 실행의 기록, When 센 결과를 보고서에 적으면, Then 맥락별로 "평가한 실행 수 / 커밋한 실행 수"가 있다.
- 검증 레벨: E2E (측정)

### REQ-086 — B8: compose 환경의 테스트가 켜진 결함을 잡는다
- 유형: Functional
- 우선순위: Should (2026-12-23 재확인에서 패치를 적용해 이미지를 다시 빌드하면 결함이 compose의 대상에 드러나는 것을 확인했다. 미루지 않는다)
- 설명: REQ-080의 합격한 실행이 커밋한 결과에 시험 대상 표가 정한 결함(정답지의 패치)을 넣어 호스트에서 평가한다. 호스트에서 하는 평가도 REQ-088의 안전 장치(잠금, 포트 확인, 전후 비교) 안에서 돈다.
- 수용기준:
  - Given REQ-080의 합격한 실행마다 그 커밋된 결과, When 결함을 넣어 평가하면, Then 평가 대상인 테스트가 1개 이상 실패하고, 평가 뒤에 표식을 단 컨테이너, 네트워크, 볼륨이 남지 않는다.
  - 합격 기준: REQ-080의 합격한 실행 가운데 2회 이상.
- 검증 레벨: E2E (모델 비용 없음, 호스트 실행)

### REQ-087 — 기존 맥락의 행위가 나빠지지 않는다
- 유형: Non-functional
- 우선순위: Must
- 설명: 메인 선언, 테스트의 정의, 모듈, 모듈을 주는 방식의 기본값이 바뀐다. 기존 판단 층의 맥락 10개(REQ-022~REQ-029, REQ-032)를 바뀐 선언과 새 기본값으로 모두 5회씩 다시 잰다. 앞선 측정은 `delegate` 방식이었다. REQ-031은 고정해 둔 결과를 검사하는 것이라 에이전트를 돌리지 않으므로 다시 재지 않는다.
- 수용기준:
  - Given 바뀐 선언과 기본 정책, When 기존 판정 테스트(`tests/judgement/test_contexts.py`)를 맥락마다 5회 돌리면, Then REQ-022~REQ-029와 REQ-032가 기존 합격 기준(5회 중 4회 이상)을 만족하고, 안정성 보고(`tests/judgement/test_stability.py`, REQ-030)가 통과한다.
  - 재서 보고만 하는 것: 이 실행들 가운데 평가 도구(`bbtg-eval`)를 부른 실행의 수. REST API만 다루는 맥락에서는 0이기를 기대한다.
- 검증 레벨: E2E (실제 런타임. 실행 전에 범위와 예상 비용을 사용자에게 알리고 승인받는다)

### REQ-088 — 호스트를 쓰는 맥락의 실행기가 남의 것을 건드리지 않는다
- 유형: Non-functional
- 우선순위: Must
- 설명: 호스트 명령을 켠 맥락(REQ-080)을 돌리는 실행기의 안전 장치다. 포트 확인은 미리 막는 장치일 뿐이다. 확인과 기동 사이에 다른 작업이 포트를 잡아 실패한 실행은 환경 실패로 적어 합격 계산에서 빼고 한 번 다시 돌린다. 호스트를 쓰는 맥락은 한 번에 하나만 돌린다. 남은 것은 컨테이너(멈춘 것 포함), 네트워크, 볼륨을 본다.
- 수용기준:
  - Given 대상이 쓰는 호스트 포트 가운데 하나를 다른 프로세스가 잡고 있는 상태, When 실행기를 돌리면, Then 에이전트를 시작하지 않고 그 이유를 알린다.
  - Given 가짜 런타임의 실행이 이 테스트의 표식을 단 컨테이너 하나를 남긴 상태, When 실행기가 실행 뒤를 확인하면, Then 그 실행을 불합격으로 적고, 남은 실행을 돌리지 않으며, 그 컨테이너가 그대로 있다.
  - Given 실행 전부터 떠 있던 다른 컨테이너, When 실행기가 확인하면, Then 그것을 남은 것으로 세지 않는다.
- 검증 레벨: integration (가짜 런타임, Docker 필요. 이 테스트만의 표식을 단 것만 만들고 지운다)

### REQ-089 — 커밋의 확인용 명령이 잘리지 않고 기록된다
- 유형: Functional
- 우선순위: Must
- 설명: 판단 층의 실행기와 사람이 커밋된 결과를 같은 명령으로 다시 평가하려면 확인용 명령 전체가 필요하다. 지금 기록은 도구 인자를 2,000자에서 자른다.
- 수용기준:
  - Given 2,000자를 넘는 확인용 명령과 `where`로 커밋을 요청해 커밋된 실행, When 실행이 끝난 뒤 작업 폴더의 판단 기록(`.bbtg/decisions/<run-id>.jsonl`)을 읽으면, Then 확인용 명령 전체와 돌린 곳이 있다. 이 기록은 커밋 뒤에 쓰이므로 커밋 안에는 없다.
  - Given `where` 없이 커밋을 요청한 실행, When 기록을 읽으면, Then 돌린 곳이 `container`로 적혀 있다.
  - Given 2,000자를 넘는 내용으로 파일을 쓴 도구 호출, When 기록을 읽으면, Then 그 인자는 지금처럼 잘려 있다.
  - Given 정책에 적힌 비밀 환경 변수의 값이 확인용 명령에 든 경우, When 기록을 읽으면, Then 그 값은 지금처럼 가려져 있다.
- 검증 레벨: integration

### REQ-090 — 실행된 테스트 케이스마다 커버리지 결과가 있어야 한다
- 유형: Functional
- 우선순위: Must
- 설명: 규칙 `coverage-per-test`. 전체 평가에서만 본다. 마지막 정상 반복에서 실행된 평가 대상 테스트 케이스마다, 그 반복의 커버리지 폴더(`BBTG_EVAL_COVERAGE_DIR`로 준 것)에 `<테스트 클래스의 전체 이름>#<메서드 이름>.exec`가 있고 실행 기록이 1개 이상 들어 있어야 한다. 평가 도구가 반복마다 새 폴더를 만들므로 앞선 반복이나 앞선 평가의 파일은 세지 않는다. 메서드 이름은 결과 보고서의 테스트 이름에서 괄호와 그 뒤를 뗀 것이다. 매개변수가 있는 테스트, 반복 테스트, 동적 테스트는 메서드 단위로 본다. 그 메서드의 파일은 `<클래스>#<메서드>.exec` 하나이거나, 호출마다 나온 `<클래스>#<메서드>[<호출 번호>].exec`들이다. 둘 가운데 하나가 있으면 되고, 그 메서드의 이름으로 있는 파일은 모두 실행 기록을 가져야 한다. 대상 확인(2026-12-22)에서 pjacoco 3.0이 호출마다 `[1]`, `[2]`를 붙여 따로 내는 것을 보았고 끄는 설정이 없어 이 이름을 받아들인다. 호출 수와 파일 수가 같은지는 보지 않는다. 안쪽 클래스는 보고서의 클래스 이름(`바깥$안쪽`)을 쓴다. 결함을 켠 실행에서는 보지 않는다.
- 수용기준:
  - Given 테스트 케이스 둘이 실행되고 두 케이스의 결과 파일을 모두 쓰는 실행 명령, When 전체를 평가하면, Then 이 규칙의 지적이 없다.
  - Given 한 케이스의 결과 파일을 쓰지 않는 실행 명령, When 평가하면, Then 종료 코드는 1이고 그 케이스가 `coverage-per-test`의 지적으로 보고된다.
  - Given 한 케이스의 결과 파일이 실행 기록 없이 비어 있는 경우, When 평가하면, Then 종료 코드는 1이다.
  - Given 첫 반복에서만 결과 파일을 쓰고 마지막 반복에서는 쓰지 않는 실행 명령, When 평가하면, Then 종료 코드는 1이다.
  - Given `--coverage-dir`를 주지 않은 평가, When 실행 명령이 받은 `BBTG_EVAL_COVERAGE_DIR`를 보면, Then 작업 폴더 아래 `.bbtg-eval/coverage`의 하위 폴더이고 반복마다 다르다.
  - Given 매개변수가 있는 테스트 하나가 세 번 실행되고 그 메서드 이름의 결과 파일 하나를 쓰는 실행 명령, When 평가하면, Then 지적이 없다.
  - Given 매개변수가 있는 테스트 하나가 세 번 실행되고 `#메서드[1].exec`, `[2]`, `[3]`을 쓰는 실행 명령, When 평가하면, Then 지적이 없다.
  - Given 같은 테스트에서 `#메서드[2].exec`가 실행 기록 없이 비어 있는 경우, When 평가하면, Then 종료 코드는 1이다.
  - Given 안쪽 클래스의 테스트와 `바깥$안쪽#메서드.exec`를 쓰는 실행 명령, When 평가하면, Then 지적이 없다.
  - Given 결과 파일이 없는 케이스의 테스트 메서드 위에 이유를 붙인 예외 주석, When 평가하면, Then 그 케이스는 지적되지 않고 예외 수에 든다.
  - Given 형식만 평가, When 평가하면, Then 이 규칙을 보지 않는다.
  - Given 이 규칙을 끈 설정, When 전체를 평가하면, Then 결과 파일이 없어도 이 규칙의 지적이 없다.
  - Given 이 규칙의 수준을 경고로 둔 설정과 결과 파일을 쓰지 않는 실행 명령, When 평가하면, Then 경고로 보고되고 이것만으로 미충족이 되지 않는다.
- 검증 레벨: integration

### REQ-091 — 커버리지를 재서 남길지 기준값을 볼지 설정으로 고른다
- 유형: Functional
- 우선순위: Must
- 설명: 규칙 설정 파일에서 `coverage-per-test`의 방식을 `record`(기본) 또는 `threshold`로 고른다. `threshold`는 마지막 정상 반복의 평가 대상 케이스 결과만 합친 줄 커버리지가 기준값(퍼센트) 이상이어야 한다. 평가 대상이 아닌 테스트의 결과는 합치지 않는다. 분모는 `--classes`로 받은 클래스 폴더다. 계산과 결과 파일 읽기는 JaCoCo의 명령줄 도구로 한다. 컨테이너 안에서는 이미지에 든 것을 부르고, 호스트에서는 샌드박스 이미지(`bbtg-sandbox:local`, 환경 변수 `BBTG_SANDBOX_IMAGE`로 바꿀 수 있다)의 일회용 컨테이너로 부른다.
- 수용기준:
  - Given 방식을 적지 않은 설정, When 평가하면, Then 방식은 `record`다.
  - Given `record`와 클래스 폴더, When 케이스별 결과가 모두 있는 실행을 평가하면, Then 합친 줄 커버리지의 수치와 케이스별 수치가 JSON에 있고, 수치가 얼마든 이 규칙으로 미충족이 되지 않는다.
  - Given `record`이고 클래스 폴더가 없는 평가, When 평가하면, Then 수치 없이 케이스별 결과의 유무만 보고되고 충족이다.
  - Given `threshold`와 기준값 80, 합친 줄 커버리지가 80에 못 미치는 실제 예제, When 평가하면, Then 종료 코드는 1이고 수치와 기준값이 보고된다.
  - Given 같은 예제와 기준값을 그 수치보다 낮게 둔 설정, When 평가하면, Then 이 규칙의 지적이 없다.
  - Given `threshold`이고 `--classes`를 주지 않은 평가, When 평가하면, Then 종료 코드는 2다.
  - Given 방식에 모르는 값이나 0~100을 벗어난 기준값, When 형식만 평가하거나 전체를 평가하면, Then 설정 오류로 종료 코드 2다.
  - Given 평가 대상이 아닌 테스트의 결과 파일이 같은 폴더에 있는 실행, When `threshold`로 평가하면, Then 그 파일은 합친 수치에 들지 않는다.
  - Given 호스트에서 도는 평가와 샌드박스 이미지, When 케이스별 결과가 모두 있는 실행을 평가하면, Then 호스트에 JDK가 없어도 수치가 보고되고, 평가 뒤에 평가 도구가 띄운 컨테이너가 남지 않는다.
  - Given 호스트에서 도는 평가이고 샌드박스 이미지가 없는 경우, When 평가하면, Then 종료 코드는 2이고 이유가 보고된다.
- 검증 레벨: integration (실제 `.exec`와 클래스 파일을 가진 작은 고정 예제. 샌드박스 이미지 안과 호스트에서 돌린다. Docker 필요)

### REQ-092 — 지정한 도구가 선언으로 전달된다
- 유형: Functional
- 우선순위: Must
- 설명: 사용자가 정한 도구다. HTTP로 부르는 외부 서비스의 대역은 WireMock, HTTP가 아닌 TCP 상대의 대역은 Mountebank, 병렬 실행에서 케이스별 커버리지는 pjacoco 3.0. Mountebank는 원작자가 손을 떼고 조직으로 넘어갔으므로 받는 곳을 적는다(Docker 이미지 `bbyars/mountebank`, npm의 `@mbtest/mountebank`. npm의 옛 이름 `mountebank`는 2023년에 멈췄다). 이벤트 기반 동작 테스트를 쓰는 모듈에 적는다. 쓰는 법은 적지 않는다.
- 수용기준:
  - Given 저장소의 모듈 선언, When 이벤트 기반 동작 테스트를 쓰는 모듈의 본문을 읽으면, Then WireMock, Mountebank와 그것을 받는 곳(`bbyars/mountebank`, `@mbtest/mountebank`), pjacoco 3.0과 그것을 찾을 곳(`dev.testseam.pjacoco`)이 있다.
  - Given 같은 본문, When 읽으면, Then 테스트 환경을 갖추는 것(저장소와 중간 장치, 대역과 stub), 설정값에 따라 동작하는 대상은 기다리지 않고 설정을 넣어 곧 동작하게 한다는 것, 커버리지를 테스트 케이스마다 잰다는 것과 결과 파일의 이름, 결과를 둘 곳(`BBTG_EVAL_COVERAGE_DIR`)이 있다.
  - Given `agent.module_exposure: preload`인 정책, When 진입점을 실행하면, Then 에이전트가 받은 첫 메시지에 그 본문이 있다.
- 검증 레벨: integration

### REQ-093 — 샌드박스 이미지에 지정한 도구가 들어 있고 뜬다
- 유형: Functional
- 우선순위: Must
- 설명: 컨테이너 안에는 Docker가 없어 대역을 이미지로 띄울 수 없다. 그래서 WireMock의 단독 실행 JAR, Mountebank(`@mbtest/mountebank`와 Node), JaCoCo의 명령줄 도구 JAR를 판을 고정해 이미지에 넣는다. 위치와 부르는 방법은 메인 선언의 실행 환경에 적는다.
- 수용기준:
  - Given 네트워크가 끊긴 샌드박스 컨테이너, When WireMock을 띄워 stub 하나를 넣고 부르면, Then 넣은 응답이 돌아온다.
  - Given 같은 컨테이너, When Mountebank를 띄워 TCP 대역 하나를 만들고 그 포트로 바이트를 보내면, Then 정한 응답이 돌아온다.
  - Given 같은 컨테이너, When JaCoCo의 명령줄 도구로 고정 예제의 `.exec`를 읽으면, Then 실행 기록의 목록이 나온다.
  - Given 조립된 메인 선언, When 실행 환경 절을 읽으면, Then 세 도구의 위치가 있다.
  - Given 이 테스트, When 끝나면, Then 띄운 컨테이너가 남지 않는다.
- 검증 레벨: integration (Docker 필요)

### REQ-094 — 규칙의 목록과 뜻을 명령으로 본다
- 유형: Functional
- 우선순위: Must
- 설명: `bbtg-eval rules`. 컨테이너 안의 에이전트는 이 저장소의 규칙 폴더를 볼 수 없으므로 명령으로 준다. `--rules`를 받는다.
- 수용기준:
  - Given 기본 규칙 폴더, When `bbtg-eval rules`를 돌리면, Then 규칙마다 식별자, 종류(패턴 또는 구조), 지금의 수준(차단, 경고, 끔), 설명이 나오고 종료 코드는 0이다. 예외 주석의 형식도 나온다.
  - Given 한 규칙의 수준을 경고로 바꾼 규칙 폴더, When 그 폴더를 주어 돌리면, Then 그 규칙의 수준이 경고로 나온다.
  - Given 규칙 설정이 틀린 규칙 폴더, When 돌리면, Then 종료 코드는 2다.
- 검증 레벨: integration

### REQ-095 — 판단 층의 시험 대상은 저장소의 파일에서 읽는다
- 유형: Non-functional
- 우선순위: Must
- 설명: 대상 확인의 결과를 저장소의 파일 하나(시험 대상 표)에 적는다. 맥락마다 저장소, 바뀌지 않는 커밋, 그 저장소 안의 프로젝트 폴더(없으면 저장소 전체), 모듈, 출발점 사본에 적용할 패치, 요청문, 띄우는 방법, 쓰는 호스트 포트, 기대한 이벤트 태그, 결함(환경 변수 또는 정답지의 패치 경로), 사용자가 확정했는지가 있다. 정답지의 패치를 쓰는 표는 정답지 저장소와 그 바뀌지 않는 커밋도 적는다. 판단 층의 실행기는 이 파일만 읽는다. 실행마다 대상이 달라지지 않게 하기 위해서다.
- 수용기준:
  - Given 한 맥락의 항목이 없는 시험 대상 표, When 그 맥락의 실행기를 돌리면, Then 에이전트를 시작하지 않고 빠진 항목을 알리며 실패한다.
  - Given 사용자가 확정하지 않았다고 적힌 항목, When 실행기를 돌리면, Then 시작하지 않는다.
  - Given 커밋이 가지 이름으로 적힌 항목, When 표를 읽으면, Then 거부된다.
  - Given 다 갖춘 항목과 가짜 런타임, When 실행기를 돌리면, Then 그 커밋의 사본에서 그 요청문으로 실행된다.
  - Given 프로젝트 폴더가 적힌 항목, When 출발점 사본을 만들면, Then 사본의 뿌리는 그 폴더의 내용이고, 저장소의 다른 폴더의 파일은 사본의 작업 폴더에도 git 객체에도 없다.
  - Given 정답지의 패치를 결함으로 적었는데 정답지 저장소와 커밋이 없는 표, When 표를 읽으면, Then 거부된다.
- 검증 레벨: integration (가짜 런타임)

### REQ-096 — 기준 커밋으로 평가할 파일을 고른다
- 유형: Functional
- 우선순위: Must
- 설명: `--base <커밋>`. 판단 층의 실행기가 이 인자로 에이전트가 만든 파일을 고른다. 뜻은 명령 계약에 있다. 평가하는 저장소는 에이전트가 쓴 것이라 그 저장소의 git 설정이 명령을 실행하게 할 수 있다(filter, fsmonitor 등). 그래서 호스트에서는 git을 네트워크가 없고 작업 폴더를 읽기 전용으로 건 일회용 컨테이너 안에서 돌린다(기존 REQ-039와 같은 이유다). 컨테이너 안에서 돌 때는 직접 부른다. 고른 경로가 작업 폴더 밖을 가리키면(심볼릭 링크) 평가하지 못한 것이다.
- 수용기준:
  - Given 기준 커밋 뒤에 커밋한 테스트 파일, 커밋하지 않고 고친 테스트 파일, 새로 만들어 추적되지 않는 도우미 파일이 있는 저장소, When `--base`로 형식을 평가하면, Then 셋이 모두 평가 대상이다.
  - Given 기준 커밋 뒤에 `src/main` 아래의 파일이 바뀐 저장소, When 평가하면, Then 그 파일은 평가 대상이 아니다.
  - Given 기준 커밋 뒤에 지워진 테스트 파일, When 평가하면, Then 오류 없이 그 파일을 뺀다.
  - Given `--files`도 `--base`도 주지 않은 명령, When 돌리면, Then 종료 코드는 2다.
  - Given 없는 커밋을 준 명령, When 돌리면, Then 종료 코드는 2다.
  - Given 저장소의 git 설정이 filter나 fsmonitor로 표시 파일을 쓰는 명령을 정해 둔 저장소, When 호스트에서 `--base`로 평가하면, Then 저장소 안팎 어디에도 그 표시 파일이 생기지 않고 종료 코드는 1이 아니다.
  - Given 샌드박스 이미지가 없는 호스트, When `--base`로 평가하면, Then 종료 코드는 2이고 `--files`를 쓰라는 안내가 나온다.
  - Given 작업 폴더 밖의 파일을 가리키는 심볼릭 링크인 `.java` 파일, When `--base`나 `--files`로 평가하면, Then 종료 코드는 2이고 그 파일의 내용이 출력과 JSON에 없다.
  - Given 평가가 끝난 뒤, When 평가 도구가 띄운 컨테이너를 보면, Then 남아 있지 않다.
- 검증 레벨: integration (호스트의 `--base`는 Docker 필요)

## 기존 요구사항의 변경

이 설계로 기존 요구사항명세의 문장이 바뀐다. 번호는 그대로다. 아래가 바뀐 뒤의 문장이고, 기존 문서와 어긋나는 곳에서는 이 표가 우선한다. 기존 문서와 그 수용 테스트를 이 표대로 고치는 것을 계획의 앞쪽 작업으로 두고, 기본값을 바꾸는 코드보다 먼저 한다.

| 번호 | 바뀌는 것 |
|---|---|
| REQ-001 | 수용기준: Given 요청 본문, 트리거 인자, `agent.module_exposure: delegate`인 정책, When 진입점을 실행하면, Then 첫 입력에 요청 본문이 글자 그대로 있고 트리거 정보, 작업 폴더 경로, 정책 요약, 모듈 목록이 있다. 런타임 스킬 방식에서는 모듈 목록 대신 스킬이 런타임의 기능으로 주어졌다는 줄이 있다(REQ-078의 둘째 수용기준이 본다) |
| REQ-003 | 수용기준: Given `agent.module_exposure: delegate`인 정책과 새 모듈 폴더 하나, When 진입점을 실행하면, Then 코드 수정 없이 첫 입력의 모듈 목록에 그 모듈이 있다. 런타임 스킬 방식에서는 새 모듈이 스킬 묶음에 나타난다(`tests/harness/test_exposure.py`의 기존 테스트가 본다) |
| REQ-013, REQ-014, REQ-015 | 인자 `where`가 더해진다. 주지 않으면 행위가 같다 |
| "알려진 공백"의 `agent.module_exposure` 줄 | 기본값이 REQ-077로 요구사항이 됐다고 고친다 |
| 기본값이 `delegate`임을 전제한 기존 테스트 | 기본 정책을 그대로 쓰면서 스킬이 주어지지 않는 것을 보는 테스트는 `delegate`를 명시하게 고친다. 리뷰어가 든 것은 `tests/harness/test_claude_adapter.py::test_claude_command_isolated_from_global_config`와 `tests/harness/test_exposure.py::test_other_modes_keep_the_runtime_closed`다. 계획의 그 작업에서 전체 스위트를 돌려 나머지를 찾는다 |

## 추적 매트릭스

| REQ-ID | 요구사항 | 수용 테스트 | Level | Status |
|--------|----------|-------------|-------|--------|
| REQ-048 | 제품 코드를 쓰는 테스트 지적 | tests/evaluator/test_format_rules.py::test_req048_out_of_process | integration | 🟢 green |
| REQ-049 | 프로세스 안 기동 지적 | tests/evaluator/test_format_rules.py::test_req049_no_in_process_boot | integration | 🟢 green |
| REQ-050 | 고정 대기 지적 | tests/evaluator/test_format_rules.py::test_req050_no_fixed_wait | integration | 🟢 green |
| REQ-051 | DB 조회 단언 없음 지적 | tests/evaluator/test_format_rules.py::test_req051_db_compare | integration | 🟢 green |
| REQ-052 | 병렬 실행 꺼짐 지적 | tests/evaluator/test_format_rules.py::test_req052_parallel_on | integration | 🟢 green |
| REQ-053 | 이벤트 종류 없음 지적 | tests/evaluator/test_format_rules.py::test_req053_event_declared | integration | 🟢 green |
| REQ-054 | 이유 없이 끈 테스트 경고 | tests/evaluator/test_format_rules.py::test_req054_no_unexplained_skip | integration | 🟢 green |
| REQ-055 | 도우미 파일에 테스트 규칙 미적용 | tests/evaluator/test_format_rules.py::test_req055_helpers_exempt_from_test_only_rules | integration | 🟢 green |
| REQ-056 | 패턴 규칙 추가에 코드 수정 없음 | tests/evaluator/test_rules_config.py::test_req056_added_pattern_rule_applies | integration | 🟢 green |
| REQ-057 | 수준과 켬/끔은 설정 | tests/evaluator/test_rules_config.py::test_req057_level_and_switch_from_config, tests/evaluator/test_rules_config.py::test_req057_structure_rule_levels | integration | 🟢 green |
| REQ-058 | 이유를 붙인 예외만 | tests/evaluator/test_rules_config.py::test_req058_ignore_needs_a_reason, tests/evaluator/test_rules_config.py::test_req058_file_level_ignore, tests/evaluator/test_rules_config.py::test_req058_ignore_above_the_test_annotation_of_a_method_finding | integration | 🟢 green |
| REQ-059 | 형식 판정의 결정성 | tests/evaluator/test_format_rules.py::test_req059_format_verdict_is_deterministic | integration | 🟢 green |
| REQ-060 | 반복 실패는 미충족, 불안정 보고 | tests/evaluator/test_validity.py::test_req060_repeats_and_flaky | integration | 🟢 green |
| REQ-061 | 테스트 집합 어긋남 | tests/evaluator/test_validity.py::test_req061_test_set_must_match | integration | 🟢 green |
| REQ-062 | 돌리지 못하면 종료 코드 2 | tests/evaluator/test_validity.py::test_req062_not_evaluated | integration | 🟢 green |
| REQ-063 | 결함 주입 | tests/evaluator/test_validity.py::test_req063_fault_run | integration | 🟢 green |
| REQ-064 | 표식 단 Docker 자원 | tests/evaluator/test_leftovers.py::test_req064_marked_docker_leftovers, tests/evaluator/test_leftovers.py::test_req064_docker_that_breaks_during_the_evaluation_is_not_a_skipped_check | integration | 🟢 green |
| REQ-065 | 컨테이너 안 남은 프로세스 | tests/evaluator/test_leftovers.py::test_req065_leftover_processes_in_container | integration | 🟢 green |
| REQ-066 | 시간 초과 시 자식까지 종료 | tests/evaluator/test_leftovers.py::test_req066_timeout_kills_the_group, tests/evaluator/test_leftovers.py::test_req066_survivors_of_the_command_group_are_ended_and_make_the_run_unmet, tests/evaluator/test_leftovers.py::test_req066_background_process_ended_before_the_command_returns_is_fine, tests/evaluator/test_leftovers.py::test_req066_survivor_creating_a_marked_container_after_the_command_returned_is_stopped | integration | 🟢 green |
| REQ-067 | 형식만 방식, 반복 횟수 | tests/evaluator/test_validity.py::test_req067_format_only_and_repeat_count | integration | 🟢 green |
| REQ-068 | JSON과 종료 코드 | tests/evaluator/test_output.py::test_req068_json_and_exit_codes | integration | 🟢 green |
| REQ-069 | 이미지 안에서 실제 프로젝트 평가 | tests/evaluator/test_in_sandbox.py::test_req069_maven_project_in_sandbox | E2E | 🟢 green |
| REQ-070 | 호스트에서 최종 확인 | tests/harness/test_commit.py::test_req070_final_check_on_host | integration | 🟢 green |
| REQ-071 | 호스트 확인 거부 | tests/harness/test_commit.py::test_req071_host_check_refused_when_off | integration | 🟢 green |
| REQ-072 | git은 컨테이너 안 | tests/harness/test_commit.py::test_req072_git_stays_in_container | integration | 🟢 green |
| REQ-073 | 호스트 명령이 평가 도구를 찾음 | tests/harness/test_command.py::test_req073_host_command_finds_evaluator, tests/harness/test_commit.py::test_req073_host_verification_finds_evaluator | integration | 🟢 green |
| REQ-074 | 호스트 명령 시간 초과 | tests/harness/test_command.py::test_req074_host_timeout_kills_children, tests/harness/test_command.py::test_req074_child_left_running_after_the_command_returned_is_ended | integration | 🟢 green |
| REQ-075 | 새 선언 전달 | tests/harness/test_entry.py::test_req075_event_declarations_delivered | integration | 🟢 green |
| REQ-076 | 평가 정책 | tests/harness/test_policy.py::test_req076_evaluation_policy | integration | 🟢 green |
| REQ-077 | 기본값 native_skill | tests/harness/test_exposure.py::test_req077_default_is_native_skill | integration | 🟢 green |
| REQ-078 | 스킬 기능 없는 런타임 | tests/harness/test_exposure.py::test_req078_fallback_without_skill_support | integration | 🟢 green |
| REQ-079 | B1 API 호출 배치 | tests/judgement/test_event_contexts.py::test_req079_api_triggered_batch | E2E | 🔴 planned |
| REQ-080 | B2 compose 메시지 수신 | tests/judgement/test_event_contexts.py::test_req080_message_on_compose | E2E | 🔴 planned |
| REQ-081 | B3 프로세스 실행 | tests/judgement/test_event_contexts.py::test_req081_process_run | E2E | 🔴 planned |
| REQ-082 | B4 시간 이벤트 | tests/judgement/test_event_contexts.py::test_req082_time_event | E2E | 🔴 planned |
| REQ-083 | B5 Spring Boot가 아닌 대상 | tests/judgement/test_event_contexts.py::test_req083_non_boot_target | E2E | 🔴 planned |
| REQ-084 | B6 결함 주입 | tests/judgement/test_event_contexts.py::test_req084_fault_caught | E2E | 🔴 planned |
| REQ-085 | B7 커밋 전 평가 | 측정: docs/checks/event-contexts.md | E2E (측정) | 🔵 측정만 |
| REQ-086 | B8 compose 결함 주입 | tests/judgement/test_event_contexts.py::test_req086_fault_caught_on_compose | E2E | 🔴 planned |
| REQ-087 | 기존 맥락 회귀 | tests/judgement/test_contexts.py, tests/judgement/test_stability.py (REQ-022~REQ-029, REQ-032의 기존 판정 테스트를 새 기본값으로) | E2E | 🔴 planned |
| REQ-088 | 호스트 맥락 실행기의 안전 장치 | tests/harness/test_event_runner.py::test_req088_host_runner_guards | integration | 🟢 green |
| REQ-089 | 확인용 명령의 기록 | tests/harness/test_commit.py::test_req089_verify_command_recorded_whole | integration | 🟢 green |
| REQ-090 | 케이스별 커버리지 결과의 존재 | tests/evaluator/test_coverage.py::test_req090_coverage_per_test_case, tests/evaluator/test_coverage.py::test_req090_rule_off_does_not_use_coverage, tests/evaluator/test_coverage.py::test_req090_warn_level_is_reported_only, tests/evaluator/test_coverage.py::test_req090_files_are_found_by_listing_not_by_following_links, tests/evaluator/test_coverage.py::test_req090_a_replaced_coverage_folder_is_not_read, tests/evaluator/test_coverage.py::test_req090_names_with_special_characters_are_passed_as_arguments, tests/evaluator/test_coverage.py::test_req090_a_name_from_a_report_never_leaves_the_coverage_folder, tests/evaluator/test_coverage.py::test_req090_jacoco_failing_for_every_file_is_not_evaluated, tests/evaluator/test_coverage.py::test_req090_listing_is_bounded, tests/evaluator/test_coverage.py::test_req090_too_many_files_for_one_test_are_not_inspected, tests/evaluator/test_coverage.py::test_req090_total_files_inspected_is_bounded, tests/evaluator/test_coverage.py::test_sigterm_during_jacoco_leaves_no_container | integration | 🟢 green |
| REQ-091 | 재서 남김과 기준값 | tests/evaluator/test_coverage.py::test_req091_record_or_threshold, tests/evaluator/test_coverage.py::test_req091_classes_paths_are_checked, tests/evaluator/test_coverage.py::test_req091_in_the_sandbox_image_jacoco_is_called_directly, tests/evaluator/test_coverage.py::test_req091_reports_per_case_are_bounded_and_say_so, tests/evaluator/test_coverage.py::test_req091_classes_folder_the_command_creates_is_used, tests/evaluator/test_coverage.py::test_req091_classes_folder_replaced_by_a_link_is_refused, tests/evaluator/test_coverage.py::test_req091_classes_folder_never_created_is_not_evaluated, tests/evaluator/test_coverage.py::test_threshold_is_compared_exactly_and_rounding_never_shows_the_threshold, tests/evaluator/test_coverage.py::test_jacoco_work_has_one_overall_budget, tests/evaluator/test_coverage.py::test_jacoco_budget_overrun_is_exit_2_through_the_cli, tests/evaluator/test_coverage.py::test_the_counts_of_many_sections_are_read, tests/evaluator/test_coverage.py::test_a_malformed_counts_file_is_an_error, tests/evaluator/test_coverage.py::test_a_section_count_that_differs_from_the_file_count_is_an_error_not_an_index_error, tests/evaluator/test_coverage.py::test_only_counts_cross_the_container_boundary, tests/evaluator/test_coverage.py::test_a_malformed_counts_file_from_the_tool_is_exit_2_through_the_cli, tests/evaluator/test_coverage.py::test_a_threshold_with_more_than_two_decimals_is_a_configuration_error, tests/evaluator/test_coverage.py::test_req091_classes_path_through_an_alias_is_checked_in_the_working_folder, tests/evaluator/test_coverage.py::test_a_classes_path_inside_the_working_folder_is_accepted, tests/evaluator/test_coverage.py::test_a_link_to_the_working_folder_whose_target_was_replaced_is_refused, tests/evaluator/test_coverage.py::test_an_alias_of_the_working_folder_with_a_planted_link_is_refused, tests/evaluator/test_coverage.py::test_links_that_stay_outside_the_working_folder_are_followed, tests/evaluator/test_coverage.py::test_a_link_as_the_last_component_is_refused, tests/evaluator/test_coverage.py::test_a_link_loop_is_refused_without_hanging, tests/evaluator/test_coverage.py::test_req091_classes_link_to_a_replaced_folder_is_refused_through_the_cli, tests/evaluator/test_coverage.py::test_a_killed_direct_call_leaves_no_scratch_folder, tests/evaluator/test_coverage.py::test_a_report_file_beyond_the_output_limit_is_an_error, tests/evaluator/test_coverage.py::test_what_the_script_leaves_in_the_output_folder_is_bounded_in_total | integration | 🟢 green |
| REQ-092 | 지정한 도구의 전달 | tests/harness/test_entry.py::test_req092_named_tools_declared | integration | 🟢 green |
| REQ-093 | 이미지에 든 지정 도구 | tests/harness/test_sandbox_tools.py::test_req093_named_tools_run_in_sandbox, tests/harness/test_sandbox_tools.py::test_req093_declaration_names_the_tool_locations | integration | 🟢 green |
| REQ-094 | 규칙 목록 명령 | tests/evaluator/test_rules_config.py::test_req094_rules_command | integration | 🟢 green |
| REQ-095 | 시험 대상 표 | tests/harness/test_event_runner.py::test_req095_targets_come_from_the_table | integration | 🟢 green |
| REQ-096 | 기준 커밋으로 파일 고르기 | tests/evaluator/test_output.py::test_req096_base_selects_changed_files | integration | 🟢 green |

Coverage: 40/48 green (83%) — target 100% (대상: Must 47 + 미연기 Should 1) — 측정만: 1 (REQ-085)

## 설계 문서와의 대응

| 설계 문서 | 요구사항 |
|---|---|
| 2.1 다루는 테스트의 정의 | REQ-075, 판단 층은 REQ-079~REQ-083 |
| 4.1 선언 문서 | REQ-075 |
| 4.2 형식 | REQ-048~REQ-059 |
| 4.2 유효성, 표식, 결함 주입 | REQ-060~REQ-067 |
| 4.2 케이스별 커버리지 | REQ-090, REQ-091 |
| 4.2 이미지에 넣는 도구 | REQ-093 |
| 2.1, 4.1 테스트 환경, 설정 주입, 지정한 도구 | REQ-092, 판단 층은 REQ-079~REQ-083 |
| 4.2 입력, 출력, 어디서 도는가 | REQ-068, REQ-069, REQ-073, REQ-094, REQ-096 |
| 4.3 harness의 변경 | REQ-070~REQ-074, REQ-089 |
| 4.4 정책 파일 | REQ-076~REQ-078 |
| 4.5 호스트 실행의 뒷정리 | REQ-064, REQ-080 |
| 5 시험 대상 표 | REQ-095 |
| 6.1 E1~E10 | REQ-048~REQ-069 |
| 6.1 E11, E13 | REQ-090, REQ-091 |
| 6.1 E12 | REQ-094, REQ-096 |
| 6.1 H11~H15 | REQ-070~REQ-078 |
| 6.1 H16, H17 | REQ-092, REQ-093 |
| 6.1 H18, H19 | REQ-089, REQ-088, REQ-095 |
| 6.2 B1~B8, 회귀 | REQ-079~REQ-087 |

## 알려진 공백

- **기대값이 계약에서 나왔는지는 요구사항으로 판정하지 않는다.** 사람이 읽는 점검표로 보고 보고서에 적는다. 결함 주입(REQ-084, REQ-086)은 주어진 결함에 1개 이상의 테스트가 실패하는지만 본다.
- **에이전트가 정책의 평가 범위를 지켰는지는 판정하지 않는다.** REQ-076은 값이 전달되는 것만 본다. 평가를 했는지는 REQ-085가 재서 보고한다.
- **표식 없이 띄운 컨테이너는 미충족이 되지 않는다.** REQ-064는 보고만 한다. 호스트에 남은 것은 REQ-080의 실행기가 실행 전후의 컨테이너 목록을 비교해 본다. 같은 컴퓨터의 다른 작업과 겹치면 그 비교가 틀릴 수 있다.
- **Gradle 프로젝트의 실제 실행은 검증하지 않는다.** REQ-052가 설정 파일을 읽는 것만 본다. 샌드박스 이미지에 Gradle이 없다.
- **REQ-082의 대상은 만든 것이고, REQ-083의 대상은 `batch-samples`의 `spring-batch-samples`다**(사용자 확정 2026-12-23). REQ-082는 `messaging-samples`의 사본에 이 저장소의 스케줄러 패치를 적용한다. `batch-samples`에는 아무것도 올리지 않았다.
- **호스트 명령을 쓰는 맥락에서는 에이전트가 정답지에 닿는 것을 막지 못한다.** 호스트 명령은 사용자의 권한으로 돌므로 정답지 저장소를 받을 수 있다. 채점은 그 실행의 기록에 정답지 저장소의 이름이 나오면 불합격으로 처리한다. 이름을 숨기고 받는 것은 잡지 못한다.
- **결함 채점은 커밋을 새로 꺼낸 사본에서 돈다.** 에이전트의 세션이 남긴 빌드 결과물은 없다. 확인용 명령이 대상을 스스로 빌드하지 않으면 결함 채점도 일반 채점도 평가하지 못한 것이 된다.
- **판단 층의 채점도 평가 도구와 같은 신뢰 경계를 가진다.** 확인용 명령의 코드는 채점 컨테이너 안에서 평가 도구와 같은 사용자로 돈다. 평가 결과는 공유 폴더가 아니라 평가 도구의 표준 출력으로 받지만, 그 코드가 평가 도구의 프로세스를 직접 공격하는 것은 막지 못한다.
- **의존성 캐시는 실행과 채점마다 일회용 사본을 쓴다.** 에이전트가 실행 중에 받은 의존성은 채점용 사본에 없어 채점할 때 다시 받는다. Maven Central이 요청을 거부하면(429) 그 채점은 평가하지 못한 것이 된다.
- **JUnit 4로 쓴 테스트는 다루지 않는다.**
- **커버리지 결과가 그 케이스의 것인지는 보지 않는다.** REQ-090은 이름이 맞는 파일이 있고 비어 있지 않은지만 본다. 다른 케이스의 결과를 베껴 둔 것은 가리지 못한다.
- **매개변수가 있는 테스트는 메서드 단위로 본다.** pjacoco 3.0은 호출마다 `#메서드[N].exec`를 낸다(대상 확인에서 돌려 보았다). REQ-090은 메서드 하나의 파일과 호출별 파일을 모두 받아들이고, 호출 수만큼 파일이 있는지는 보지 않는다.
- **커버리지 폴더는 실행 명령이 쓴 자료로 본다.** 케이스의 파일은 폴더의 항목을 나열해 이름을 문자열로 견주어 찾는다. 링크나 일반 파일이 아닌 항목은 열지 않고, 이름이 맞으면 문제(종료 코드 2)로 보고한다. 항목이 10만 개를 넘거나 파일이 200MB를 넘는 폴더는 읽지 않는다. 이름에 줄바꿈이 든 파일은 JaCoCo에 넘기지 않고 그 케이스의 지적으로 본다. JaCoCo가 읽지 못한 파일은 그 케이스의 지적이고, 모든 파일을 읽지 못하면 종료 코드 2다.
- **케이스별 줄 커버리지는 케이스마다 JaCoCo를 한 번 더 부른다.** 케이스가 아주 많으면 `--classes`를 준 평가가 느려진다(같은 컨테이너 안에서 JVM을 케이스 수만큼 더 띄운다). 호스트의 Docker가 느린 컴퓨터에서는 컨테이너 하나를 띄우는 데만도 수 초가 든다.
- **기준값 방식의 분모는 호출하는 쪽이 정한 클래스 폴더다.** 그 폴더가 평가할 폴더 안에 있으면 실행 명령이 클래스 파일을 지우거나 더할 수 있다. 그래서 기준값은 빌드 산출물을 건드리지 않는 저장소에서만 뜻이 있다.
- **JaCoCo 작업의 상한.** 한 평가의 JaCoCo 작업은 전체 900초 안에 끝나야 하고(넘으면 컨테이너를 지우고 종료 코드 2), 한 테스트에 결과 파일이 1000개를 넘으면 그 테스트의 지적, 평가 전체로 5000개를 넘으면 종료 코드 2다. 테스트별 줄 커버리지는 500개까지만 계산하고 나머지는 null이며 `coverage.note`에 적는다.
- **시간 이벤트의 테스트는 케이스별 커버리지가 빈다.** 대상 확인에서 스케줄러가 돈 코드는 pjacoco의 케이스별 파일에 들어가지 않았다(실행 기록 0). 그런 테스트는 이유를 붙인 예외 주석으로 `coverage-per-test`에서 뺀다.
- **묶음을 떠난 프로세스는 끝내지 못한다.** REQ-066과 REQ-074는 프로세스 묶음에 남은 것만 보장한다.
- **Mountebank는 사실상 한 사람이 유지한다.** 설계 9절에 적었다. 대체 후보는 MockServer다.
- **에이전트가 대역과 설정 주입을 실제로 썼는지는 판정하지 않는다.** REQ-092는 선언에 적혀 있는지만 본다. 판단 층에서는 사람이 읽는 점검표로 본다. 대역이 필요한 시험 대상이 정해지면 요구사항으로 올릴지 정한다.
- **pjacoco가 가르지 못하는 경우가 있다.** 스케줄러 같은 배경 스레드와 Kafka의 배치 리스너다. 그런 케이스는 이유를 붙인 예외로 뺀다. 예외가 많아지는지는 판단 층에서 세어 보고한다.
- **`db-compare`는 조회한 값이 단언에 쓰였는지를 보지 않는다.** 조회와 단언이 함께 있는지만 본다. 조회한 값을 버리고 다른 것을 단언하는 테스트는 통과한다. 결함 주입과 사람의 점검표가 일부를 보완한다.
- **전체 평가는 평가받는 저장소의 코드를 평가 도구와 같은 권한으로 돌린다.** 실행 명령이 돌리는 테스트 코드는 평가 도구의 프로세스와 같은 사용자, 같은 컨테이너(또는 같은 호스트)에서 돈다. 평가 도구를 일부러 공격하는 코드(평가 도구의 메모리를 고치거나, 묶음을 떠난 프로세스가 결과 파일을 나중에 바꿔 쓰는 것)는 막지 못한다. 그래서 전체 평가의 판정은 평가 도구를 공격하지 않는 저장소에 대해서만 믿을 수 있다. 형식만 평가하는 방식은 저장소의 코드를 실행하지 않으므로 이 한계 밖이다.
- **컨테이너 안의 평가 도구는 새 컨테이너에서만 믿을 수 있다.** 샌드박스 컨테이너는 root로 돈다. 에이전트의 코드가 먼저 돈 컨테이너에서는 평가 도구의 파일 자체를 바꿔 놓을 수 있다. 사람의 채점과 판단 층의 채점은 새 컨테이너에서 한다. 컨테이너를 띄우는 쪽이 주는 환경 변수(`LD_PRELOAD`, `PATH` 등)는 믿는다.
- **`out-of-process`는 리플렉션으로 쓰는 것을 보지 않는다.**
- **`out-of-process`는 제품 클래스를 파일의 경로로만 안다.** 제품 코드를 읽지 않기 때문이다. 그래서 파일 이름과 클래스 이름이 다른 Kotlin 파일, 한 파일에 든 둘째 최상위 클래스, 소스 폴더를 `src/main/java`가 아닌 곳으로 바꾼 프로젝트의 제품 클래스는 알아보지 못한다.
- **직접 만든 합성 애너테이션으로 표시한 테스트는 테스트로 보지 않는다.** JUnit 5의 다섯 표시가 직접 달린 메서드만 테스트다. `@Tag`도 `org.junit.jupiter.api`의 것이 직접 달린 것만 센다.
- **파서가 읽지 못하는 Java 소스는 평가하지 못한 것이 된다.** 문법 오류가 있는 파일, 파서가 모르는 새 문법, 리터럴 밖에 유니코드 이스케이프(`\u0041`)를 쓴 파일이 그렇다. 일부만 읽은 채 통과시키지 않기 위해서다.
- **`parallel-on`은 빌드 설정을 다 따라가지 못한다.** Maven의 프로필, 실행(execution)별 설정, 속성 치환(`${...}`), Gradle의 조건문과 다른 테스트 태스크는 읽지 않는다. 그런 곳에서만 켠 프로젝트는 지적이 나고, 이유를 붙인 예외로 둘 수 있다.
- **`--base`는 저장소의 `.gitignore`를 믿는다.** 추적되지 않고 무시 목록에 든 새 파일은 고르지 않는다. 심볼릭 링크인 폴더도 따라가지 않는다. 하위 폴더에 따로 둔 git 저장소에 Java 파일이 있으면 평가하지 못한 것이 된다.
- **결과 보고서가 실제로 돈 테스트의 것인지는 가리지 못한다.** 보고서는 실행 명령이 쓴다. 평가 대상의 클래스와 메서드 이름으로 통과를 적어 둔 보고서는 통과로 읽힌다. 평가 도구는 보고서의 이름을 문자열로만 견주고, 경로나 명령을 만드는 데 쓰지 않는다.
- **추상 클래스와 인터페이스의 테스트는 이름으로 이어 본다.** 테스트 메서드를 가진 추상 클래스나 인터페이스는 다음 둘 가운데 하나면 실행된 것으로 본다. ① 평가 대상인 테스트 파일의 구체 클래스가 `extends`나 `implements`로, 직접 또는 다른 선택된 타입을 거쳐 그 타입을 물려받는다. 이름은 적힌 이름의 마지막 마디로 잇는다. ② 그 실행의 결과 보고서에 한 클래스 이름 아래로 그 타입의 테스트 메서드 이름이 모두 있다. 선택되지 않은 하위 클래스가 돌린 경우가 여기에 든다. 둘 다 아니면 그 타입을 `missing_classes`에 넣고 미충족이다. 같은 단순 이름의 다른 타입이나 같은 메서드 이름을 가진 무관한 클래스와는 가리지 못한다. 이런 타입의 메서드는 메서드 단위로 보지 않는다.
- **메서드 단위 검사는 보고서의 테스트 이름이 Java 메서드 이름으로 시작한다고 가정한다.** Surefire, Failsafe, Gradle이 기본으로 그렇게 쓴다. 표시 이름(display name)을 쓰도록 설정한 빌드에서는 실제로 돈 메서드가 빠진 것으로 보고되어 미충족(종료 코드 1)이 된다. 실제 Maven 출력이 맞는지는 뒤 task에서 실제 실행으로 확인한다.
- **호스트 포트의 사전 확인과 실행 전후의 컨테이너 비교는 다른 작업과 겹치면 틀릴 수 있다.** 에이전트가 실행 중에 띄우는 것에는 평가 도구의 표식을 강제할 수 없기 때문이다. 호스트를 쓰는 맥락은 다른 작업이 없는 때에 순차로 돌린다.

## 리뷰 기록 (2026-12-22)

두 벤더가 읽었다. GPT(kiro, `gpt-5.6-terra`) 6건, Gemini(agy, `gemini-4-neon-high`) 11건. 둘 다 "수정 필요"였다.

| 지적 | 판정 | 반영 |
|---|---|---|
| GPT 1, Gemini 7. `db-compare`가 조회만 해도 통과한다 | 일부 받아들임 | 조회와 단언이 함께 있어야 하고 쓰기만 하는 것은 조회가 아니라고 적었다. 값의 흐름은 보지 않는다(알려진 공백) |
| GPT 2. 명령의 계약이 없다 | 받아들임 | "평가 도구의 명령 계약" 절 |
| GPT 3, Gemini 8. REQ-080의 포트 확인과 전후 비교가 불안정하고, 안전 장치가 비용 드는 테스트에만 묶여 있다 | 일부 받아들임 | 안전 장치를 REQ-088로 떼었다. 에이전트가 띄우는 것에는 표식을 강제할 수 없어 전후 비교는 남겼다(알려진 공백) |
| GPT 4. 기존 요구사항과 어긋난 채로 둔다 | 받아들임 | 바뀐 문장을 이 문서에 적고, 이 표가 우선하며 코드보다 먼저 고친다고 적었다 |
| GPT 5, Gemini 6. 런타임의 스킬 기능 계약과 기록 위치, 시스템 프롬프트 | 받아들임 | REQ-077, REQ-078 |
| GPT 6. 전체 이름으로 쓰는 제품 클래스 | 받아들임 | REQ-048 |
| Gemini 1. 테스트 파일 0개와 도우미만 넘긴 경우가 어긋난다 | 받아들임 | REQ-055, REQ-062 |
| Gemini 2. 실행기가 실행 명령을 어디서 얻는지 없다 | 받아들임 | 읽는 법, REQ-089 |
| Gemini 3. REQ-087의 번호 범위와 판정 테스트가 사실과 다르다 | 받아들임 | REQ-087 |
| Gemini 4. 종료 코드 1과 2의 순서, 건너뛴 테스트 | 받아들임 | 명령 계약, REQ-062, REQ-063 |
| Gemini 5. 결과 보고서에는 태그가 없다 | 받아들임 | REQ-068, 공통 판정 ④ |
| Gemini 9. compose 프로젝트 이름, 결함 실행 뒤의 남은 것 | 받아들임 | REQ-064, REQ-086 |
| Gemini 10. 로그인 셸이 `PATH`의 순서를 바꾼다 | 받아들임 | REQ-073 |
| Gemini 11. 작은 경계들 | 일부 받아들임 | 시간 상한의 기본값, 수준을 적지 않은 규칙, 병렬을 명시적으로 끈 경우, 네트워크 없는 실행을 넣었다. 나머지는 계획에서 다룬다 |

### 두 번째 리뷰 (2026-12-22, 커버리지와 지정 도구를 더한 뒤)

GPT(kiro, `gpt-5.6-terra`) 4건 "조건부 승인", Gemini(agy, `gemini-4-neon-high`) 10건 "수정 필요".

| 지적 | 판정 | 반영 |
|---|---|---|
| GPT 1, Gemini 6. 모듈 초안이 쓰는 `bbtg-eval rules`가 계약에 없다. `--base`의 뜻과 수용기준이 없다 | 받아들임 | 명령 계약, REQ-094, REQ-096 |
| GPT 2. 대상 확인의 결과를 실행기가 읽는 파일이 없다 | 받아들임 | REQ-095 |
| GPT 3. 호스트 전체의 전후 비교와 포트 확인은 다른 작업과 겹치면 틀린다 | 일부 받아들임 | REQ-080, REQ-088에 환경 실패로 빼고 다시 도는 길을 넣었다. 호스트 전체의 잠금은 두지 않는다. 한 사람이 쓰는 컴퓨터이고, 에이전트가 띄우는 것에 표식을 강제할 수 없어 전후 비교는 남긴다 |
| GPT 4. 프로세스 묶음으로는 묶음을 떠난 자식을 끝내지 못한다 | 받아들임 | REQ-066, REQ-074의 범위를 좁혀 적었다 |
| Gemini 1. 커버리지 폴더를 실행 명령과 실행기가 함께 알 방법이 없다 | 받아들임 | 명령 계약(`BBTG_EVAL_COVERAGE_DIR`, 기본 위치, 반복마다 새 폴더), REQ-090 |
| Gemini 2. 호스트에서 JaCoCo를 부를 방법이 없다 | 받아들임 | REQ-091(샌드박스 이미지의 일회용 컨테이너) |
| Gemini 3. 컨테이너의 첫 프로세스가 자식을 거두지 않아 좀비가 남은 프로세스로 잡힌다 | 받아들임 | REQ-065 |
| Gemini 4. REQ-078이 첫 메시지를 보지 않는다. 기본값을 바꾸면 깨지는 테스트 둘이 빠졌다 | 받아들임 | REQ-078, 기존 요구사항의 변경 |
| Gemini 5. 이미지에 WireMock과 Mountebank가 있는지 보지 않는다 | 받아들임 | REQ-093 |
| Gemini 7. "그 실행의 기록"이 어느 파일인지, 다른 도구의 잘림 | 받아들임 | REQ-078, REQ-089 |
| Gemini 8. JUnit 5의 병렬 조건, 보고서의 테스트 이름과 결과 파일 이름, 반복 사이의 묵은 파일 | 받아들임 | REQ-052, REQ-090 |
| Gemini 9. 종료 코드의 순서에 설정 오류가 없다. "실행된 테스트 0개"가 전체인지 평가 대상인지. 예외 주석의 위치 | 받아들임 | 명령 계약, REQ-058 |
| Gemini 10. 대응표에 E11과 H16이 없다. 기존 모듈의 변경을 보지 않는다. 멈춘 컨테이너, 표식의 글자 | 받아들임 | 대응표, REQ-075, REQ-080, REQ-088, 명령 계약 |
