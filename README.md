# agentic-bbtg

Agentic BBTG is an orchestrator that runs one CI trigger (PR, schedule, release tag, manual) end to end: it collects context, lets a rule table choose actions, asks an LLM agent to fill black-box REST test templates, and keeps only tests that pass every guardrail and gate.
Phase 1 (branch `phase1`) is the skeleton and the safety rails; it has not yet run against real docker, kiro or a real Maven project.

## 무엇인가

agentic-bbtg는 CI 트리거 하나를 받아 처음부터 끝까지 처리하는 프로그램이다. 트리거는 PR, 정기 실행(schedule), 릴리스 태그(release_tag), 수동 실행(manual) 네 가지다.

한 번의 실행은 다음 순서로 간다.

1. 대상 저장소를 상태 디렉터리 안의 비공개 bare 미러로 가져온다. 호출한 쪽의 작업 트리에서는 아무것도 실행하지 않는다.
2. 설정을 합친다. 순서는 기본값, 조직 정책, 저장소의 `agentic-bbtg.yaml`, 환경 변수(`AGENTIC_BBTG__<SECTION>__<KEY>`), 실행 인자다. 조직 정책 말고는 더 엄격하게만 바꿀 수 있다.
3. 에이전트가 읽을 읽기 전용 스냅샷을 만들고, 맥락(엔드포인트 목록, 변경 파일, 백로그, 예산)을 모은다.
4. 규칙 표가 이번 실행에 허용되는 행동을 정한다. LLM 계획기는 그 안에서 순서와 범위만 고른다.
5. 생성 행동마다 예산을 예약하고, 에이전트에게 템플릿 슬롯 값을 JSON으로 묻고, Java 테스트를 렌더링하고, 생성 게이트(경로, 정적 검사, 템플릿 일치, 세 번 연속 통과, 테스트별 커버리지 증가)를 돌린다.
6. 모든 게이트를 통과한 파일만 작업 브랜치 `agentic-bbtg/work/<run-id>`에 커밋해 푸시한다. 판단 기록, 진행 기록, 백로그, 비용은 대상 저장소의 `agentic-bbtg/*` ref에 남긴다.

모든 판단은 판단 기록(YAML 앞부분과 본문 다섯 절의 md 파일)으로 남는다. 확신도는 코드가 정한다.

## 상태

- 1단계다. 코드는 `phase1` 브랜치에 있고, 아직 `main`에 병합하지 않았다.
- 합격 기준 결과는 [docs/acceptance.md](docs/acceptance.md)에 있다.
- 실제 kiro-cli 2.37.1(`acp`)에서는 돌렸다. Task 25 실측(phase1 ce6af56)과 그 결과를 고친 뒤의 재측정(phase1 eeacaa8)이다. 결과는 [docs/acceptance.md](docs/acceptance.md)의 '기준 2 판단'에 있다. `tool_profile: read-search`는 아직 실제 kiro에서 확인하지 않아 기본값이 `none`이다.
- 실제 docker, semgrep에서는 아직 돌리지 않았다. 생성된 Java를 실제 Maven 프로젝트에서 pjacoco testkit으로 컴파일하는 것도 아직 확인하지 않았다(아래 '확인하지 않은 것').

## 설치

필요한 것:

- Python 3.11 이상
- POSIX 운영체제(Linux, macOS). 실행 잠금에 `fcntl`을 쓴다.
- `git`. PR을 실제로 열려면 `gh`도 필요하다.
- 실제 실행에는 docker가 필요하다(아래 '필요한 컨테이너').

```
pip install -e .            # 실행만
pip install -e '.[test]'    # 테스트까지 (pytest)
pip install -e '.[semgrep]' # semgrep 규칙 엔진까지 (선택)
```

설치하면 `agentic-bbtg` 명령이 생긴다. 설치 없이 소스에서 돌릴 때는 `PYTHONPATH=src python -m agentic_bbtg`을 쓴다.

## 조직 정책 파일

조직 정책은 YAML 파일 하나다. `--org-policy`로 넘긴다. 이 파일에는 모르는 키가 있으면 오류다. 기본값은 `src/agentic_bbtg/config/defaults.yaml`에 있고, 정책 파일에는 바꿀 값만 적는다.

아래는 kiro로 REST 테스트를 생성하는 최소 예시다. 이미지 이름, 호스트, 계정은 모두 예시 값이다.

```yaml
runtime:
  default: kiro
  runners:
    kiro:
      command: ["kiro-cli", "acp"]
      api_key_env: KIRO_API_KEY          # 모델 키를 읽을 환경 변수 이름
      tool_profile: none                 # none(기본) | read-search. 아래 설명 참고
triggers:
  trust:
    bots: [dependabot, renovate]
    instructors: [example-lead]          # 수동 지시를 할 수 있는 사람
budget:
  per_run: {pr: 5, schedule: 30, release: 30}
  daily: 50
  monthly: 800
  credits:
    per_run: {pr: 50, schedule: 300, release: 300}
    daily: 500
    monthly: 8000
  on_exceed: run-only
containers:
  agent_image: registry.example.com/kiro-agent@sha256:<digest>
  build_image: registry.example.com/maven-jdk17@sha256:<digest>
  proxy_image: registry.example.com/tinyproxy@sha256:<digest>
  sidecar_image: registry.example.com/dind-rootless@sha256:<digest>
  model_api_hosts: [api.example-model-host.com]
  maven_hosts: [repo.maven.apache.org]
  sut:
    image: registry.example.com/petclinic-sut@sha256:<digest>
    port: 8080
    health_path: /actuator/health
    jacoco_exec_dir: /pjacoco/exec
    db:
      image: registry.example.com/mysql@sha256:<digest>
      jdbc_url: jdbc:mysql://db:3306/app
    wiremock:
      image: registry.example.com/wiremock@sha256:<digest>
jira:
  enabled: false                         # 1단계에는 Jira 연동이 없다
```

중요한 절이 하는 일은 다음과 같다.

- `runtime`: 어떤 실행기로 모델을 부를지 정한다. 1단계에서 실제로 쓸 수 있는 것은 `kiro`(ACP)와 `local-http`(OpenAI 호환 HTTP)뿐이다. `json_retries`는 답이 스키마에 맞지 않을 때 다시 묻는 횟수다. 스냅샷 밖을 읽었거나 묻지 않고 다른 도구를 돌려 버려진 턴도 이 다시 묻기 한 번을 쓴다(대상의 게이트 시도 횟수는 쓰지 않는다).
- `runtime.runners.kiro.tool_profile`: `none`(기본)이면 kiro의 기본 에이전트로 띄운다. `read-search`면 실행기가 kiro의 읽기·검색 내장 도구만 켠 에이전트 설정(`agentic-bbtg-read-search`)을 자기 전용 임시 작업 디렉터리의 `.kiro/agents/`에 만들고 `--agent agentic-bbtg-read-search`로 띄운다. 컨테이너 모드에서는 이 설정을 읽기 전용으로 `/agent/.kiro/agents`에 붙이고 `/agent`에서 시작한다. 도구 이름과 kiro가 설정 파일을 찾는 위치를 실제 kiro-cli 2.37.1에서 아직 확인하지 않아서 기본은 꺼 둔다. 조직 정책에서만 바꿀 수 있고, `none`·`read-search` 밖의 값은 읽을 때 거부한다. 사용자가 `command`에 `--agent`나 다른 설정 이름을 넣는 것은 여전히 거부한다.
- `triggers.trust`: 누가 에이전트를 부를 수 있는지 정한다. 외부 기여자와 봇의 PR은 모델에 닿지 않고 기존 테스트만 돈다. 쓰기 권한이 있는 사람이 승인한 외부 PR(`run_approved_by_writer`)은 멤버처럼 돈다.
- `budget`: 실행별, 하루, 한 달 상한이다. 금액(`per_run`, `daily`, `monthly`)과 kiro 크레딧(`credits`)을 따로 둔다. 모든 프롬프트는 원장에 예약한 뒤에만 나간다. 예약이 안 되면 돈 드는 일을 시작하지 않는다. `on_exceed`는 상한에 닿았을 때 테스트 실행만 계속할지(`run-only`) 멈출지(`stop`) 정한다.
- `limits`: 실행당 프롬프트 수, 프롬프트당과 실행당 읽기 요청 수, 프롬프트 시간, 재생성 횟수(`regenerate_loop`, 첫 시도 포함), 실행 시간 상한이다.
- `containers`: 에이전트, 빌드, 프록시, 사이드카 이미지와 네트워크 허용 목록이다. 조직 정책에서만 바꾼다. 아래 '필요한 컨테이너'를 본다.
- `records.refs`: 판단 기록(`records`)과 맥락(`context`)을 둘 ref 이름이다. 원장은 항상 `refs/heads/agentic-bbtg/ledger-runs/<run-id>`에 쓴다.
- `context`: 맥락을 저장하고 다시 쓰는 방법이다. `store`는 `git` 또는 `path`다. `s3`는 아직 없어서 거부된다.
- `gates.green_runs`: 생성 테스트가 연속으로 통과해야 하는 횟수다.
- `approval`: 행동별로 자동 반영(`auto`)할지 PR만 만들지(`pr`) 정한다.

1단계가 아직 하지 않는 일을 약속하는 키는 기본값과 다르게 주면 설정을 읽을 때 거부한다(종료 코드 2). `records.store: repo`, `records.repo`, `records.refs.ledger`, `coverage.pr_drop_pp`, `approval.precision_floor`, `approval.precision_source`, `approval.recover_after`, `gates.contract_filter`, `triggers.trust.members`, `budget.rates.gpu_second`가 그렇다. `gates.mutation`은 끌 수만 있다. 받아 두기만 하고 아무 일도 하지 않는 나머지 키는 아래 '아직 연결 안 된 것'에 적었다.

## 트리거 이벤트 JSON

`--event`로 넘기는 JSON 객체다. 누가 요청했는지는 다음 순서로 정한다.

1. `author_kind`: `member`, `instructor`, `bot`, `external` 가운데 하나.
2. 없으면 GitHub의 `author_association`: `OWNER`, `MEMBER`, `COLLABORATOR`는 멤버로, `CONTRIBUTOR`, `FIRST_TIME_CONTRIBUTOR`, `FIRST_TIMER`, `NONE`은 포크에서 온 외부로 본다. 그 밖의 값은 외부로 본다.
3. 둘 다 없으면 `actor_permission`과 `fork`를 본다.

`author_kind`와 `author_association`이 둘 다 있으면 `author_kind`가 이긴다. 아무것도 없으면 권한을 모르는 것이므로 외부로 본다. 봇은 `triggers.trust.bots`에 없어도 봇이고, 쓰기 권한을 받지 않는다.

트리거별 필드는 다음과 같다.

| 트리거 | 필드 |
|---|---|
| `pr` | `head`(브랜치 이름 또는 커밋 id, 필수), `head_ref`(PR 브랜치 이름, `head`가 커밋 id면 필수), `base`(기본: 기본 브랜치), `number`(포크 PR의 `refs/pull/<n>/head`를 가져올 때), `author`, `fork`, `run_approved_by_writer` |
| `schedule` | 필드 없음. 기본 브랜치를 본다. |
| `release_tag` | `tag`(필수). `triggers.release_tag_pattern`에 맞지 않으면 릴리스로 보지 않고 끝난다. |
| `manual` | `head`(선택), `instruction`(선택, `triggers.trust.instructors`에 있는 사람만) |

PR 이벤트의 예:

```json
{"author": "alice", "author_association": "MEMBER", "base": "main",
 "head": "feature/pets", "number": 7}
```

## `run` 명령

```
agentic-bbtg run --repo <checkout> --trigger pr --event event.json \
  --org-policy org-policy.yaml --run-id pr-7-1 [--remote <url>] \
  [--state-dir <dir>] [--dry-run | --create-pr]
```

- `--repo`: 대상 저장소의 체크아웃. `--remote`가 없을 때 그 `origin` 주소만 읽는다. 체크아웃 안에서는 아무것도 실행하거나 바꾸지 않는다.
- `--remote`: 브랜치와 기록 ref를 가진 git 원격. 기본값은 체크아웃의 `origin`이다.
- `--trigger`: `pr`, `schedule`, `release_tag`, `manual`.
- `--event`: 위의 트리거 이벤트 JSON 파일.
- `--org-policy`: 조직 정책 YAML 파일.
- `--run-id`: 실행 id. 같은 커밋에서 같은 id로 다시 돌리면 진행 기록에서 이어서 한다. 앞선 시도의 프롬프트 수, 시간, 지출도 상한에 함께 센다.
- `--state-dir`: 미러, 진행 버퍼, git 객체 저장소를 둘 곳. 기본값은 `$AGENTIC_BBTG_STATE_DIR/<run-id>`, 없으면 시스템 임시 디렉터리 아래다.
- `--resume`: 아무 일도 하지 않는다. 스크립트 호환용이다.
- `--dry-run`(기본): PR을 열지 않고 열 PR의 내용만 출력한다. `--create-pr`: `gh`로 PR을 연다.

끝나면 표준 출력에 결과 JSON 한 줄(`run_id`, `exit`, `status`, `head`, `work_branch`, `pull_request`, `notes`)을 쓴다.

종료 코드:

| 코드 | 뜻 |
|---|---|
| 0 | 끝남 |
| 1 | 릴리스 실행인데 스위트에 아직 실패하는 테스트가 있음 |
| 2 | 인자나 이벤트, 설정이 잘못됨(실행을 시작하지 않음) |
| 3 | 아직 구현하지 않은 하위 명령 |
| 4 | 환경 문제(git, 원장, 기록, 빌드 환경, 실행기 준비, PR, 비밀값 검사에서 막힌 쓰기) |
| 5 | 상한에 닿아 멈춤(상한 기록을 남김) |

`validate-config`, `records`, `ledger`, `context` 하위 명령은 아직 껍데기다. 부르면 종료 코드 3으로 끝난다.

## git과 gh 인증

- git은 허용 목록에 있는 환경 변수(`PATH`, `HOME`, 로케일, `TZ`, `TMPDIR` 등)만 보고 돈다. `GIT_*` 변수나 토큰 변수는 넘어가지 않는다. 그래서 원격 인증은 `HOME`의 git 설정에 있는 credential helper로 하거나, 원격 주소에 토큰을 넣어서 한다. 오류 메시지에 나오는 주소의 사용자 정보는 지운다.
- 실행은 대상 원격에 `agentic-bbtg/records`, `agentic-bbtg/context`, `agentic-bbtg/ledger-runs/<run-id>`, `agentic-bbtg/work/<run-id>` 브랜치를 푸시한다. 기본 브랜치와 PR 브랜치에는 푸시하지 않는다. 이 브랜치들에 푸시할 권한이 있어야 한다.
- `--create-pr`일 때 `gh`는 `GITHUB_TOKEN` 또는 `GH_TOKEN`으로 인증한다.
- 모델 키는 `runtime.runners.<이름>.api_key_env`가 가리키는 환경 변수에서 읽는다. kiro는 이 값 하나만 0600 권한의 env 파일로 에이전트 컨테이너에 넘긴다.

## 필요한 컨테이너

실제 실행은 실행마다 docker 컨테이너와 네트워크를 만들고, 끝나면 지운다. 이미지는 `name@sha256:...`로 고정해야 한다(`require_digest`).

- 에이전트 이미지(`containers.agent_image`): `kiro-cli`가 든 이미지. 스냅샷만 읽기 전용으로 붙고, 프록시를 거쳐 `model_api_hosts`에만 나갈 수 있다.
- 프록시 이미지(`containers.proxy_image`): tinyproxy 1.11 이상. 허용 호스트 밖으로는 못 나가게 한다.
- 빌드 이미지(`containers.build_image`): JDK, Maven, `containers.jacoco_cli` 경로의 JaCoCo CLI가 든 이미지. Maven 저장소는 `maven_hosts`(빌드 전용 프록시) 또는 `maven_repo`(읽기 전용 로컬 디렉터리)로 닿는다.
- 사이드카 이미지(`containers.sidecar_image`): 실행별 Docker 데몬(예: dind-rootless). `sidecar_mode`는 `rootless`, `sysbox`, `privileged` 가운데 하나다.
- 시험 서비스(`containers.sut`, `sut.db`, `sut.wiremock`): 생성 테스트가 부르는 SUT, 데이터베이스, WireMock. 외부로 나가지 못하는 시험 네트워크에만 붙는다. 셋 중 하나라도 없으면 생성은 프롬프트 전에 거부되고 실행은 종료 코드 4로 끝난다. 기존 테스트 실행은 된다.

`containers.allow_host_agent`: `agent_image`가 비어 있을 때 kiro를 이 호스트에서 바로 돌려도 되는지 정한다. 기본값은 `false`이고, 그러면 실행을 거부한다(종료 코드 4). `true`는 개발 전용이다. 실제 kiro-cli 2.37.1 `acp`는 실행 한 번 동안 권한 요청(`session/request_permission`)을 한 번도 보내지 않고 도구를 모두 묻지 않고 돌렸다(`command` 키가 있는 도구 포함). 실행기는 그런 턴을 도구가 돈 뒤에 버릴 뿐 실행 전에 막지 못하므로, 호스트에서는 도구가 이 컴퓨터에서 그대로 돈다. 실제로 막는 것은 에이전트 컨테이너다.

## 안전장치 요약

- 에이전트는 스냅샷 안의 파일 읽기만 허용된다. 쓰기, 명령, 가져오기, 스냅샷 밖 읽기는 거부되고 `guardrail-block` 기록이 남는다.
- 에이전트가 한 턴 안에서 스냅샷 밖(예: `/proc`, 환경 변수, 자격 증명 파일)을 읽었거나 읽으려 했으면, 그 턴의 답은 쓰지 않는다. `guardrail-block` 기록을 남기고 그 대상의 실패한 시도 한 번으로 센다. 실행은 계속된다. 경로를 밝히지 않고 실행된 읽기도 같은 취급을 한다.
- 실행 밖으로 나가는 모든 쓰기(기록과 원장과 맥락 ref, `cost.json`, 생성 파일, 작업 브랜치, PR 본문)는 먼저 비밀값 검사를 거친다. 실행이 가진 자격 증명의 값 그대로(base64, URL 인코딩 형태 포함)와 흔한 토큰 모양(GitHub, AWS, Slack, OpenAI, Anthropic, Google, Atlassian, 개인 키, 비밀번호가 든 URL)을 찾는다. 찾으면 그 쓰기를 막고, 비밀의 종류만 적은 `guardrail-block` 기록을 남기고, 실행을 종료 코드 4로 끝낸다. 값은 어디에도 적지 않는다.
- 모든 LLM 답은 스키마로 검사한다. 틀리면 오류를 붙여 다시 묻고(`json_retries`), 그래도 틀리면 그 대상을 포기하고 백로그에 넣는다.
- 예산, 원장, 기록 쓰기가 실패하면 멈춘다(fail-closed).

## 테스트 실행

테스트는 네트워크 없이 돈다. 가짜 실행기, 로컬 bare git 원격, 가짜 ACP 에이전트를 쓴다.

```
PYTHONPATH=src pytest -q --ignore=tests/e2e     # 단위·통합 테스트
PYTHONPATH=src pytest -q tests/e2e              # e2e 테스트
```

docker, semgrep, kiro, bbtg 체크아웃, Maven이 필요한 테스트는 `docker`, `semgrep`, `kiro`, `bbtg`, `maven` 표시가 붙어 있어 기본 실행에서 빠진다. `kiro` 표시 테스트는 kiro 크레딧을 쓴다.

합격 기준은 한 명령으로 확인한다. 자세한 내용과 결과는 [docs/acceptance.md](docs/acceptance.md)에 있다.

```
PYTHONPATH=src pytest -m "not kiro" tests/test_acceptance.py
```

e2e 테스트 전략은 [docs/testing/e2e-test-strategy.md](docs/testing/e2e-test-strategy.md)에 있다.

## 아직 연결 안 된 것

1단계는 뼈대와 안전장치다. 다음은 아직 하지 않는다.

행동:

- 실패 판정(triage), 원인 분석(RCA), Jira 보고, 확인 요청.
- 격리(quarantine), 재생성(regenerate), 삭제(delete), 보강(augment), 복원(restore), manifest 채우기. 계획에 들어 있으면 진행 기록에 `skipped`로, 쓰기 행동이면 판단 기록에 '연결 안 됨'으로 남는다.
- 실제 병합. PR은 `--create-pr`일 때 `gh`로 여는 것까지만 한다.
- 실행 도중 테스트 결과가 나왔을 때 규칙 표를 다시 돌리는 일.
- 메시지(Kafka, RabbitMQ, IBM MQ)와 배치 대상 생성. REST 대상만 생성한다.

게이트:

- 변이(mutation), 계약(contract), unslop 게이트. 기본값의 `gates.mutation.schedule: on`도 아직 아무 일을 하지 않는다.
- PR 커버리지 하락 게이트.
- 작업 브랜치 전체를 한 번에 컴파일하고 돌리는 검사. 대상마다 기준 커밋 위에서 따로 게이트를 돌리고 작업 브랜치에 쌓는다. 그래서 생성된 클래스들이 같은 DB를 함께 쓸 때의 영향은 확인하지 않는다.
- 정적 검사는 내장 엔진만 쓴다. semgrep 규칙은 `pytest -m semgrep`이 semgrep이 있는 곳에서 통과한 뒤에 켠다.

실행기와 저장소:

- `opencode`, `claude-acp`, `bedrock`, `headless` 실행기. 고르면 실행기 준비 단계에서 종료 코드 4로 끝난다. `runtime.fallback`도 아직 쓰지 않는다.
- `validate-config`, `records`, `ledger`, `context` 하위 명령(종료 코드 3).
- `context.store: s3`, `records.store: repo`(설정에서 거부).

받아 두기만 하고 아직 아무 일도 하지 않는 설정 키(기본값 그대로 두면 된다):

- `limits.rerun_on_failure`, `limits.quarantine_per_pr`, `limits.hotspot_top_n`, `limits.mutation_rounds`
- `quarantine_days`
- `coverage.require_exception_reason`, `coverage.llm_reason_cap_pp`
- `jira.*` 전부
- `triage.*` 가운데 `triage.confidence`를 뺀 나머지(`rca`, `intent_sources`, `confirm_sources`, `confirmers`, `allow_author`, `allow_author_requesters`, `pr_description_only`, `author_only`, `confirm_timeout_days`, `confirm_per_pr`)
- `runtime.fallback`

아직 쓰지 않는 스키마: `batch-map`, `jira-cursor`, `rca-input`, `rca-output`. 뒤 단계에서 쓴다.

확인하지 않은 것:

- 실제 docker에서의 실행. 특히 rootless dind가 `--privileged` 없이 뜨는지.
- 실제 kiro. kiro가 크레딧을 턴마다 보내는지 누계로 보내는지, 읽기 도구 호출에 경로를 항상 밝히는지(밝히지 않으면 그 턴은 버려진다).
- `tool_profile: read-search`. `--agent` 옵션이 `acp`에서 먹는지, kiro가 작업 디렉터리의 `.kiro/agents/<이름>.json`을 찾는지, 같은 이름의 전역 설정(`~/.kiro/agents`)보다 앞서는지, 도구 이름 `read`·`grep`·`glob`이 맞는지, 그때 kiro가 다른 도구(턴 끝의 `Goal complete` 같은 `other` 도구 포함)를 쓰지 않는지. 프로필을 쓰면 프로세스 작업 디렉터리(호스트의 임시 디렉터리, 컨테이너의 `/agent`)와 ACP 세션 작업 디렉터리(스냅샷, `/snapshot`)가 달라지므로, kiro가 상대 경로를 프로세스 작업 디렉터리가 아니라 세션 작업 디렉터리 기준으로 푸는지, 두 디렉터리의 상위 디렉터리에서도 `.kiro/`를 찾는지.
- 실제 Maven 프로젝트(petclinic 등)에서 생성 테스트의 컴파일과 pjacoco exec 파일 기록 시점.

코드 주석의 'spec line N'은 비공개 설계 문서의 줄 번호다. 공개 저장소에서는 따라갈 수 없다.
