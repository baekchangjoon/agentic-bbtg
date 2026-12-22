# 다른 프로젝트에서 테스트를 잘 만드는지 확인 (2026-12-22)

`fresh/initial-build`(`f8c8d07`)의 도구를 처음 보는 프로젝트 5개에 한 번씩 돌려 테스트를 만들게 하고, 만들어진 테스트를 모델 없이 다시 확인했다.

- 워크트리: `~/agentic-bbtg-fresh-eval`, 브랜치 `eval/target-projects`
- 모델: `claude-sonnet-5-5`. 선언을 주는 방식은 기본값(`delegate`)이다.
- 요청: "이 저장소의 변경을 봐 달라." (README의 첫 실행 예와 같다)
- 실행당 상한: 5달러, 60분. 도구와 sandbox 이미지는 고치지 않았다.

## 요약

- 5개 모두 테스트를 만들어 커밋했다. 합계 1.71달러, 21분이다.
- 깨끗한 상태에서 다시 돌리면 4개는 두 번 다 통과한다. petclinic은 커밋된 상태 그대로는 빌드가 실패한다. 도구가 커밋에 넣은 판단 기록 때문이다.
- 서비스에 결함 18개를 하나씩 넣었더니 테스트가 16개를 잡았다.
- 큰 서비스에서는 일부만 다룬다. petclinic은 REST 엔드포인트 17개 중 5개, order-service는 29개 중 4개다.
- 5개 중 2개는 빌드 산출물(jar 포함)을 함께 커밋했다.

실행이 대상마다 1회라, 아래 숫자는 경향이 아니라 한 번의 결과다.

## 대상

| 대상 | 출처 | 스택 | REST 엔드포인트 | 사본을 만들며 바꾼 것 |
|---|---|---|---|---|
| spring-petclinic | `baekchangjoon/spring-petclinic@b6f9393` | Boot 4.0, Java 17, Maven, H2, JWT | 17 | 이미 있던 서비스 밖 REST Assured 테스트 폴더(`src/test/.../api`, 파일 10개)를 지움 |
| order-service | `graph-rag-test-generator@c6654bf`의 `samples/order-service` | Boot 3.5, Gradle, PostgreSQL, Kafka, JWT, 외부 재고 호출 | 29 | 단독 Gradle 프로젝트로 분리 |
| error-envelope-service | 같은 저장소의 `samples/error-envelope-service` | Boot 3.5, Gradle, PostgreSQL, 외부 가격 호출 | 2 | 단독 Gradle 프로젝트로 분리 |
| gateway-service | 같은 저장소의 `samples/gateway-service` | Spring Cloud Gateway(WebFlux) | 전달 경로 1 | 단독 Gradle 프로젝트로 분리 |
| legacy-tram | 같은 저장소의 `samples/legacy-tram` | Boot 2.7, Java 8, 서비스 3개, MySQL, Kafka, ZooKeeper, CDC | 2 | 없음 |

- 사본은 `eval/build_targets.sh`가 만든다. git 이력 없이 커밋 하나로 시작한다.
- Gradle 샘플 3개는 원본에서 루트 빌드의 하위 모듈이다. `settings.gradle.kts`를 새로 넣고 `build.gradle.kts`에 Java 17과 JUnit Platform 설정을 더해 단독으로 빌드되게 했다. 원본 저장소 전체를 주면 다른 도구의 코드와 생성물이 함께 보이기 때문이다.
- petclinic의 `pom.xml`에는 `blackbox` 프로필이, README와 설계 문서에는 블랙박스 테스트에 대한 언급이 남아 있다. 이 대상은 힌트가 있는 조건이다.
- sandbox 이미지에는 JDK 11, 17, 21과 Maven이 있고, JDK 8, Gradle, Kafka, ZooKeeper는 없다. legacy-tram을 뺀 4개는 이미지 안에서 빌드되는 것을 실행 전에 확인했다.

## 만든 것

| 대상 | 비용(달러) | 시간(분) | 도구 호출 | 테스트 | 다룬 REST 엔드포인트 | 외부 호출 대역 | DB 전·후처리 |
|---|---|---|---|---|---|---|---|
| error-envelope-service | 0.27 | 3.5 | 18 | 6 | 2 / 2 | WireMock | 있음 |
| gateway-service | 0.20 | 3.6 | 19 | 7 | 경로 1 / 1 | WireMock | DB 없음 |
| spring-petclinic | 0.56 | 6.3 | 27 | 57 | 5 / 17 | 외부 호출 없음 | 있음 (H2 TCP) |
| order-service | 0.35 | 4.8 | 21 | 19 | 4 / 29 | WireMock | 있음 |
| legacy-tram | 0.33 | 3.0 | 25 | 6 | 1 / 2 | WireMock | 있음 |
| 합계 | 1.71 | 21.2 | | 95 | | | |

- 5개 모두 종료 사유가 `completed`이고, 커밋 전 최종 확인을 통과했고, `.bbtg/manifest.json`을 남겼다.
- 5개 모두 병렬 실행을 켰고, 서비스를 별도 프로세스로 띄우는 실행 스크립트나 설정을 함께 만들었다.
- 서비스의 제품 코드를 고친 실행은 없다. 빌드 파일(`build.gradle.kts`)은 3개 실행이 테스트 의존성을 더하려고 고쳤다.
- 결함을 보고한 실행은 없다.
- 하위 행위 모듈에 위임한 것은 order-service의 1회(`check-tests`)뿐이다. 나머지는 메인 세션이 직접 했다.

## 다시 돌려 확인한 것

`eval/verify_results.py`가 한다. 에이전트가 커밋한 결과를 새로 받아, 실행마다 새 컨테이너에서 에이전트가 알려 준 확인 명령을 돌린다. 모델은 쓰지 않는다.

에이전트가 쓴 저장소는 호스트의 git으로 열지 않는다. 읽기 전용으로 붙인 네트워크 없는 컨테이너에서 커밋된 내용만 꺼내 쓴다. 실행 사이에 나눠 쓰는 빌드 캐시도 두지 않는다. 아래 결과는 이 방식으로 돌린 것이고, 그 전에 호스트에서 복제해 돌린 결과와 같았다.

### 깨끗한 상태에서 통과하는가

| 대상 | 1회 | 2회 | 실행된 테스트 |
|---|---|---|---|
| error-envelope-service | 통과 | 통과 | 6 |
| gateway-service | 통과 | 통과 | 7 |
| legacy-tram | 통과 | 통과 | 6 |
| order-service | 통과 | 통과 | 19 |
| spring-petclinic | **실패** | **실패** | 빌드에서 멈춤 |
| spring-petclinic (판단 기록 폴더를 지우고) | 통과 | 통과 | 57 |

### 결함을 넣으면 실패하는가

서비스 코드를 한 곳씩 바꾸고 같은 명령을 돌렸다. 결함은 테스트가 다루는 엔드포인트 안에서 내가 골랐다. petclinic은 판단 기록 폴더를 지운 상태로 돌렸다.

| 대상 | 넣은 결함 | 결과 |
|---|---|---|
| error-envelope-service | 없는 항목의 오류 코드 404를 500으로 | 잡음 |
| | 가격에 1을 더함 | 잡음 |
| | 상류의 오류 상세를 버림 | 잡음 |
| gateway-service | 응답 헤더 값 `forwarded`를 `proxied`로 | 잡음 |
| | 경로 조건을 한 단계까지만 (`/**`를 `/*`로) | **놓침** |
| | downstream의 상태 코드를 200으로 덮음 | 잡음 |
| legacy-tram | 응답 상태 202를 200으로 | 잡음 |
| | reservation에 보내는 금액에 1을 더함 | 잡음 |
| | 트랜잭션을 없앰 | 잡음 |
| order-service | 금액 0을 받아들임 (`<= 0`을 `< 0`으로) | 잡음 |
| | 재고와 주문 수량이 같으면 거절 (`<`를 `<=`로) | **놓침** |
| | 새 주문의 상태 `PENDING`을 `CREATED`로 | 잡음 |
| | 없는 사용자에 404 대신 400 | 잡음 |
| spring-petclinic | 숙박일 상한 30을 31로 | 잡음 |
| | VIP 포인트 경계 (`< 500`을 `<= 500`으로) | 잡음 |
| | 방 정원 경계 (`>=`를 `>`로) | 잡음 |
| | 생성 응답 201을 200으로 | 잡음 |
| | 프로모션 코드 `WELCOME10`을 `WELCOME20`으로 | 잡음 |

18개 중 16개를 잡았다. 놓친 둘은 경계다. gateway-service의 테스트는 한 단계 경로만 부르고, order-service의 테스트는 재고와 수량이 같은 경우를 넣지 않았다.

이 16/18은 테스트가 다루는 엔드포인트 안에서의 수치다. 다루지 않은 엔드포인트에 넣은 결함은 당연히 잡지 못한다.

### 정적 검사

커밋된 결과를 두 도구(`restassured-unslop`의 gate, `restassured-semgrep`)로 다시 검사했다.

| 대상 | 커밋 전에 두 검사를 돌렸는가 | 차단 지적 | 경고 (unslop, semgrep) |
|---|---|---|---|
| error-envelope-service | 돌림 | 0 | 2, 2 |
| gateway-service | 돌림 | 0 | 3, 2 |
| spring-petclinic | 돌림 | 0 | 28, 14 |
| order-service | 돌림 | 0 | 19, 6 |
| legacy-tram | 돌림 | 0 | 6, 2 |

- 5개 모두 커밋 전에 검사했고, 차단 지적은 0건이다.
- 경고는 그대로 남긴다. 에이전트의 응답에 따르면 본문이 없는 오류 응답의 "상태 코드만 확인", 테스트 전용 접속값의 "비밀값 의심", localhost 기본 주소의 "하드코딩 URL"이 대부분이다. 경고 하나하나가 옳게 남겨진 것인지는 보지 않았다.

## 드러난 문제

### 1. 도구가 커밋에 넣은 판단 기록이 대상의 빌드를 깨뜨린다 (harness의 결함)

- petclinic의 빌드에는 저장소의 모든 파일에서 `http://` 주소를 금지하는 검사(nohttp checkstyle)가 있다.
- harness는 커밋에 `.bbtg/decisions/<실행 식별자>.jsonl`을 넣는다. 이 파일에는 도구 호출의 출력이 들어 있고, Maven 오류 출력의 `http://` 주소가 3곳 있었다.
- 그래서 커밋된 상태 그대로는 `./mvnw package`가 실패한다.
- 커밋 전 최종 확인은 통과했다. harness가 확인 명령을 돌린 다음에 기록을 작업 폴더에 넣고 커밋하기 때문이다(`harness/tools/executor.py`의 `_tool_request_commit`). 확인한 상태와 커밋한 상태가 다르다.
- 이 대상만의 문제가 아니다. 저장소 전체를 훑는 검사(형식, 라이선스 헤더, 금지 문자열)가 있는 프로젝트면 같은 일이 생길 수 있다.

### 2. 큰 서비스에서는 일부만 다룬다

- petclinic: 예약 API 5개만 다뤘다. owner, pet, vet, auth의 12개는 다루지 않았다. 에이전트는 "이번 변경(예약 기능) 범위가 아니어서"라고 적었다. 그런데 사본에는 커밋이 하나뿐이라 변경이라고 할 것이 없었다.
- order-service: 로그인과 주문 3개만 다뤘다. booking, coupon, transfer 등 25개는 "범위를 줄이려고" 다루지 않았다.
- legacy-tram: order-web의 `POST /orders`만 다뤘다. reservation과 ledger(Kafka, CDC를 거치는 비동기 경로)는 "한 컨테이너 안에서 띄우기에 구성이 무겁다"며 다루지 않았다.
- 세 실행 모두 다루지 않은 것을 manifest와 최종 응답에 적었다.
- 어디까지 다룰지를 정하는 기준이 선언에 없다. 요청도 "변경을 봐 달라"뿐이었다. 요청에 "모든 엔드포인트"라고 적으면 달라지는지는 확인하지 않았다.

### 3. 빌드 산출물이 커밋에 섞인다

- error-envelope-service는 새로 커밋한 파일 57개 중 48개가 빌드 도구가 만든 파일이다(`build/` 34개, `.gradle/` 14개). 55MB짜리 서비스 jar도 들어갔다.
- legacy-tram은 25개 중 17개가 빌드 산출물이다(class 파일, jar, 테스트 보고서).
- 원인은 에이전트가 정적 검사를 돌리려고 `git add -N`을 실행한 것이다. 검사 도구의 `--base` 방식은 커밋된 변경만 보므로, 아직 커밋하지 않은 파일을 보이게 하려는 우회였다. 5개 중 3개 실행이 이렇게 했다.
- 그 시점에 빌드 폴더가 git 색인에 올라갔다. 뒤에 `.gitignore`를 만들었지만 이미 올라간 파일은 빠지지 않았고, harness의 `git add -A`가 그대로 커밋했다.
- `check-tests` 선언은 "커밋하지 않은 변경은 파일을 직접 넘긴다"고 적고 있다. 3개 실행 모두 결국 파일을 직접 넘겨 검사했지만, 그 전에 이 우회를 먼저 시도했다.

### 4. legacy-tram은 실제와 다른 구성으로 돌렸다

- 이미지에 Gradle이 없어서, 에이전트가 Maven용 `api-tests/service-pom.xml`을 따로 만들어 order-web을 빌드했다. 원본의 빌드 파일(`build.gradle.kts`)과 의존성이 같은지는 확인하지 않았다.
- DB 스키마는 원본의 `mysql/init.sql`이 아니라 실행 스크립트 안의 `CREATE TABLE` 문으로 만들었다.
- 테스트는 통과하고 결함도 잡지만, 배포되는 것과 같은 산출물을 테스트한 것은 아니다.

### 5. 놓친 경계

위 결함 표의 두 건이다. 경계값 한쪽만 넣고 맞닿는 값은 넣지 않았다.

## 이 확인이 말하지 못하는 것

- 대상마다 1회다. 앞선 측정에서 같은 요청의 테스트 수가 8개에서 30개까지 흔들렸다.
- 결함은 내가 손으로 고른 18개다. 테스트가 다루는 엔드포인트 안에서만 골랐고, 대상마다 3~5개다.
- 테스트의 기대값이 계약에서 왔는지, 지금 돌아오는 응답을 그대로 적은 것인지는 보지 않았다. order-service의 에이전트는 "인증 없이 부르면 401이 아니라 403이 돌아와 현재 동작을 기대값으로 삼았다"고 적었다.
- 기본 방식(`delegate`)에서만 돌렸다.
- petclinic은 힌트가 남은 조건이었다. 만든 파일의 이름이 지운 원본과 같다(`ApiBlackBoxTestSupport`, `ReservationApiBlackBoxIT`). 내용을 원본과 비교하지는 않았다.

## 다시 돌리는 방법

```bash
cd ~/agentic-bbtg-fresh-eval
eval/build_targets.sh                                   # 출발점 사본 (원본은 eval/work/src 에 받아 둔다)
BBTG_MODEL=claude-sonnet-5-5 uv run python eval/run_targets.py error-envelope-service   # 비용이 든다
uv run python eval/verify_results.py error-envelope-service                             # 모델 없음
```

실행 폴더는 `eval/work/runs/<대상>/01/`, 재확인 기록은 `eval/work/verify/<대상>/`에 있다(저장소에 넣지 않는 폴더다). 재확인이 끝난 뒤 `bbtg-run`, `bbtg-observe`, `bbtg-eval-verify`, `bbtg-eval-precheck` 표식의 컨테이너와 볼륨은 0개였다.
