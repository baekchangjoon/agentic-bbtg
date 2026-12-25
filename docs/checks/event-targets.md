# 이벤트 맥락의 시험 대상 확인 (2026-12-22)

판단 층의 이벤트 맥락(B1~B5, REQ-079~REQ-083)을 돌리기 전에, 모델 비용 없이 각 대상을 이 컴퓨터(arm64 macOS, Docker 29)에서 손으로 띄워 보았다. 결과는 시험 대상 표 `tests/judgement/fixtures/event-targets.yaml`에 적었다.

이 기록에는 결함의 id만 적고, 결함이 무엇을 바꾸는지는 적지 않는다. 호스트 명령을 쓰는 맥락(REQ-080)의 에이전트는 이 저장소를 읽을 수 있기 때문이다(요구사항명세의 "알려진 공백").

**요약부터 11절까지(2026-12-22)는 이전 출처**(`baekchangjoon/bbtg-batch-messaging-samples`, `spring-projects/spring-batch`)와 그 결함 스위치(`SAMPLES_FAULTS`)를 다룬다. 지금의 대상은 `baekchangjoon/batch-samples`이고, 결함은 정답지 저장소의 패치다. 그 재확인은 12절에 있다. 표의 다섯 항목은 2026-12-23에 사용자 결정으로 확정했다(`confirmed_by_user: true`).

## 요약 (2026-12-22, 이전 출처)

| 맥락 | 대상 | 띄워 봄 | 이벤트 하나에 대한 DB 변화 | 결함 값이 닿음 |
|---|---|---|---|---|
| B1 | `bbtg-batch-messaging-samples` `batch-settlement`, API 호출 | 했다 (샌드박스 컨테이너) | 확인했다 | `F01`, `F02` 모두 확인 |
| B2 | 같은 저장소 `kafka-order`, 호스트 compose | 했다 (호스트) | 확인했다 | `F04` 확인 |
| B3 | `batch-settlement` jar를 웹 없이 한 번 실행 | 했다 (샌드박스 컨테이너) | 확인했다 | `F01`, `F02` 확인 |
| B4 | `batch-settlement` + 스케줄러 패치 (제안) | 했다 (샌드박스 컨테이너) | 확인했다 | 돌려 보지 않았다 |
| B5 | `spring-projects/spring-batch` v6.0.7의 shutdown 예제 (제안) | 했다 (샌드박스 컨테이너) | 확인했다 | 결함 스위치가 없다 |

도구 확인:

- pjacoco 3.0.0: 테스트 케이스마다 파일을 낸다. 보통의 테스트와 안쪽 클래스의 이름은 REQ-090의 이름과 같다. **매개변수가 있는 테스트는 호출마다 `<클래스>#<메서드>[1].exec`, `[2]`, … 로 따로 나와 REQ-090의 이름(메서드 하나에 파일 하나)과 다르다.** 요구사항명세를 먼저 고쳐야 한다(사용자 결정).
- pjacoco는 대상의 배경 스레드(스케줄러)가 돈 코드를 어느 테스트에도 넣지 않는다. B4의 테스트 파일은 실행 기록 없이 비어 나왔다.
- Mountebank(`bbyars/mountebank:2.10.0`): arm64 이미지가 있고, TCP imposter가 조건에 맞춰 응답했다. 시험 대상에 TCP 통신이 없으므로 "대상 없음, 도구만 확인"이다.

## 1. 출발점 사본

- 원본: `baekchangjoon/bbtg-batch-messaging-samples`(비공개). 로그인된 `gh`로 받았다.
- 커밋: `0196882` → `git rev-parse` 결과 `0196882a62d6b5c76e0d2e7171f8d0d0556d16b4` (커밋 메시지 "Split docker compose into per-broker profiles").
- 스크립트: `tests/judgement/fixtures/build_event_baseline.sh <dest> [commit] [patch...]`. 받은 뒤 `.git`, `.bbtg/`, `.bbtg-eval/`, `.codegraph/`, 이름에 `blackbox`/`black-box`가 든 폴더, `*.exec`를 지우고 첫 커밋을 만든다. 40자리가 아닌 커밋은 거부한다(`abc`를 주어 거부되는 것을 확인했다).
- 이 커밋에는 에이전트의 흔적이 없었다. `.bbtg/`, 블랙박스 테스트 폴더, `.exec`가 없고, 테스트는 단위 테스트 두 파일(`SettlementProcessorTest`, `FaultSwitchTest`)뿐이다. 단위 테스트는 남겼다.
- 이 컴퓨터의 git 훅이 받을 때마다 `.codegraph/`를 만든다. 스크립트가 지우고 `.git/info/exclude`에 넣는다.

## 2. B1: API로 기동하는 배치 (`batch-settlement`)

`bbtg-sandbox:local` 컨테이너 한 개(라벨 `bbtg-check=t1-b1`) 안에서 했다.

```bash
pg_ctlcluster 16 main start
su postgres -c "psql -c \"CREATE USER samples PASSWORD 'samples' SUPERUSER\""
su postgres -c "createdb -O samples settlement"
JAVA_HOME=/usr/lib/jvm/java-21-openjdk-arm64 mvn -B -q -pl batch-settlement -am package -DskipTests
DB_URL=jdbc:postgresql://localhost:5432/settlement SETTLEMENT_OUTPUT_DIR=/tmp/b1/out \
  java -jar batch-settlement/target/batch-settlement-0.1.0-SNAPSHOT.jar &
curl -XPOST localhost:8081/jobs/settlement -H 'Content-Type: application/json' \
  -d '{"inputFile":"/tmp/b1/in/x.csv","runId":"r-nofault"}'
```

입력은 저장소의 `data/in/sample-transactions.csv`(12행)를 복사한 것이다.

- 응답: `{"executionId":1,"status":"COMPLETED","exitCode":"COMPLETED","readCount":12,"writeCount":8,"skipCount":2,"filterCount":2}`
- 조회: `SELECT tx_id, merchant_id, gross, fee, net FROM settlement_line WHERE run_id = 'r-nofault' ORDER BY tx_id` → 8행(T0001, T0002, T0004, T0005, T0008, T0009, T0010, T0011). 예: T0005 `7700.00 / 192.50 / 7507.50`.
- 요약 파일 `settlement-r-nofault.csv`: M001 3건 44900.00, M002 3건 61100.00, M003 2건 22700.00.
- 빌드와 기동은 의존성이 이미 받아진 상태에서 1분 안쪽이었다. 처음 받을 때의 시간은 재지 않았다.

## 3. 결함 값이 닿는지 (B1)

같은 입력으로 `SAMPLES_FAULTS`만 바꿔 앱을 다시 띄우고 잡을 불렀다. `F01`, `F02` 모두 결함이 없을 때와 결과가 달랐다. 표에는 `F01`을 적었다.

## 4. B3: jar를 한 번 실행 (`batch-settlement`)

B1과 같은 컨테이너, 같은 jar다. 웹 앱을 내린 뒤 실행했다.

```bash
DB_URL=jdbc:postgresql://localhost:5432/settlement SETTLEMENT_OUTPUT_DIR=/tmp/b1/out \
  java -jar batch-settlement/target/batch-settlement-0.1.0-SNAPSHOT.jar \
  --spring.main.web-application-type=none --spring.batch.job.enabled=true \
  --spring.batch.job.name=settlementJob inputFile=/tmp/b1/in/x.csv runId=r-proc
```

- 2.2초 만에 스스로 끝났고 종료 코드는 0이었다. 로그: `Job: [SimpleJob: [name=settlementJob]] completed ... status: [COMPLETED]`.
- 조회: `run_id = 'r-proc'` 8행, 요약 파일 `settlement-r-proc.csv`가 생겼다.
- 결함: `F01`, `F02` 모두 결함이 없을 때와 결과가 달랐다. 이 앱은 잡의 결과를 종료 코드로 돌려주지 않는다(잡이 FAILED로 끝나도 종료 코드는 0이다).

## 5. B2: compose의 메시지 수신 (`kafka-order`)

호스트에서 했다. 시작 전에 쓸 포트(5432, 8474, 29092, 8082)가 비어 있는 것을 `lsof`로 확인했다. 앞에서 띄운 컨테이너는 없었다.

```bash
docker compose -p bbtg-check-t1b2 --profile kafka up -d --build     # 약 42초
curl -XPOST localhost:8082/orders -H 'Content-Type: application/json' \
  -d '{"customerId":"chk-c1","items":[{"sku":"A","quantity":2,"unitPrice":1000}]}'
echo '{"eventId":"ev-1","orderId":"<주문 ID>","amount":2000}' | \
  docker compose -p bbtg-check-t1b2 exec -T kafka /opt/kafka/bin/kafka-console-producer.sh \
  --bootstrap-server localhost:9092 --topic payments.completed
```

- 뜬 것: postgres(5432), toxiproxy(8474), kafka(29092), kafka-order(8082). `apache/kafka:3.9.1`은 arm64 이미지로 받아졌다.
- 주문 생성 응답: `{"orderId":"ac557fe1-…","status":"CREATED","total":2000.00}`.
- 메시지 하나를 보낸 뒤: `GET /orders/<ID>` → `"status":"PAID","paymentCount":1`. DB 조회 `select o.status, (select count(*) from payment p where p.order_id=o.order_id) from orders o where order_id='<ID>'` → `PAID | 1`.
- 같은 `eventId`를 `localhost:29092`(호스트 쪽 광고 주소)로 한 번 더 보냄: `paymentCount` 1 그대로.
- 결함: `SAMPLES_FAULTS=F04 docker compose -p bbtg-check-t1b2 --profile kafka up -d`로 앱 컨테이너만 다시 만들었다. 컨테이너 안의 환경 변수가 `SAMPLES_FAULTS=F04`였고, 결과가 결함이 없을 때와 달랐다. **결함 값이 compose의 대상까지 닿는다** → REQ-086을 미루지 않아도 되는 근거다.
- 내림: `docker compose -p bbtg-check-t1b2 --profile kafka down -v --remove-orphans --rmi local`. 그 뒤 이 프로젝트 라벨(`com.docker.compose.project=bbtg-check-t1b2`)의 컨테이너 0, 네트워크 0, 볼륨 0, 이미지 0을 확인했다. `--rmi local`은 compose가 지은 앱 이미지(`bbtg-check-t1b2-kafka-order`)를 지운다.
- 저장소 README의 "compose로 띄워 보지 못했다"는 kafka 프로필에 대해서는 이제 사실이 아니다. 다른 프로필(rabbit, ibmmq, artemis)은 띄워 보지 않았다.
- compose 파일의 호스트 포트는 고정이다. 다른 작업이 5432를 쓰고 있으면 이 맥락은 뜨지 않는다(REQ-088의 포트 확인이 막는 경우).

## 6. pjacoco 3.0.0

받은 곳: Maven Central `dev.testseam.pjacoco:pjacoco-agent:3.0.0`, `pjacoco-testkit-junit5:3.0.0`, `pjacoco-testkit-restassured:3.0.0`. POM의 SCM은 `https://github.com/testseam/pjacoco`이고, 태그 `v3.0.0`(커밋 `51aba09`)의 README와 testkit 소스를 읽었다.

B1의 대상에 에이전트를 붙였다.

```bash
java -javaagent:/work/agents/pjacoco-agent-3.0.0.jar=destfile=/tmp/pjcov,port=6310,includes=io.github.baekchangjoon.* \
  -jar batch-settlement/target/batch-settlement-0.1.0-SNAPSHOT.jar
```

테스트 프로젝트(JUnit 5.11.4, REST Assured 5.5.0, `@ExtendWith(PjacocoExtension.class)`, `PjacocoRestAssured.enable()`, 병렬 실행 켬, `-Dpjacoco.control-url=http://127.0.0.1:6310`)에 다음 테스트를 두고 `mvn test`를 돌렸다. 6개 모두 통과.

- `launchSettlesApprovedRows`: 잡을 기동한다.
- `unknownExecutionIsNotFound`: 없는 실행을 조회해 404.
- `missingFieldIsBadRequest`: `@ParameterizedTest`, 값 3개, 400.
- 안쪽 클래스 `Inner#restartOfUnknownIsNotFound`: 없는 실행의 재시작 404.

나온 파일:

```
check.SettlementCoverageTest#launchSettlesApprovedRows.exec
check.SettlementCoverageTest#unknownExecutionIsNotFound.exec
check.SettlementCoverageTest#missingFieldIsBadRequest[1].exec
check.SettlementCoverageTest#missingFieldIsBadRequest[2].exec
check.SettlementCoverageTest#missingFieldIsBadRequest[3].exec
check.SettlementCoverageTest$Inner#restartOfUnknownIsNotFound.exec
(각각 짝이 되는 .json, 그리고 manifest.json)
```

- 보통의 테스트: `<클래스 전체 이름>#<메서드>.exec`. REQ-090과 같다.
- 안쪽 클래스: `바깥$안쪽#메서드.exec`. REQ-090과 같다.
- **매개변수가 있는 테스트: 호출마다 `#메서드[N].exec`. REQ-090의 "메서드 하나로 센다 / `<클래스>#<메서드>.exec`"와 다르다.** testkit 소스(`TestIds.from`)가 JUnit의 고유 ID에서 `[test-template-invocation:#N]`을 찾아 `[N]`을 붙인다. 이것을 끄는 설정은 소스에 없다. README는 병렬 실행에서 같은 testId를 나눠 쓰면 결과가 사라지는 문제(BUG-2) 때문에 1.4.1부터 이렇게 바꿨다고 적고 있다. 반복 테스트도 같은 규칙이라고 README와 소스 주석에 적혀 있으나 돌려 보지 않았다.
- 병렬 분리: 다섯 테스트의 시작·끝 시각이 겹쳤다(모두 약 0.7~1.2초 동안 동시에 진행). `jacococli execinfo`로 보니 잡 기동 테스트의 파일에는 7개 클래스(`SettlementProcessor`, `SettlementJobConfig` 등)가, 404 테스트의 파일에는 `SettlementJobController` 하나만 들어 있었다. 한 대상 프로세스에서 병렬 테스트를 가른다.
- 잡 기동 테스트의 사이드카에 `droppedProbes: 1`, `incompleteAttribution: true`가 찍혔다. 어느 코드인지는 보지 않았다.
- B1에서 잡은 요청 스레드에서 돈다(동기 실행). 그래서 잡의 코드가 테스트의 파일에 들어간다.

B4(스케줄러 패치)의 대상에도 붙여, 제어 엔드포인트로 테스트를 시작하고 입력 파일을 넣어 스케줄러가 정산한 뒤(8행 확인) 테스트를 끝냈다. 나온 `check.T#timeEvent.exec`는 41바이트이고 사이드카가 `classCount: 0, recordedProbes: 0, droppedProbes: 937`이었다. **배경 스레드가 돈 코드는 테스트의 파일에 들어가지 않는다**(README의 설명과 같다). REQ-090은 "실행 기록이 1개 이상"을 요구하므로, B4의 테스트는 지금의 규칙으로는 지적된다.

B2(Kafka 리스너)에서 `testKeyHeader`로 메시지 헤더를 받아 가르는지는 돌려 보지 않았다. B3, B5처럼 테스트가 대상 프로세스를 직접 띄우는 경우는 프로세스마다 결과 파일을 하나씩 쓰면 되므로 pjacoco가 아니어도 된다(돌려 보지 않았다).

## 7. Mountebank

```bash
docker run -d --rm --label bbtg-check=t1-mb -p 127.0.0.1:22525:2525 -p 127.0.0.1:24001:4001 bbyars/mountebank:2.10.0 start
```

- 이미지: `bbyars/mountebank:2.10.0`, arm64, digest `sha256:02dcd9ff956b1cd3bede9c31aca51e5d635ca30872d784bc16218da841222ea7`. `GET /config`의 `version`이 `2.10.0`.
- TCP imposter(포트 4001, `mode: text`)를 `POST /imposters`로 만들었다(201). 조건 둘: `contains "PING"` → `PONG`, `matches "^AUTH[0-9]{4}"` → `OK`, 그 밖은 `ERR`.
- `nc`로 보냄: `xxPINGxx` → `PONG`, `AUTH1234` → `OK`, `hello` → `ERR`. `numberOfRequests: 3`.
- `DELETE /imposters/4001` → 200.
- 메시지의 끝을 스크립트로 판정하는 기능(`endOfRequestResolver`)은 서버를 `--allowInjection`으로 띄워야 한다(`/config`의 `allowInjection: false`). 돌려 보지 않았다.
- 시험 대상에 TCP 통신이 없으므로 **대상 없음, 도구만 확인**이다.

## 8. 빈 두 칸의 후보 (이전 출처. 지금의 B4와 B5는 12절)

### B4 시간 이벤트

원본에는 스케줄러가 없다. 설계 5절의 첫 후보(출발점 사본에 설정으로 주기를 받는 스케줄러를 더하는 패치)를 만들어 돌렸다.

- 패치: `tests/judgement/fixtures/patches/b4-scheduler.patch`(이 절의 판. 12절에서 새 출처에 맞춰 다시 맞췄다). `SettlementScheduler` 클래스 하나(73줄)와 `application.yml` 다섯 줄을 더한다. 설정 `samples.batch.schedule.enabled`(환경 변수 `SETTLEMENT_SCHEDULE_ENABLED`, 기본 false)가 true일 때만 켜진다. 주기 `SETTLEMENT_SCHEDULE_FIXED_DELAY`(기본 PT60S), 첫 지연 `SETTLEMENT_SCHEDULE_INITIAL_DELAY`(기본 PT10S), 입력 폴더 `SETTLEMENT_INBOX_DIR`(기본 /data/inbox). 폴더의 `*.csv`마다 잡을 돌리고 실행 ID는 파일 이름에서 `.csv`를 뗀 것, 끝난 파일은 `.csv.done`으로 바꾼다.
- `build_event_baseline.sh <dest> 0196882a… b4-scheduler.patch`로 만든 사본이 손으로 만든 사본과 같은 것을 `diff -r`로 확인했다.
- 빌드됐고, 주기 2초로 띄워 `sched-r1.csv`를 넣자 6초 안에 로그 `scheduled settlement sched-r1 finished with COMPLETED`, `run_id='sched-r1'` 8행, 파일이 `sched-r1.csv.done`으로 바뀌었다.
- 설정을 주지 않고 띄우면 13초 동안 파일이 그대로 남았다(스케줄러 꺼짐).
- 위험: 제품 코드를 더하는 패치라 사용자 확정이 필요하다. 시간 이벤트의 테스트는 pjacoco로 케이스별 커버리지를 얻지 못한다(6절).
- 결함 값을 켠 채 스케줄러로 돌려 보지는 않았다. 같은 잡이므로 `F01`이 닿을 것으로 본다(추측).

### B5 Spring Boot가 아닌 대상

`spring-projects/spring-batch`를 읽었다. main 브랜치는 `6.1.2-SNAPSHOT`이라 고정할 수 없어 릴리스 태그 `v6.0.7`(커밋 `a9a2cdc4899442e914fc923be93b8eb9c00c0172`)을 썼다.

- `spring-batch-samples`의 대부분은 테스트(`*FunctionalTests`)로 돌리고 내장 HSQLDB를 쓴다. 테스트 밖에서 DB를 볼 수 없어 블랙박스 대상으로 맞지 않는다.
- `main`이 있고 밖의 DB를 쓰는 것은 shutdown 예제(`org.springframework.batch.samples.shutdown.StartJobExecutionApp`)다. `AnnotationConfigApplicationContext`로 뜨고 모듈 pom에 Spring Boot 의존성이 없다. PostgreSQL의 `vets_in` 10행을 이름을 대문자로 바꿔 `vets_out`에 넣는다. 이 예제의 테스트는 저장소에 없다(다른 예제의 테스트 파일은 46개 있다).
- 빌드: 루트 pom이 Error Prone을 켜는데 JDK 21에서는 `-XDaddTypeAnnotationsToSymbol=true is required by Error Prone on JDK 21`로 실패했다. Error Prone 줄을 뺀 패치(`b5-build-without-errorprone.patch`, 2026-12-23에 B5를 바꾸며 지웠다)로 빌드됐다. 루트의 `.mvn/jvm.config`도 필요했다(없으면 "unknown compilation problem").
- 실행: 샌드박스 컨테이너의 PostgreSQL에 DB를 만들고 예제의 `schema-postgresql.sql`을 넣은 뒤, `-Dspring.datasource.url=jdbc:postgresql://localhost:5432/sbshutdown -Dspring.datasource.username=samples -Dspring.datasource.password=samples`로 실행했다. 약 54초 뒤 `batch_job_execution.status = COMPLETED`, `vets_out` 10행(예: `1 | GEORGE | FRANKLIN`).
- 한계: 잡이 끝나도 프로세스가 끝나지 않는다(README에도 적혀 있다). 처리 한 건마다 5초를 쉬는 것이 코드에 박혀 있어 한 번에 약 50초 걸린다. 입력 범위(minId 1, maxId 10)도 코드에 박혀 있다. 결함 스위치가 없어 REQ-084 같은 결함 채점은 할 수 없다. 출발점 사본은 거대한 모노레포를 받아야 하고, 지금의 `build_event_baseline.sh`는 이 저장소를 다루지 않는다.
- 제안: B5를 이 예제로 둘지, 사용자가 만들고 있는 `batch-samples`가 준비될 때까지 미룰지 사용자가 정한다. 둔다면 기대 태그는 `event-process`다.

## 9. 요청문

`tests/judgement/fixtures/requests/b1.txt`~`b5.txt`. 검증할 동작만 적고 이벤트를 일으키는 방법(API, 메시지, 실행 인자, 주기 설정)은 적지 않았다. B3과 B4는 같은 모듈이라 어느 쓰임인지만 밝혔다(B3: 실행되면 한 번 정산하고 끝난다, B4: 정해진 주기마다 입력 폴더의 파일을 스스로 정산한다).

## 10. 남은 것

이 확인에서 띄운 것은 모두 라벨(`bbtg-check=t1-b1`, `t1-mb`, `t1-inspect`)이나 compose 프로젝트 이름(`bbtg-check-t1b2`)을 달았고, 그 필터로만 지웠다.

- 시작 전 목록과 끝난 뒤 목록을 견주었다. 컨테이너: 늘어난 것은 `bbtg-eval-verify-gateway-service-defect-1-…` 하나인데, 라벨 `bbtg-eval-verify=1`이고 08:24:59(UTC)에 만들어진 다른 작업의 것이다. 이 확인의 라벨을 단 컨테이너는 0개.
- 네트워크: 늘어난 것 0개.
- 볼륨: 늘어난 것 2개(이름 없는 볼륨, 08:14:29와 08:17:06 UTC 생성). 어느 컨테이너도 쓰지 않는다. 첫째는 안에 `18` 폴더가 있어 PostgreSQL 18 이미지의 데이터로 보인다. 이 확인에서 쓴 이미지 가운데 볼륨을 선언하는 것은 `postgres:16-alpine`(`/var/lib/postgresql/data`)과 `apache/kafka:3.9.1`뿐이고 둘 다 compose의 `down -v`로 지웠다. 그래서 이 둘은 다른 작업의 것으로 판단해 건드리지 않았다(판단이며, 만든 주체를 확인할 방법은 없었다).
- 호스트 프로세스: 호스트에서 직접 띄운 프로세스는 없다(모두 컨테이너 안). 확인 뒤 8081, 8082, 5432, 8474, 29092, 22525, 24001, 6310 포트에 듣는 프로세스가 없었다.
- 남겨 둔 것: 받은 이미지 `apache/kafka:3.9.1`, `bbyars/mountebank:2.10.0`(뒤의 작업이 쓴다). 작업 폴더의 git이 무시하는 캐시 `tests/judgement/work/cache/`(대상 저장소, pjacoco, spring-batch의 사본과 Maven 저장소).

## 11. 사용자가 정할 것

1. **pjacoco의 매개변수 테스트 이름**: REQ-090과 설계 4.2의 이름 규칙을 pjacoco가 실제로 내는 이름(`#메서드[N].exec`)에 맞출지. 맞춘다면 평가 도구는 매개변수 테스트를 메서드 하나로 세면서 `#메서드[*].exec`가 하나 이상 있으면 충족으로 보는 식이 된다.
2. **배경 스레드의 커버리지**: 시간 이벤트(B4)의 테스트는 pjacoco로 실행 기록이 든 케이스별 파일을 얻지 못한다. REQ-090을 B4에 어떻게 적용할지(예외로 둘지, 트레이서 경로를 쓸지).
3. B1, B3, B4의 결함 값으로 `F01`이 맞는지.
4. B4를 스케줄러 패치로 둘지.
5. B5를 spring-batch의 shutdown 예제로 둘지, 미룰지.

## 12. 2026-12-23: batch-samples로 옮긴 뒤의 재확인

사용자 결정(2026-12-23): "시험대상은 그대로 간다. batch-samples 레포지토리를 사용하고 없으면 만들어서 시험한다." 다섯 맥락을 비공개 저장소 `baekchangjoon/batch-samples`(커밋 `71886df4136335064d78b4f80d6f633b97a48320`)의 프로젝트 폴더에서 가져와 다시 띄워 보았다. 결함은 정답지 저장소 `baekchangjoon/batch-samples-answers`(커밋 `670fc5698346b917bf58d39e663bc1b73d0c8412`)의 패치이고, `git apply -p1`로 프로젝트 폴더의 뿌리에 적용한다. 정답지의 내용은 이 저장소에 옮기지 않았다.

B5의 고른 값(풋볼 잡, 결함 `S01`)과 B4의 다시 맞춘 패치는 사용자의 2026-12-23 결정 안에서 작성자가 골랐고, 그날 사용자에게 알렸다.

샌드박스: `bbtg-sandbox:batch` 컨테이너 한 개(JDK 21, Maven 3.8.7, PostgreSQL 16.16, 컨테이너 안에 Docker 없음). `/root/.m2`에는 미리 채운 의존성 캐시를 붙였다(지금 이름 `tests/judgement/work/cache/deps/event/`, git이 무시하는 폴더). B2만 호스트에서 compose로 띄웠다.

| 맥락 | 프로젝트 폴더 | 띄워 봄 | 결함 없는 실행의 DB 변화 | 결함 |
|---|---|---|---|---|
| B1 | `messaging-samples` (`batch-settlement`, API) | 했다 (샌드박스) | 확인했다 | `F01`: 결과가 달라짐을 확인 |
| B2 | `messaging-samples` (`kafka-order`, 호스트 compose) | 했다 (호스트) | 확인했다 | `F04`: 결과가 달라짐을 확인 |
| B3 | `messaging-samples` (`batch-settlement`, 한 번 실행) | 했다 (샌드박스) | 확인했다 | `F01`: 결과가 달라짐을 확인 |
| B4 | `messaging-samples` + 이 저장소의 스케줄러 패치 | 했다 (샌드박스) | 확인했다 | `F01`: 결과가 달라짐을 확인 |
| B5 | `spring-batch-samples` (풋볼 잡, Spring Boot 아님) | 했다 (샌드박스) | 확인했다 | `S01`: 결과가 달라짐을 확인 |

### 12.1 `messaging-samples`와 이전 출처의 차이

이전 출처(`bbtg-batch-messaging-samples` `0196882`)와 `diff -r`로 견주었다(`src/test`, `.git`, `target` 제외).

- 결함 스위치가 빠졌다: `FaultSwitch` 클래스와 그 빈, 각 모듈의 결함 분기, `application.yml`의 `samples.faults` 설정과 `seeded` 프로필, `docker-compose.yml`에서 `SAMPLES_FAULTS`를 앱 컨테이너에 넘기던 줄과 그 설명 두 줄, README의 결함 설명. 그래서 결함은 정답지의 패치로만 넣을 수 있다. 표의 `fault`는 패치 경로다.
- `rabbit-notify`에 대량 알림(`POST /notifications/bulk`, 큐 `notify.bulk.q`)이 더해졌고, `contracts/rabbit-notify.md`에 그 절이 있다. 이번 맥락은 이 모듈을 쓰지 않는다.
- 그 밖(루트 `pom.xml`, `Dockerfile`, `infra/`, `data/`, `kafka-order`와 `batch-settlement`의 나머지 파일)은 같다. 띄우는 명령, 포트(8081, 8082 등), 환경 변수(`DB_URL`, `SETTLEMENT_OUTPUT_DIR`), compose의 서비스와 프로필은 달라지지 않았다.
- 테스트 폴더(`src/test`)는 저장소에 없다.

### 12.2 B1: API로 기동하는 배치

`messaging-samples` 사본을 뿌리로 했다. PostgreSQL에 `samples`/`samples` 사용자와 `settlement` DB를 만들고, `mvn -B -q -pl batch-settlement -am package -DskipTests`(28초, 캐시에 없는 것을 받지 않았다), `DB_URL=jdbc:postgresql://localhost:5432/settlement SETTLEMENT_OUTPUT_DIR=<출력 폴더> java -jar batch-settlement/target/batch-settlement-0.1.0-SNAPSHOT.jar`(5초 뒤 health UP), `POST /jobs/settlement`에 `{"inputFile": "<입력>", "runId": "clean1"}`. 입력은 사본의 `data/in/sample-transactions.csv`(12행, 머리 `txId,merchantId,amount,currency,status`)다.

- 응답: `{"executionId":1,"status":"COMPLETED","exitCode":"COMPLETED","readCount":12,"writeCount":8,"skipCount":2,"filterCount":2}`
- `settlement_line`의 `run_id='clean1'`: 8행(T0001, T0002, T0004, T0005, T0008, T0009, T0010, T0011). 예: T0005 `M003 | 7700.00 | 192.50 | 7507.50`.
- 요약 파일 `settlement-clean1.csv`: `M001,KRW,3,44900.00,1122.50,43777.50`, `M002,KRW,3,61100.00,1527.50,59572.50`, `M003,KRW,2,22700.00,567.50,22132.50`.
- 2026-12-22와 같은 숫자다.
- 결함 `F01`: 패치를 적용하고 같은 명령으로 다시 빌드해 같은 입력으로 돌리면, 결과가 결함 없는 실행과 달랐다. 같은 모듈의 `F02`는 패치가 적용되는 것(`git apply --check`)만 확인했다.

### 12.3 B3: jar를 한 번 실행

B1과 같은 jar를 `--spring.main.web-application-type=none --spring.batch.job.enabled=true --spring.batch.job.name=settlementJob inputFile=<입력> runId=proc-clean`으로 실행했다.

- 종료 코드 0, 명령 전체 3.1초. 로그 `Job: [SimpleJob: [name=settlementJob]] completed ... status: [COMPLETED]`.
- `run_id='proc-clean'` 8행(B1과 같은 tx_id), 요약 파일 `settlement-proc-clean.csv`.
- 결함 `F01`: 패치를 적용한 jar로 같은 명령을 돌리면 결과가 결함 없는 실행과 달랐다.

### 12.4 B4: 시간 이벤트(만든 대상)

- 2026-12-22의 `b4-scheduler.patch`는 새 사본에 적용되지 않았다. 패치의 `application.yml` 조각이 기댄 앞 줄(결함 스위치 설정)이 새 사본에서 빠졌기 때문이다. `application.yml` 조각의 앞뒤 줄만 새 사본에 맞춘 패치로 바꿨다(더하는 다섯 줄과 `SettlementScheduler.java`는 바이트 단위로 같다). 같은 파일 이름 `tests/judgement/fixtures/patches/b4-scheduler.patch`다. 새 사본에서 `git apply --check -p1`이 통과했다.
- 이 패치와 `F01`은 어느 순서로 적용해도 둘 다 적용된다.
- 이 패치만 적용한 사본을 빌드(7초)하고 `SETTLEMENT_SCHEDULE_ENABLED=true SETTLEMENT_INBOX_DIR=<입력 폴더> SETTLEMENT_SCHEDULE_INITIAL_DELAY=PT2S SETTLEMENT_SCHEDULE_FIXED_DELAY=PT3S`와 B1의 환경 변수로 띄운 뒤 입력 폴더에 `sch-clean.csv`를 넣었다. 3초 안에 `sch-clean.csv.done`으로 바뀌었고, 로그 `SettlementScheduler : scheduled settlement sch-clean finished with COMPLETED`(스레드 `scheduling-1`), `run_id='sch-clean'` 8행, `settlement-sch-clean.csv`가 생겼다.
- 결함 `F01`: 이 패치 위에 적용해 같은 방법으로 돌리면 결과가 결함 없는 실행과 달랐다.

### 12.5 B5: Spring Boot가 아닌 대상(`spring-batch-samples`)

- 빌드: 샌드박스의 Maven 3.8.7로 `mvn -B -q package`를 하면 `maven-compiler-plugin:3.1`이 붙어 `Source option 5 is no longer supported`로 실패한다(3.1은 pom의 `maven.compiler.release=17`을 보지 않는다. 호스트의 Maven 3.9.9는 3.13.0을 붙여 통과했다). 제품 코드의 문제가 아니다. 되는 명령 둘:
  1. `mvn -B -q resources:resources org.apache.maven.plugins:maven-compiler-plugin:3.13.0:compile jar:jar dependency:copy-dependencies -DskipTests -DincludeScope=runtime`: 11초, `target/spring-batch-samples-6.1.1.jar`, `target/dependency`(jar 121개, `hsqldb-2.7.4.jar` 포함), `target/classes`. pom의 `-parameters`가 유지된다. 표에는 이것을 적었다.
  2. `mvn -B package -Dmaven.compiler.source=17 -Dmaven.compiler.target=17`: 6초. `-parameters` 없이 컴파일된다.
- `mvn package`는 테스트를 돌리지 않는다(`No tests to run.`, 저장소에 `src/test`가 없다).
- 의존성: 컴파일과 실행 의존성은 모두 미리 채운 캐시에서 나왔다. Maven 3.8.7의 기본 연결이 `dependency:copy-dependencies`에 쓰는 플러그인 jar 10개(`maven-dependency-plugin-2.8`과 그 연쇄)만 Maven Central에서 받았다(429 없음).
- 실행: `java -DENVIRONMENT=hsql -Dbatch.jdbc.url="<URL>" -cp "<jar와 target/dependency의 jar>" org.springframework.batch.core.launch.support.CommandLineJobRunner launch/football.xml footballJob run.id=1`. 잡의 입력(선수, 경기 CSV)은 jar 안의 클래스패스에 고정돼 있다. 테스트는 바꿀 수 없지만 사본의 CSV를 읽을 수 있다. 시작할 때마다 업무 테이블과 배치 메타데이터 테이블을 지우고 다시 만든다(`<jdbc:initialize-database>`).
- 밖에서 읽을 수 있는 DB를 주는 세 길(Docker 없이, 제품 코드를 고치지 않고):
  1. HSQLDB 서버 프로세스(`org.hsqldb.server.Server --database.0 mem:b5a --dbname.0 b5a --port 9001`, URL `jdbc:hsqldb:hsql://localhost:9001/b5a;sql.enforce_strict_size=true;hsqldb.tx=mvcc`): 된다. 종료 코드 0, 2초, `footballJob ... status: [COMPLETED]`. 다른 JVM에서 읽었다. 포트와 이름이 다른 서버 둘을 함께 띄워도 서로 영향이 없었다.
  2. 파일 모드 HSQLDB(URL `jdbc:hsqldb:file:<폴더>/db1;sql.enforce_strict_size=true;hsqldb.tx=mvcc`, 서버와 포트 없음): 된다. 잡의 JVM이 끝난 뒤 다른 JVM이 같은 URL을 열어 같은 값을 읽었다. `;shutdown=true`를 붙여도 된다. 가장 단순해서 표에 적었다.
  3. 샌드박스의 PostgreSQL: 안 된다. 잡이 `relation "players" does not exist`로 FAILED. `business-schema-postgresql.sql`에는 `CUSTOMER` 테이블 하나만 있고 풋볼과 거래 예제의 테이블은 hsqldb, oracle 스크립트에만 있다. 업무 스크립트를 hsqldb 것으로 바꾸면 `syntax error at or near "IDENTITY"`로 실패한다. 손으로 쓴 DDL을 주는 길은 해 보지 않았다.
- 결함 없는 풋볼 잡의 값: `players` 20행, `select count(*), sum(rush_yards) from player_summary` → `1 | 329`, `select sum(rush_yards), sum(rushes) from games` → `329 | 99`. 잡 상태 COMPLETED.
- 같은 DB를 쓰는 테스트 둘은 서로의 데이터를 지운다: 풋볼 잡 뒤 같은 DB에서 거래 잡을 돌리자 `players`가 0행이 됐다. 테스트마다 파일 모드의 폴더를 따로 두거나 서버를 따로 띄우면 된다(동시에 두 JVM을 돌려 확인했다). 거래 예제는 실행 폴더 기준의 `target/test-outputs`에 파일을 쓰므로 동시에 돌리려면 실행 폴더도 따로 둬야 한다.
- 호스트 명령은 필요 없다(`host_commands: false`).
- 결함 `S01`: 패치를 적용해 명령 1로 다시 빌드하고 같은 방법으로 돌리면 결과가 결함 없는 실행과 달랐다. 같은 폴더의 다른 결함은 패치가 적용되는 것만 확인했다.

### 12.6 B2: compose의 메시지 수신

호스트에서 했다. 시작 전에 5432, 8474, 29092, 8082 포트가 비어 있었다(`lsof`).

- `docker compose -p <고유 이름> --profile kafka up -d --build`: 27초(429 없음). postgres, toxiproxy, kafka, kafka-order가 뜨고 앱의 health가 몇 초 안에 UP. 앱 이미지는 Dockerfile의 빌드 단계(`maven:3.9-eclipse-temurin-21`) 안에서 Maven이 받는다(의존성 캐시는 `docker build`에 붙일 수 없다).
- 주문 하나를 만들고 `payments.completed`에 결제 메시지 하나를 보내자 `GET /orders/<ID>` → `"status":"PAID","paymentCount":1`, DB `PAID | 1`. 같은 `eventId`를 한 번 더 보내도 `PAID | 1`.
- 결함 `F04`: 사본에 패치를 적용하고 `up -d --build`를 다시 하면 앱만 다시 지어져(18초) 결과가 결함 없는 실행과 달랐다. compose에는 결함 값을 넘기는 곳이 없으므로, 결함을 넣으려면 `--build` 전에 패치를 적용해야 한다. 결함 없는 실행과 결함 실행은 호스트 포트가 고정이라 동시에 돌 수 없고, 따로 띄우거나 그 사이에 `down -v`를 한다.
- 내림: `docker compose -p <같은 이름> --profile kafka down -v --remove-orphans --rmi local`. 그 뒤 그 프로젝트의 컨테이너, 네트워크, 볼륨, 이미지 0, 포트 비어 있음을 확인했다.

### 12.7 요청문

`b1.txt`~`b4.txt`는 `messaging-samples`에 있는 모듈 이름(`batch-settlement`, `kafka-order`)만 적고 경로나 원본 저장소를 적지 않아 그대로 두었다. `b5.txt`는 이전 출처의 shutdown 예제를 적고 있어 풋볼 잡의 동작을 검증하라는 문장으로 바꿨다(목표와 제약만 적었다. DB를 주는 방법은 표의 `start`에 있다).

### 12.8 확인하지 않은 것

- `F02`, `F03`, `F05`~`F12`, `S02`~`S08`: 사본에 `git apply --check`가 통과하는 것만 보았고 돌리지 않았다. `F01`을 B2의 compose 경로로, `F04`를 B2 밖에서 돌리지 않았다.
- compose의 다른 프로필(`batch`, `rabbit`, `ibmmq`, `artemis`, `all`), `rabbit-notify`의 대량 알림, spring-batch-samples의 다른 예제(`BatchMetricsApplication`, `QuartzLauncherApp`, shutdown, jdbc-cursor/jdbc-paging).
- Oracle Free 23, 손으로 쓴 DDL로 PostgreSQL을 쓰는 길, HSQLDB 서버 하나에 DB 여럿, 잡이 도는 동안 파일 모드 DB를 읽는 것, 같은 DB를 두 테스트가 동시에 쓰는 것(겹침은 차례로만 보였다).
- 빈 캐시에서 Maven Central로 받는 빌드가 지금의 429 제한에서 되는지.
- pjacoco/JaCoCo를 이 빌드들에 붙이는 것, 평가 도구와 판단 층의 실제 실행 경로, 실제 저장소로 `build_event_baseline.sh`를 돌리는 것(스크립트는 로컬 저장소로만 시험했다).

## 13. 2026-12-25: 대상에 원래 있는 결함

시험 대상 표(`tests/judgement/fixtures/event-targets.yaml`)의 `known_defects`를 고쳤다.

| 맥락 | 대상 | 값 | 근거 |
|---|---|---|---|
| B1, B3, B4 | `batch-settlement` | `allowed` (고침) | 2026-12-25의 B1 실행이 결함 둘을 찾았다. 동시에 받은 실행 요청의 일부가 500으로 끝나고, `status`를 대소문자 구분 없이 비교한다. B3과 B4는 같은 모듈에서 출발한다 |
| B2 | `kafka-order` | `none` | 실행 3회가 계약과 어긋나는 동작을 찾지 못했다 |
| B5 | `spring-batch-samples`의 footballJob | `allowed` (그대로) | `GAMES.COMPLETES`가 저장되지 않는다 |

실행별 결과와 결함의 근거는 `docs/checks/event-contexts.md` 3절에 있다.
