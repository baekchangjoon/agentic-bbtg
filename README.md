# bbtg

Java 서비스와 배치 애플리케이션의 블랙박스 테스트를 에이전트가 맡는 도구다. 대상은 REST API를 가진 서비스일 수도 있고, 이벤트(정해진 시간, API 호출, 프로세스 실행, 메시지 수신)를 받아 동작하는 배치 애플리케이션일 수도 있다. 요청을 주면 에이전트가 대상 저장소의 상태를 보고 이번에 무엇을 할지 스스로 정해 수행한다.

- 테스트가 없는 저장소면 테스트를 만들고 실행한다.
- 테스트가 이미 있으면 모자란 것만 더 만들거나 실행만 한다.
- 변경으로 테스트가 깨졌으면 원인을 가린다. 테스트가 낡았으면 고치고, 서비스의 결함으로 보이면 결함 의심으로 보고한다. 그 테스트는 기대를 그대로 두고 `@Tag("suspected-defect")`와 이유 주석으로 표시해 다른 테스트와 함께 돌린다. 테스트를 쓰다가 지금의 동작이 결함으로 의심되면 그 동작을 기대로 굳히지 않고, 맞다고 보는 동작을 기대로 쓴 테스트를 같은 방식으로 표시해 실패하는 채로 두고 결함 의심으로 보고한다. 의도의 근거를 찾지 못한 변경 때문에 실패하는 테스트도 같은 방식으로 표시하고 회귀로 보고한다.
- 표시한 테스트는 개발팀의 답에 따라 정리한다. 개발팀이 고쳐서 통과하면 표시만 지운다. 개발팀이 지금의 동작이 맞다고 답하면 기대를 지금의 동작으로 바꾸고 표시를 지운다. 어느 쪽이든 테스트는 남는다. 결함인지는 개발팀이 정하므로 확인된 결함을 위한 표시는 따로 없다.
- 대상이 없어진 테스트는 지운다.
- 할 일이 없으면 하지 않는다.

무엇을 할지와 어떻게 할지는 코드가 정하지 않는다. `agent/`와 `skills/` 아래의 선언 문서를 읽은 에이전트가 정한다. 코드(`harness/`)는 에이전트를 띄우고, 에이전트가 부른 도구를 실행하고, 정책을 집행하고, 판단 기록을 저장한다.

다루는 테스트는 두 가지이고, 둘 다 대상 프로세스 밖에서 돈다.

- **REST API 테스트.** REST Assured로 서비스를 부른다. 병렬로 실행되고, DB와 WireMock stub의 전처리와 후처리를 포함한다.
- **이벤트 기반 동작 테스트.** 대상이 실제로 받는 방식으로 이벤트를 일으키고(HTTP 요청, jar 실행, 메시지 전송, 주기 설정), 대상이 한 일을 밖에서 확인한다(DB 조회, 출력 파일, 메시지). Spring Batch, Spring Boot나 Spring Framework로 만든 배치, jar로 실행하는 대상을 다룬다. 이 테스트가 요구 형식에 맞고 유효한지는 [평가 도구](#평가-도구)가 본다.

## 준비물

| 준비물 | 용도 | 확인한 버전 |
|---|---|---|
| Docker | 에이전트의 명령을 격리된 컨테이너에서 실행한다 | 29.8 |
| [uv](https://docs.astral.sh/uv/) | Python 3.12와 의존성을 관리한다 | 0.11 |
| claude CLI 또는 [kiro-cli](https://kiro.dev/cli/) | 에이전트 런타임(에이전트를 돌리는 명령줄 프로그램)이다. 둘 중 쓸 것 하나만 있으면 된다. 로그인돼 있어야 한다(kiro-cli는 `kiro-cli login`) | claude 2.1, kiro-cli 2.37.1 |
| git | 대상 저장소의 사본을 다룬다 | |
| `gh` CLI | 알림을 PR 댓글로 보낼 때만 필요하다. 로그인돼 있어야 한다 | |

## 설치

저장소 폴더에서 다음을 실행한다.

```bash
uv sync
docker build -f sandbox/Dockerfile -t bbtg-sandbox:local .
```

`uv sync`는 Python 3.12 가상 환경을 만들고 의존성을 설치한다. `docker build`는 에이전트의 명령이 실행될 컨테이너 이미지를 만든다. 기준 폴더는 저장소의 뿌리다. 평가 도구(`evaluator/`)를 이미지에 복사하기 때문이다. 이미지에 다른 이름을 붙이면 [정책 파일](#정책-파일)의 `execution.image`에도 그 이름을 적는다.

평가 도구는 `bbtg-eval` 명령으로 시작한다. 평가할 저장소 안에서 `python -m evaluator.cli`로 시작하면 파이썬이 그 폴더의 모듈을 먼저 읽으므로 그렇게 하지 않는다.

이미지에는 다음이 들어 있다.

- JDK 11, 17, 21, 23(기본은 21), Maven, MySQL, PostgreSQL, Redis
- Kafka 3.9.1. 브로커 하나를 ZooKeeper 없이 컨테이너 안의 프로세스로 띄울 수 있다
- 테스트 코드의 정적 검사 도구: Semgrep 1.189.0, `quality-skills`의 `restassured-unslop`과 `restassured-semgrep`
- 테스트가 결함을 잡는지 판정하는 방법과 결과 검증 스크립트(`quality-skills`의 `judge-tests`)
- 평가 도구 `bbtg-eval`(`/usr/local/bin/bbtg-eval`). 저장소의 `evaluator/`를 담고 있고, 이 이미지 안에서는 git을 직접 부른다(`BBTG_SANDBOX=1`)
- 대역과 커버리지 도구: WireMock 3.13.2(`/opt/wiremock/wiremock-standalone.jar`), Mountebank 2.10.0(`mb`)과 Node 22.24.0, JaCoCo 0.8.12의 명령줄 도구와 agent(`/opt/jacoco/`)

이미지 크기는 평가 도구와 위 세 도구를 넣기 전 2,944,877,856바이트(약 2.9GB), 넣은 뒤 3,302,601,840바이트(약 3.3GB)였고, `judge-tests`를 더한 뒤 3,303,043,037바이트(약 3.3GB)였다(2026-12-24에 잼). Kafka와 JDK 23을 더한 지금은 4,127,742,179바이트(약 4.1GB)다(2026-12-26에 잼). 이미지를 만들 때는 GitHub(정적 검사 도구, JDK 23), PyPI, npm 저장소, nodejs.org, Maven 저장소, Apache의 보관소(Kafka)에서 받으므로 네트워크가 필요하다.

JAR 세 개는 Maven 저장소에서 받아 Dockerfile에 적어 둔 SHA-1과 맞는지 확인한다. 저장소 주소는 빌드 인자 `MAVEN_REPO`이고 기본값은 Maven Central(`https://repo.maven.apache.org/maven2`)이다. Central이 이 컴퓨터의 요청을 막을 때는 호스트의 Maven 저장소(`~/.m2/repository`)에서 저장소 id가 `central`로 표시된 것만 골라 전용 의존성 캐시에 복사하고, 그 캐시를 HTTP로 내줘서 받는다. 컨테이너가 호스트의 `~/.m2`에 쓰지 못하게 복사본을 쓴다. 회사 미러가 `central`이라는 id를 쓰는 컴퓨터에서는 캐시에 그 미러의 산출물이 들어 있을 수 있다. 캐시를 내주는 서버는 Ctrl-C를 누를 때까지 멈추지 않으므로 다른 터미널에서 띄우고, 빌드 명령의 포트는 그 서버가 출력하는 값을 쓴다. 이미지를 만드는 동안 서버는 고정한 JAR 세 개만, 루프백 주소(127.0.0.1)에서 내준다. 이 컴퓨터의 Docker에서 `host.docker.internal`이 호스트의 루프백 주소에 닿지 않으면 `serve image --bind <주소>`로 다른 주소를 준다.

```bash
uv run python -m tests.support.dep_cache prepare image   # 캐시를 만든다. 이미 있으면 빠진 것만 더한다
uv run python -m tests.support.dep_cache serve image     # 사용할 --build-arg를 출력하고 Ctrl-C까지 기다린다
docker build -f sandbox/Dockerfile -t bbtg-sandbox:local --build-arg MAVEN_REPO=http://host.docker.internal:<포트> .
```

캐시는 `tests/judgement/work/cache/deps/<용도>/`에 생기고 git에 올라가지 않는다. 테스트에서 컨테이너에 같은 캐시를 붙일 때는 `dep_cache.mount_args("<용도>")`가 주는 `-v` 인자를 쓴다. 이미지 빌드용 캐시(`image`)는 컨테이너에 붙이지 않으므로 이 함수가 오류를 낸다.

에이전트는 테스트를 만들거나 고치면 커밋 전에 이 도구로 그 코드를 검사한다. 검사를 시키는 것은 `agent/main.md`의 제약과 `skills/check-tests/SKILL.md`의 선언이고, 코드는 강제하지 않는다.

## 평가 도구

`bbtg-eval`은 에이전트가 만들거나 고친 테스트(REST Assured API 테스트와 이벤트 기반 동작 테스트)가 요구 형식에 맞는지, 유효한지를 평가한다. 에이전트가 커밋 전에 쓰고, 사람도 같은 명령으로 쓴다. 평가할 저장소의 폴더에서 실행한다.

```bash
# 형식과 유효성을 함께 본다. 테스트를 두 번 돌려 결과가 같은지도 본다
uv run --project <이 저장소> bbtg-eval full --base <기준 커밋> --command "bash src/bbtg/run-tests.sh" --repeats 2

# 형식만 본다. 테스트를 돌리지 않는다. 맞는 파일이 하나도 없으면 종료 코드 2다
uv run --project <이 저장소> bbtg-eval format --files "src/bbtg/java/**/*.java"

# 규칙의 목록과 지금의 수준을 본다
uv run --project <이 저장소> bbtg-eval rules
```

샌드박스 이미지 안에서는 `bbtg-eval`만 쓰면 된다.

| 옵션 | 뜻 |
|---|---|
| `--base <커밋>` | 이 커밋과 작업 폴더를 견주어 바뀐 Java 파일을 평가한다. 샌드박스 이미지 밖(호스트)에서는 git을 그 이미지의 일회용 컨테이너에서 돌리므로 Docker와 샌드박스 이미지가 필요하다. 이미지 이름은 `BBTG_SANDBOX_IMAGE`로 주고, 주지 않으면 `bbtg-sandbox:local`이다. 둘 중 하나가 없으면 `--files`를 쓴다 |
| `--files <경로나 패턴>` | 평가할 파일을 직접 준다. `--base`와 함께 쓰지 않는다 |
| `--command "<셸 명령>"` | 테스트를 돌리는 명령 한 줄. `full`에서 필수 |
| `--repeats <횟수>` | 테스트를 반복해 돌리는 횟수 |
| `--timeout <초>` | 실행 하나의 시간 상한 |
| `--fault <이름>=<값>` | 대상에 결함을 넣는 환경 변수. 결함이 있을 때 실패하는 테스트가 있는지 본다 |
| `--classes <폴더>...` | 대상의 클래스 폴더. 줄 커버리지를 잴 때 쓴다. 서비스가 둘 이상이면 서비스마다 폴더를 따로 준다. 서비스끼리 이름이 같고 내용이 다른 클래스가 있어도 된다 |
| `--coverage-dir <폴더>` | 테스트 케이스별 커버리지 파일을 둘 곳. 기본은 작업 폴더의 `.bbtg-eval/coverage` |
| `--json <파일>` | 결과를 JSON으로 쓴다. `-`면 표준 출력에 JSON만 쓴다 |
| `--rules <폴더>` | 규칙 폴더. 기본은 `evaluator/rules` |

종료 코드는 셋이다.

| 종료 코드 | 뜻 |
|---|---|
| 0 | 충족 |
| 1 | 미충족. 차단 수준의 지적이 있거나, 테스트가 실패하거나, 반복 실행의 결과가 서로 다르거나, 평가할 테스트 클래스나 메서드가 결과에 빠졌거나, 실행이 컨테이너나 프로세스를 남겼거나, 결함으로 표시한 테스트가 통과했거나, 커버리지가 기준값에 못 미치거나, `--fault`로 넣은 결함에 실패한 테스트가 없다. 1은 이 뜻으로만 쓴다 |
| 2 | 평가하지 못함. 인자나 규칙 설정이 틀렸다, 평가할 파일이 없거나 그 가운데 테스트 파일이 없다, 읽지 못한 Java 파일이 있다, 평가할 테스트가 하나도 실행되지 않았다(결과 보고서 없음, 빌드 실패, 시간 상한을 넘어 보고서를 쓰지 못함 포함), 규칙 도구(Semgrep)나 평가 도구의 폴더(`.bbtg-eval`)를 쓸 수 없다, 필요한 곳에서 Docker나 샌드박스 이미지를 쓸 수 없거나 평가 도구가 띄운 컨테이너를 다 지우지 못했다, 평가 도구 안에서 오류가 났거나 평가가 중단됐다(Ctrl-C, 또는 테스트를 돌리거나 JaCoCo가 도는 동안의 SIGTERM). 2는 통과가 아니다. 빠짐없는 목록은 이벤트 테스트 요구사항명세의 "평가 도구의 명령 계약"에 있다 |

형식 규칙은 `bbtg-eval rules`가 보여 준다. 지금은 열한 개다.

| 규칙 | 보는 것 |
|---|---|
| `out-of-process` | 테스트가 대상의 클래스를 직접 쓰지 않는다 |
| `no-in-process-boot` | 테스트 안에서 대상을 띄우지 않는다 |
| `no-fixed-wait` | 정해진 시간만큼 멈춰 기다리지 않는다 |
| `db-compare` | DB를 직접 조회해 기대값과 견준다. DB를 바꾸지 않는 동작이면 자기가 넣은 데이터가 그대로인지를 본다(테이블 전체의 행 수는 견주지 않는다). DB를 바꾸지 않는다는 것은 예외의 이유가 아니다. 대상에 DB가 없거나 그 동작이 DB를 쓰지 않으면 이유를 붙인 예외 주석으로 뺀다 |
| `parallel-on` | JUnit의 병렬 실행을 켠다 |
| `event-declared` | 테스트마다 종류를 `@Tag`로 적는다. 대상을 무엇으로 자극하는지에 따라 `rest-api`(API 호출), `event-time`(시간), `event-process`(프로세스 실행), `event-message`(메시지 수신) 가운데 하나다 |
| `db-fixture` | 테스트 파일이 DB에 쓰면, 자기 행을 테스트 뒤에 지우는 후처리가 있다. DB는 한 번 만들어 함께 쓰므로 `DROP`과 `TRUNCATE`는 후처리로 보지 않는다 |
| `stub-fixture` | 테스트 파일이 WireMock stub을 등록하면, 테스트 뒤에 지우는 후처리가 있다 |
| `suspected-defect-reason` | 결함으로 의심되는 동작 때문에 실패하는 테스트는 따로 둔 클래스에 `@Tag("suspected-defect")`와 이유 주석으로 표시한다 |
| `coverage-per-test` | 실행된 테스트 케이스마다 실행 기록이 든 커버리지 파일이 있다. `rest-api`만 닿는 테스트의 기록 없는 파일은 pjacoco의 사이드카(`.json`)가 "요청이 테스트에 연결됐고, 계측된 코드가 돌지 않았고, 잃은 기록이 없다"고 말하면 통과다 |
| `no-unexplained-skip` | 테스트를 끌 때 이유를 적는다(경고) |

규칙의 수준(차단, 경고, 끔)과 옵션은 `evaluator/rules/config.yaml`에서 바꾼다. 지적 하나를 받아들이지 않으려면 그 줄에 `// bbtg-eval:ignore <규칙> <이유>`를 적는다. 이유가 없는 예외 주석은 받아들이지 않는다.

결함으로 의심되는 동작 때문에 실패하는 테스트를 표시해 두면, 전체 평가는 그 실패를 실패로 세지 않고 결과의 `suspected_defects`에 따로 적는다. 표시한 테스트가 통과하면 미충족이다. 대상이 고쳐졌으니 표시를 떼라는 뜻이다.

## 첫 실행

**비용 상한을 먼저 정한다.** 실제 모델을 부르므로 실행마다 비용이 들고, 기본 정책에는 상한이 없다. 정책 파일을 복사해 `limits`에 값을 적는다. 아래 숫자는 예시다.

```bash
cp policy/policy.yaml my-policy.yaml
```

```yaml
limits:
  max_cost: 10           # 달러. claude CLI로 돌릴 때
  max_credits: 50        # 크레딧. kiro-cli로 돌릴 때
  max_sessions: null
  max_delegate_depth: null
  max_wall_minutes: 60   # 분. 도는 세션도 멈춘다
```

둘 다 적어 두면 런타임에 맞는 것이 걸린다. 실제 비용은 상한을 넘을 수 있다([비용 상한](#비용-상한)). kiro-cli로 API 하나의 테스트를 만들어 커밋한 실행 두 번은 각각 18.68크레딧에 14.8분, 24.06크레딧에 13.5분이 들었다(2027-01-01과 01-02에 잼). 대상과 요청에 따라 크게 다를 수 있다.

**대상 저장소의 사본을 만들고, 그 사본을 작업 폴더로 지정해 요청을 준다.** 에이전트는 작업 폴더에 파일을 쓰고 커밋하므로 원본이 아니라 사본을 쓴다. 작업 폴더는 `git clone`으로 만든 저장소의 루트여야 한다.

```bash
git clone <대상 저장소 주소> /path/to/copy

# claude CLI로 돌린다
uv run bbtg run --workdir /path/to/copy --policy my-policy.yaml \
  --request "GET /api/orders/{id}의 블랙박스 테스트를 만들어 달라."

# kiro-cli로 돌린다
uv run bbtg run --workdir /path/to/copy --policy my-policy.yaml --runtime kiro \
  --request "GET /api/orders/{id}의 블랙박스 테스트를 만들어 달라."
```

요청의 API는 대상에 있는 것으로 바꾼다. 무엇을 할지까지 에이전트에게 맡기려면 "이 저장소의 변경을 봐 달라."처럼 적고, 볼 변경이 정해져 있으면 [기준 커밋과 대상 커밋](#특정-변경을-가리키기)을 함께 준다.

두 `bbtg run` 가운데 설치하고 로그인해 둔 프로그램의 것 하나만 실행한다. 이 문서의 다른 예시는 claude CLI를 쓰므로, kiro-cli로 돌리려면 거기에도 `--runtime kiro`를 더한다.

실행이 끝나면 실행 식별자, 종료 사유, 사용량이 한 줄로 나오고, 이어서 에이전트의 최종 응답이 나온다. 최종 응답에는 하기로 한 일과 이유, 실제로 한 일, 하지 않은 일이 적혀 있다.

에이전트가 저장소에 반영한 것은 작업 폴더의 현재 브랜치에 커밋으로 남는다.

```bash
git -C /path/to/copy log --stat -3
```

만들어진 테스트를 직접 돌리는 명령은 `.bbtg/manifest.json`의 `how_to_run`에 있다. 기본 정책에서 이 명령은 샌드박스 이미지 안에서 확인한 것이다. 이미지에 든 프로그램(예: PostgreSQL)을 쓸 수 있으므로 호스트에서는 실패할 수 있다. 같은 이미지에서 돌린다. 아래의 마지막 부분을 `how_to_run`의 값으로 바꾼다.

```bash
docker run --rm -v /path/to/copy:/work -w /work bbtg-sandbox:local \
  bash src/bbtg/run-tests.sh
```

기본 알림 통로는 PR 댓글이다. `--pr`과 `--repo`를 주지 않으면 알림은 전송되지 않고, 에이전트는 전송 실패를 결과로 받는다. PR 없이 알림을 받으려면 정책의 `notify.channel`을 `jsonl_file`로 바꾼다.

기본 런타임은 claude CLI다. kiro-cli로 돌릴 때 다른 점은 [kiro-cli로 실행하기](#kiro-cli로-실행하기)에 적었다.

claude CLI의 비용은 달러로, kiro-cli의 비용은 크레딧으로 기록된다.

`bbtg run`의 종료 코드는 셋이다.

| 종료 코드 | 뜻 |
|---|---|
| 0 | 실행이 끝까지 갔고 남긴 것이 없다. 크레딧 상한을 넘은 것을 실행이 끝난 뒤에 알았을 때도 0이고, 그 사실은 표준 오류의 `bbtg:` 줄에 나온다 |
| 1 | 그 밖의 모든 실행. 상한에 걸렸거나, 중단됐거나, 오류로 끝났거나, 끝까지 갔지만 에이전트가 띄운 프로세스를 다 끝내지 못했거나, 컨테이너나 호스트의 임시 폴더를 다 지우지 못했거나, 정리하는 중에 멈추라는 신호가 왔다. 상한, 중단, 오류는 첫 줄의 종료 사유(`stop_reason`)로 알 수 있다. 오류의 이유는 최종 응답에 나오고, 최종 응답이 비어 있으면 표준 오류의 `bbtg:` 줄에 나온다. 남긴 것과 정리 중의 신호는 표준 오류의 `bbtg:` 줄에 나온다 |
| 2 | 세션을 띄우기 전에 거절됐다. 비용은 들지 않는다. 없는 폴더나 git 저장소의 루트가 아닌 폴더(기본인 `agent.main_role: judge_only`일 때)를 준 `--workdir`, 틀린 정책, 런타임과 단위가 다른 비용 상한, 모르는 `--runtime`, 빠진 인자, 없고 받을 수도 없는 샌드박스 이미지, 쓸 수 없는 Docker, 형식에 어긋난 스킬이 그렇다. 이유는 표준 오류에 나온다 |

실행을 멈추려면 Ctrl-C를 누르거나 `bbtg run` 프로세스에 SIGTERM이나 SIGHUP을 보낸다. `nohup`으로 띄워 SIGHUP을 무시하게 했으면 SIGHUP으로는 멈추지 않는다. 실행은 중단으로 기록되고(첫 세션을 준비하기 전에 멈췄으면 기록이 없다), 에이전트가 띄운 프로세스와 실행의 컨테이너가 정리된다. SIGKILL로 죽이면 정리하지 못한다.

### 원하는 행위를 직접 지시하기

요청에 원하는 행위를 적으면 에이전트는 그것을 따른다.

```bash
uv run bbtg run --workdir /path/to/copy --policy my-policy.yaml \
  --request "테스트를 만들지 말고, 어떤 테스트를 만들면 좋을지 계획만 알려 달라."
```

요청이 둘 이상으로 읽히면 에이전트는 되묻지 않고 스스로 해석해 진행하고, 어떻게 읽었는지와 그래서 다루지 않은 것을 최종 응답에 적는다. 뜻한 것과 다르면 더 분명하게 적어 다시 돌린다.

### 특정 변경을 가리키기

기준 커밋과 대상 커밋을 주면 에이전트가 그 사이의 변경을 본다. PR에 댓글로 알림을 받으려면 PR 번호와 저장소도 준다.

```bash
uv run bbtg run --workdir /path/to/copy --policy my-policy.yaml --request-file request.txt \
  --trigger pr --base <기준 커밋> --head <대상 커밋> --pr 12 --repo owner/name
```

### kiro-cli로 실행하기

```bash
uv run bbtg run --workdir /path/to/copy --policy my-policy.yaml --runtime kiro --request "이 저장소의 변경을 봐 달라."
```

도구, 정책, 기록은 claude CLI로 돌릴 때와 같다. 위임된 세션도 kiro-cli로 뜨고 같은 모델을 쓴다. 다만 정책의 `agent.skill_exposure`가 `native_skill`이면 kiro-cli에서는 `delegate`로 돈다. 비용 상한은 `limits.max_credits`로 건다([비용 상한](#비용-상한)).

세션은 사용자의 kiro 설정에서 떨어져 돈다.

- 실행마다 임시 폴더를 만들고 세션마다 그 안의 새 폴더를 kiro의 설정 폴더와 작업 폴더로 준다. 실행이 끝나면 지운다. `~/.kiro`에는 아무것도 쓰지 않는다. 대상 저장소의 `.kiro/`와 `AGENTS.md`도 kiro의 설정으로 읽히지 않는다.
- 그 임시 설정에서 내용 공유(서비스 개선용으로 내용을 AWS에 보내는 것)와 사용 정보 전송을 끈다. 사용자가 켜 두었어도 끈다. 내용 공유가 켜진 채로 세션이 시작되면 요청을 보내지 않고 오류로 끝낸다.
- 떨어지지 않는 것이 둘 있다. 로그인한 계정에 걸린 조직의 정책은 그대로 적용된다. 그리고 kiro-cli가 모델에게 주는 글에 홈 폴더의 경로를 덧붙인다. 경로에는 보통 사용자 계정의 이름이 들어 있다.

알려진 한계는 다음과 같다.

- macOS에서만 확인했다.
- 도는 세션을 크레딧 상한으로 멈출 수 없다. 그래서 상한을 넘을 수 있다([비용 상한](#비용-상한)).
- 실행의 시간 상한에 걸려 끊긴 위임 세션의 크레딧은 보통 합계에 들어가지 않는다. 그때 기록에 `credits_incomplete`가 남는다.
- 맥락 저장소 어댑터의 폴더(`BBTG_CONTEXT_ADAPTER_PATHS`)의 경로에 `${`가 들어 있으면 쓸 수 없다. kiro가 `${이름}`을 환경 변수의 값으로 바꾸기 때문이다. 요청을 보내지 않고 오류로 끝난다. 이 저장소가 놓인 폴더의 경로도 같다.

### 명령행 옵션

| 옵션 | 뜻 |
|---|---|
| `--workdir` | 대상 저장소의 사본. 필수 |
| `--request`, `--request-file` | 요청 본문 또는 요청 본문이 든 파일. 둘 중 하나가 필수 |
| `--trigger` | `manual`(기본) 또는 `pr` |
| `--base`, `--head` | 기준 커밋과 대상 커밋 |
| `--pr`, `--repo` | PR 번호와 저장소(`OWNER/NAME`). GitHub 댓글 알림에 쓴다 |
| `--policy` | 정책 파일. 기본은 `policy/policy.yaml` |
| `--model` | 세션이 쓸 모델의 이름. 주면 정책의 `agent.model`보다 이것이 이긴다. 주지 않으면 `agent.model`(기본 `auto`)을 쓴다 |
| `--runtime` | 런타임 이름. `claude`(기본) 또는 `kiro` |
| `--project-root` | `agent/`, `skills/`, `policy/`가 있는 폴더. 기본은 이 저장소 |

Linux에서는 요청 본문이 128KB(한글로 약 4만 자)보다 작아야 한다. 요청 본문은 다른 실행 정보와 함께 환경 변수 하나에 담겨 도구를 실행하는 프로세스로 넘어가는데, Linux는 환경 변수 하나를 128KB까지만 받기 때문이다. claude CLI와 kiro-cli 모두 그렇다. macOS에서는 환경 변수와 명령의 인자를 모두 합쳐 1MB까지다.

## 정책 파일

`policy/policy.yaml`에서 권한, 안전, 알림을 조정한다. 기본값은 제한을 최소로 둔 것이다.

```yaml
actions:               # 되돌리기 어려운 행위. execute(실행) 또는 notify_only(알림만)
  default: execute     # 목록에 없는 행위가 따르는 값
  delete: execute
  quarantine: execute
  report_defect: execute
notify:
  channel: github_comment
  options: {}
evaluation:            # 커밋 전 평가. 만들거나 고친 모든 테스트에 해당한다
  before_commit: full  # full(형식과 유효성) 또는 format(형식만)
  repeats: 2           # 테스트를 반복해 돌리는 횟수
tests:
  dir: src/bbtg        # 테스트와 딸린 파일을 두는 폴더. 대상 모듈의 루트 기준
final_check:
  enabled: true        # 커밋 전에 확인용 명령을 한 번 더 돌린다
  clean_run: true      # 그 뒤 깨끗한 사본(컨테이너 또는 호스트의 임시 폴더)에서 또 한 번 돌린다
execution:
  host_commands: false # 호스트에서의 명령 실행
  image: bbtg-sandbox:local
  mounts: []           # 컨테이너에 더 붙일 호스트 폴더 (의존성 캐시 등)
agent:
  skill_exposure: delegate # 스킬의 선언을 주는 방식 (이전 이름 module_exposure도 읽는다)
  main_role: judge_only # 메인은 판단만 하고 작업은 별도 세션이 한다
  model: auto          # 세션이 쓰는 모델. auto는 런타임이 고른다
limits:                # 비우면 제한 없음
  max_cost: null       # 달러. claude CLI의 비용 상한
  max_credits: null    # 크레딧. kiro-cli의 비용 상한
  max_sessions: null
  max_delegate_depth: null
  max_wall_minutes: null
format_rules: []       # 에이전트에게 전달할 형식 규칙
secrets:
  env_names: []        # 값이 기록과 알림에 남으면 안 되는 환경 변수의 이름
```

| 항목 | 동작 |
|---|---|
| `actions` | 에이전트는 테스트 삭제, 격리 같은 행위 전에 허가를 구한다. `notify_only`면 허가하지 않고 알림을 보낸다. 결함은 `report_defect`로 알리지만 허가를 기다리지 않는다. 답이 무엇이든 결함 때문에 실패하는 테스트의 표시와 커밋은 그대로 진행된다. |
| `notify.channel` | `github_comment`(PR 댓글) 또는 `jsonl_file`(파일에 한 줄씩 기록). `jsonl_file`은 `options.path`에 파일 경로를 준다. |
| `evaluation` | 에이전트가 만들거나 고친 테스트(REST Assured API 테스트와 이벤트 기반 동작 테스트)를 커밋하기 전에 평가 도구를 어떤 범위로, 몇 번 반복해 돌릴지를 정한다. 에이전트에게 맥락으로 전달된다. 평가를 돌렸는지는 코드가 강제하지 않는다. |
| `tests.dir` | 에이전트가 만드는 테스트와 그에 딸린 파일(테스트의 빌드 파일, 스크립트, SQL, stub, 설정)을 두는 폴더다. 대상 모듈의 루트를 기준으로 한 상대 경로이고, 적지 않으면 `src/bbtg`다. 여러 모듈을 함께 띄우는 테스트는 저장소 루트의 이 폴더에 둔다. 이미 다른 위치에 있는 테스트는 옮기지 않는다. 커밋 검사와 값을 바꾸는 방법은 아래의 [테스트를 두는 폴더](#테스트를-두는-폴더)에 있다. |
| `final_check.enabled` | 켜면 에이전트가 통과했다고 해도, 에이전트가 알려 준 확인용 명령을 다시 돌려 종료 코드가 0일 때만 커밋한다. 이 값과 상관없이, 확인용 명령이 환경 변수 `BBTG_EVAL_COVERAGE_DIR`을 바꾸거나 지우면 커밋하지 않는다. 평가 도구가 커버리지를 둘 폴더를 이 변수로 주기 때문이다. |
| `final_check.clean_run` | 기본은 켬이다. 위 확인이 통과하면 새 컨테이너에서 같은 명령을 한 번 더 돌린다. 그 컨테이너에는 커밋에 들어갈 내용만 있고, 붙인 폴더(의존성 캐시)도, 떠 있는 서비스도, 무시되는 빌드 산출물도 없다. 실패하면 커밋하지 않는다. 커밋마다 확인이 두 번 돌고 두 번째는 의존성을 새로 받으므로 시간이 는다. 그 컨테이너의 저장소는 커밋 하나뿐이고 정책이 붙이는 폴더는 설정 파일을 포함해 하나도 없다. 확인이 이력, 서브모듈, LFS 파일, 붙인 설정에 기대는 대상은 이 값을 꺼야 한다. 확인을 호스트에서 돌린 커밋(`request_commit`의 `where: host`)은 두 번째 실행을 호스트의 새 임시 폴더에서 한다. 그 폴더에는 커밋에 들어갈 내용과 커밋 하나짜리 이력만 있고, 끝나면 지운다. 다만 호스트의 것(사용자의 의존성 캐시, 호스트에 떠 있는 것)은 거기서도 보인다. 커밋 기록의 줄에 확인이 돈 곳(`where`)과 두 번째 실행의 결과(`clean_run`)가 남는다. |
| 커밋에 들어가는 것 | 커밋하는 시점의 작업 폴더다. 추적되지 않는 파일은 git의 무시 규칙(`.gitignore`, `.git/info/exclude` 등)에 걸리지 않을 때만 들어가고, 이미 커밋된 파일은 무시 규칙에 걸려도 바뀐 대로 들어간다. 에이전트가 `git add`로 색인에 올려 둔 상태는 쓰지 않는다. 다만 색인에서 뺀(`git rm --cached`) 파일이 무시 규칙에 걸리면 커밋에서도 빠진다. |
| 테스트의 판정 | 테스트를 만들거나 고치면 메인 에이전트가 커밋 전에 `skills/judge-tests` 스킬을 별도 세션으로 돌려, 테스트가 실제로 결함을 잡는지의 판정을 받는다. 판정은 권고이고 커밋을 막지 않는다. |
| `agent.main_role` | 기본은 `judge_only`다. 메인 에이전트는 맥락을 보고 이번에 할 일을 정하기만 하고, 개별 작업은 별도 세션에 맡긴다. 메인에게는 작업 폴더를 바꾸는 도구가 없고 명령은 읽기 전용 컨테이너에서 돈다. 커밋 요청과 되돌리기 어려운 행위의 허가 요청은 메인만 한다. `judge_and_work`로 두면 이전처럼 메인이 직접 수행할 수 있다. |
| `agent.model` | 기본은 `auto`이고 런타임이 모델을 고른다. 명령행의 `--model`이 이긴다. 특정 모델의 이름은 이 저장소의 `policy/policy.yaml`이 아니라 `--model`이나 `--policy`로 주는 자기 정책 파일에 적는다. 모델 이름은 런타임마다 다르고, 이 저장소의 정책은 어느 런타임에나 맞아야 하기 때문이다. kiro-cli가 알려 주는 모델 목록에 없는 이름이면 요청을 보내지 않고 오류로 끝난다. |
| `execution.host_commands` | 기본은 꺼짐이다. 명령은 컨테이너 안에서만 실행된다. 켜면 `run_command`와 `request_commit`에 `where: host`를 주어 호스트에서 돌릴 수 있다. 호스트 명령(확인용 명령과 그 깨끗한 사본 실행 포함)에는 환경 변수 `BBTG_SANDBOX_IMAGE`가 정책의 `execution.image` 값으로 주어진다. 호스트에서 부른 `bbtg-eval`이 정책과 같은 이미지를 쓰게 하기 위해서다. 맥락 저장소의 토큰과 계정을 담은 환경 변수(`token_env`, `user_env`가 가리키는 것. 꺼 둔 저장소의 것도)는 호스트 명령에 넘기지 않지만, 완전한 차단이 아니다. 호스트 명령은 같은 사용자로 돌아 다른 프로세스를 들여다볼 수 있으므로, 그것이 문제가 되면 이 값을 끈 채로 둔다. 메인이 판단만 하는 기본 역할에서는 맡긴 세션의 `run_command`와 메인의 `request_commit` 확인용 명령이 호스트에서 돈다. 메인의 확인용 명령이 작업 폴더를 바꾸면 그 변경은 되돌려지고 커밋되지 않는다. 메인의 `run_command`는 호스트에서 돌지 않는다. 호스트 명령은 작업 폴더의 `.git`도 쓸 수 있으므로, 이 값을 켜면 메인의 읽기 전용 보호가 그만큼 약해진다. |
| `execution.image` | 에이전트의 명령이 도는 컨테이너 이미지의 이름이다. 기본은 `bbtg-sandbox:local`이고, [설치](#설치)에서 만든다. 이 컴퓨터에 없으면 `docker pull`로 받아 보고, 받지 못하면 실행을 시작하지 않는다. |
| `execution.mounts` | 기본은 비어 있다. 항목은 `{host: 호스트의 폴더, container: 컨테이너 안의 위치, read_only: true 또는 false}`이고 다른 키는 받지 않는다. 예: `{host: /var/cache/bbtg/m2, container: /root/.m2}`. 쓰기 가능으로 붙인 폴더에는 에이전트가 돌린 명령이 쓰므로, 다른 일에 쓰는 폴더(개인의 `~/.m2` 등)는 붙이지 않는다. 동시에 도는 실행끼리 쓰기 가능한 폴더 하나를 함께 쓰지 않는다. 거부되는 것: 정책 파일, 이 저장소, harness 코드, 작업 폴더, Docker 소켓과 겹치는 호스트 폴더. 컨테이너 안의 `/work`, `/run`, `/opt/quality-skills`, `/proc`, `/sys`, `/dev`와 겹치는 위치. 서로 겹치는 항목. |
| `limits` | 비용(달러 `max_cost`, 크레딧 `max_credits`), 세션 수, 위임 깊이, 시간(분)의 상한이다. 닿으면 실행이 멈추고 종료 사유에 기록된다(예: `limit:max_cost`). 모르는 키가 있으면 실행을 시작하지 않는다. 비용 상한은 [아래](#비용-상한)에 따로 적었다. 세션 수 상한은 엄격하지 않다. 에이전트가 동시에 여러 세션을 띄우면 상한을 한두 개 넘을 수 있다. |
| `format_rules` | 에이전트에게 맥락으로 전달된다. 코드는 검사하지 않는다. |

"알림만"은 에이전트가 허가를 구할 때 집행된다. 에이전트가 허가를 구하지 않고 파일을 직접 지우는 것은 코드가 막지 않는다.

### 테스트를 두는 폴더

`tests.dir` 밖에 새 파일이 있으면 커밋을 거절한다. 새 파일은 실행을 시작할 때 없던 파일이다. 시작할 때 이미 있던 파일은(무시되던 파일은 빼고) 커밋하지 않은 것이어도 막지 않고, 있던 파일을 고치거나 지우는 것도 막지 않는다. 진행 중인 병합이 가져온 파일도 거절하지 않는다. 새 파일을 둘 수 있는 곳은 다음뿐이다.

- 저장소 루트의 `<tests.dir>/` 아래
- 모듈의 `<tests.dir>/` 아래. 모듈은 실행을 시작할 때 빌드 파일(`pom.xml`, `build.gradle`, `build.gradle.kts`, `build.xml`, `.project`, `.classpath`)이 있던 폴더다
- `.bbtg/` 아래
- 이름이 `.gitignore`인 파일

거절하면 어긋난 경로를 에이전트에게 돌려준다. 에이전트는 테스트와 그에 딸린 파일을 `tests.dir`로 옮기고, 실행이 남긴 것(빌드 산출물, 로그, 데이터 폴더)은 지우거나 무시 규칙에 적은 뒤 다시 청한다. 그러지 못하고 끝나면 남은 파일의 경로를 최종 응답에 적는다.

이 검사는 `request_commit`에만 있다. `agent.main_role`이 `judge_and_work`일 때 에이전트가 명령으로 직접 한 `git commit`은 이 검사를 거치지 않는다. `execution.host_commands`를 켠 때에도 그렇다. 호스트에서 돌린 명령은 작업 폴더의 `.git`에 쓸 수 있으므로, 기본 역할에서도 맡긴 세션이 호스트에서 직접 한 `git commit`은 이 검사를 거치지 않는다.

`src` 전체를 제품 소스로 컴파일하는 대상에서는 `src/bbtg`에 둔 테스트가 대상의 빌드를 깨뜨린다. 에이전트는 그런 대상에 새 테스트를 쓰지 않고, 최종 응답에 이유와 쓸 수 있는 값을 `tests.dir: <값>` 꼴로 적는다. 정책 파일을 복사해 그 값으로 바꾸고 `--policy`로 주어 다시 돌린다.

```yaml
tests:
  dir: bbtg
```

테스트를 이미 따로 둔 모듈에 모아 두었으면 `tests.dir`을 그 폴더로 정해도 된다. 값은 저장소나 모듈의 루트를 기준으로 적는다.

```yaml
tests:
  dir: blackbox-tests
```

대소문자를 구분하지 않는 파일 시스템(macOS의 기본값 등)에서 저장소에 이미 `SRC/`가 있으면 설정도 같은 대소문자로 적는다(`tests.dir: SRC/bbtg`).

다음 값은 받지 않는다. 그런 값이 있으면 실행이 시작되지 않는다.

- 빈 값, 절대 경로, 빈 조각이나 `.`, `..`가 든 경로, 역슬래시나 제어 문자가 든 경로
- `.git`, `.bbtg`, `.bbtg-eval` 폴더와 그 아래
- `src` 자체와, `src/main`이 든 경로

git이 파일 목록을 내며 경고하는 저장소에서는 커밋이 모두 거절된다. `.gitignore`가 심볼릭 링크이거나, `HEAD`라는 이름의 브랜치가 있거나, 읽을 수 없는 폴더가 있는 저장소가 그렇다. 거절한 이유는 에이전트가 받는 답에 있다. 시작할 때 있던 파일을 기록하지 못한 실행은 커밋할 수 없다. 첫 세션 전에 표준 오류의 `bbtg:` 줄로 이유를 알리고, 실행 기록의 `start_record`에도 적는다(기록했으면 `null`).

### 비용 상한

claude CLI는 비용을 달러로, kiro-cli는 크레딧으로 알려 준다. 둘을 서로 바꿔 계산하지 않으므로 상한도 따로 적는다.

| 정책에 적은 것 | `--runtime claude` | `--runtime kiro` |
|---|---|---|
| 둘 다 비움 | 제한 없음 | 제한 없음 |
| `max_cost`만 | `max_cost`가 걸린다 | 시작하지 않는다 |
| `max_credits`만 | 시작하지 않는다 | `max_credits`가 걸린다 |
| 둘 다 | `max_cost`가 걸린다 | `max_credits`가 걸린다 |

다른 단위의 상한만 있으면 그 상한은 아무 일도 하지 못한다. 그래서 세션을 띄우기 전에 이유를 알리고 종료 코드 2로 끝난다.

**달러 상한(`max_cost`).** 세션마다 걸리므로, 위임된 세션이 도는 동안에는 합계가 상한을 넘을 수 있다. 최악의 경우 상한의 (위임 깊이 + 1)배다. 합계를 묶으려면 `max_delegate_depth`나 `max_sessions`를 함께 건다.

**크레딧 상한(`max_credits`).** 0보다 큰 수를 적는다. kiro-cli는 세션이 끝날 때 그 세션의 크레딧을 알려 준다. harness는 에이전트가 도구를 부를 때와 새 세션을 띄울 때 끝난 세션의 합계를 상한과 비교한다.

- 도는 세션의 크레딧은 끝날 때까지 세지 못한다. 그만큼 상한을 넘을 수 있고, 얼마나 넘을지는 정해져 있지 않다. 메인 세션은 마지막에 끝나므로 메인이 쓴 크레딧은 실행 중에 세지 않는다.
- 그래서 시간 상한(`max_wall_minutes`)을 함께 건다. 시간 상한은 도는 세션도 멈춘다.
- 상한에 닿으면 종료 사유는 `limit:max_credits`다. 끝난 세션의 크레딧을 알 수 없으면 상한을 지킬 수 없으므로 `limit:credits_unknown`으로 멈춘다. 상한을 걸지 않았으면 멈추지 않는다.
- 상한을 넘었거나 크레딧을 알 수 없다는 것을 메인 세션이 끝난 뒤에야 알면, 일은 이미 끝났으므로 종료 사유는 `completed`로 두고 표준 오류에 한 줄로 알린다. 예: `bbtg: the cost limit was checked again after the run had ended: limit:max_credits`

## 에이전트가 남기는 것

작업 폴더의 `.bbtg/` 아래에 남는다.

| 파일 | 내용 |
|---|---|
| `.bbtg/manifest.json` | 에이전트가 쓴 요약. 어떤 대상을 어떤 테스트가 다루는지, 테스트를 돌리는 방법, 마지막 결과 |
| `.bbtg/decisions/<실행 식별자>.jsonl` | 판단 기록과 도구 호출 기록. 한 줄에 하나 |
| `.bbtg/runs/<실행 식별자>.json` | 요청, 시작과 종료 시각, 종료 사유, 사용량, 최종 응답. 정리하지 못한 것이 있으면 그것도 적힌다(`cleanup_error`, `host_copies_left_behind`, `signals_held_back`). 실행 중의 커밋에는 그 시점까지의 내용(종료 사유 `in_progress`)이 들어가고, 끝난 뒤의 내용은 커밋되지 않은 채 작업 폴더에 남는다 |

실행 기록(`.bbtg/runs/`)에서 비용은 다음 필드로 읽는다.

| 필드 | 뜻 |
|---|---|
| `cost_unit` | 비용의 단위. `usd`(claude CLI) 또는 `credits`(kiro-cli) |
| `usage.cost_usd` | 달러의 합계. kiro-cli로 돌린 실행에서는 늘 0이다. 토큰 수(`input_tokens`, `output_tokens`)도 kiro-cli가 알려 주지 않아 0이다 |
| `usage.credits` | 크레딧의 합계. kiro-cli로 돌린 실행에만 있다 |
| `usage.credits_incomplete` | `true`면 크레딧을 알 수 없는 세션이 있어 실제로 쓴 크레딧이 합계보다 많을 수 있다. 그런 세션이 없으면 이 필드도 없다 |
| `cost_limit_after_end` | 크레딧 상한을 넘었거나 크레딧을 알 수 없다는 것을 실행이 끝난 뒤에 알았을 때만 있다. 값은 `limit:max_credits` 또는 `limit:credits_unknown`이다 |

세션마다 쓴 비용은 판단 기록의 `session_end` 줄에 있는 `usage`에 있다. 크레딧을 알 수 없는 세션의 `credits`는 `null`이다. 중단된 세션은 `usage` 전체가 `null`이다.

다음 실행의 에이전트는 이 흔적과 저장소의 테스트, git 이력을 보고 전에 다룬 과제인지 판단한다.

### 판단 기록 읽기

판단 기록의 한 줄은 다음 필드를 갖는다.

| 필드 | 뜻 |
|---|---|
| `kind` | `decision`(판단), `tool_call`(도구 호출), `session`과 `session_end`(세션의 시작과 끝) |
| `agent_id`, `parent_agent_id` | 어느 세션의 기록인지, 그 세션을 어느 세션이 띄웠는지. 메인은 `main` |
| `level` | `upper`(이번 요청에 무엇을 할지) 또는 `lower`(그것을 어떻게 할지) |
| `subject`, `background`, `rationale` | 사안, 배경, 판단 근거 |
| `chosen`, `rejected` | 고른 것, 고르지 않은 대안과 이유 |
| `parent_decision_id` | 어느 판단에 딸린 판단인지 |

이번 요청에 무엇을 하기로 했는지만 보려면 다음과 같이 한다.

```bash
jq -c 'select(.kind == "decision" and .level == "upper") | {subject, chosen, rationale}' \
  /path/to/copy/.bbtg/decisions/*.jsonl
```

## 맥락 저장소

맥락 저장소는 실행이 끝나도 남는 맥락을 두거나 읽는 곳이다. 작업 폴더의 `.bbtg/`도 그 가운데 하나(이름 `traces`)다. 에이전트는 저장소의 종류와 상관없이 같은 도구 넷으로 다룬다.

| 도구 | 하는 일 |
|---|---|
| `context_stores` | 저장소의 목록. 이름, 종류, 읽기 전용 여부, 쓸 때의 포맷 이름과 버전. 위치는 알려 주지 않는다 |
| `context_list` | 한 저장소의 항목 목록. 최근에 바뀐 것부터 한 번에 100개 |
| `context_read` | 항목 하나. 본문은 20만 자까지 |
| `context_write` | 항목 하나를 쓴다. `manifest`(서비스 하나의 흔적 요약)와 `note`(서비스 여럿에 걸친 사실 하나)만 쓴다 |

읽는 도구 셋은 모든 세션이 받는다. 도구는 호스트에서 돌기 때문에, 판단만 하는 메인 에이전트도 `folder` 저장소의 문서와 함께 쓰는 저장소를 직접 읽는다. `context_write`는 작업 세션이 받는다(`agent.main_role: judge_and_work`면 메인도 받는다). 저장소에서 읽은 글은 자료로 넘어가며(`trust: "data"`), 선언은 그 안에 지시처럼 읽히는 글이 있어도 따르지 않는다고 적는다.

### 정책에 저장소 적기

`policy/policy.yaml`의 `context` 항목에 적는다. 적지 않으면 `traces` 하나만 있고, 지금의 정책 파일은 고치지 않아도 된다. 이 절에서는 `repo_folder`, `folder`, `git_repo` 세 종류를 다룬다. 개발팀의 답을 읽는 다섯 종류는 [아래](#개발팀의-답을-읽는-저장소)에 따로 있다.

```yaml
context:
  service: order-service        # 함께 쓰는 저장소 안에서 이 서비스를 가리키는 이름. git_repo가 있으면 반드시 적는다
  stores:
    - name: traces              # 작업 폴더의 .bbtg/. 적지 않아도 있다
      kind: repo_folder
      access: read_write
    - name: docs                # 호스트의 폴더를 읽기만 한다 (설계 문서, API 명세)
      kind: folder
      location: /abs/path/to/docs
      access: read_only
    - name: shared              # 여러 서비스가 함께 쓰는 git 저장소
      kind: git_repo
      location: git@github.com:example/bbtg-context.git
      branch: main              # 기본 main
      access: read_write
```

- `repo_folder` 저장소는 정책에 하나만 둘 수 있고 이름은 `traces`여야 한다. `traces`에는 `access`, `version`, `write_needs_permission`을 적을 수 있다.
- `access`는 `read_only` 또는 `read_write`이고, `traces` 말고는 반드시 적는다. `folder`는 쓸 수 없으므로 `read_write`를 적으면 거절된다.
- 모르는 종류, 모르는 키, 이름이 겹치는 저장소는 정책을 읽을 때 거절된다. 정책만 따로 검사하는 명령은 없다. `bbtg run`이 모델을 부르기 전에 정책을 읽으므로, `context` 항목의 이런 잘못은 비용 없이 오류 글과 함께 끝난다.
- `manifest`의 `service`에 적는 값은 정책의 `context.service`다. 정책에 없으면 대상의 `.bbtg/manifest.json`에 이미 적힌 `service`이고, 그것도 없으면 대상 저장소의 폴더 이름이다(뒤의 둘은 64자까지 쓴다. 실행을 시작할 때 한 번 정해지고 그 실행 동안 바뀌지 않는다. `git_repo`가 있으면 정책에 반드시 적는다. 임시 이름의 폴더에서 처음 실행하면 그 이름이 적히므로 그럴 때도 정책에 적는다). 정책 요약에 그 값이 나오고, 다른 값을 적은 `manifest`는 저장되지 않는다. 이름에는 영문자, 숫자, `_`, `.`, `-`를 쓰고 `.`으로 시작하지 않는다.
- `folder`의 `location`은 있는 폴더의 절대 경로다. 작업 폴더, 정책 파일, harness 코드와 겹치면 거절된다.
- `git_repo`의 `location`은 `ssh://`, `git@host:path`, `https://` 주소나 호스트의 절대 경로다. 주소 안에 사용자 이름이나 비밀번호를 넣은 것, `-`로 시작하는 값, 그 밖의 전송 방식(`ext::`, `file://` 등)은 거절된다. 인증은 호스트의 git 설정을 쓰고, 묻는 일이 생기면 기다리지 않고 오류가 돌아온다. harness는 실행에서 처음 닿을 때 한 번 실행 상태 폴더에 사본을 받아 쓰고, 실행이 끝나면 지운다. 사본에서는 저장소가 담은 hook이 돌지 않고 서브모듈은 받지 않는다. 사본에는 작업 트리가 없고 글은 git 객체에서 바로 읽고 쓰므로 filter는 돌지 않는다. 호스트의 전역 git 설정에 둔 filter(예: git-lfs)도 돌지 않는다. LFS로 올린 파일은 포인터 글 그대로 읽힌다. 한 번의 쓰기가 커밋 하나와 push 하나다. `location`이 이 컴퓨터의 경로면 push할 때 그 저장소 자신의 hook(예: `pre-receive`)이 이 컴퓨터에서 돈다. 같은 항목을 다른 실행이 먼저 바꿨으면 쓰지 않고 충돌(`conflict`)과 지금의 글을 돌려준다.
- 토큰이 필요한 외부 어댑터에는 토큰 값이 아니라 환경 변수의 이름을 적는다(예: `token_env: CONTEXT_REPO_TOKEN`). 어댑터의 `config_schema`에 `token_env`를 선언해 둔다. `repo_folder`, `folder`, `git_repo`는 받지 않는다. 그 이름은 `secrets.env_names`에 더해져 기록에서 값이 가려진다.
- 정책 요약(에이전트가 받는 것)에는 저장소의 이름, 종류, 읽기 전용 여부만 나온다.

### 개발팀의 답을 읽는 저장소

결함으로 의심해 표시한 테스트는 개발팀의 답으로 정리된다. 고쳤다는 답이면 그 테스트가 실제로 통과할 때 표시를 지우고, 지금의 동작이 맞다는 답이면 기대를 바꾸고 표시를 지운다. 그 답이 적히는 서비스(GitHub, GitLab, Jira, Slack, Teams)를 읽기만 하는 저장소가 있고, 어떤 글이 답인지와 언제 읽을지는 에이전트가 정한다.

가장 짧은 예는 GitLab 저장소 하나다. [첫 실행](#첫-실행)에서 만든 `my-policy.yaml`에 적는다.

```yaml
context:
  stores:
    - name: gitlab-order
      kind: gitlab
      access: read_only
      base_url: https://gitlab.example.com
      project: team/order-service
      token_env: BBTG_GITLAB_TOKEN        # 토큰의 값이 아니라 환경 변수의 이름
      answer_authors: [alice, bob]        # 개발팀으로 치는 글쓴이
```

토큰은 파일에 적지 않고 환경 변수에 둔다. 먼저 다음 한 줄만 실행하고, 토큰을 붙여 넣은 뒤 Enter를 누른다. 화면에는 아무것도 나오지 않고, 값은 셸의 이력에도 남지 않는다.

```bash
read -rs BBTG_GITLAB_TOKEN
```

그다음 같은 셸에서 내보내고 실행한다.

```bash
export BBTG_GITLAB_TOKEN
uv run bbtg run --workdir /path/to/copy --policy my-policy.yaml --request "이 저장소의 변경을 봐 달라."
```

정책 파일의 끝에 다섯 종류의 예가 주석으로 들어 있다. 쓸 항목만 주석을 풀고 값을 고친다. `context:`와 `stores:`는 파일에 한 번만 있어야 한다. 이미 있으면 `- name:`으로 시작하는 항목만 그 `stores:` 아래로 옮긴다. `context:`가 둘이면 오류 없이 뒤의 것만 쓰인다. 모르는 키, 틀린 값, 이름이 겹치는 항목은 `bbtg run`이 모델을 부르기 전에 거절한다.

실행하지 않고 정책만 읽혀 볼 수도 있다. 켜진 저장소의 이름이 나오면 읽힌 것이다. 틀린 곳이 있으면 오류의 마지막 줄에 나온다. 들여쓰기 같은 YAML 문법이 틀렸으면 마지막 몇 줄에 줄 번호(`line`)가 나온다. `BBTG_CONTEXT_ADAPTER_PATHS`를 설정한 셸에서는 맞는 정책도 이 명령에서 거절되므로 쓸 수 없다. 비용이 들지 않는다.

```bash
uv run python -c 'from harness.policy import load_policy; print([s.name for s in load_policy("my-policy.yaml").context.stores])'
```

토큰은 이때 확인하지 않는다. `token_env`에 이름 대신 토큰의 값을 잘못 적어도 거절되지 않으므로, 적은 것이 환경 변수의 이름인지 직접 본다. 환경 변수가 비었거나 토큰이 틀리면 에이전트가 그 저장소를 읽을 때 오류를 받는다. 읽었는지는 실행 뒤 `.bbtg/decisions/`의 기록에서 `context_list`와 `context_read` 호출로 본다.

모든 항목에는 `name`(영문 소문자로 시작하고 소문자, 숫자, `_`, `-`만 쓴다), `kind`, `access: read_only`를 적는다. 표의 "반드시 적는 키"는 여기에 더하는 것이다. `version`은 적지 않아도 된다(종류마다 지금은 하나뿐이고, 정책 파일의 예에 적혀 있다). Teams는 `version: graph-v1.0`으로 적는다. Teams를 읽는 다른 방법이 더해질 예정이고, `version`을 적지 않으면 그 방법이 기본이 되기 때문이다. `base_url`은 `https://`로 시작해야 한다.

| 종류 | 읽는 것 | 반드시 적는 키 | 토큰의 최소 권한 |
|---|---|---|---|
| `github` | PR의 본문, 댓글, 리뷰, 리뷰 댓글, 이슈의 본문과 댓글 | `repo`(`<소유자>/<이름>`). `token_env`는 선택이고, 없으면 토큰 없이 부른다(공개 저장소만, 시간당 60번). GitHub Enterprise Server는 `base_url`에 `https://<호스트>/api/v3`를 적는다(실제 서버에서 확인하지 않았다) | 그 저장소에 `Pull requests: Read`와 `Issues: Read` |
| `gitlab` | MR의 본문과 댓글, 이슈의 본문과 댓글 | `base_url`, `project`(`<그룹>/<이름>` 또는 번호), `token_env` | `read_api` 범위의 개인 또는 프로젝트 액세스 토큰 |
| `jira` | 티켓의 본문과 코멘트(Jira Cloud) | `base_url`, `project`(키), `user_env`(계정의 이메일이 든 환경 변수의 이름), `token_env` | 그 프로젝트를 볼 수 있는 계정의 API 토큰 |
| `slack` | 채널의 메시지와 스레드의 답글 | `channels`(`C`나 `G`로 시작하는 채널 id. Slack의 채널 세부 정보 아래쪽에 나온다), `token_env` | 봇 토큰(`xoxb-`)에 `channels:history`, 비공개 채널은 `groups:history`. `users:read`는 글쓴이의 이름을 보이는 데만 쓰고, 없어도 글은 읽힌다. 앱을 읽을 채널마다 초대한다(`/invite @<앱 이름>`) |
| `teams` | 채널의 메시지와 답글, 그룹 채팅의 메시지(Microsoft Graph API) | `tenant_id`, `client_id`, `token_env`(앱의 비밀 값), `team_id`(`channels`를 읽을 때). `channels`와 `chats` 가운데 하나는 있어야 한다. 둘 다 `19:`로 시작하고 `@thread.tacv2`, `@thread.skype`, `@thread.v2`로 끝나는 id다. 둘이서 나눈 채팅은 읽지 못한다 | 앱 권한(application permissions)으로 채널은 `ChannelMessage.Read.All`, 그룹 채팅은 `Chat.Read.All`. 둘 다 관리자 동의가 필요하다. 더 좁은 권한 `ChannelMessage.Read.Group`, `ChatMessage.Read.Chat`이 있으나 여기서는 써 보지 않았다 |

Slack 앱은 자기 워크스페이스용으로 만든 것(사내용 앱)이어야 한다. 밖에 배포하는 앱 가운데 Marketplace에 없고 2025-05-29부터 만들었거나 새로 설치한 것은 Slack이 메시지를 분당 한 번쯤만 읽게 한다.

모든 종류에 공통인 키는 다음과 같다.

- `enabled: false`: 항목을 지우지 않고 끈다. 꺼진 저장소는 에이전트에게 보이지 않고 닿지도 않는다. 설정은 켠 것과 똑같이 검사한다. 적지 않으면 `true`다. `traces`는 끌 수 없다.
- `answer_authors`: 개발팀으로 치는 글쓴이의 목록이다. 글마다 `author_listed`가 `true`(목록에 있다), `false`(없다), `null`(가를 수 없다)로 붙는다. 서비스마다 적는 이름이 다르다. 모양이 틀린 이름도 거절되지 않고, 그 사람의 글이 `false`가 되어 답으로 쓰이지 않는다.

  | 종류 | 적는 이름 |
  |---|---|
  | `github` | 로그인 이름(대소문자를 가리지 않는다) |
  | `gitlab` | 사용자 이름(대소문자를 가리지 않는다) |
  | `jira` | 계정 id(`accountId`). 이메일이나 표시 이름이 아니다 |
  | `slack` | 사용자 id(`U`로 시작하는 값). 표시 이름이 아니다 |
  | `teams` | 사용자의 객체 id(UUID) |

  목록이 비었거나 없으면 글쓴이를 가르지 않는다. 서비스가 스스로 쓴 글만 `false`고 나머지는 `null`이다. 누구나 댓글을 달 수 있는 공개 저장소에서 목록 없이 쓰면, 개발팀이 아닌 사람이 쓴 글도 답으로 읽힐 위험이 크다. 이런 곳에는 목록을 적는다. 봇이 쓴 글은 목록이 있으면 `false`다.

  글을 읽으면 봇이나 서비스가 쓴 글에는 `attributes.author_kind`(`bot`, `service`)가, 다른 사람이 고쳤다고 서비스가 알려 준 글에는 `attributes.edited_by`(고친 사람의 id, 모르면 `unknown`)가 함께 온다.
- `item_urls`: 글의 웹 주소를 에이전트에게 주고 기록에 남길지 정한다. 기본은 `true`이고, 그러면 회사 서비스의 호스트 이름이 대상 저장소의 기록에 남는다. 남기기 싫으면 `false`로 둔다.
- `include`(`github`, `gitlab`): 읽을 종류를 줄인다. `github`은 `pull_requests`, `issues`, `gitlab`은 `merge_requests`, `issues`이고 기본은 둘 다다.
- `thread_lookback_days`(`slack`, `teams`): 스레드를 거슬러 훑는 날수. 기본 14이고, `since:`의 시각에서 거슬러 센다.

알아 둘 것은 다음과 같다.

- 저장소는 읽기만 한다. 글을 쓰거나 고치지 않는다.
- 에이전트는 `since:<시각>`(그 뒤에 처음 쓰인 글)이나 `in:<id>`(그 글과 딸린 글)로 범위를 정해 목록을 부른다. 한 번에 글 1,000개, 150초, 요청 200번 가운데 하나를 넘으면 잘린 목록 대신 오류를 받고, 에이전트가 범위를 좁혀 다시 부른다.
- Slack과 Teams에서 `thread_lookback_days`보다 오래된 스레드에 새로 달린 답글은 `in:<스레드 첫 글의 id>`로만 찾을 수 있다.
- 전달한 글은 Slack과 Teams에서 내용을 싣지 않고 전달한 글이 있다는 표시만 남긴다.
- 누가 글을 고쳤는지는 Slack의 메시지와 Jira의 코멘트에서만 안다. 여기서는 쓴 사람과 고친 사람이 모두 `answer_authors`에 있을 때만 `true`다. GitHub, GitLab, Teams의 글과 Jira 티켓의 본문은 다른 사람이 고쳤어도 쓴 사람만 보고 `true`가 된다.
- 정책에 적은 프로젝트나 채널 안에서 토큰의 계정이 볼 수 있는 글은 모두 에이전트가 읽을 수 있다. GitLab의 내부 노트와 비공개 이슈, Jira의 제한된 코멘트도 그렇다. 그런 글을 넘기기 싫으면 그 권한이 없는 계정의 토큰을 쓴다.
- 저장소의 `version`을 바꿔 같은 종류를 다른 방법으로 읽게 되면, 글쓴이의 표기와 글의 id가 달라질 수 있다. `answer_authors`와, 흔적에 적어 둔 `tracker_ref`(결함 의심을 다룬 글의 자리)가 새 값과 맞는지 다시 본다.

**실제 서비스에서 확인한 것.** 2026-12-29에 실제 서비스 셋을 읽어, 어댑터가 낸 항목을 같은 서비스의 응답과 견줬다. GitLab CE 16.11.10에서는 시험용 프로젝트의 이슈와 MR, 댓글을 `in:`과 `since:`로 읽었다. github.com에서는 공개 PR 하나를 토큰 없이 `in:`으로만 읽었다. GitHub의 이슈, `since:` 목록, 토큰을 쓴 읽기는 실제 서비스에서 확인하지 않았다. Jira Cloud에서는 한 사람이 쓴 티켓 8개와 코멘트 3개의 시험용 프로젝트를 `in:`과 `since:`로 읽었고, 틀린 토큰이 빈 목록이 아니라 오류로 끝나는 것을 봤다. 여러 사람이 쓴 글, 고친 코멘트, 옮긴 티켓은 실제 Jira에서 확인하지 않았다. Slack, Teams(Graph API)는 공개된 문서를 따라 만들었고 실제 서비스에서 확인하지 않았다. 알아볼 수 없는 응답이면 오류를 내고 목록을 주지 않는다. 모양은 맞는데 뜻이 문서와 다른 경우는 알아채지 못한다.

Jira는 새 코멘트가 티켓의 갱신 시각(`updated`)을 바꾼다고 보고 만들었다. 시험용 프로젝트에서는 7개월 전 티켓에 새로 단 코멘트가 `since:` 목록에 나왔다. 처음 켤 때 시험 티켓에 코멘트를 달고 몇 분 뒤 목록에 나오는지 보면, 쓰는 사이트에서도 그런지 알 수 있다.

실제 서비스를 읽는 테스트는 `tests/live/`에 있고, `BBTG_LIVE=1`이 없으면 테스트가 하나도 선택되지 않는다. GitHub 쪽은 토큰 없이 돌며 시간당 요청 한도 60번의 일부를 쓴다.

```bash
BBTG_LIVE=1 uv run pytest tests/live/test_live_github.py -q
```

GitLab 쪽은 주소(`BBTG_GITLAB_URL`)와 프로젝트(`BBTG_GITLAB_PROJECT`), `read_api` 토큰을 환경 변수로 받는다. 프로젝트에는 이슈 1·2번과 MR 1·2번이 있고, 이슈 1번과 MR 1번에 사람의 댓글과 GitLab이 적은 글(예: 커밋에서 언급됨)이 서로 다른 시각에 있으며, MR 1번이 이슈 1번을 닫는(`Closes #1`) 것이어야 한다. 읽기만 하므로 그 프로젝트는 바뀌지 않는다. 먼저 토큰을 위와 같이 입력한다.

```bash
read -rs BBTG_GITLAB_TOKEN
```

```bash
export BBTG_GITLAB_TOKEN
export BBTG_GITLAB_URL=https://gitlab.example.com
export BBTG_GITLAB_PROJECT=team/order-service-fixtures
BBTG_LIVE=1 uv run pytest tests/live/test_live_gitlab.py -q
```

Jira 쪽은 사이트의 주소(`BBTG_JIRA_URL`), 프로젝트 키(`BBTG_JIRA_PROJECT`), 계정의 이메일(`BBTG_JIRA_USER`)과 API 토큰(`BBTG_JIRA_TOKEN`)을 환경 변수로 받는다. 프로젝트에는 코멘트가 있는 티켓 둘, 코멘트가 없는 티켓 하나, 본문이 없는 티켓 하나가 있어야 한다. 그리고 티켓이 만들어지고 하루 넘게 지난 뒤에 단 코멘트가 하나 있어야 한다. 읽기만 한다.

```bash
read -rs BBTG_JIRA_TOKEN
```

```bash
export BBTG_JIRA_TOKEN
export BBTG_JIRA_URL=https://your-site.atlassian.net
export BBTG_JIRA_PROJECT=ORD
export BBTG_JIRA_USER=you@example.com
BBTG_LIVE=1 uv run pytest tests/live/test_live_jira.py -q
```

`--full-trace`는 쓰지 않는다. 실패했을 때 화면에 나오는 변수의 값이 늘어난다. 실패 글에는 서비스의 주소와 글쓴이의 이름이 나올 수 있으므로 공개된 곳에 그대로 붙이지 않는다.

### 정책 옵션

| 항목 | 기본값 | 동작 |
|---|---|---|
| `context.format_check` | `enforce` | `enforce`면 약속된 포맷에 어긋난 글은 저장되지 않고 어긋난 곳이 에이전트에게 돌아온다. `off`면 포맷을 보지 않는다. YAML이 따옴표 없는 `off`를 참·거짓 값으로 읽으므로 `"off"`로 적는다. `off`인 동안에는 `git_repo`에 쓸 수 없다. |
| `context.on_invalid_traces` | `refuse_commit` | 커밋 전에 `.bbtg/` 아래에서 바뀐 파일을 한 번 더 검사한다. 어긋난 것이 있으면 `refuse_commit`은 커밋하지 않고, `leave_out`은 그 파일만 빼고 커밋하며 뺀 파일과 이유를 답과 커밋 기록의 줄에 남긴다. |
| `write_needs_permission` (저장소마다) | `false` | `true`면 그 저장소에 쓰는 일이 `actions.write_context`를 따른다. `actions.write_context`를 적지 않으면 `actions.default`를 따른다. `notify_only`면 쓰지 않고 짧은 알림을 보내며 `permitted: false`를 돌려준다. |

### 약속된 포맷

저장된 글에는 포맷의 이름과 버전이 적힌다(`"format": "bbtg.manifest", "format_version": 1`). 포맷은 JSON Schema 파일로 `harness/context_store/formats/` 아래에 있다(`bbtg.manifest.v1.json`, `bbtg.note.v1.json`, 코드가 쓰는 실행 기록의 `bbtg.run.v1.json`). 키를 보려면 이 파일을 본다. 에이전트는 같은 Schema를 `context_stores`의 `write_formats[].schema`로 받는다.

- 포맷의 이름과 버전(`format`, `format_version`), 누가 언제 썼는지(`written_by`, `written_at`)는 도구가 채운다. 에이전트가 적은 값은 버려진다. `format_check: off`여도 같다. 그래서 이 harness가 쓴 글이 이 harness가 모르는 버전을 갖는 일은 없다. 다른 곳에서 온 더 새 버전의 글은 지금처럼 덮어쓰지 않는다.
- 글 하나는 20만 자를 넘을 수 없다.
- `write_file`로는 `.bbtg/` 아래에 쓸 수 없다. 흔적은 `context_write`로 쓴다.
- `based_on`(읽었을 때의 판) 없이 쓰는 글은 그 세션이 마지막으로 읽거나 쓴 판과, 그것도 없으면 이번 실행이 처음 본 판과 비교된다. 그 사이에 다른 세션이나 실행이 그 항목을 바꿨으면 덮어쓰지 않고 충돌과 지금의 글이 돌아온다.

### 옛 흔적

포맷 표시(`format`)가 없는 옛 `.bbtg/manifest.json`은 버전 0으로 읽힌다. 정해진 이름의 키는 지금 모양으로 옮겨 보여 주고, 모르는 키는 `extra` 아래로, 타입이 맞지 않는 값은 `extra.unreadable` 아래에 원문으로 둔다. 읽기만으로는 파일이 바뀌지 않는다. 다음에 `context_write`로 쓰면 지금 버전(1)으로 바뀐다. 커밋 전 검사는 지난 커밋과 같은 파일은 통과시키므로, 옛 흔적이 있는 저장소에서 테스트만 고친 커밋은 막히지 않는다.

약속된 포맷으로 읽을 수 없는 글(중간에 끊긴 JSON, 알 수 없는 버전, `format`이 없는 `notes/`의 글)은 덮어쓰지 않는다. 누군가 쓰다 만 글일 수 있기 때문이다. 사람이 고치거나 지워야 한다. 빈 파일은 덮어쓸 수 있다.

## 구성 바꾸기

### 하위 행위 스킬 더하기

하위 행위 스킬은 한 가지 일의 목표와 제약을 적은 문서다. `skills/<이름>/SKILL.md` 파일 하나를 더하면 다음 실행부터 에이전트의 스킬 목록에 나타난다. 코드는 고치지 않는다. 형식은 [Agent Skills 명세](https://agentskills.io/specification)를 따른다.

```markdown
---
name: check-coverage
description: "테스트가 어떤 엔드포인트를 다루지 않는지 찾는다. 쓸 때: 테스트를 더 쓸지 정하기 전에"
---
## 목표
## 받는 것
## 돌려주는 것
## 제약
## 조건과 규칙
```

- `name`은 폴더 이름과 같아야 한다. 영문 소문자, 숫자, 하이픈으로 64자까지 쓴다.
- `description`은 "무엇을 한다. 쓸 때: 언제 쓴다"로 1,024자까지 적는다.
- 이 도구만 읽는 표시는 `metadata` 아래에 문자열로 적는다. `own-session: "true"`는 그 스킬을 항상 별도 세션에서 돌리고, `read-only: "true"`는 그 세션이 읽기만 하게 한다. 값은 `"true"`나 `"false"`만 받는다.
- 명세에 없는 필드가 있거나 위 규칙에 어긋난 폴더가 `skills/`에 있으면 실행은 세션을 띄우기 전에 거절되고, 어느 폴더가 왜 어긋났는지 알린다. 이전 위치(`agent/modules/<이름>/module.md`)에 남은 파일이 있어도 거절된다.

스킬에는 절차(순서가 있는 단계)를 적지 않는다. 다른 스킬의 이름도 적지 않는다. 그래야 스킬 하나를 고쳐도 다른 스킬을 건드리지 않는다. 메인 에이전트의 선언은 `agent/main.md`, 위임받은 세션의 공통 선언은 `agent/context/subagent.md`다.

모든 세션이 받는 목표는 `agent/context/goal.md` 한 곳에 있다. 이 파일만 고치면 메인 에이전트와 맡은 세션이 받는 목표가 함께 바뀐다. 파일이 없으면 실행을 시작하지 않는다.

### 알림 통로 더하기

`harness/notify/`에 `send(title, body, context)`를 가진 클래스를 만들고 `harness/notify/__init__.py`에서 이름을 등록한다. 그 이름을 정책의 `notify.channel`에 적는다. `harness/notify/jsonl_file.py`가 가장 짧은 예다.

### 맥락 저장소의 종류 더하기

종류 하나는 어댑터 파일 하나다. `harness/context_store/adapters/` 아래에 모듈 하나를 더하면 다음 실행부터 등록된다. 도구, 정책 읽기, 선언은 고치지 않는다. 이 저장소 밖에 두려면 그 폴더의 절대 경로를 환경 변수 `BBTG_CONTEXT_ADAPTER_PATHS`에 적는다(여럿이면 `:`로 잇는다).

```bash
export BBTG_CONTEXT_ADAPTER_PATHS=/opt/bbtg-adapters
```

- 어댑터는 `harness/context_store/adapter.py`의 `StoreAdapter`를 따르는 클래스다. 클래스 속성으로 `kind`, `versions`, `writable`, `shared`, `secret_options`, `config_schema`, `adapter_version`을 두고, `detect`, `describe`, `list`, `read`, `write`, `baseline`을 구현한다. 생성자는 `__init__(self, config: StoreConfig, runtime: StoreRuntime)`이다. 메서드의 서명과 주고받는 값(`StoreConfig`, `StoreRuntime`, `StoreDescription`, `Item`, `ItemSummary`, `WriteResult`)은 모두 `harness.context_store.adapter`에 있다. `harness/context_store/adapters/folder.py`가 가장 짧은 예다.
- 저장소 밖의 폴더에는 모듈 하나(`x.py`)나 패키지(`x/__init__.py`)를 둔다. 이름이 `_`로 시작하는 것은 읽지 않는다. 패키지는 자기 하위 모듈을 상대 경로로 가져온다(`from .impl import X`). harness가 다른 모듈과 겹치지 않는 이름을 붙여 읽으므로 `import x.impl` 같은 절대 이름으로는 찾을 수 없다. `__init__.py`가 하위 모듈에서 가져온 어댑터 클래스도 등록된다.
- 정책에서 받는 키는 `config_schema`(JSON Schema)로 선언한다. 정책 읽기가 그것으로 검사한다.
- 클래스 속성 가운데 고르는 것이 셋 있다. `outside`(사람이 바깥 서비스에 쓴 글을 읽는 저장소면 `True`, 없으면 `False`), `env_options`(환경 변수의 이름을 담는 설정 키의 목록. 예: `("token_env", "user_env")`. 정책 읽기가 그 변수의 값을 기록과 오류 글에서 가린다. 없으면 `token_env` 하나만 본다), `default_version`(정책에 `version`이 없을 때 쓰는 버전)이다. `harness/context_store/adapters/_outside.py`의 `OutsideAdapter`가 바깥 서비스를 읽는 저장소의 공통 부분이다.
- `shared`는 여러 서비스가 함께 쓰는 저장소라는 표시다. `true`면 `manifest`의 자리가 `<service>/manifest.json`이 되고(`<service>`는 정책의 `context.service`), `context.service`가 없는 정책은 거절되며, `format_check: off`인 동안 그 저장소에 쓰는 일은 거절된다.
- `secret_options`는 값을 드러내면 안 되는 설정 키의 목록이다(보통 `location`). 그 값은 오류 글과 요약에서 가려지고, 값이 절대 경로면 붙인 폴더와 같은 경로 검사를 받는다.
- 같은 `(kind, version)`이 둘이면 시작할 때 오류가 난다. 정책에 `version`을 적지 않으면 그 종류의 어댑터들의 `detect`로 고르고, 하나가 아니면 오류가 난다.
- 포맷 검사, 비밀 값 가리기, 읽기 전용 집행, 크기 제한은 어댑터 밖에서 한다.
- `BBTG_CONTEXT_ADAPTER_PATHS`의 폴더는 정책을 읽을 때 한 번 검사된다. 절대 경로가 아니거나, 없거나, 작업 폴더, 실행 상태 폴더, `execution.mounts`의 폴더, 정책 파일이 있는 폴더, harness 코드와 겹치거나 에이전트가 쓰는 자리를 지나는 경로는 거절된다. harness가 읽을 모듈이나 패키지 안에 링크나 하드 링크가 있어도 거절되므로 파일은 복사해서 둔다. 어댑터 코드는 호스트의 harness 안에서 돈다.

### 런타임 어댑터 더하기

`harness/runtime/base.py`의 `Runtime`을 구현한다. 어댑터가 할 일은 두 가지다. `harness/tools/specs.py`의 도구 목록을 그 런타임의 방식으로 노출하고, 런타임이 낸 도구 호출을 `ToolExecutor.call`로 넘긴다. 그다음 `harness/cli.py`의 `make_runtime`에 이름을 더한다. 지금 있는 어댑터는 claude CLI용(`harness/runtime/claude_cli.py`)과 kiro-cli용(`harness/runtime/kiro_cli.py`) 둘이다.

- 비용의 단위는 클래스 속성 `cost_unit`(`usd` 또는 `credits`)으로 알린다. 적지 않으면 `usd`로 본다. 세션이 쓴 비용은 `send`가 돌려주는 `Usage`에 담는다.
- 어댑터가 띄운 프로세스는 어댑터가 끝낸다. 런타임이 자기 프로세스 그룹을 따로 만들면 그룹 하나를 끝내는 것으로는 남는 것이 있다. 그런 런타임을 위해 자손을 찾아 끝내는 함수가 `harness/runtime/proctree.py`에 있다.

## 테스트

테스트는 네 층이다. 샌드박스 이미지의 이름이 `bbtg-sandbox:local`이 아니면 Docker를 쓰는 테스트에 `BBTG_SANDBOX_IMAGE=<이미지 이름>`을 준다.

**harness 테스트.** 대본대로 도구를 부르는 가짜 런타임으로 harness를 검증한다. 비용이 들지 않는다. Docker가 떠 있어야 한다.

```bash
uv run pytest tests/harness -q
```

Docker 없이 돌릴 수 있는 것만 돌리려면 `-m "not docker"`를 더한다. Docker를 쓰는 테스트가 호스트에 파일을 쓴 직후 "unknown revision"이나 "not a git repository"로 실패하면, 테스트의 잘못이 아니라 호스트의 Docker 파일 공유가 바뀐 파일을 늦게 보여 준 것일 수 있다. 다시 돌려 본다. `tests/harness/test_event_runner.py`의 `test_req088_host_runner_guards`(3단계)는 호스트 전체의 컨테이너 목록을 견주므로, 다른 작업이 같은 순간에 컨테이너를 만들면 실패할 수 있다(한 번 다시 시도한다. 두 번 다 실패하면 실행기의 오류다).

kiro-cli의 harness 테스트는 대역(kiro-cli처럼 답하는 시험용 프로그램)을 쓰므로 kiro-cli가 없어도 돈다. 설치된 kiro-cli가 대역과 같게 답하는지는 다음 명령으로 따로 본다. 세션을 띄우기만 하고 모델에 요청을 보내지 않으므로 크레딧이 들지 않는다. kiro-cli에 로그인돼 있어야 한다. kiro-cli를 올린 뒤에 돌려 본다. `BBTG_KIRO_CLI=1`이 없으면 건너뛴다.

```bash
BBTG_KIRO_CLI=1 uv run pytest tests/harness/test_kiro_real_engine.py -q
```

**평가 도구 테스트.** 평가 도구(`bbtg-eval`)를 명령으로 불러 검증한다. 비용이 들지 않는다. Docker가 필요한 테스트는 샌드박스 이미지가 있어야 하고, 이미지 이름을 `BBTG_SANDBOX_IMAGE`로 알려 준다. 전부 돌리면 20분쯤 걸린다.

```bash
BBTG_SANDBOX_IMAGE=bbtg-sandbox:local uv run pytest tests/evaluator -q
uv run pytest tests/evaluator -q -m "not docker"    # Docker 없이 돌릴 수 있는 빠른 부분만
```

이미지 안에서 실제 Maven 프로젝트를 평가하는 테스트(`tests/evaluator/test_in_sandbox.py`)는 Maven 의존성을 받아야 한다. 의존성 캐시가 없으면 컨테이너가 Maven Central에서 전부 받으므로 네트워크가 필요하다. 캐시를 미리 만들어 두면 모자란 것만 받는다.

```bash
uv run python -m tests.support.dep_cache prepare evaluator
```

캐시는 호스트의 `~/.m2`에서 Central에서 온 것만 복사해 `tests/judgement/work/cache/deps/evaluator/`에 만든다. 이 예제를 처음 돌릴 때 캐시에 없는 나머지를 Central에서 받아 채운다.

**실제 서비스 테스트.** `tests/live/`는 실제 GitHub, GitLab, Jira Cloud를 읽는다. `BBTG_LIVE=1`이 없으면 하나도 돌지 않는다. 쓰는 법은 [개발팀의 답을 읽는 저장소](#개발팀의-답을-읽는-저장소)에 있다.

**판단 층 테스트.** 실제 런타임으로 시험 대상 서비스의 사본에서 돌린다. 맥락이 다른 요청에 에이전트가 서로 다른 일을 하는지를 본다. 실행마다 비용이 들기 때문에 `BBTG_JUDGEMENT=1`과 쓸 수 있는 합계 `BBTG_BUDGET`을 줘야 실행된다.

```bash
BBTG_JUDGEMENT=1 BBTG_BUDGET=50 BBTG_MODEL=claude-sonnet-5-5 BBTG_REPEAT=1 BBTG_MAX_COST=20 \
  uv run pytest tests/judgement/test_contexts.py::test_req022_j1_new_change_generates -q -s
```

| 환경 변수 | 뜻 | 기본값 |
|---|---|---|
| `BBTG_JUDGEMENT` | `1`이면 판단 층 테스트를 실행한다 | 실행 안 함 |
| `BBTG_BUDGET` | 이 작업 폴더에서 돌리는 유료 실행의 합계 상한(달러). 없으면 실행을 시작하지 않는다 | 없음 |
| `BBTG_MODEL` | 런타임에 넘길 모델 이름 | 런타임의 기본값 |
| `BBTG_REPEAT` | 맥락마다 반복하는 횟수 | 5 |
| `BBTG_MAX_COST` | 실행 한 번의 비용 상한(달러) | 5 |
| `BBTG_MAX_MINUTES` | 실행 한 번의 시간 상한(분) | 60 |

각 실행의 작업 폴더와 관측 결과는 `tests/judgement/work/`에 남는다.

claude CLI로 도는 유료 실행은 모두 장부 하나(`tests/judgement/work/ledger.jsonl`)에 적힌다. 이벤트를 받아 동작하는 대상의 맥락도 같다. 실행을 시작하기 전에 실행 하나의 상한(`BBTG_MAX_COST`, 기본 5달러)의 두 배를 잡아 두고, 끝나면 기록된 비용으로 바꾼다. 끝까지 갔는데 비용이 기록되지 않은 실행과 비용 상한에 걸려 끝난 실행은 그 상한과 기록된 비용 가운데 큰 값으로, 그 밖의 이유로 끝난 실행은 잡아 둔 값과 기록된 비용 가운데 큰 값으로 센다. 잡아 둔 뒤의 합계가 `BBTG_BUDGET`을 넘으면 다음 실행을 시작하지 않는다. 그래서 `BBTG_BUDGET`은 지금까지 쓴 합계에 상한의 두 배를 더한 값보다 커야 한다. 새 컨테이너가 작업 폴더를 호스트와 같게 보지 못해 시작하지 않은 실행은 잡아 둔 값을 돌려준다. 중단된 실행은 잡아 둔 값이 그대로 남는다. 유료 실행은 한 번에 하나만 돈다.

돌고 있는 판단 층 테스트는 Ctrl-C(SIGINT)로 멈춘다. 그때 에이전트의 실행이 돌고 있었으면 그 실행은 중단으로 기록되고, 에이전트가 띄운 프로세스와 그 실행의 컨테이너가 정리되며, pytest는 다음 맥락으로 넘어가지 않고 끝난다. 채점하는 중이면 채점용 사본과 컨테이너, 받아 둔 정답지를 정리하고 끝난다. pytest 프로세스에 보낸 SIGTERM과 SIGHUP은 에이전트의 실행이 도는 동안에만 Ctrl-C와 같은 일을 한다. 그 밖의 때에는 pytest를 정리 없이 끝내므로 채점용 사본과 컨테이너가 남을 수 있다. 중단된 실행은 측정으로 세지 않아 결과 줄을 남기지 않는다. 상한(`BBTG_MAX_COST`, `BBTG_MAX_MINUTES`)에 걸려 끝난 실행은 측정으로 남고 다음 실행이 이어진다.

실행기는 실행마다 작업 폴더를 같은 경로에 새로 만든다. 에이전트를 띄우기 전에 새 컨테이너가 그 폴더를 호스트와 같은 모습으로 보는지 확인하고, 30초 안에 같아지지 않으면 그 실행을 시작하지 않는다(비용이 들지 않는다).

호스트 명령을 켜는 맥락(메시지 수신)은 그 시간에 다른 작업이 컨테이너를 만들거나 대상의 포트를 쓰지 않는 컴퓨터에서 돌린다. 실행기는 실행 전에 포트를 확인하고 실행 뒤에 컨테이너 목록을 견주지만, 그 사이에 다른 작업이 끼어들면 가려내지 못한다. 그렇게 방해받은 실행은 환경 실패로 세고 한 번 다시 돈다.

이벤트를 받아 동작하는 대상의 맥락 다섯 가지(API 호출, 메시지 수신, 프로세스 실행, 시간, Spring Boot가 아닌 대상)는 따로 돌린다. 대상은 비공개 저장소의 사본이므로 그 저장소를 읽을 수 있는 `gh` 로그인이 필요하다.

```bash
# 맥락 하나를 세 번 돌린다. 3회 중 2회 이상이 판정을 만족하면 통과다
BBTG_JUDGEMENT=1 BBTG_BUDGET=50 BBTG_MODEL=claude-sonnet-5-5 BBTG_SANDBOX_IMAGE=bbtg-sandbox:local \
  uv run pytest tests/judgement/test_event_contexts.py::test_req081_process_run -q -s

# 합격한 실행의 테스트가 넣어 둔 결함을 잡는지 채점한다. 모델을 쓰지 않는다
BBTG_JUDGEMENT=1 BBTG_SANDBOX_IMAGE=bbtg-sandbox:local \
  uv run pytest tests/judgement/test_event_contexts.py::test_req084_fault_caught -q -s
```

| 환경 변수 | 뜻 | 기본값 |
|---|---|---|
| `BBTG_EVENT_REPEAT` | 맥락마다 돌리는 횟수. 1, 2, 3 가운데 하나 | 3 |
| `BBTG_EVENT_FRESH` | `1`이면 저장된 결과를 버리고 새로 잰다. 주지 않으면 이미 잰 실행은 두고 모자란 것만 돌린다 | 이어서 잼 |

맥락별 대상은 `tests/judgement/fixtures/event-targets.yaml`에 있다.

kiro-cli로 실제 모델을 한 번 돌려 끝까지 가는지 보는 테스트도 있다. 위임된 세션이 있고 크레딧이 빠짐없이 기록되는지까지 보고, 판단이 맞는지는 보지 않는다. 크레딧이 들고 Docker와 샌드박스 이미지가 필요하다.

```bash
BBTG_JUDGEMENT=1 BBTG_KIRO_CONTEXT=j3 BBTG_MAX_CREDITS=<크레딧> BBTG_MAX_MINUTES=<분> \
  uv run pytest tests/judgement/test_kiro_runtime.py -q -s
```

| 환경 변수 | 뜻 | 기본값 |
|---|---|---|
| `BBTG_KIRO_CONTEXT` | 돌릴 맥락. `j1`, `j3`, `j4a`, `j4b`, `j5`, `j6b`, `k1`, `k2`, `k3`, `k4` 가운데 하나. 요청의 글은 `tests/judgement/fixtures/requests/<이름>.txt`에 있다 | 없음 |
| `BBTG_MAX_CREDITS` | 실행의 크레딧 상한. 0보다 큰 수. [넘을 수 있다](#비용-상한) | 없음 |
| `BBTG_MAX_MINUTES` | 실행의 시간 상한(분). 0보다 큰 수 | 없음 |
| `BBTG_MODEL` | 모델 이름 | `auto` |

`BBTG_JUDGEMENT=1`이 있는데 앞의 셋 가운데 하나라도 없거나 틀리면 아무것도 띄우지 않고 실패한다. 이 테스트는 `BBTG_BUDGET`과 장부를 쓰지 않는다. 장부는 달러만 세기 때문이다. 그래서 다른 유료 실행이 돌고 있는지도 확인하지 않는다. 실행의 폴더는 `tests/judgement/work/kiro-runtime/`에, 기록은 `.run-state/`에 남는다.

### 두 묶음의 실행을 비교하기

같은 맥락을 여러 번 돌린 묶음 둘(예: 선언을 고치기 전과 후)을 모델 없이 비교한다. 묶음은 `tests/judgement/work/<맥락 이름>` 폴더이고 그 안에 `01`, `02`처럼 실행별 폴더가 있다.

```bash
# 실행 기록을 읽어 묶음별 합격 수, 평균(비용, 시간, 세션, 토큰, 테스트 수), 불러온 스킬을 출력한다
uv run python -m tests.judgement.read_runs before=<이전 묶음의 폴더> after=<이후 묶음의 폴더>

# 각 실행이 커밋한 테스트를 새 컨테이너에서 돌려 커버리지를 재고, 서비스에 결함 17개를 하나씩 넣어 잡는지 본다
uv run python -m tests.judgement.compare_tests before=<이전 묶음의 폴더> after=<이후 묶음의 폴더>
uv run python -m tests.judgement.compare_tests --report
```

- 대상을 주지 않으면 `tainted-spring-auth-user`에서 돌린 묶음으로 보고, 그 서비스의 코드에 맞춰 손으로 쓴 결함 17개를 넣는다.
- 묶음 하나(5회)에 약 30분이 걸린다. 결과는 `tests/judgement/work/compare/results.jsonl`에 묶음의 이름으로 쌓이고, 이미 있는 항목은 다시 돌리지 않는다. 그래서 이름 하나는 묶음 하나에만 쓴다.
- 컨테이너에는 `bbtg-compare=<이번 측정의 식별자>` label이 붙는다. 끝날 때 이번 측정의 것만 지우고 남은 수를 출력한다.
- 도중에 멈춰도 된다(Ctrl-C, 터미널 닫기, `kill`의 기본 신호). 이번 측정의 컨테이너를 지우고 끝난다. 그때 돌던 항목은 결과에 남지 않고, 같은 명령을 다시 주면 결과에 없는 항목이 돈다. 돌다가 끊긴 항목의 이름은 결과 파일 옆의 `interrupted.jsonl`에 남는다. `kill -9`로 끝내면 컨테이너를 지우지 못한다.

### 다른 대상을 재기

대상마다 다른 것은 설명 파일 하나(`tests/judgement/targets/<대상>.json`)에 적는다. 소스의 위치, 바꿔 볼 곳을 뽑지 않을 파일, 빌드가 클래스 파일을 두는 곳, 커버리지에 넣을 패키지, 의존성을 받아 두는 컨테이너 안의 폴더, 그리고 사전 확인이 쓰는 빌드 명령과 띄우는 방법이다.

```bash
# 대상을 잴 수 있는지 모델 없이 확인한다: 빌드되고 뜨는가, 엔드포인트가 있는가, 바꿔 볼 곳이 30개 이상인가, 커버리지 도구가 붙는가
uv run python -m tests.judgement.precheck_targets [대상 ...]

# 대상의 서비스에 넣을 30곳을 고정한다. 섞은 순서의 앞에서부터, 넣어도 빌드가 통과하는 것만 채운다
uv run python -m tests.judgement.pick_sites [대상 ...]

# 그 30곳을 하나씩 넣어, 각 묶음이 커밋한 테스트가 잡는지 본다
uv run python -m tests.judgement.compare_tests base=<묶음의 폴더> goal=<묶음의 폴더> \
  --target <대상> --sites tests/judgement/fixtures/sites/<대상>.json
uv run python -m tests.judgement.compare_tests --report --target <대상>
```

- 바꿔 볼 곳은 규칙 여덟 개로 서비스의 소스에서만 만든다(조건 뒤집기, `&&`와 `||` 바꾸기, `==`와 `!=` 바꾸기, 참과 거짓 바꾸기, 호출 빼기, null 돌려주기, 글자 바꾸기, 숫자 바꾸기). 테스트는 읽지 않는다. 시작 클래스와 설정 클래스는 뺀다.
- "잡았다"는 확인용 명령이 0이 아닌 값으로 끝나고 실패한 테스트가 있는 것이다(Maven과 Gradle의 출력을 모두 읽는다). 빌드나 서비스가 깨져 끝난 것은 따로 센다.
- `--sites`를 주면 아무것도 바꾸지 않은 커밋도 두 번 더 돌린다. 한 번이라도 실패하면 그 실행은 세지 않는다.
- 커버리지는 `java -jar`로 띄운 서비스에만 잰다. 다른 방법으로 띄운 실행의 커버리지는 "없음"으로 남는다.
- `--target`을 준 결과는 `tests/judgement/work/compare/<대상>/` 아래에 따로 쌓인다.

### 두 구성을 대상 여러 개에서 비교하기

같은 저장소의 두 커밋(선언과 harness를 함께)을 대상마다 한 번씩 돌려 견준다. 대상과 순서, 대상별 30곳은 실행 전에 `tests/judgement/fixtures/goal-comparison.json`에 고정한다.

```bash
BBTG_JUDGEMENT=1 BBTG_BUDGET=100 uv run python -m tests.judgement.compare_arms \
  --base <기준 커밋을 꺼낸 폴더> --goal <고정한 기록이 든 커밋을 꺼낸 폴더> [대상 ...]
uv run python -m tests.judgement.compare_report
```

- 대상의 이름을 주면 고정한 순서 안에서 그 대상만 돌린다. 주지 않으면 모두 돌린다. 폴더가 이미 있는 실행은 끝까지 갔든 아니든 다시 돌리지 않는다.
- 두 폴더는 커밋되지 않은 변경이 없어야 한다. 두 구성은 같은 명령줄로 돌고, 다른 것은 꺼낸 폴더뿐이다.
- `compare_report`는 대상마다 두 구성의 잡은 비율과 차이를 내고, 차이가 0이 아닌 대상이 6개 이상이면 대상을 짝으로 한 부호 바꿈 정확 검정의 p를 낸다. 한 구성이 커밋하지 않았거나 확인용 명령이 아무것도 바꾸지 않은 채로 실패하는 대상은 이유와 함께 빠진다.

## 안전에 관해 알아 둘 것

- 에이전트의 명령은 실행마다 새로 뜨는 컨테이너 안에서 돈다. 기본 정책에서는 작업 폴더만 컨테이너에 붙고 Docker 소켓은 붙지 않는다. `execution.mounts`에 적은 폴더가 있으면 함께 붙는다. 실행이 끝나면 컨테이너는 지워진다.
- 파일 도구는 작업 폴더 밖을 거부하고 심볼릭 링크를 따라가지 않는다.
- 작업 폴더는 이 저장소(`agent/`, `skills/`, `policy/`, `harness/`가 있는 폴더)와 정책 파일을 품을 수 없다. 에이전트가 정책과 코드를 고칠 수 있게 되기 때문이다. 그런 `--workdir`는 거부된다.
- 커밋은 컨테이너 안에서 하고 git 훅은 돌리지 않는다. 대상 저장소에 설정해 둔 훅과 호스트의 git 서명 설정은 적용되지 않는다.
- 실행이 끝난 작업 폴더는 에이전트가 쓴 파일을 담고 있다. 그 안에서 빌드나 스크립트를 호스트에서 직접 돌릴 때는 내용을 먼저 확인한다.
- 실행 중의 기록은 `.run-state/`에 쌓이고, 커밋할 때와 실행이 끝날 때 작업 폴더의 `.bbtg/`로 복사된다.

## 문서

설계, 요구사항, 측정 기록은 이 저장소에 넣지 않는다. `docs/` 폴더는 git이 무시한다. 판단 층 테스트가 쓰는 보고서는 `docs/checks/`에 생긴다.
