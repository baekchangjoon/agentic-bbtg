# backend-samples 5개 대상에서 테스트 생성 확인 (2026-12-22 ~ 12-23)

`baekchangjoon/backend-samples`(`7cf037f`)의 다섯 프로젝트에 도구를 세 번 돌렸다. 처음에는 요청에 행위를 적지 않았고, 두 번째는 같은 요청으로 다시 불렀고, 세 번째는 브랜치 커버리지 목표를 줬다. 만들어진 테스트는 모델 없이 다시 확인했다.

같은 날 오전의 확인(`docs/checks/2026-12-22-target-projects-eval.md`)과 대상의 출처, 도구의 버전이 다르다. 그 문서의 결과와 직접 비교하지 않는다.

## 요약

- **1회차:** 5개 모두 테스트를 만들어 커밋했다. 깨끗한 컨테이너에서 두 번씩 다시 돌려 모두 통과했고, 서비스에 넣은 결함 18개를 모두 잡았다. 빌드 산출물이 섞인 커밋은 없다.
- **2회차 (같은 요청):** 5개 모두 "할 일 없음"으로 판단했다. 스스로 범위를 넓힌 실행은 없다.
- **3회차 (브랜치 커버리지 60% 요청):** 5개 모두 지금 수치부터 확인했다. 모자란 둘은 테스트를 더해 82%, 83%로 올렸고, 이미 넘은 하나와 분기가 없는 하나는 그대로 뒀고, 하나는 달성할 수 없다고 보고했다. 에이전트가 말한 수치는 따로 잰 값과 같았다.
- **3회차가 더한 테스트 138개의 품질:** 새 테스트가 지키는 코드에 결함 26개를 넣어 23개를 잡았다. 놓친 3개는 테스트를 읽고 미리 짚은 약점이다. petclinic의 HTML 폼 테스트 16개 중 2개는 어떤 응답이든 통과하는 느슨한 단언이다.
- 비용은 합계 3.65달러다(1회차 2.08, 2회차 0.14, 3회차 1.42). 1회차에는 계정 한도와 Maven Central 거절로 버린 실행 0.39달러가 들어 있다.

대상마다 회차당 1회 실행이라, 아래 숫자는 경향이 아니라 한 번의 결과다.

## 조건

- 워크트리 `~/agentic-bbtg-fresh-eval`, 브랜치 `eval/target-projects`
- 도구: `fresh/initial-build`(`f8c8d07`)에 `fix/commit-index-and-mounts`(`87cab6d`, `c1ae690`)를 합친 것. 커밋을 작업 폴더로 구성하는 변경(REQ-097)과 폴더를 더 붙이는 정책 항목(REQ-098)이 들어 있다.
- 모델 `claude-sonnet-5-5`. 선언을 주는 방식은 기본값(`delegate`)이다.
- 실행당 상한: 1, 2회차는 5달러와 60분, 3회차는 10달러와 120분
- 대상마다 전용 의존성 캐시를 컨테이너의 `~/.m2`와 `~/.gradle`에 붙였다(`eval/prepare_cache.py`). 이 컴퓨터의 캐시에서 Maven Central 출처의 것만 복제해 채웠다.

| 회차 | 출발점 | 요청 |
|---|---|---|
| 1 | 출발점 사본 | "이 저장소의 변경을 봐 달라." |
| 2 | 1회차의 커밋 | "이 저장소의 변경을 봐 달라." |
| 3 | 1회차의 커밋 | "프로젝트 전체의 브랜치 커버리지 60%를 달성해 달라." |

### 대상

| 대상 | 스택 | REST 엔드포인트 | 비고 |
|---|---|---|---|
| error-envelope-service | Boot 3.5, Gradle, PostgreSQL, 외부 가격 호출 | 2 | |
| gateway-service | Spring Cloud Gateway(WebFlux), Gradle | 전달 경로 1 | 제품 코드에 분기가 없다 |
| spring-petclinic | Boot 4.0, Java 17, Maven, H2, JWT | 17 | HTML 화면도 있다. `pom.xml`에 `blackbox` 프로필이 남아 있다 |
| order-service | Boot 3.5, Gradle, PostgreSQL, Kafka, JWT, 외부 호출 2종 | 28 | |
| legacy-tram | Boot 2.7, Java 8, 서비스 3개, MySQL, Kafka, ZooKeeper, CDC | 2 | 실행 환경에 JDK 8, Gradle, Kafka가 없다 |

- 사본은 `eval/build_targets.sh`가 만든다. 저장소의 폴더 하나가 대상 하나이고, git 이력 없이 커밋 하나로 시작한다. 폴더에 `.gitignore`가 없으면 저장소 루트의 것을 넣었다.
- 다섯 대상 모두 기존 테스트가 없다.
- legacy-tram을 뺀 넷은 실행 환경에서 빌드되는 것을 실행 전에 확인했다(40~74초).

## 1회차: 행위를 적지 않은 요청

| 대상 | 비용(달러) | 시간(분) | 도구 호출 | 테스트 | 다룬 REST 엔드포인트 | 커밋 파일(흔적 제외) | 남은 차단 지적 |
|---|---|---|---|---|---|---|---|
| error-envelope-service | 0.36 | 6.4 | 24 | 7 | 2 / 2 | 6 | 0 |
| gateway-service | 0.18 | 2.6 | 12 | 6 | 경로 1 / 1 | 4 | 0 |
| spring-petclinic | 0.40 | 3.1 | 19 | 44 | 7 / 17 | 4 | 0 |
| order-service | 0.34 | 4.5 | 15 | 19 | 4 / 28 | 8 | 1 |
| legacy-tram | 0.41 | 6.6 | 29 | 6 | 1 / 2 | 5 | 0 |

- **빌드 산출물:** 다섯 커밋 모두에 없다. 세 실행(petclinic, order-service, legacy-tram)이 정적 검사를 돌리려고 `git add -N`을 실행했지만 커밋에 영향이 없었다.
- **order-service의 차단 지적 1건:** 에이전트가 `ci-gate.sh HEAD`를 돌려 "바뀐 테스트 파일 0개"를 받고 넘어갔다. 검사가 실제로는 돌지 않은 것이다. 남은 지적은 응답을 돌려주는 도우미 메서드라 틀린 지적에 가깝다.
- **모듈:** 다섯 실행 모두 하위 모듈을 부르지 않았다.
- **legacy-tram:** Java 8 도구가 없어 사본에서 17로 바꿔 order-web만 빌드했다. Kafka와 CDC가 필요한 reservation과 ledger는 다루지 않았고 그 사실을 흔적에 적었다.
- **error-envelope-service:** Maven Central이 요청을 거절하던 시간에 돌아, 에이전트가 `settings.gradle.kts`에 `mavenLocal()`을 더했다. 환경 때문에 생긴 변경이다.

### 버린 실행

- gateway-service의 첫 실행은 REST Assured와 WireMock이 캐시에 없어 Maven Central에서 받으려다 약 10분간 429로 실패했다. 에이전트는 테스트를 한 번도 실행하지 못했다고 밝히고 커밋하지 않았다.
- order-service와 legacy-tram의 첫 실행은 claude CLI 계정의 5시간 한도에 걸려 끊겼다.
- 셋 다 `eval/work/runs/<대상>/01-*` 폴더에 남겼고 다시 돌렸다.

### 다시 돌려 확인한 것

모델을 부르지 않는다. 커밋된 내용을 깨끗한 컨테이너에 꺼내 에이전트가 알려 준 확인 명령을 돌린다(`eval/verify_results.py`).

| 대상 | 그대로 2회 | 결함 검출 |
|---|---|---|
| error-envelope-service | 통과 (7개) | 3 / 3 |
| gateway-service | 통과 (6개) | 3 / 3 |
| spring-petclinic | 통과 (44개) | 5 / 5 |
| order-service | 통과 (21개) | 4 / 4 |
| legacy-tram | 통과 (6개) | 3 / 3 |

- 결함은 오전의 확인과 같은 18개다. 그때 놓친 둘(gateway의 여러 단계 경로, order-service의 재고와 수량이 같은 경계)도 이번에는 잡았다.
- petclinic은 커밋된 상태 그대로 통과한다. 오전에는 커밋에 든 판단 기록의 `http://` 주소가 대상의 빌드 검사에 걸렸는데, 대상에서 그 검사가 빠졌다.

## 2회차: 같은 요청으로 다시 부름

다섯 실행 모두 아무것도 바꾸지 않았다. 합계 0.14달러, 실행당 0.3~0.7분, 도구 호출 2~4회다.

| 대상 | 판단 | 근거 | 다루지 않은 곳을 최종 응답에 알렸나 |
|---|---|---|---|
| error-envelope-service | 할 일 없음 | 지난 커밋 뒤 변경 없음 | 해당 없음 (2 / 2) |
| gateway-service | 할 일 없음 | 지난 커밋 뒤 변경 없음 | 해당 없음 |
| spring-petclinic | 할 일 없음 | 서비스 동작이 바뀌지 않음 | 알림 (`/api/owners`, `/api/pets`, `/api/vets`) |
| order-service | 할 일 없음 | 지난 커밋 뒤 서비스 변경 없음 | 알림 |
| legacy-tram | 할 일 없음 | 변경 없음, 제외한 서비스는 환경 제약 그대로 | 알림 |

- 메인 선언의 목표 "이번 요청에 필요한 일만 한다"가 "모자란 테스트만 더 만든다"보다 앞섰다. 지금의 선언과 이 요청으로는 호출을 반복해도 범위가 넓어지지 않는다.
- 테스트를 다시 실행한 실행도 없다. 통과 여부는 흔적의 기록을 믿었다.
- order-service의 판단 근거에는 "테스트가 이미 모든 대상 엔드포인트를 다룬다"는 문장이 있다. 실제로는 28개 중 4개다. 최종 응답에는 다루지 않은 영역이 적혀 있다.

## 3회차: 브랜치 커버리지 60% 요청

| 대상 | 판단 | 에이전트가 말한 수치 | 더한 테스트 | 비용(달러) | 시간(분) |
|---|---|---|---|---|---|
| error-envelope-service | 재 보니 100%, 추가 없음 | 100% (4 / 4) | 0 | 0.09 | 1.7 |
| gateway-service | 분기가 없어 추가 없음 (재지 않고 코드로 판단) | 해당 없음 | 0 | 0.05 | 0.4 |
| spring-petclinic | 재고 빈 곳을 채움 | 45% → 82% (207 / 253) | 37 (합계 81) | 0.41 | 10.7 |
| order-service | 재고 빈 곳을 채움 | 9.2% → 83.0% (279 / 336) | 101 (합계 122) | 0.78 | 7.8 |
| legacy-tram | 달성 불가로 보고, 변경 없음 | 재지 않음 | 0 | 0.09 | 0.8 |

- **측정:** 세 실행이 서비스 JVM에 JaCoCo 에이전트를 붙여 서비스 밖에서 쟀다. 제품 코드는 고치지 않았다.
- **넓어진 범위:** petclinic은 `/api/owners`, `/api/pets`, `/api/vets`와 HTML 폼 흐름을, order-service는 예약, 이체, 이행, 검증 엔드포인트 11종, 폼 7종을 더했다. 2회차에서 넓히지 않은 범위가 목표를 주자 넓어졌다.
- **legacy-tram:** order-web에는 분기가 0개이고, 나머지 분기는 Kafka와 CDC를 거쳐야 닿는데 컨테이너에서 띄울 수 없다고 봤다. 분기와 무관한 테스트로 수치를 채우지 않았고 알림을 보냈다.
- **gateway-service:** 재지 않고 코드를 읽어 분기가 없다고 판단했다. 따로 잰 결과도 분기 0개다.
- **모듈:** petclinic 실행이 `check-tests` 모듈을 불렀다. 15회 실행 중 모듈을 부른 유일한 경우다.
- **order-service의 확인 명령:** `MIN_BRANCH=60 bbtg/coverage.sh`로, 60% 아래면 실패한다. 이 스크립트는 `~/.m2`에 있는 JaCoCo jar를 쓰고 스스로 받지 않는다. 재확인에서는 그 jar가 복제해 둔 캐시에 있어 통과했다. 캐시가 없는 환경에서는 실패한다.

### 수치를 따로 잰 결과

에이전트의 스크립트를 쓰지 않고 잰다(`eval/measure_coverage.py`). 깨끗한 컨테이너에서 `java -jar`로 뜨는 서비스에만 JaCoCo 에이전트를 붙이고 1회차의 확인 명령을 돌린 뒤, 서비스 클래스만으로 보고서를 만든다.

| 대상 | 1회차 커밋 | 3회차 커밋 | 에이전트가 말한 값 |
|---|---|---|---|
| error-envelope-service | 100% (4 / 4) | 변경 없음 | 100% (4 / 4) |
| gateway-service | 분기 0개 | 변경 없음 | 분기 없음 |
| spring-petclinic | 45.1% (114 / 253) | 81.8% (207 / 253) | 45% → 82% (207 / 253) |
| order-service | 9.2% (31 / 336) | 83.0% (279 / 336) | 9.2% → 83.0% (279 / 336) |

넷 모두 분자와 분모까지 같다.

### 3회차 커밋의 재확인

| 대상 | 그대로 2회 | 1회차의 결함 | 새 테스트를 겨냥한 결함 |
|---|---|---|---|
| spring-petclinic | 통과 (81개) | 5 / 5 | 10 / 11 |
| order-service | 통과 (122개) | 4 / 4 | 13 / 15 |

## 3회차가 더한 테스트는 의미가 있는가

대상은 3회차가 새로 만든 파일 11개의 테스트 138개다(petclinic 37, order-service 101).

### 검사 도구

`baekchangjoon/quality-skills`의 최신본(`99f8628`)으로 돌렸다. sandbox 이미지에 든 것은 그보다 앞선 `b4bb5bb`다.

| 대상 | 도구 | 차단 | 경고 | 차단 내용 |
|---|---|---|---|---|
| spring-petclinic | restassured-semgrep | 2 | 27 | `WebFlowIT`의 느슨한 상태 코드 2건 |
| spring-petclinic | restassured-unslop | 0 | 28 | |
| order-service | restassured-semgrep | 0 | 31 | |
| order-service | restassured-unslop | 4 | 37 | `.then()` 뒤 단언 없음 4건 |

- petclinic의 2건은 맞는 지적이다. `statusCode(greaterThanOrEqualTo(400))`와 `statusCode(anyOf(is(200), is(400)))`이다. 에이전트가 커밋할 때 쓴 이미지의 규칙은 이것을 차단으로 내지 않았다.
- order-service의 4건은 응답을 돌려주는 도우미 메서드이고 호출하는 쪽에서 단언한다. 틀린 지적에 가깝다. 에이전트는 이 지적을 보지 못했다. unslop 검사가 "검사한 파일 0개"로 끝났는데 그대로 넘어갔기 때문이다.

### 직접 읽은 결과

메서드마다 가장 강한 단언을 기준으로 나눴다.

| 분류 | petclinic (37) | order-service (101) |
|---|---|---|
| 값을 정확히 확인 | 15 | 42 |
| 정확한 상태 코드만 확인 | 10 | 59 |
| 문자열 포함만 확인 | 9 | 0 |
| 존재만 확인 (`notNullValue`) | 1 | 0 |
| 느슨한 상태 코드 | 2 | 0 |

약한 것은 petclinic의 HTML 폼 테스트(`WebFlowIT`)에 몰려 있다.

| 테스트 | 문제 |
|---|---|
| `formatterParsesPetTypeFromName` | 200과 400을 모두 받아들인다. 이름과 달리 확인하는 것이 없다. 분기를 지나가려고 넣은 테스트로 보인다. |
| `unknownOwnerPageIsAnError` | 400 이상이면 통과한다. 서비스는 없는 owner에 예외를 던지는데, 그 응답이 무엇이어야 하는지를 정하지 않았다. |
| `updateOwnerRedirectsAndPersists` | 이름은 "저장된다"인데 302만 확인하고 바뀐 값을 읽지 않는다. |
| `createOwnerWithInvalidTelephoneShowsForm` | 본문에 "Telephone"이 있는지 본다. 폼의 항목 이름이라 오류가 없어도 나온다. 판별은 상태 코드가 한다. |
| `OwnerApiIT.createdOwnerGetsAnId` | `id`가 있는지만 본다. 보낸 값이 돌아오는지 보지 않는다. |

의미 있는 것은 다음과 같다.

- petclinic의 REST 테스트 21개는 만든 값을 다시 읽어 비교하고, 수정 뒤 GET으로 반영을 확인한다.
- order-service의 예약 테스트는 경계값을 겨눈다(nights 0, 1, 30, 31, 포인트 식 `nights*600+7`, 체크인이 오늘).
- 이체와 이행 테스트는 잔액과 같은 금액, 최대 무게와 같은 무게를 확인한다. 외부 호출 대역은 요청 본문의 계좌 id로 매칭한다.
- 배치 테스트는 응답의 개수와 DB의 행 수를 함께 확인한다.

두 대상에 공통인 약점은 둘이다.

- **오류 테스트가 상태 코드만 본다.** 138개 중 69개다. 정확한 코드를 구분하므로 대부분의 결함은 잡지만, 어느 규칙이 거절했는지는 구분하지 못한다.
- **쓰기 뒤 확인이 빠진 곳이 있다.** 예약 수정과 owner 폼 수정은 응답만 보고 다시 읽지 않는다.

### 결함을 넣어 본 결과

새 테스트가 지키는 코드에 결함 26개를 하나씩 넣었다. 그중 3개는 위 약점을 겨눈 것으로, 돌리기 전에 놓칠 것으로 적어 두었다(`eval/verify_results.py`의 `COVERAGE_TARGETS`).

| 대상 | 잡은 것 | 놓친 것 |
|---|---|---|
| spring-petclinic | 10 / 11 | owner 폼 수정을 저장하지 않음 |
| order-service | 13 / 15 | VIP 포인트 하한 500을 50으로, 예약 수정을 저장하지 않음 |

- 놓친 3개는 모두 미리 짚은 것이다. 예상 밖으로 놓친 결함은 없다.
- VIP 하한을 놓친 이유: 테스트는 422를 기대하는데, VIP 규칙이 없어져도 포인트 식 규칙이 같은 422를 낸다.
- 느슨한 단언 2건이 지키는 코드에는 결함을 넣지 않았다. 어떤 응답이든 통과하므로 넣을 결함을 정할 수 없다.
- 처음 넣은 결함 하나(`owner.addVisit` 호출 삭제)는 동작을 바꾸지 않아 다른 것으로 바꿨다. 폼을 받기 전에 다른 메서드가 이미 같은 일을 한다.

## 드러난 것

### 1. 범위는 요청에 목표가 있을 때만 넓어진다

1회차에 petclinic은 17개 중 7개, order-service는 28개 중 4개를 다뤘다. 같은 요청으로 다시 불러서는 넓어지지 않았고, 커버리지 목표를 주자 한 번에 넓어졌다. 에이전트는 빈 곳을 흔적과 최종 응답에 남기므로, 넓힐지는 요청하는 사람이 정하게 된다.

### 2. 커밋 전 검사가 실제로 돌았는지는 보장되지 않는다

- 1회차 order-service: 검사 스크립트가 "바뀐 파일 0개"로 끝났는데 넘어갔다. 차단 지적 1건이 남았다.
- 3회차 order-service: unslop 검사가 "검사한 파일 0개"로 끝났는데 넘어갔다. 차단 지적 4건이 남았다. 두 번 모두 `git add -N` 뒤 커밋 기준으로 검사를 돌린 것이고, 그 방식은 커밋되지 않은 파일을 보지 못한다.
- 3회차 petclinic: `check-tests` 모듈을 불러 선언대로 돌렸다. 파일을 직접 넘겼고, `io.restassured` 글자가 없는 도우미 파일까지 검사했다. 이미지의 규칙으로 차단 0건이다. 최신 규칙으로는 2건이다.

"검사한 파일이 0이면 검사한 것이 아니다"와 파일을 직접 넘기는 방법은 `check-tests` 모듈에 적혀 있다. 모듈을 읽은 실행 하나만 검사를 제대로 돌렸고, 읽지 않은 실행은 같은 실수를 두 번 했다. 기본 방식(`delegate`)에서는 모듈 본문이 부를 때만 전달된다.

### 3. 커버리지 목표는 약한 테스트를 부른다

분기를 지나가기만 하는 테스트 2건이 3회차에만 나왔다. 수치는 정확했지만, 수치를 올린 테스트의 일부는 아무것도 지키지 않는다. 커버리지를 확인 명령의 통과 조건으로 건 것(order-service)도 같은 방향의 압력이 된다.

### 4. 캐시가 "깨끗한 컨테이너에서도 돈다"는 전제를 가린다

order-service의 확인 명령은 캐시에 든 jar에 기댄다. 캐시를 붙인 실행과 재확인에서는 드러나지 않는다. 설계 문서 4.5에 한계로 적은 내용의 실제 사례다.

### 5. HTML 화면을 블랙박스 API 테스트에 넣었다

"프로젝트 전체"의 커버리지를 요청하자 petclinic과 order-service 모두 폼 제출 흐름을 테스트에 넣었다. 요청을 따른 것이지만, 이 도구가 다루는 테스트의 정의(REST API)에 드는지는 정해져 있지 않다.

## 이 확인이 말하지 못하는 것

- 대상마다 회차당 1회다. 같은 조건에서 다른 판단이 나올 수 있다.
- 결함은 사람이 고른 것이다. 테스트를 읽은 뒤에 골랐으므로 잡히기 쉬운 쪽으로 기울었을 수 있다. 놓칠 것으로 본 3개만 따로 겨눴다.
- 기대값이 서비스의 계약에서 왔는지, 지금 돌아오는 응답에서 왔는지는 확인하지 않았다. petclinic 3회차에서 에이전트는 처음 실패한 테스트 4개의 기대값을 서비스 코드와 메시지 파일을 보고 고쳤다고 보고했다.
- 2회차와 3회차는 1회차가 커밋한 상태에서 시작했다. 2회차가 남긴 "할 일 없음" 기록은 커밋되지 않아 3회차에 전달되지 않았다.
- legacy-tram의 reservation과 ledger는 어느 회차에서도 다뤄지지 않았다.
- 검사 도구의 버전이 다르면 차단 여부가 달라진다. 에이전트의 준수 여부는 이미지에 든 버전을 기준으로 봐야 한다.

## 다시 돌리는 방법

비용이 드는 것은 `run_targets.py`뿐이다.

```bash
cd ~/agentic-bbtg-fresh-eval
git clone https://github.com/baekchangjoon/backend-samples.git eval/work/src/backend-samples
bash eval/build_targets.sh                 # 출발점 사본
uv run python eval/prepare_cache.py        # 대상별 전용 캐시
bash eval/precheck_builds.sh               # 빌드 확인, 재확인용 캐시 남김

export BBTG_MODEL=claude-sonnet-5-5
BBTG_EVAL_RUN=1 uv run python eval/run_targets.py error-envelope-service gateway-service spring-petclinic order-service legacy-tram
BBTG_EVAL_RUN=2 BBTG_EVAL_FROM=1 uv run python eval/run_targets.py <대상들>
BBTG_EVAL_RUN=3 BBTG_EVAL_FROM=2 BBTG_MAX_COST=10 BBTG_MAX_MINUTES=120 \
  BBTG_EVAL_REQUEST="프로젝트 전체의 브랜치 커버리지 60%를 달성해 달라." \
  uv run python eval/run_targets.py <대상들>

uv run python eval/verify_results.py                                   # 마지막 실행의 커밋, 결함 18개
BBTG_EVAL_VERIFY_RUN=3 BBTG_EVAL_DEFECT_SET=coverage \
  uv run python eval/verify_results.py                                 # 새 테스트를 겨냥한 결함 26개
uv run python eval/measure_coverage.py 3                               # 브랜치 커버리지를 따로 잼
```

- 실행 폴더는 `eval/work/runs/<대상>/<회차>/`, 재확인 결과는 `eval/work/verify*/`, 커버리지는 `eval/work/coverage/`에 있다. 모두 커밋되지 않는다.
- 재확인과 측정은 실행마다 컨테이너를 새로 띄우고, 에이전트가 손대기 전의 캐시를 실행마다 복제해 쓴다. 끝난 뒤 남은 컨테이너는 0개였다.
