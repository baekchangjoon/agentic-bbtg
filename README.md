# bbtg

Java/Spring REST 서비스의 블랙박스 API 테스트를 에이전트가 맡는 도구다. 요청을 주면 에이전트가 대상 저장소의 상태를 보고 이번에 무엇을 할지 스스로 정해 수행한다.

- 테스트가 없는 저장소면 테스트를 만들고 실행한다.
- 테스트가 이미 있으면 모자란 것만 더 만들거나 실행만 한다.
- 변경으로 테스트가 깨졌으면 원인을 가린다. 테스트가 낡았으면 고치고, 서비스의 결함이면 보고한다.
- 대상이 없어진 테스트는 지운다.
- 할 일이 없으면 하지 않는다.

무엇을 할지와 어떻게 할지는 코드가 정하지 않는다. `agent/`와 `skills/` 아래의 선언 문서를 읽은 에이전트가 정한다. 코드(`harness/`)는 에이전트를 띄우고, 에이전트가 부른 도구를 실행하고, 정책을 집행하고, 판단 기록을 저장한다.

다루는 테스트는 서비스 프로세스 밖에서 REST Assured로 서비스를 부르는 테스트다. 병렬로 실행되고, DB와 WireMock stub의 전처리와 후처리를 포함한다.

## 준비물

| 준비물 | 용도 | 확인한 버전 |
|---|---|---|
| Docker | 에이전트의 명령을 격리된 컨테이너에서 실행한다 | 29.8 |
| [uv](https://docs.astral.sh/uv/) | Python 3.12와 의존성을 관리한다 | 0.11 |
| claude CLI | 에이전트 런타임이다. 로그인돼 있어야 한다 | 2.1 |
| git | 대상 저장소의 사본을 다룬다 | |
| `gh` CLI | 알림을 PR 댓글로 보낼 때만 필요하다. 로그인돼 있어야 한다 | |

## 설치

저장소 폴더에서 다음을 실행한다.

```bash
uv sync
docker build -t bbtg-sandbox:local sandbox/
```

`uv sync`는 Python 3.12 가상 환경을 만들고 의존성을 설치한다. `docker build`는 에이전트의 명령이 실행될 컨테이너 이미지를 만든다. 이미지에는 JDK 11, 17, 21, 23(기본은 21), Maven, MySQL, PostgreSQL, Redis, Kafka 3.9.1(브로커 하나를 컨테이너 안에서 띄울 수 있다)과 테스트 코드의 정적 검사 도구(Semgrep 1.189.0, `quality-skills`의 `restassured-unslop`과 `restassured-semgrep`), 테스트가 결함을 잡는지 판정하는 방법과 그 결과를 검증하는 스크립트(`quality-skills`의 `judge-tests`)가 들어 있고 크기는 약 3.8GB다. 정적 검사 도구, Kafka, JDK 23은 이미지를 만들 때 GitHub와 Apache의 보관소에서 받으므로 네트워크가 필요하다.

에이전트는 테스트를 만들거나 고치면 커밋 전에 이 도구로 그 코드를 검사한다. 검사를 시키는 것은 `agent/main.md`의 제약과 `skills/check-tests/SKILL.md`의 선언이고, 코드는 강제하지 않는다.

## 첫 실행

대상 저장소의 사본을 만들고, 그 사본을 작업 폴더로 지정해 요청을 준다. 에이전트는 작업 폴더에 파일을 쓰고 커밋하므로 원본이 아니라 사본을 쓴다.

```bash
git clone <대상 저장소 주소> /path/to/copy
uv run bbtg run --workdir /path/to/copy --request "이 저장소의 변경을 봐 달라."
```

실행이 끝나면 실행 식별자, 종료 사유, 사용량이 한 줄로 나오고, 이어서 에이전트의 최종 응답이 나온다. 최종 응답에는 하기로 한 일과 이유, 실제로 한 일, 하지 않은 일이 적혀 있다.

에이전트가 저장소에 반영한 것은 작업 폴더의 현재 브랜치에 커밋으로 남는다.

```bash
git -C /path/to/copy log --stat -3
```

기본 알림 통로는 PR 댓글이다. `--pr`과 `--repo`를 주지 않으면 알림은 전송되지 않고, 에이전트는 전송 실패를 결과로 받는다. PR 없이 알림을 받으려면 정책의 `notify.channel`을 `jsonl_file`로 바꾼다.

실제 런타임을 부르므로 실행마다 비용이 든다. 상한을 걸려면 [정책 파일](#정책-파일)의 `limits`를 쓴다.

### 원하는 행위를 직접 지시하기

요청에 원하는 행위를 적으면 에이전트는 그것을 따른다.

```bash
uv run bbtg run --workdir /path/to/copy \
  --request "테스트를 만들지 말고, 어떤 테스트를 만들면 좋을지 계획만 알려 달라."
```

### 특정 변경을 가리키기

기준 커밋과 대상 커밋을 주면 에이전트가 그 사이의 변경을 본다. PR에 댓글로 알림을 받으려면 PR 번호와 저장소도 준다.

```bash
uv run bbtg run --workdir /path/to/copy --request-file request.txt \
  --trigger pr --base <기준 커밋> --head <대상 커밋> --pr 12 --repo owner/name
```

### 명령행 옵션

| 옵션 | 뜻 |
|---|---|
| `--workdir` | 대상 저장소의 사본. 필수 |
| `--request`, `--request-file` | 요청 본문 또는 요청 본문이 든 파일. 둘 중 하나가 필수 |
| `--trigger` | `manual`(기본) 또는 `pr` |
| `--base`, `--head` | 기준 커밋과 대상 커밋 |
| `--pr`, `--repo` | PR 번호와 저장소(`OWNER/NAME`). GitHub 댓글 알림에 쓴다 |
| `--policy` | 정책 파일. 기본은 `policy/policy.yaml` |
| `--model` | 런타임에 넘길 모델 이름 |
| `--runtime` | 런타임 이름. 지금은 `claude`뿐이다 |
| `--project-root` | `agent/`, `skills/`, `policy/`가 있는 폴더. 기본은 이 저장소 |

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
final_check:
  enabled: true        # 커밋 전에 확인용 명령을 한 번 더 돌린다
  clean_run: true      # 그 뒤 깨끗한 컨테이너에서 또 한 번 돌린다
execution:
  host_commands: false # 호스트에서의 명령 실행
  image: bbtg-sandbox:local
  mounts: []           # 컨테이너에 더 붙일 호스트 폴더 (의존성 캐시 등)
agent:
  skill_exposure: delegate # 스킬의 선언을 주는 방식 (이전 이름 module_exposure도 읽는다)
  main_role: judge_only # 메인은 판단만 하고 작업은 별도 세션이 한다
limits:                # 비우면 제한 없음
  max_cost: null
  max_sessions: null
  max_delegate_depth: null
  max_wall_minutes: null
format_rules: []       # 에이전트에게 전달할 형식 규칙
secrets:
  env_names: []        # 값이 기록과 알림에 남으면 안 되는 환경 변수의 이름
```

| 항목 | 동작 |
|---|---|
| `actions` | 에이전트는 테스트 삭제, 격리, 결함 보고 같은 행위 전에 허가를 구한다. `notify_only`면 허가하지 않고 알림을 보낸다. |
| `notify.channel` | `github_comment`(PR 댓글) 또는 `jsonl_file`(파일에 한 줄씩 기록). `jsonl_file`은 `options.path`에 파일 경로를 준다. |
| `final_check.enabled` | 켜면 에이전트가 통과했다고 해도, 에이전트가 알려 준 확인용 명령을 다시 돌려 종료 코드가 0일 때만 커밋한다. |
| `final_check.clean_run` | 기본은 켬이다. 위 확인이 통과하면 새 컨테이너에서 같은 명령을 한 번 더 돌린다. 그 컨테이너에는 커밋에 들어갈 내용만 있고, 붙인 폴더(의존성 캐시)도, 떠 있는 서비스도, 무시되는 빌드 산출물도 없다. 실패하면 커밋하지 않는다. 커밋마다 확인이 두 번 돌고 두 번째는 의존성을 새로 받으므로 시간이 는다. 그 컨테이너의 저장소는 커밋 하나뿐이고 정책이 붙이는 폴더는 설정 파일을 포함해 하나도 없다. 확인이 이력, 서브모듈, LFS 파일, 붙인 설정에 기대는 대상은 이 값을 꺼야 한다. |
| 커밋에 들어가는 것 | 커밋하는 시점의 작업 폴더다. 추적되지 않는 파일은 git의 무시 규칙(`.gitignore`, `.git/info/exclude` 등)에 걸리지 않을 때만 들어가고, 이미 커밋된 파일은 무시 규칙에 걸려도 바뀐 대로 들어간다. 에이전트가 `git add`로 색인에 올려 둔 상태는 쓰지 않는다. 다만 색인에서 뺀(`git rm --cached`) 파일이 무시 규칙에 걸리면 커밋에서도 빠진다. |
| 테스트의 판정 | 테스트를 만들거나 고치면 메인 에이전트가 커밋 전에 `skills/judge-tests` 스킬을 별도 세션으로 돌려, 테스트가 실제로 결함을 잡는지의 판정을 받는다. 판정은 권고이고 커밋을 막지 않는다. |
| `agent.main_role` | 기본은 `judge_only`다. 메인 에이전트는 맥락을 보고 이번에 할 일을 정하기만 하고, 개별 작업은 별도 세션에 맡긴다. 메인에게는 작업 폴더를 바꾸는 도구가 없고 명령은 읽기 전용 컨테이너에서 돈다. 커밋 요청과 되돌리기 어려운 행위의 허가 요청은 메인만 한다. `judge_and_work`로 두면 이전처럼 메인이 직접 수행할 수 있다. |
| `execution.host_commands` | 기본은 꺼짐이다. 명령은 컨테이너 안에서만 실행된다. |
| `execution.mounts` | 기본은 비어 있다. 항목은 `{host: 호스트의 폴더, container: 컨테이너 안의 위치, read_only: true 또는 false}`이고 다른 키는 받지 않는다. 예: `{host: /var/cache/bbtg/m2, container: /root/.m2}`. 쓰기 가능으로 붙인 폴더에는 에이전트가 돌린 명령이 쓰므로, 다른 일에 쓰는 폴더(개인의 `~/.m2` 등)는 붙이지 않는다. 동시에 도는 실행끼리 쓰기 가능한 폴더 하나를 함께 쓰지 않는다. 거부되는 것: 정책 파일, 이 저장소, harness 코드, 작업 폴더, Docker 소켓과 겹치는 호스트 폴더. 컨테이너 안의 `/work`, `/run`, `/opt/quality-skills`, `/proc`, `/sys`, `/dev`와 겹치는 위치. 서로 겹치는 항목. |
| `limits` | 비용(런타임이 보고하는 달러), 세션 수, 위임 깊이, 시간(분)의 상한이다. 닿으면 실행이 멈추고 종료 사유에 기록된다. 비용 상한은 세션마다 걸리므로, 위임된 세션이 도는 동안에는 합계가 상한을 넘을 수 있다. 최악의 경우 상한의 (위임 깊이 + 1)배다. 합계를 묶으려면 `max_delegate_depth`나 `max_sessions`를 함께 건다. 세션 수 상한은 엄격하지 않다. 에이전트가 동시에 여러 세션을 띄우면 상한을 한두 개 넘을 수 있다. |
| `format_rules` | 에이전트에게 맥락으로 전달된다. 코드는 검사하지 않는다. |

"알림만"은 에이전트가 허가를 구할 때 집행된다. 에이전트가 허가를 구하지 않고 파일을 직접 지우는 것은 코드가 막지 않는다.

## 에이전트가 남기는 것

작업 폴더의 `.bbtg/` 아래에 남는다.

| 파일 | 내용 |
|---|---|
| `.bbtg/manifest.json` | 에이전트가 쓴 요약. 어떤 대상을 어떤 테스트가 다루는지, 테스트를 돌리는 방법, 마지막 결과 |
| `.bbtg/decisions/<실행 식별자>.jsonl` | 판단 기록과 도구 호출 기록. 한 줄에 하나 |
| `.bbtg/runs/<실행 식별자>.json` | 요청, 시작과 종료 시각, 종료 사유, 사용량, 최종 응답. 실행 중의 커밋에는 그 시점까지의 내용(종료 사유 `in_progress`)이 들어가고, 끝난 뒤의 내용은 커밋되지 않은 채 작업 폴더에 남는다 |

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

### 런타임 어댑터 더하기

`harness/runtime/base.py`의 `Runtime`을 구현한다. 어댑터가 할 일은 두 가지다. `harness/tools/specs.py`의 도구 목록을 그 런타임의 방식으로 노출하고, 런타임이 낸 도구 호출을 `ToolExecutor.call`로 넘긴다. 그다음 `harness/cli.py`의 `make_runtime`에 이름을 더한다. 지금 있는 어댑터는 claude CLI용(`harness/runtime/claude_cli.py`) 하나다.

## 테스트

테스트는 두 층이다.

**harness 테스트.** 대본대로 도구를 부르는 가짜 런타임으로 harness를 검증한다. 비용이 들지 않는다. Docker가 떠 있어야 한다.

```bash
uv run pytest tests/harness -q
```

Docker 없이 돌릴 수 있는 것만 돌리려면 `-m "not docker"`를 더한다.

**판단 층 테스트.** 실제 런타임으로 시험 대상 서비스의 사본에서 돌린다. 맥락이 다른 요청에 에이전트가 서로 다른 일을 하는지를 본다. 실행마다 비용이 들기 때문에 `BBTG_JUDGEMENT=1`과 쓸 수 있는 합계 `BBTG_BUDGET`을 줘야 실행된다.

```bash
BBTG_JUDGEMENT=1 BBTG_BUDGET=30 BBTG_MODEL=claude-sonnet-5-5 BBTG_REPEAT=1 BBTG_MAX_COST=20 \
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

유료 실행은 모두 장부 하나(`tests/judgement/work/ledger.jsonl`)에 적힌다. 실행을 시작하기 전에 10달러를 잡아 두고 끝나면 기록된 비용으로 바꾼다. 비용이 기록되지 않았거나 상한에 걸려 끝난 실행은 5달러와 기록된 비용 가운데 큰 값으로 센다. 잡아 둔 뒤의 합계가 `BBTG_BUDGET`을 넘으면 다음 실행을 시작하지 않는다. 유료 실행은 한 번에 하나만 돈다.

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

- 설계: `docs/superpowers/specs/2026-12-20-agentic-blackbox-design.md`
- 요구사항과 수용 테스트의 대응: `docs/superpowers/requirements/2026-12-20-agentic-blackbox-requirements.md`
- 개발 중 내린 판단: `docs/decisions/`
- 측정과 점검 기록: `docs/checks/`
