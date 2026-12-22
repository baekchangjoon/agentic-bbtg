# 이벤트 맥락의 시험 대상 확인 (2026-12-22)

판단 층의 이벤트 맥락(B1~B5, REQ-079~REQ-083)을 돌리기 전에, 모델 비용 없이 각 대상을 이 컴퓨터(arm64 macOS, Docker 29)에서 손으로 띄워 보았다. 결과는 시험 대상 표 `tests/judgement/fixtures/event-targets.yaml`에 적었다. 이 기록에는 결함 값과 그 효과가 들어 있으므로 에이전트에게 주지 않는다.

모든 항목은 아직 사용자가 확정하지 않았다(`confirmed_by_user: false`).

## 요약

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

같은 입력으로 `SAMPLES_FAULTS`만 바꿔 앱을 다시 띄우고 잡을 불렀다.

| 값 | 응답 | `settlement_line` 행 |
|---|---|---|
| 없음 | COMPLETED, write 8, skip 2, filter 2 | 8행 |
| `F01` | COMPLETED, write 6, skip 2, filter 4 | 6행 (T0005, T0010이 빠짐). 요약 파일에서 M003이 없어짐 |
| `F02` | FAILED, read 10, write 4, skip 0 | 4행 |

표에는 `F01`을 적었다. 잡은 COMPLETED로 끝나지만 DB의 행이 빠지므로, 응답 상태만 보는 테스트로는 잡히지 않고 DB 내용을 보는 테스트만 잡는다. `F02`(잡 실패)나 `F01,F02`로 바꿀지는 사용자가 정한다.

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
- 결함: `F01`로 6행, `F02`로 4행(로그 `status: [FAILED]`). **둘 다 종료 코드는 0이었다.** 이 앱은 잡의 결과를 종료 코드로 돌려주지 않는다. 테스트가 종료 코드로 성공을 판정하면 결함을 놓친다.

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
- 결함: `SAMPLES_FAULTS=F04 docker compose -p bbtg-check-t1b2 --profile kafka up -d`로 앱 컨테이너만 다시 만들었다. 컨테이너 안의 환경 변수가 `SAMPLES_FAULTS=F04`였다. 새 주문에 같은 `eventId`를 두 번 보내자 `paymentCount: 2`. **결함 값이 compose의 대상까지 닿는다** → REQ-086을 미루지 않아도 되는 근거다.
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

## 8. 빈 두 칸의 후보

### B4 시간 이벤트

원본에는 스케줄러가 없다. 설계 5절의 첫 후보(출발점 사본에 설정으로 주기를 받는 스케줄러를 더하는 패치)를 만들어 돌렸다.

- 패치: `tests/judgement/fixtures/patches/b4-scheduler.patch`. `SettlementScheduler` 클래스 하나(73줄)와 `application.yml` 다섯 줄을 더한다. 설정 `samples.batch.schedule.enabled`(환경 변수 `SETTLEMENT_SCHEDULE_ENABLED`, 기본 false)가 true일 때만 켜진다. 주기 `SETTLEMENT_SCHEDULE_FIXED_DELAY`(기본 PT60S), 첫 지연 `SETTLEMENT_SCHEDULE_INITIAL_DELAY`(기본 PT10S), 입력 폴더 `SETTLEMENT_INBOX_DIR`(기본 /data/inbox). 폴더의 `*.csv`마다 잡을 돌리고 실행 ID는 파일 이름에서 `.csv`를 뗀 것, 끝난 파일은 `.csv.done`으로 바꾼다.
- `build_event_baseline.sh <dest> 0196882a… b4-scheduler.patch`로 만든 사본이 손으로 만든 사본과 같은 것을 `diff -r`로 확인했다.
- 빌드됐고, 주기 2초로 띄워 `sched-r1.csv`를 넣자 6초 안에 로그 `scheduled settlement sched-r1 finished with COMPLETED`, `run_id='sched-r1'` 8행, 파일이 `sched-r1.csv.done`으로 바뀌었다.
- 설정을 주지 않고 띄우면 13초 동안 파일이 그대로 남았다(스케줄러 꺼짐).
- 위험: 제품 코드를 더하는 패치라 사용자 확정이 필요하다. 시간 이벤트의 테스트는 pjacoco로 케이스별 커버리지를 얻지 못한다(6절).
- 결함 값을 켠 채 스케줄러로 돌려 보지는 않았다. 같은 잡이므로 `F01`이 닿을 것으로 본다(추측).

### B5 Spring Boot가 아닌 대상

`spring-projects/spring-batch`를 읽었다. main 브랜치는 `6.1.2-SNAPSHOT`이라 고정할 수 없어 릴리스 태그 `v6.0.7`(커밋 `a9a2cdc4899442e914fc923be93b8eb9c00c0172`)을 썼다.

- `spring-batch-samples`의 대부분은 테스트(`*FunctionalTests`)로 돌리고 내장 HSQLDB를 쓴다. 테스트 밖에서 DB를 볼 수 없어 블랙박스 대상으로 맞지 않는다.
- `main`이 있고 밖의 DB를 쓰는 것은 shutdown 예제(`org.springframework.batch.samples.shutdown.StartJobExecutionApp`)다. `AnnotationConfigApplicationContext`로 뜨고 모듈 pom에 Spring Boot 의존성이 없다. PostgreSQL의 `vets_in` 10행을 이름을 대문자로 바꿔 `vets_out`에 넣는다. 이 예제의 테스트는 저장소에 없다(다른 예제의 테스트 파일은 46개 있다).
- 빌드: 루트 pom이 Error Prone을 켜는데 JDK 21에서는 `-XDaddTypeAnnotationsToSymbol=true is required by Error Prone on JDK 21`로 실패했다. Error Prone 줄을 뺀 패치(`tests/judgement/fixtures/patches/b5-build-without-errorprone.patch`)로 빌드됐다. 루트의 `.mvn/jvm.config`도 필요했다(없으면 "unknown compilation problem").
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
