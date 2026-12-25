# 배치와 이벤트 기반 동작의 블랙박스 테스트 구현 계획

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**목표:** 에이전트가 쓴 이벤트 기반 동작 테스트(배치, 메시지, 프로세스 실행, 시간)를 형식과 유효성으로 평가하는 도구 `bbtg-eval`을 만들고, 그 테스트를 쓰게 하는 선언과 harness의 정책 집행을 더한다.

**구조:** 테스트를 만드는 일은 `agent/`의 선언 문서가 맡고 코드는 만들지 않는다. 새 코드는 `evaluator/`(평가 도구, 규칙은 `evaluator/rules/`의 데이터)와 `harness/`의 네 가지 변경(확인을 돌릴 곳, 시간 초과, `PATH`, 확인용 명령의 기록)뿐이다. 평가 도구는 테스트 소스, 실행 명령의 JUnit 결과 보고서, Docker와 프로세스의 상태, 케이스별 커버리지 파일만 본다.

**기술:** Python 3.12(uv), pytest, PyYAML, Semgrep 1.189.0(패턴 규칙), tree-sitter 0.27과 tree-sitter-java 0.23(Java 소스 읽기), Docker, JaCoCo CLI 0.8.12, WireMock 3.13.2, `@mbtest/mountebank` 2.10.0(Node 20.19 이상), claude CLI. (JaCoCo와 WireMock의 판은 처음에 0.8.16과 3.13.3으로 적었으나, 2026-12-22 저녁에 이 컴퓨터의 주소가 Maven Central에서 429를 받아 내려받을 수 없게 되어, 호스트에 Central에서 받아 둔 판으로 바꿨다.)

**설계:** `docs/superpowers/specs/2026-12-22-batch-blackbox-design.md`
**요구사항명세:** `docs/superpowers/requirements/2026-12-22-batch-blackbox-requirements.md` (REQ-048~REQ-096. 수용기준의 Given/When/Then은 이 문서에 있고, 이 계획은 되풀이하지 않는다)
**근거:** `BRIEF.md` (고치지 않는다)

## 전역 제약

- 평가 도구의 코드는 테스트를 만들지 않고, 요청이나 대상을 해석해 분기하지 않는다. 넘겨받은 파일과 실행 결과를 판정할 뿐이다. harness의 코드가 하는 일은 지금처럼 진입점, 도구 실행부, 정책 집행, 기록 저장 넷이다. 이 밖의 코드가 필요해 보이면 멈추고 사용자에게 한 문장으로 확인받는다.
- `agent/main.md`와 `agent/modules/*/module.md`에 번호가 매겨진 단계나 순서를 적지 않는다. 목표, 제약, 조건, 규칙만 적는다. 모듈은 다른 모듈의 이름을 적지 않는다.
- 작업은 이 worktree(`/Users/changjoonbaek/agentic-bbtg-fresh-batch`, 브랜치 `feat/batch-blackbox`) 안에서만 한다. `~/agentic-bbtg*`의 다른 폴더, `~/github_bbtg`, 기존 브랜치, `bbtg:*` 스킬을 읽거나 쓰지 않는다. `~/agentic-bbtg-fresh`의 체크아웃을 건드리지 않는다. 예외는 사용자가 따로 정해 둔 둘뿐이다. 문서를 Google Drive의 `Markdown/agentic-bbtg-fresh/`와 Evernote 노트북 `agentic-bbtg-fresh`에 올리는 것, 세션의 인계를 `~/agentic-bbtg-fresh/.remember/remember.md`에 쓰는 것이다(이 파일은 git이 추적하지 않는다).
- **기존 이미지 `bbtg-sandbox:local`을 다시 만들지 않는다.** 다른 세션이 쓰고 있다. 이 작업의 이미지는 `bbtg-sandbox:batch`로 만들고, 테스트는 환경 변수 `BBTG_SANDBOX_IMAGE=bbtg-sandbox:batch`로 돌린다. 정책 파일과 README의 기본 이름은 `bbtg-sandbox:local`로 둔다.
- `~/.claude`, `~/.kiro` 등 런타임의 전역 설정과 컴퓨터의 전역 설정(셸 설정, 전역 `PATH`)을 바꾸지 않는다.
- **의존성은 전용 캐시에서 쓴다.** 깨끗한 컨테이너에서 Maven 빌드를 되풀이하면 Maven Central이 이 컴퓨터의 주소를 막는다(2026-12-22에 429). 그래서 `tests/support/dep_cache.py`가 호스트의 `~/.m2/repository`에서 출처가 Central인 것만 `tests/judgement/work/cache/deps/<용도>/m2`로 복제하고(git이 무시하는 폴더, APFS에서는 복제라 디스크를 거의 쓰지 않는다), 테스트가 띄우는 컨테이너는 그것을 `/root/.m2`에 붙인다. 호스트의 `~/.m2`를 직접 붙이지 않는다(에이전트나 테스트의 빌드가 거기에 쓰게 되고, 공개 저장소 밖의 산출물이 섞여 있다). 용도마다 폴더를 따로 두고 다른 세션의 캐시와 함께 쓰지 않는다. 캐시에 없는 것은 여전히 Central에서 받으므로, 내려받기가 429로 실패하면 코드의 문제가 아니라 환경 실패로 다룬다.
- 비용이 드는 실행은 실행 전에 범위와 예상 비용을 사용자에게 알리고 승인받는다. 순차로 돌린다. 승인은 대화로 받는다. 판단 층의 테스트는 환경 변수 `BBTG_JUDGEMENT=1`이 없으면 돌지 않으며, 승인받은 뒤에만 그 값을 준다. 이 계획에서 모델 비용이 드는 task는 16과 17이다. Task 1은 모델 비용은 없으나 호스트에서 compose를 띄우므로 시작 전에 알린다.
- 키와 토큰의 값을 파일, 기록, 로그에 적지 않는다. push는 사용자가 요청할 때만 한다.
- 문서는 한국어로 쓴다. 코드, 식별자, 커밋 메시지는 영어다. 커밋 메시지 끝에 세션의 attribution 두 줄을 붙인다.
- 테스트가 띄운 컨테이너, 네트워크, 볼륨, 프로세스는 모든 종료 경로에서 지운다. 표식은 harness 테스트가 `bbtg-run=<run_id>`, 평가 도구 테스트가 `bbtg-eval-test=<테스트마다 고유한 값>`이다. 표식 없는 `docker rm`, `docker system prune`, 넓은 `pkill`을 쓰지 않는다.
- 각 task는 그 task의 REQ 수용 테스트를 먼저 쓰고(실패 확인), 안쪽 단위 테스트로 구현을 끌고, 통과시키고, 요구사항명세의 추적 매트릭스 상태를 고치고(🔴→🟡→🟢), 커밋한다. 수용 테스트의 이름은 매트릭스에 적힌 이름 그대로다.
- 구현 중 새 요구가 드러나면 멈추고 요구사항명세와 설계 문서를 먼저 고친다.
- `agent/modules/write-event-tests/`와 `agent/modules/evaluate-tests/`에 있는 커밋되지 않은 초안은 예시다. Task 14에서 본문을 요구사항에 맞춰 새로 쓴다. 그전까지 커밋하지 않는다.

## 리뷰 중점

설계가 암시하지만 요구사항의 수용 테스트가 직접 다루지 않는 조건이다. 각각을 맡은 task에 테스트로 넣었다.

1. `--files`의 패턴이 아무 파일도 고르지 못하거나, 경로에 공백이나 한글이 있다. 죽지 않고 종료 코드 2와 이유가 나와야 하고, 공백과 한글 경로의 파일은 평가돼야 한다. (Task 4)
2. Java 소스가 문법 오류를 갖거나 새 문법(record, 텍스트 블록)을 쓴다. 구조 규칙이 죽지 않아야 하고, 읽지 못한 파일은 이름과 함께 종료 코드 2로 보고돼야 한다. (Task 6)
3. JUnit 결과 보고서가 깨졌거나 쓰다 만 XML이다. 그 실행은 보고서를 읽지 못한 실행으로 적히고 평가가 끝까지 가야 한다. (Task 7)
4. 실행 명령의 출력이 수백 MB다. 메모리에 다 담지 않고, 요약과 JSON에는 꼬리만 남아야 한다. (Task 7)
5. 평가 도중 Ctrl-C나 SIGTERM을 받는다. 실행 명령의 프로세스 묶음이 끝나고, 평가 도구가 띄운 JaCoCo용 컨테이너가 남지 않아야 한다. (Task 8, Task 10)

---

## 파일 구조

```
evaluator/
  __init__.py
  cli.py              인자 해석, 종료 코드의 순서, 세 명령(format, full, rules)
  environment.py      컨테이너 안인지 알아낸다
  selection.py        --files와 --base로 평가할 Java 파일을 고르고 테스트 파일과 도우미 파일로 나눈다 (호스트에서는 git을 일회용 컨테이너에서 돌린다)
  java_source.py      tree-sitter로 Java 파일 하나를 읽어 JavaFile을 만든다
  findings.py         Finding, 수준, 예외 주석의 적용
  config.py           규칙 설정 파일 읽기와 검증, 규칙 목록
  pattern_rules.py    Semgrep을 불러 패턴 규칙을 적용한다
  structure/
    out_of_process.py
    db_compare.py
    parallel_on.py
    event_declared.py
  procgroup.py        명령을 자기만의 프로세스 묶음으로 띄우고 시간 초과 때 묶음을 끝낸다 (harness도 쓴다)
  reports.py          JUnit 결과 보고서 찾기, 실행 전후 견주기, 읽기
  runs.py             반복 실행, 표식, 결함 실행, 유효성 판정
  leftovers.py        표식을 단 Docker 자원, 컨테이너 안의 남은 프로세스, 컨테이너 안인지 알아내기
  coverage.py         케이스별 결과의 존재, JaCoCo CLI 부르기(안에서는 직접, 호스트에서는 이미지로)
  output.py           JSON과 사람이 읽는 요약
  rules/
    config.yaml       규칙마다 수준과 설정
    patterns/         Semgrep 규칙 파일 (no-in-process-boot, no-fixed-wait, no-unexplained-skip)
harness/
  policy.py           evaluation 항목, module_exposure 기본값
  context.py          effective_exposure
  entry.py            실제로 쓴 방식을 정하고 실행 기록에 남긴다
  runtime/{base,fake,claude_cli}.py   supports_native_skills
  tools/{specs,executor}.py           request_commit의 where, 거부 순서, 커밋 기록
  records.py          append_commit
  sandbox.py          run_on_host: PATH, 프로세스 묶음
agent/                Task 14
sandbox/Dockerfile    평가 도구와 지정 도구 (빌드 기준 폴더는 저장소의 뿌리)
.dockerignore
tests/evaluator/      평가 도구 층의 수용 테스트와 단위 테스트, fixtures/
tests/harness/        test_event_runner.py, test_sandbox_tools.py, 기존 파일에 추가
tests/judgement/
  event_targets.py    시험 대상 표 읽기
  event_runner.py     이벤트 맥락의 실행기와 채점
  test_event_contexts.py
  fixtures/event-targets.yaml, fixtures/requests/b1.txt ~ b5.txt
docs/checks/event-targets.md   대상 확인의 결과 (Task 1)
docs/checks/event-contexts.md  판단 층의 결과와 REQ-085의 측정 (Task 16)
```

`evaluator/` 안의 의존 방향은 한쪽이다. `findings`, `java_source`, `procgroup`은 다른 모듈을 가져오지 않는다. `config`, `selection`, `reports`, `leftovers`는 그것들만 쓴다. `pattern_rules`, `structure/*`, `runs`, `coverage`가 그 위에 있고, `cli`와 `output`만 모두를 안다. 만드는 순서도 이 순서다(Task 4~11).

만드는 사람의 결정으로 이 계획이 정한 것: Java 소스는 tree-sitter로 읽는다(`javalang`은 Java 8 문법에서 멈췄다). 프로세스 묶음 처리는 `evaluator/procgroup.py` 하나에 두고 harness가 가져다 쓴다. 이미지에는 `harness`를 넣지 않고 `evaluator/` 폴더만 복사한다.

---

### Task 1: 대상 확인

**REQ-IDs:** REQ-095 (표의 내용), REQ-079~REQ-086의 전제

모델 비용이 없다. 호스트에서 compose를 띄우므로 시작 전에 사용자에게 알린다. 이 task의 끝은 사용자 확정이고, 확정을 기다리는 동안 Task 2부터 진행한다.

**Files:**
- Create: `tests/judgement/fixtures/event-targets.yaml`, `tests/judgement/fixtures/requests/b1.txt`~`b5.txt`, `docs/checks/event-targets.md`
- Create: `tests/judgement/fixtures/build_event_baseline.sh` (로그인된 `gh`로 비공개 저장소의 정해진 커밋을 받아 `tests/judgement/work/cache/` 아래에 출발점 사본을 만든다)

**Interfaces:**
- Produces: 시험 대상 표. 형식은 아래와 같고 Task 15의 `load_targets`가 읽는다.

```yaml
contexts:
  b1:
    req: REQ-079
    repo: baekchangjoon/bbtg-batch-messaging-samples
    commit: <40자리 커밋 해시>        # 가지 이름과 줄인 해시는 거부된다
    module: batch-settlement
    request_file: requests/b1.txt
    start: "띄우는 방법 (사람이 읽는 글)"
    host_commands: false
    host_ports: []
    event_tag: event-api
    fault: {SAMPLES_FAULTS: "<값>"}   # 없으면 null
    classes: ["batch-settlement/target/classes"]
    patches: []                       # 선택. 출발점 사본에 더하는 fixtures/patches/ 아래의 파일 이름 (Task 1에서 더한 항목)
    confirmed_by_user: false          # 사용자가 확정한 뒤에만 true
```

- [ ] **Step 1: 출발점 사본 스크립트를 쓰고 `bbtg-batch-messaging-samples`의 커밋 `0196882`를 받는다.** 전체 해시를 `git rev-parse`로 얻어 표에 적는다. 사본에는 에이전트의 흔적(`.bbtg/`, 기존 블랙박스 테스트)이 없어야 한다. 있으면 스크립트가 지운 사본을 만든다.
- [ ] **Step 2: B1(`batch-settlement`, API 호출)을 손으로 띄운다.** 샌드박스 컨테이너 안에서 Postgres와 대상을 띄우고, 잡을 기동하는 API를 한 번 불러 DB의 변화를 조회로 확인한다. 띄운 명령과 확인한 조회를 `docs/checks/event-targets.md`에 적는다.
- [ ] **Step 3: 결함 값이 닿는지 본다.** `SAMPLES_FAULTS`를 준 채로 같은 일을 해 DB의 결과가 달라지는 값을 하나 고른다. 달라지지 않으면 그 사실을 적는다.
- [ ] **Step 4: B3(같은 모듈을 jar로 한 번 실행)을 손으로 돌린다.** 웹을 끄고 잡을 한 번 돌리고 끝나는 실행 옵션을 찾는다. 안 되면 "대상 없음"으로 적는다.
- [ ] **Step 5: B2(`kafka-order`, compose)를 호스트에서 띄운다.** `docker compose -p bbtg-check-<값> up -d`로 띄우고, 메시지 하나를 보내 DB의 변화를 확인하고, `down -v --remove-orphans`로 내린 뒤 그 프로젝트 이름의 컨테이너, 네트워크, 볼륨이 0인지 확인한다. 쓰는 호스트 포트를 표에 적는다. 결함 값이 compose의 대상까지 닿는지도 본다(REQ-086을 둘지 정하는 근거).
- [ ] **Step 6: pjacoco 3.0을 돌려 본다.** B1의 대상에 `dev.testseam.pjacoco:pjacoco-agent:3.0.0`을 붙이고, `pjacoco-testkit-junit5`로 테스트 둘을 병렬로 돌려 결과 파일의 이름을 본다. 매개변수가 있는 테스트 하나도 넣어 파일이 호출마다 나오는지 메서드마다 나오는지 본다. REQ-090의 이름(`<클래스 전체 이름>#<메서드>.exec`)과 다르면 멈추고 요구사항명세를 먼저 고친다. 이름만 다른 것이 아니라 케이스별 파일을 아예 내지 못하면(설정으로도 안 되면) 고치지 않고 멈춰 사용자에게 묻는다. pjacoco는 사용자가 지정한 도구다.
- [ ] **Step 7: Mountebank의 TCP 대역을 돌려 본다.** `bbyars/mountebank` 이미지로 TCP imposter 하나를 만들고 `nc`로 바이트를 보내 응답을 확인한다. 시험 대상에 TCP 통신이 없으면 "대상 없음, 도구만 확인"으로 적는다.
- [ ] **Step 8: 빈 두 칸(B4 시간 이벤트, B5 Spring Boot가 아닌 대상)의 후보를 읽고 제안을 적는다.** 설계 5절의 후보(`spring-batch-samples`, `batch-settlement`에 스케줄러 패치)를 실제로 읽어, 뜨는지와 DB 변화를 확인한다. 못 찾으면 "미루거나 뺀다"를 제안으로 적는다.
- [ ] **Step 9: 요청문 b1~b5를 쓴다.** 검증할 동작만 말하고 이벤트를 어떻게 일으킬지는 말하지 않는다.
- [ ] **Step 10: 남은 것 확인.** 이 task가 띄운 컨테이너, 네트워크, 볼륨, 프로세스가 0인지 확인해 문서에 적는다.
- [ ] **Step 11: 커밋하고 결과를 사용자에게 보여 대상을 확정받는다.** 확정된 항목만 `confirmed_by_user: true`로 고친다. B4, B5를 미루면 요구사항명세의 우선순위와 매트릭스를 고친다.

```bash
git add tests/judgement/fixtures docs/checks/event-targets.md
git commit -m "test: event targets checked by hand and written to the targets table"
```

---

### Task 2: 기존 요구사항과 테스트를 새 기본값에 맞춘다

**REQ-IDs:** 없음 (기존 REQ-001, REQ-003, REQ-013~REQ-015의 문장을 요구사항명세의 "기존 요구사항의 변경" 표대로 고친다. 외부에서 보이는 행위는 이 task에서 바뀌지 않는다)

**Files:**
- Modify: `docs/superpowers/requirements/2026-12-20-agentic-blackbox-requirements.md` (REQ-001, REQ-003, REQ-013~015, "알려진 공백"의 `agent.module_exposure` 줄)
- Modify: `docs/superpowers/specs/2026-12-20-agentic-blackbox-design.md` (4.5의 기본값 줄, 새 설계를 가리키는 줄)
- Modify: `tests/harness/test_exposure.py`, `tests/harness/test_claude_adapter.py`, 그 밖에 기본값이 `delegate`임을 전제한 테스트
- Modify: `tests/harness/conftest.py` (`project_root`가 `BBTG_SANDBOX_IMAGE`가 있으면 정책의 `execution.image`를 그 값으로 바꾼다)

- [ ] **Step 1: 기준선을 잰다.** `uv run pytest tests/harness -q`가 모두 통과하는지 본다(커밋되지 않은 모듈 초안은 임시 사본 저장소를 쓰는 테스트에 영향이 없다. 영향이 있으면 그 테스트 이름을 적는다).
- [ ] **Step 2: `delegate`의 행위를 보는 테스트가 `delegate`를 명시하게 고친다.** 찾는 방법: `policy/policy.yaml`의 `agent.module_exposure`를 임시로 `native_skill`로 바꾸고 `uv run pytest tests/harness -q`를 돌려 깨지는 테스트를 모은다. 리뷰어가 든 둘(`test_claude_command_isolated_from_global_config`, `test_other_modes_keep_the_runtime_closed`)이 들어 있어야 한다. 각 테스트에 `write_policy(project_root, agent={"module_exposure": "delegate"})`를 넣는다. 기본값 자체를 단언하는 `test_default_is_delegate_and_unchanged`는 Task 3에서 고친다. 정책 파일은 되돌린다.
- [ ] **Step 3: 기존 요구사항명세와 기존 설계의 문장을 고친다.**
- [ ] **Step 4: `uv run pytest tests/harness -q`가 통과하는지 확인하고 커밋한다.**

```bash
git commit -am "test: tests that rely on delegate exposure say so; earlier requirements reworded"
```

---

### Task 3: 정책의 평가 항목과 모듈을 주는 방식의 기본값

**REQ-IDs:** REQ-076, REQ-077, REQ-078

**Files:**
- Modify: `harness/policy.py`, `harness/context.py`, `harness/entry.py`, `harness/runtime/base.py`, `harness/runtime/fake.py`, `harness/runtime/claude_cli.py`, `policy/policy.yaml`
- Test: `tests/harness/test_policy.py`, `tests/harness/test_exposure.py`

**Interfaces:**
- Produces:
  - `Policy.evaluation_before_commit: str = "full"`, `Policy.evaluation_repeats: int = 2`. `load_policy`는 `before_commit`이 `("full", "format")` 밖이거나 `repeats`가 1보다 작은 정수(또는 정수가 아님)면 `ValueError`.
  - `Policy.summary()`에 한 줄: `커밋 전 평가 (evaluation, 이벤트 기반 동작 테스트에만 해당한다): before_commit=full, repeats=2`
  - `Policy.module_exposure`의 기본값과 `load_policy`의 기본값이 `"native_skill"`.
  - `Runtime` 프로토콜에 `supports_native_skills: bool`. `ClaudeCliRuntime.supports_native_skills = True`. `FakeRuntime(scripts, notifier=None, costs=None, supports_native_skills=False)`.
  - `harness.context.effective_exposure(policy_value: str, runtime) -> str`: `policy_value`가 `native_skill`이고 `getattr(runtime, "supports_native_skills", False)`가 거짓이면 `"delegate"`, 아니면 `policy_value`.
  - 실행 기록(`.bbtg/runs/<run-id>.json`)에 `"module_exposure": {"policy": "<정책의 값>", "used": "<실제로 쓴 방식>"}`. 처음 쓰는 기록과 끝에 쓰는 기록 모두에 넣는다.

- [ ] **Step 1: 수용 테스트를 쓴다.** `test_req076_evaluation_policy`, `test_req077_default_is_native_skill`, `test_req078_fallback_without_skill_support`. 요구사항명세의 수용기준마다 한 단언이다. REQ-078의 첫 경우는 다음을 단언한다.

```python
runtime = fake_runtime([lambda tools, message: "done"])            # supports_native_skills=False
record = run(make_ctx(), runtime)
assert "# 하위 행위 모듈" in runtime.messages[0] and "- sample-module: 시험용 모듈" in runtime.messages[0]
assert record["module_exposure"] == {"policy": "native_skill", "used": "delegate"}
```

  둘째 경우는 `fake_runtime([...], supports_native_skills=True)`로 `"스킬은 런타임의 스킬 기능으로 주어져 있다"`가 첫 메시지에 있고, `project_root`의 `agent/main.md`에 `## 하위 행위 모듈과 위임` 절과 `agent/context/modules-native-skill.md`를 두어 조립된 시스템 프롬프트에 `## 스킬과 위임`이 있는지 본다. 셋째 경우는 `ClaudeCliSession._argv`에 `--plugin-dir`이 있는지 본다.
- [ ] **Step 2: 실패를 확인한다.** `uv run pytest tests/harness/test_policy.py tests/harness/test_exposure.py -q`
- [ ] **Step 3: 구현한다.** `entry.run`은 정책을 읽은 뒤 `dataclasses.replace(policy, module_exposure=effective_exposure(policy.module_exposure, runtime))`를 `build_system_prompt`와 `build_first_message`에 준다. `test_default_is_delegate_and_unchanged`를 새 기본값의 테스트로 바꾼다. `policy/policy.yaml`에 `evaluation` 항목을 더하고 `agent.module_exposure`를 `native_skill`로, 주석의 "(기본)"을 옮긴다.
- [ ] **Step 4: `uv run pytest tests/harness -q` 통과를 확인하고 매트릭스를 고쳐 커밋한다.**

```bash
git commit -am "feat: evaluation policy, native_skill default, fallback for runtimes without skills"
```

---

### Task 4: 평가 도구의 뼈대 — 명령, 파일 고르기, 규칙 설정, 규칙 목록

**REQ-IDs:** REQ-094, REQ-096 (REQ-062의 "테스트 파일 0개"와 REQ-068의 JSON 틀도 여기서 시작하고 Task 7에서 닫는다)

**Files:**
- Create: `evaluator/{__init__,cli,selection,java_source,findings,config,output}.py`, `evaluator/rules/config.yaml`
- Modify: `pyproject.toml` (의존성 `tree-sitter>=0.27`, `tree-sitter-java>=0.23`. Semgrep은 넣지 않는다. `mcp`의 판이 harness와 충돌한다(설계 4.2). `[project.scripts]`에 `bbtg-eval = "evaluator.cli:main"`. wheel의 `packages`에 `evaluator`. `evaluator/rules/**`가 wheel에 들어가게 한다)
- Create: `tests/evaluator/__init__.py`, `tests/evaluator/conftest.py`, `tests/evaluator/test_rules_config.py`, `tests/evaluator/test_output.py`, `tests/evaluator/test_in_sandbox.py`, `tests/evaluator/test_selection.py`

**Interfaces:**
- Produces:
  - `evaluator.cli.main(argv: list[str] | None = None) -> int`. 인자와 종료 코드는 요구사항명세의 명령 계약 그대로다.
  - `evaluator.findings.Finding(rule: str, level: str, file: str, line: int, message: str, anchor: tuple[int, int] | None = None)`. `level`은 `"block"` 또는 `"warn"`. `file`은 작업 폴더 기준 상대 경로. `anchor`는 선언에 대한 지적일 때 (선언의 첫 애너테이션 줄, 선언 줄)이다.
  - `evaluator.config.RuleConfig`: `level_of(rule_id: str) -> str`(`"block"|"warn"|"off"`, 설정에 없는 규칙은 `"block"`), `options(rule_id: str) -> dict`. `load_config(rules_dir: Path) -> RuleConfig`는 모르는 수준, 모르는 방식, 0~100 밖의 기준값, 어느 규칙에도 맞지 않는 식별자에 `ConfigError`.
  - `evaluator.config.list_rules(rules_dir: Path) -> list[RuleInfo(id, kind, level, description)]`. `kind`는 `"pattern"` 또는 `"structure"`. 구조 규칙의 식별자와 설명은 코드의 표에, 패턴 규칙의 것은 `patterns/*.yaml`의 `id`와 `message`에 있다.
  - `evaluator.selection.select(cwd: Path, files: list[str] | None, base: str | None) -> Selection(tests: list[JavaFile], helpers: list[JavaFile])`. 고를 수 없으면 `SelectionError`.
  - `evaluator.java_source.parse_java(path: Path, root: Path) -> JavaFile`. `JavaFile(path, package, imports, types, is_test, text)`. `imports`는 `Import(name, is_static, is_wildcard, line)`. `types`는 `TypeDecl(name, binary_name, line, first_line, superclass, tags, methods)`. `methods`는 `Method(name, line, first_line, annotations, tags, disabled_reason, body, calls)`. `is_test`는 `@Test`, `@ParameterizedTest`, `@RepeatedTest`, `@TestFactory`, `@TestTemplate` 가운데 하나가 달린 메서드가 있으면 참. `binary_name`은 안쪽 클래스를 `바깥$안쪽`으로 적은 전체 이름.
  - `tests/evaluator/conftest.py`: `run_eval(cwd: Path, *args: str) -> EvalRun(code: int, stdout: str, data: dict | None)`. venv의 `bbtg-eval` 실행 파일을 프로세스 밖에서 부르고 `--json`을 임시 파일로 받아 읽는다. `rules_dir(tmp_path, **levels) -> Path`는 기본 규칙 폴더의 사본을 만들어 수준을 덮어쓴다. `coverage_off` 고정 설비는 `coverage-per-test`를 끈 규칙 폴더를 준다. `java(tmp_path, relative, source) -> Path`는 예제 소스를 쓴다.
- 규칙 설정 파일의 형식(이 계획이 정한다):

```yaml
rules:
  out-of-process:      {level: block}
  no-in-process-boot:  {level: block}
  no-fixed-wait:       {level: block}
  db-compare:          {level: block, query_patterns: ['(?i)"\s*(select|with)\b', '\bexecuteQuery\s*\('], assert_patterns: ['\bassert\w*\s*\(', '\bthen\s*\(']}
  parallel-on:         {level: block}
  event-declared:      {level: block}
  no-unexplained-skip: {level: warn}
  coverage-per-test:   {level: block, mode: record, threshold: 80}
```

- JSON의 틀(이 계획이 정한다. 키 이름을 뒤 task들이 그대로 쓴다):

```json
{"verdict": "met|unmet|not_evaluated", "exit_code": 0, "mode": "format|full",
 "environment": {"in_container": false, "docker": true, "skipped_checks": []},
 "files": {"tests": [], "helpers": []},
 "findings": [{"rule": "", "level": "", "file": "", "line": 0, "message": ""}],
 "ignored": 0,
 "events": {"event-api": {"declared": 0, "executed": 0}},
 "runs": [{"index": 1, "kind": "repeat|fault", "run_id": "", "exit_code": 0, "timed_out": false,
           "tests": 0, "skipped": 0, "failed": [], "failed_outside": [], "missing_classes": [],
           "leftovers": {"containers": [], "networks": [], "volumes": [], "processes": [], "unmarked": []},
           "coverage_dir": "", "output_tail": ""}],
 "flaky": [], "set_mismatch": [], "fault": {"ran": false, "reason": "", "failed": []},
 "coverage": {"mode": "record", "threshold": null, "line_pct": null, "cases": {}},
 "problems": []}
```

  테스트의 이름은 어디서나 `<클래스의 binary_name>#<메서드 이름>`이다.

- [ ] **Step 1: 바깥 고리의 수용 테스트를 먼저 쓴다.** `tests/evaluator/test_in_sandbox.py::test_req069_maven_project_in_sandbox`. 예제 프로젝트와 이미지가 아직 없어 실패한다. Task 11까지 빨간 채로 둔다. 건너뛰게 하지 않는다. 그래서 Task 4~10에서 "`tests/evaluator` 통과"는 `uv run pytest tests/evaluator -q --deselect tests/evaluator/test_in_sandbox.py::test_req069_maven_project_in_sandbox`가 통과하고, 뺀 그 테스트는 따로 돌려 실패하는 것을 뜻한다. 빼지 않은 `uv run pytest tests/evaluator -q`의 통과는 Task 11부터 요구한다.
- [ ] **Step 2: 이 task의 수용 테스트를 쓴다.** `test_req094_rules_command`(식별자 8개, 종류, 수준, 설명, 예외 주석의 형식이 출력에 있다. 수준을 바꾼 폴더, 틀린 설정의 종료 코드 2), `test_req096_base_selects_changed_files`(다섯 경우. 임시 git 저장소를 만든다).
- [ ] **Step 3: 리뷰 중점 1의 테스트를 쓴다.** `tests/evaluator/test_selection.py::test_pattern_that_matches_nothing_is_not_evaluated`(종료 코드 2, 출력에 패턴이 있다), `::test_paths_with_spaces_and_korean_are_evaluated`(`src/test/java/주문 배치/OrderIT.java`가 `files.tests`에 있다).
- [ ] **Step 4: 실패를 확인한다.** `uv sync && uv run pytest tests/evaluator -q`
- [ ] **Step 5: 구현한다.** `--base`는 `git diff --name-only --diff-filter=d <base>`(작업 폴더와 견줌)와 `git ls-files --others --exclude-standard`를 합쳐 `.java`만 남기고 경로에 `src/main/`이 든 것을 뺀다. 없는 커밋은 `SelectionError`. `format`과 `full`은 이 task에서 파일을 고르고 설정을 검증한 뒤 지적 없이 JSON의 틀을 낸다(테스트 파일 0개는 2).
- [ ] **Step 6: 통과를 확인하고(바깥 고리의 테스트만 빨갛다) 매트릭스를 고쳐 커밋한다.**

```bash
git add evaluator tests/evaluator pyproject.toml uv.lock
git commit -m "feat: bbtg-eval skeleton with file selection, rule config and the rules command"
```

---

### Task 5: 패턴 규칙, 설정, 예외 주석

**REQ-IDs:** REQ-049, REQ-050, REQ-054, REQ-056, REQ-057, REQ-058, REQ-059

**Files:**
- Create: `evaluator/pattern_rules.py`, `evaluator/rules/patterns/no-in-process-boot.yaml`, `no-fixed-wait.yaml`, `no-unexplained-skip.yaml`
- Modify: `evaluator/findings.py`, `evaluator/cli.py`
- Test: `tests/evaluator/test_format_rules.py`, `tests/evaluator/test_rules_config.py`

**Interfaces:**
- Consumes: `Finding`, `RuleConfig`, `Selection`, `run_eval`, `rules_dir`.
- Produces:
  - `evaluator.pattern_rules.semgrep_command() -> list[str]`. 찾는 순서: 환경 변수 `BBTG_EVAL_SEMGREP`(실행 파일의 경로) → `/opt/semgrep/bin/semgrep`이 있으면 그것 → `uv`가 `PATH`에 있으면 `["uv", "tool", "run", "--quiet", "--from", "semgrep==1.189.0", "semgrep"]` → `PATH`의 `semgrep`. 없으면 `ToolError`. 판은 모듈 상수 `SEMGREP_VERSION = "1.189.0"`이다.
  - `evaluator.pattern_rules.run_patterns(rules_dir: Path, files: list[Path], cwd: Path) -> list[Finding]`. `semgrep scan --config <rules_dir>/patterns --json --quiet --metrics=off --disable-version-check --disable-nosem --no-git-ignore <files>`를 부르고, 환경에 `SEMGREP_SEND_METRICS=off`, `SEMGREP_ENABLE_VERSION_CHECK=0`을 준다. 규칙의 식별자는 Semgrep이 붙인 경로 접두를 뗀 마지막 마디다. Semgrep이 돌지 못하면 `ToolError`(종료 코드 2).
  - `evaluator.findings.apply_ignores(findings: list[Finding], sources: dict[str, str]) -> tuple[list[Finding], int]`. 남은 지적과 예외로 둔 수.
- 예외 주석을 받아들이는 자리(코드와 테스트가 같은 뜻을 쓰도록 여기에 정한다): 주석은 `//\s*bbtg-eval:ignore\s+(\S+)\s+(\S.*)$`에 맞아야 한다(이유가 비면 맞지 않는다). 지적의 줄, 그 바로 윗줄, 그리고 `anchor`가 있으면 `anchor[0] - 1`부터 `anchor[1]`까지의 줄 가운데 하나에 있으면 그 지적을 뺀다. 파일 전체에 대한 지적은 그 파일의 첫 최상위 클래스를 `anchor`로 갖는다.
- 수준의 적용: 수준이 `off`인 규칙의 지적은 버리고, 나머지는 설정의 수준을 `Finding.level`에 넣는다. 형식만 평가의 종료 코드는 차단 지적이 있으면 1, 없으면 0이다.
- 결정적인 출력: `findings`는 (file, line, rule)로 정렬한다. JSON에 실행 시각을 넣지 않는다.

- [ ] **Step 1: 수용 테스트를 쓴다.** `test_req049_no_in_process_boot`(`@SpringBootTest`, `@SpringBatchTest`, `MockMvc` 각각), `test_req050_no_fixed_wait`(`Thread.sleep`, `TimeUnit.SECONDS.sleep`, 지적의 줄 번호), `test_req054_no_unexplained_skip`(`@Disabled`는 경고와 종료 코드 0, `@Disabled("이유")`는 경고 없음), `test_req056_added_pattern_rule_applies`, `test_req057_level_and_switch_from_config`, `test_req058_ignore_needs_a_reason`(여섯 경우), `test_req059_format_verdict_is_deterministic`. REQ-057의 `event-declared`와 `parallel-on` 경우, REQ-058의 `db-compare` 경우는 Task 6의 규칙이 있어야 통과하므로 Task 6까지 빨갛다.
- [ ] **Step 2: 실패를 확인한다.**
- [ ] **Step 3: 규칙 파일과 구현을 쓴다.** `no-unexplained-skip`은 인자가 없거나 빈 문자열인 `@Disabled`다. `no-fixed-wait`은 `Thread.sleep(...)`과 `$X.sleep(...)` 가운데 `TimeUnit`의 것이다.
- [ ] **Step 4: 통과를 확인하고 매트릭스를 고쳐 커밋한다.**

```bash
git commit -am "feat: pattern rules through Semgrep, rule levels from config, reasoned ignores"
```

---

### Task 6: 구조 규칙

**REQ-IDs:** REQ-048, REQ-051, REQ-052, REQ-053, REQ-055

**Files:**
- Create: `evaluator/structure/{__init__,out_of_process,db_compare,parallel_on,event_declared}.py`
- Modify: `evaluator/cli.py`, `evaluator/java_source.py`
- Test: `tests/evaluator/test_format_rules.py`, `tests/evaluator/test_java_source.py`

**Interfaces:**
- Consumes: `Selection`, `JavaFile`, `Finding`, `RuleConfig`.
- Produces: 규칙마다 `check(selection: Selection, cwd: Path, config: RuleConfig, command: str | None) -> list[Finding]`. `evaluator.structure.RULES: dict[str, tuple[str, Callable]]`(식별자 → 설명과 함수). `coverage-per-test`는 Task 10에서 이 표에 설명만 더한다.
- 판정 기준(서명과 테스트만으로 정해지지 않는 것):
  - **`out-of-process`.** 제품 클래스는 작업 폴더 아래 모든 `src/main/java`와 `src/main/kotlin`의 파일에서 경로로 얻는다(패키지는 폴더, 이름은 파일 이름. 제품 코드는 읽지 않는다). 테스트 파일과 도우미 파일 모두에서 ① 제품 클래스의 가져오기(정적 가져오기 포함. 별표 가져오기는 그 패키지의 제품 클래스 이름이 파일에 쓰일 때), ② 파일의 패키지가 제품 패키지와 같고 그 패키지의 제품 클래스 이름이 식별자로 쓰인 것, ③ 주석과 문자열 밖에서 제품 클래스의 전체 이름이 쓰인 것을 지적한다. 줄은 가져오기 줄 또는 처음 쓰인 줄이다.
  - **`db-compare`.** 테스트 파일마다 "닿는 본문"을 모은다. 출발은 그 파일 전체다. 그 본문에서 부른 메서드 이름이 ⓐ 상위 클래스(평가 대상에 있을 때), ⓑ 그 파일이 이름을 쓰는 평가 대상 도우미 클래스에 선언돼 있으면 그 메서드의 본문을 더한다. 이름만으로 잇는다(오버로드는 가리지 않는다). 세 단계까지 되풀이한다. 닿는 본문 안에 설정의 `query_patterns` 가운데 하나와 `assert_patterns` 가운데 하나가 모두 있으면 지킨 것이다. 지적은 파일 전체에 대한 것이다.
  - **`parallel-on`.** 테스트 파일이 속한 모듈은 `pom.xml`, `build.gradle`, `build.gradle.kts` 가운데 하나가 있는 가장 가까운 윗폴더다. 값 셋(`junit.jupiter.execution.parallel.enabled`, `...mode.default`, `...mode.classes.default`)을 아래 순서로 읽어 뒤의 것이 앞의 것을 덮는다: 모듈의 `src/test/resources/junit-platform.properties` → 모듈과 윗폴더의 빌드 파일(`pom.xml`의 `configurationParameters`의 `키 = 값` 줄과 `systemPropertyVariables`의 원소, Gradle의 `systemProperty` 호출) → `--command`의 `-D키=값`. `enabled`가 `true`이고 두 방식 가운데 하나가 `concurrent`이면 켜진 것이다. 지적은 모듈마다 하나이고 그 모듈의 첫 테스트 파일에 단다.
  - **`event-declared`.** 테스트 표시가 달린 메서드마다, 메서드와 그것을 감싼 클래스들의 `@Tag`(`@Tags` 안의 것 포함) 가운데 네 값 중 하나가 문자열 리터럴로 있어야 한다. 지적은 메서드에 대한 것이다(`anchor` 있음).
  - `db-compare`와 `event-declared`는 `selection.tests`에만 적용한다.
- JSON의 `events`: 테스트 메서드마다 그 메서드에 닿는 이벤트 태그별로 `declared`를 센다(Task 7이 `executed`를 채운다).

- [ ] **Step 1: 수용 테스트를 쓴다.** `test_req048_out_of_process`(네 경우), `test_req051_db_compare`(여덟 경우), `test_req052_parallel_on`(일곱 경우. Maven 예제와 Gradle 예제는 `pom.xml`/`build.gradle`과 테스트 파일 하나만 가진 작은 폴더다), `test_req053_event_declared`(세 경우), `test_req055_helpers_exempt_from_test_only_rules`(두 경우). 단위 테스트 하나를 더한다: `tests/evaluator/test_format_rules.py::test_db_compare_follows_overloaded_helpers_by_name`(도우미에 같은 이름의 메서드가 둘이고 하나만 DB를 조회한다. 이름으로 잇기 때문에 지적이 없다. 이 한계를 `bbtg-eval rules`의 설명에 적는다). REQ-068의 셋째 경우(이벤트 종류별 적힌 수 2와 1)도 `tests/evaluator/test_output.py::test_req068_json_and_exit_codes`에 쓴다(나머지 경우는 Task 7).
- [ ] **Step 2: 리뷰 중점 2의 테스트를 쓴다.** `tests/evaluator/test_java_source.py::test_records_and_text_blocks_are_read`(record, sealed 인터페이스, 텍스트 블록, switch 식, `instanceof` 패턴을 쓴 테스트 파일에서 메서드와 태그가 읽힌다. tree-sitter-java 0.23이 이 문법을 읽는지를 이 테스트가 확인한다. 읽지 못하는 문법이 있으면 그 문법을 README의 알려진 한계에 적는다), `::test_syntax_error_does_not_crash`(괄호가 빠진 파일을 넘겨도 `format`이 끝나고 다른 파일의 지적이 나온다), `::test_unreadable_file_is_not_evaluated`(UTF-8이 아닌 바이트의 파일은 종료 코드 2와 파일 이름).
- [ ] **Step 3: 실패를 확인하고 구현한다.**
- [ ] **Step 4: `uv run pytest tests/evaluator -q`에서 Task 5가 남긴 빨간 경우까지 통과하는지 확인하고, 매트릭스를 고쳐 커밋한다.**

```bash
git commit -am "feat: structure rules for product-code use, DB comparison, parallel runs and event tags"
```

---

### Task 7: 유효성 — 반복 실행, 결과 보고서, 결함 실행

**REQ-IDs:** REQ-060, REQ-061, REQ-062, REQ-063, REQ-067, REQ-068

**Files:**
- Create: `evaluator/procgroup.py`, `evaluator/reports.py`, `evaluator/runs.py`, `tests/evaluator/fake_runner.py`
- Modify: `evaluator/cli.py`, `evaluator/output.py`
- Test: `tests/evaluator/test_validity.py`, `tests/evaluator/test_output.py`, `tests/evaluator/test_reports.py`

**Interfaces:**
- Produces:
  - `evaluator.procgroup.run_group(command: str, cwd: Path, env: dict[str, str], timeout_s: float, output_path: Path, login_shell: bool = False) -> GroupResult(exit_code: int | None, timed_out: bool)`. `bash -c`(`login_shell`이면 `bash -lc`)를 새 세션(`start_new_session=True`)으로 띄우고 출력을 `output_path`에 쓴다. 넘으면 묶음에 `SIGTERM`, 10초 뒤에도 살아 있으면 `SIGKILL`. `KeyboardInterrupt`와 `SIGTERM`을 받으면 같은 방식으로 묶음을 끝내고 다시 올린다. 기다리는 시간 10초는 모듈 상수 `GRACE_S`다(테스트가 줄여 쓴다).
  - `evaluator.reports.snapshot(cwd: Path) -> dict[Path, tuple]`와 `evaluator.reports.new_reports(cwd: Path, before: dict) -> list[Path]`. 찾는 곳은 `**/target/surefire-reports/TEST-*.xml`, `**/target/failsafe-reports/TEST-*.xml`, `**/build/test-results/**/TEST-*.xml`이다. 견주는 값은 (수정 시각, inode, 내용의 해시)이고 하나라도 다르면 이번 실행의 것이다.
  - `evaluator.reports.read_cases(paths: list[Path]) -> tuple[list[Case], list[Path]]`. `Case(class_name: str, method: str, status: str)`에서 `method`는 보고서의 이름에서 첫 `(`와 그 뒤, `[`와 그 뒤를 뗀 것이고 `status`는 `passed|failed|error|skipped`다. 같은 메서드의 호출 여럿은 케이스 여럿으로 읽되, 테스트의 이름(`클래스#메서드`)으로 묶어 하나로 센다(하나라도 실패면 실패, 모두 건너뛰었으면 건너뜀). 둘째 값은 읽지 못한 보고서다.
  - `evaluator.runs.evaluate_runs(selection, cwd, command, repeats, timeout_s, faults: dict[str, str], coverage_root: Path | None) -> RunsResult`. 실행마다 `BBTG_EVAL_RUN_ID`와 `COMPOSE_PROJECT_NAME`에 `bbtg-eval-<소문자 16진수 12자>`를 준다. `coverage_root`가 있으면 그 아래 `<run_id>/`를 만들어 `BBTG_EVAL_COVERAGE_DIR`로 준다. 결함 값은 결함 실행에만 준다.
  - `tests/evaluator/fake_runner.py`: `python3 fake_runner.py <plan.json>`. 계획 파일은 실행 차례마다 쓸 보고서의 케이스 목록, 종료 코드, 남길 흔적 파일, 쓸 커버리지 파일, 환경 변수가 있을 때 바뀌는 케이스를 적는다. 몇 번째 실행인지는 계획 파일 옆의 셈 파일로 안다. 받은 환경 변수(`BBTG_EVAL_*`, `COMPOSE_PROJECT_NAME`, 결함 값)를 `env-<차례>.json`에 남긴다. `conftest.py`에 `fake_command(tmp_path, plan: dict) -> str`를 더한다.
- 판정(명령 계약의 순서를 `cli.py` 한 곳에서 정한다): 실행 하나가 "평가 대상 가운데 실행된 것 0개"이면 `not_evaluated`. 종료 코드가 0이 아님, 실패나 오류가 1개 이상(평가 대상 밖의 것은 `failed_outside`), 평가 대상 클래스가 보고서에 없음(`missing_classes`), 반복 사이에 실행된 집합이 다름(`set_mismatch`), 결함 실행에서 실패 0개는 `problems`에 한 줄씩 넣고 `unmet`이다. 한 번이라도 실패한 테스트는 `flaky`에 넣는다(모든 반복에서 실패한 것은 넣지 않는다).
- `events.<태그>.executed`: 소스의 태그를 마지막 정상 반복의 건너뛰지 않은 케이스와 `클래스#메서드`로 맞춰 센다.

- [ ] **Step 1: 수용 테스트를 쓴다.** `test_req060_repeats_and_flaky`(세 경우), `test_req061_test_set_must_match`(세 경우), `test_req062_not_evaluated`(일곱 경우), `test_req063_fault_run`(다섯 경우. 마지막 경우는 `env-*.json`에 결함 변수가 없는 것을 본다), `test_req067_format_only_and_repeat_count`(세 경우), `test_req068_json_and_exit_codes`(네 경우). 모두 `coverage_off`를 쓴다.
- [ ] **Step 2: 리뷰 중점 3과 4의 테스트를 쓴다.** `tests/evaluator/test_reports.py::test_truncated_report_is_reported_not_fatal`(쓰다 만 XML 하나와 온전한 XML 하나: 평가가 끝나고 읽지 못한 보고서가 `problems`에 있다), `tests/evaluator/test_validity.py::test_huge_output_is_kept_on_disk`(200MB를 내는 명령: 평가 도구의 최대 메모리가 100MB를 넘지 않고(`resource.getrusage`로 잰다) `output_tail`이 20,000자를 넘지 않는다).
- [ ] **Step 3: 실패를 확인하고 구현한다.** 실행의 출력 파일은 작업 폴더 아래 `.bbtg-eval/output/<run_id>.log`에 둔다.
- [ ] **Step 4: 통과를 확인하고 매트릭스를 고쳐 커밋한다.**

```bash
git commit -am "feat: repeated runs judged from JUnit reports, flaky and missing tests, fault run"
```

---

### Task 8: 남은 Docker 자원과 시간 초과

**REQ-IDs:** REQ-064, REQ-066

**Files:**
- Create: `evaluator/leftovers.py`
- Modify: `evaluator/runs.py`, `tests/evaluator/conftest.py`
- Test: `tests/evaluator/test_leftovers.py`

**Interfaces:**
- Produces:
  - `evaluator.leftovers.docker_available() -> bool`
  - `evaluator.leftovers.marked(run_id: str) -> dict[str, list[str]]`. 키는 `containers`, `networks`, `volumes`. 라벨 `bbtg-eval-run=<run_id>` 또는 `com.docker.compose.project=<run_id>`인 것(컨테이너는 `docker ps -a`로 멈춘 것까지).
  - `evaluator.leftovers.docker_ids() -> set[tuple[str, str]]`. 실행 전후에 견줘 표식 없이 늘어난 것을 `unmarked`에 넣는다(판정에 쓰지 않는다).
  - Docker를 쓸 수 없으면 `environment.skipped_checks`에 `"docker-leftovers"`를 넣는다.
  - `conftest.py`: `test_label` 고정 설비. 테스트마다 고유한 값을 주고, 끝날 때 라벨 `bbtg-eval-test=<값>`의 컨테이너, 네트워크, 볼륨만 지우고 0인지 단언한다. 가짜 실행 명령은 띄우는 것마다 이 라벨을 함께 단다. 이미지는 `BBTG_SANDBOX_IMAGE`(없으면 `bbtg-sandbox:local`)를 쓴다(새로 받지 않기 위해서다).
- 평가 도구는 남은 것을 지우지 않는다. 보고만 한다.

- [ ] **Step 1: 수용 테스트를 쓴다.** `test_req064_marked_docker_leftovers`(일곱 경우. `@pytest.mark.docker`. "Docker를 쓸 수 없는 환경"은 `PATH`에서 `docker`를 가린 환경으로 `bbtg-eval`을 부른다), `test_req066_timeout_kills_the_group`(자식으로 `sleep 600`을 띄우고 PID를 파일에 적는 명령과 `--timeout 2`: 평가가 끝난 뒤 그 PID가 없다).
- [ ] **Step 2: 리뷰 중점 5의 테스트를 쓴다.** `::test_sigterm_ends_the_command_group`(평가 도구에 `SIGTERM`을 보내면 15초 안에 끝나고 실행 명령의 자식 PID가 없다).
- [ ] **Step 3: 실패를 확인하고 구현한다.**
- [ ] **Step 4: 통과와 누수 0을 확인하고(`docker ps -a --filter label=bbtg-eval-test`가 빈다) 매트릭스를 고쳐 커밋한다.**

```bash
git commit -am "feat: marked Docker leftovers fail the evaluation; timeouts end the whole process group"
```

---

### Task 9: 샌드박스 이미지 — 평가 도구와 지정 도구

**REQ-IDs:** REQ-093

**Files:**
- Modify: `sandbox/Dockerfile`, `README.md`(빌드 명령과 이미지의 내용, 크기), `agent/main.md`(실행 환경 절에 세 도구와 평가 도구의 위치만. 나머지 문장은 Task 14)
- Create: `.dockerignore`, `tests/harness/test_sandbox_tools.py`, `tests/evaluator/fixtures/coverage/`(Task 10이 쓸 고정 예제. 아래 Step 4), `tests/support/__init__.py`, `tests/support/dep_cache.py`(전용 의존성 캐시를 만들고, 이미지 빌드용으로 잠깐 내주는 도구), `tests/harness/test_dep_cache.py`

**Interfaces:**
- Produces: 이미지 안의 위치(메인 선언과 테스트가 같은 값을 쓴다).

| 도구 | 위치와 부르는 방법 | 판 |
|---|---|---|
| 평가 도구 | `/usr/local/bin/bbtg-eval` (`/opt/semgrep`의 Python으로 `/opt/bbtg-eval/evaluator`를 돌리는 래퍼) | 저장소의 것 |
| JaCoCo CLI | `java -jar /opt/jacoco/jacococli.jar` | `org.jacoco:org.jacoco.cli:0.8.12:nodeps` |
| JaCoCo agent | `/opt/jacoco/jacocoagent.jar` | `org.jacoco:org.jacoco.agent:0.8.12:runtime` |
| WireMock | `java -jar /opt/wiremock/wiremock-standalone.jar` | `org.wiremock:wiremock-standalone:3.13.2` |
| Mountebank | `mb` (`/usr/local/bin/mb`) | `@mbtest/mountebank@2.10.0`, Node 22 LTS(20.19 이상. 정확한 판은 Dockerfile의 `ARG NODE_VERSION`에 고정) |

- 빌드: `docker build -f sandbox/Dockerfile -t bbtg-sandbox:batch .` (기준 폴더가 저장소의 뿌리다). `.dockerignore`는 `.git`, `.venv`, `tests/judgement/work`, `.run-state`, `.bbtg-eval`, `docs`, `**/__pycache__`를 뺀다. JAR는 Maven 저장소 주소(`ARG MAVEN_REPO`, 기본 `https://repo.maven.apache.org/maven2`)에서 받고 SHA-1을 Dockerfile의 `ARG`로 고정해 `sha1sum -c`로 확인한다. Central이 막혀 있을 때는 전용 캐시(`tests/judgement/work/cache/deps/image/m2/repository`)를 호스트에서 잠깐 HTTP로 내주고 `--build-arg MAVEN_REPO=http://host.docker.internal:<포트>`로 빌드한다(`tests/support/dep_cache.py`가 그 서버를 띄우고 내리는 명령을 준다). 이미지는 `ENV BBTG_SANDBOX=1`을 둔다(평가 도구가 이 이미지 안에서만 git을 직접 부른다). Mountebank는 `npm install -g --omit=dev`로 넣는다. `/opt/semgrep`의 venv에 `pyyaml`, `tree-sitter`, `tree-sitter-java`를 `uv.lock`과 같은 판으로 넣는다.

- [ ] **Step 1: 수용 테스트를 쓴다.** `tests/harness/test_sandbox_tools.py::test_req093_named_tools_run_in_sandbox`(`@pytest.mark.docker`). `docker run -d --network none --label bbtg-run=<값>`으로 컨테이너를 띄우고 `docker exec`로 다음을 본다: WireMock을 띄워 `/__admin/mappings`에 stub을 넣고 `curl`로 부르면 넣은 본문이 온다. `mb`를 띄워 `POST :2525/imposters`로 TCP imposter(포트 4545, 응답 `pong`)를 만들고 `printf ping | nc -w 2 localhost 4545`가 `pong`이다. `java -jar /opt/jacoco/jacococli.jar execinfo '/fixture/fixture.CaseIT#one.exec'`(Step 4의 고정 예제를 읽기 전용으로 건다)의 출력에 클래스 이름 `fixture/A`가 있다. 조립된 메인 선언의 실행 환경 절에 세 위치가 있다. 끝에 컨테이너가 0이다.
- [ ] **Step 2: 실패를 확인한다.**
- [ ] **Step 3: Dockerfile을 고치고 `bbtg-sandbox:batch`로 빌드한다.** 빌드 전후의 이미지 크기를 재서 README와 설계 문서 4.2에 적는다. `bbtg-sandbox:local`은 건드리지 않는다.
- [ ] **Step 4: 커버리지 고정 예제를 만든다.** `tests/evaluator/fixtures/coverage/build.sh`가 `bbtg-sandbox:batch`의 일회용 컨테이너 안에서 클래스 둘(`fixture.A`, `fixture.B`. `javac`로 만든다)을 JaCoCo agent를 붙여 돌려 `classes/`, `fixture.CaseIT#one.exec`(A만 돎), `fixture.CaseIT#two.exec`(A와 B의 일부), `empty.exec`(실행 기록 없음)를 만든다. 만든 파일을 커밋한다(모두 합쳐 수십 KB). 스크립트의 머리에 합친 줄 커버리지의 값을 주석으로 적는다. Task 10의 테스트가 그 값을 쓴다.
- [ ] **Step 5: `BBTG_SANDBOX_IMAGE=bbtg-sandbox:batch uv run pytest tests/harness/test_sandbox_tools.py -q` 통과를 확인한다.** 이 뒤로 Docker가 필요한 테스트는 모두 이 환경 변수를 주고 돌린다.
- [ ] **Step 6: 매트릭스를 고쳐 커밋한다.**

```bash
git add sandbox/Dockerfile .dockerignore README.md agent/main.md tests/harness/test_sandbox_tools.py tests/evaluator/fixtures/coverage
git commit -m "feat: sandbox image carries bbtg-eval, JaCoCo, WireMock and Mountebank at pinned versions"
```

---

### Task 10: 케이스별 커버리지

**REQ-IDs:** REQ-090, REQ-091

**Files:**
- Create: `evaluator/coverage.py`
- Modify: `evaluator/cli.py`, `evaluator/runs.py`, `evaluator/structure/__init__.py`(규칙 목록에 `coverage-per-test`의 설명)
- Test: `tests/evaluator/test_coverage.py`

**Interfaces:**
- Consumes: `RunsResult`(마지막 정상 반복의 케이스와 그 반복의 커버리지 폴더), `RuleConfig.options("coverage-per-test")`, 고정 예제.
- Produces:
  - `evaluator.coverage.Jacoco.locate() -> Jacoco | None`. 환경 변수 `BBTG_EVAL_JACOCO_CLI`나 `/opt/jacoco/jacococli.jar`가 있고 `java`가 `PATH`에 있으면 직접 부른다. 아니면 `BBTG_SANDBOX_IMAGE`(없으면 `bbtg-sandbox:local`) 이미지가 있을 때 일회용 컨테이너로 부른다. 둘 다 아니면 `None`(종료 코드 2와 이유).
  - `Jacoco.inspect(coverage_dir: Path, exec_names: list[str], classes: list[Path]) -> CoverageData(executions: dict[str, int], line_pct: dict[str, float], merged_line_pct: float | None)`. 컨테이너로 부를 때는 `docker run --rm --label bbtg-eval-tool=<run_id>` 한 번으로 모든 파일을 처리한다(커버리지 폴더와 클래스 폴더는 읽기 전용으로, 결과 폴더만 쓰기로 건다). 실행 기록의 수는 `execinfo`의 클래스 줄 수다. 줄 커버리지는 `report --csv`의 `LINE_MISSED`와 `LINE_COVERED`의 합으로 구한다. 0바이트 파일은 도구를 부르지 않고 실행 기록 0으로 본다.
  - 케이스의 파일: 테스트(`클래스#메서드`)마다 커버리지 폴더에서 `<클래스>#<메서드>.exec`와 `<클래스>#<메서드>[<숫자>].exec`를 모은다. 하나도 없으면 지적이다. 있는 파일 가운데 실행 기록이 0인 것이 있으면 지적이다. 수치는 그 파일들을 합쳐 낸다(pjacoco 3.0은 매개변수가 있는 테스트를 호출마다 따로 낸다. Task 1에서 확인).
  - `evaluator.coverage.check(runs: RunsResult, selection: Selection, config: RuleConfig, classes: list[Path]) -> tuple[list[Finding], dict]`. 지적은 그 케이스의 테스트 메서드에 대한 것이다(`anchor` 있음. 예외 주석이 적용된다). 둘째 값은 JSON의 `coverage`다.
- 규칙이 `off`가 아니고 `full`일 때만 `--coverage-dir`(기본 `.bbtg-eval/coverage`)를 쓴다. `threshold`인데 `--classes`가 없으면 실행 명령을 돌리기 전에 종료 코드 2다. 합친 수치가 기준값에 못 미치면 `coverage-per-test`의 지적 하나를 첫 테스트 파일에 단다(수치와 기준값이 메시지에 있다).

- [ ] **Step 1: 수용 테스트를 쓴다.** `test_req090_coverage_per_test_case`(열세 경우. 가짜 실행 명령이 고정 예제의 `.exec`를 `BBTG_EVAL_COVERAGE_DIR`에 이름을 바꿔 복사한다), `test_req091_record_or_threshold`(열 경우. `@pytest.mark.docker`. "샌드박스 이미지가 없는 경우"는 `BBTG_SANDBOX_IMAGE=bbtg-missing:none`으로 부른다. "컨테이너가 남지 않는다"는 라벨 `bbtg-eval-tool`로 본다).
- [ ] **Step 2: 리뷰 중점 5의 테스트를 쓴다.** `::test_sigterm_during_jacoco_leaves_no_container`(JaCoCo를 컨테이너로 부르는 도중 `SIGTERM`: 라벨 `bbtg-eval-tool`의 컨테이너가 0이다. 컨테이너에 이름을 주고 `finally`에서 `docker rm -f <이름>`).
- [ ] **Step 3: 실패를 확인하고 구현한다.**
- [ ] **Step 4: 통과와 누수 0을 확인하고 매트릭스를 고쳐 커밋한다.**

```bash
git commit -am "feat: per-test coverage files are required; record or threshold mode through the JaCoCo CLI"
```

---

### Task 11: 컨테이너 안 — 남은 프로세스와 실제 Maven 프로젝트

**REQ-IDs:** REQ-065, REQ-069

**Files:**
- Modify: `evaluator/leftovers.py`, `evaluator/runs.py`
- Create: `tests/evaluator/fixtures/maven-example/`
- Test: `tests/evaluator/test_leftovers.py`, `tests/evaluator/test_in_sandbox.py`

**Interfaces:**
- Produces:
  - 컨테이너 안인지는 Task 4가 만든 `evaluator.environment.in_container() -> bool`로 안다(`/.dockerenv`가 있거나 `/proc/1/cgroup`에 `docker`나 `kubepods`가 있으면 참. `--base`의 git도 이것으로 가른다). 결과를 `environment.in_container`에 적는다. 호스트면 `skipped_checks`에 `"process-leftovers"`.
  - `evaluator.leftovers.processes() -> dict[int, tuple[int, str]]`. `/proc/<pid>/stat`에서 (시작 시각, 상태). 실행 전후를 견줘, 전에 없던 (pid, 시작 시각) 가운데 상태가 `Z`가 아니고 평가 도구 자신과 그 조상이 아닌 것을 `leftovers.processes`에 넣는다. 하나라도 있으면 `unmet`이다.
  - `conftest.py`: `sandbox` 고정 설비. `docker run -d --label bbtg-eval-test=<값> -v <tmp 사본>:/work`(전용 캐시 `tests/judgement/work/cache/deps/evaluator/m2`가 있으면 `/root/.m2`에도 붙인다)로 컨테이너를 띄우고 `exec(command) -> (code, output)`를 준다. 끝날 때 그 라벨의 것만 지운다. `tests/evaluator/`의 `fake_runner.py`와 예제를 사본에 넣는다.
- 예제 프로젝트(REQ-069): 모듈 둘의 Maven 프로젝트다. `app/`은 `src/main`에 `main`을 가진 클래스 하나로, 실행되면 H2 파일 DB(`AUTO_SERVER=TRUE`)의 표에 행 하나를 넣고 끝난다. `blackbox-tests/`는 `src/test`만 갖고, 테스트 둘이 `app`의 jar를 `ProcessBuilder`로 띄워 끝나기를 상한을 두고 기다린 뒤 JDBC로 조회해 단언한다(`@Tag("event-process")`, 병렬 실행 켬, 제품 클래스를 가져오지 않음, 테스트마다 다른 DB 파일). 대상 프로세스에 `-javaagent:/opt/jacoco/jacocoagent.jar=destfile=$BBTG_EVAL_COVERAGE_DIR/<클래스>#<메서드>.exec`를 붙인다. 실행 명령은 `mvn -q -B -f pom.xml verify` 하나다. 어기는 사본 둘은 테스트가 파일 하나를 고쳐 만든다(`Thread.sleep` 추가, 기대값 변경). 예제의 의존성과 플러그인의 판은 전용 캐시에 있는 것으로 고정한다(캐시를 만든 뒤 `find`로 확인해 고른다). 그래야 Central에 닿지 않고 돈다.

- [ ] **Step 1: 수용 테스트를 쓴다.** `test_req065_leftover_processes_in_container`(다섯 경우. 컨테이너 안에서 `bbtg-eval full`을 가짜 실행 명령으로 부른다. "호스트에서 도는 평가" 경우만 호스트에서 부른다), `test_req069_maven_project_in_sandbox`(네 경우. "네트워크가 끊긴 컨테이너"는 `--network none`으로 띄운 둘째 컨테이너에서 `format`만 부른다).
- [ ] **Step 2: 실패를 확인하고 구현한다.**
- [ ] **Step 3: `BBTG_SANDBOX_IMAGE=bbtg-sandbox:batch uv run pytest tests/evaluator -q` 전체 통과와 누수 0을 확인한다.** 이미지에 든 평가 도구가 지금의 코드와 같도록 먼저 이미지를 다시 빌드한다.
- [ ] **Step 4: 매트릭스를 고쳐 커밋한다.** 평가 도구 층(REQ-048~069, 090, 091, 094, 096)이 모두 🟢인지 본다.

```bash
git commit -am "feat: leftover processes inside the container; a real Maven project evaluated in the sandbox image"
```

---

### Task 12: 커밋의 최종 확인을 돌릴 곳과 확인용 명령의 기록

**REQ-IDs:** REQ-070, REQ-071, REQ-072, REQ-089

**Files:**
- Modify: `harness/tools/specs.py`, `harness/tools/executor.py`, `harness/records.py`
- Test: `tests/harness/test_commit.py`

**Interfaces:**
- Produces:
  - `request_commit`의 인자에 `where: {"type": "string", "enum": ["container", "host"]}`(선택). 설명에 "where를 host로 주면 확인용 명령을 호스트에서 돌리며, 정책이 호스트 명령을 허용할 때만 된다"를 더한다.
  - `ToolExecutor._tool_request_commit`: 맨 먼저 `where`를 정하고(`args.get("where") or "container"`), `host`인데 `policy.host_commands`가 거짓이면 `_run`의 호스트 거부와 **같은 dict**를 돌려준다. git을 부르기 전이고 `final_check_enabled`와 무관하다. 거부 문장은 `_run`과 함께 쓰는 한 함수(`_host_refusal() -> dict | None`)에서 나온다.
  - `RecordStore.append_commit(agent: AgentRef, verify_command: str, where: str, commit: str) -> str`. `kind`가 `"commit"`인 줄을 판단 기록에 더한다. `_append`를 거치므로 비밀 값은 가려지고 길이는 자르지 않는다. 커밋에 성공한 뒤에 부른다.
  - 도구 호출 기록(`tool_call`)의 인자는 지금처럼 2,000자에서 자른다.

- [ ] **Step 1: 수용 테스트를 쓴다.** `test_req070_final_check_on_host`(확인용 명령 `test "$(uname)" = "$(cat host-uname.txt)"`처럼 호스트에서만 참인 것. 테스트가 호스트의 `uname`을 작업 폴더에 적어 둔다. macOS 호스트와 Linux 컨테이너가 달라야 뜻이 있으므로, 같으면 `/.dockerenv`가 없는 것으로 본다), `test_req071_host_check_refused_when_off`(두 경우. `harness.sandbox.run_on_host`를 감싸 한 번도 불리지 않은 것과 커밋 수가 그대로인 것을 본다), `test_req072_git_stays_in_container`(`run_on_host`로 간 명령 가운데 `git`으로 시작하는 것이 없고, 커밋의 작성자가 `bbtg`다), `test_req089_verify_command_recorded_whole`(네 경우. 3,000자 명령은 `: <2,990자>; true`로 만든다. `run()`이 끝난 뒤 `<workdir>/.bbtg/decisions/<run-id>.jsonl`에서 `kind == "commit"`인 줄을 읽는다).
- [ ] **Step 2: 실패를 확인하고 구현한다.**
- [ ] **Step 3: `uv run pytest tests/harness -q` 통과를 확인하고 매트릭스를 고쳐 커밋한다.**

```bash
git commit -am "feat: request_commit can verify on the host; the verify command is recorded whole"
```

---

### Task 13: 호스트 명령 — 평가 도구 찾기와 시간 초과

**REQ-IDs:** REQ-073, REQ-074

**Files:**
- Modify: `harness/sandbox.py`
- Test: `tests/harness/test_command.py`

**Interfaces:**
- Consumes: `evaluator.procgroup.run_group`.
- Produces: `harness.sandbox.run_on_host(command: str, cwd: Path, timeout_s: int = 600) -> CommandResult`(서명은 그대로). 돌리는 명령은 `export PATH=<도구의 실행 파일 폴더>:"$PATH"; <command>`이고 `bash -lc`로 돈다(로그인 셸이 `PATH`를 다시 짠 뒤에 더해진다). 폴더는 `sysconfig.get_path("scripts")`다. 출력은 임시 파일로 받아 꼬리 `OUTPUT_LIMIT`자를 돌려주고 파일을 지운다. 시간 초과는 `run_group`이 묶음 전체를 끝낸다.

- [ ] **Step 1: 수용 테스트를 쓴다.** `test_req073_host_command_finds_evaluator`(두 경우. 작업 폴더는 `tmp_path`의 사본이다. "로그인 셸이 순서를 바꿔도"는 `HOME`을 임시 폴더로 바꾸고 그 안의 `.bash_profile`이 `PATH=/usr/bin:/bin`으로 덮어쓰게 한 뒤 `command -v bbtg-eval`의 결과가 venv의 것임을 본다), `test_req074_host_timeout_kills_children`(자식 `sleep 600`의 PID를 파일에 적는 명령과 `timeout_s=2`. `evaluator.procgroup.GRACE_S`를 1로 줄인다. `timed_out`이 참이고 그 PID가 없다).
- [ ] **Step 2: 실패를 확인하고 구현한다.**
- [ ] **Step 3: `uv run pytest tests/harness -q` 통과를 확인하고 매트릭스를 고쳐 커밋한다.**

```bash
git commit -am "feat: host commands find bbtg-eval and end their whole process group on timeout"
```

---

### Task 14: 선언 문서 — 두 번째 정의, 새 모듈 둘, 메인 선언

**REQ-IDs:** REQ-075, REQ-092

실제 모듈을 여기서 쓴다. 사용자가 초안을 예시로 본다고 했다(2026-12-22). 초안과의 차이를 따지지 않으며, 기준은 아래 표와 수용 테스트다. 커밋되지 않은 초안은 참고만 하고 본문은 설계 2.1과 4.1, 그리고 Task 1에서 확인한 사실(pjacoco가 내는 파일 이름, Mountebank를 받는 곳)에 맞춰 새로 쓴다.

**Files:**
- Modify: `agent/context/test-definition.md`, `agent/main.md`, `agent/modules/analyze-target/module.md`, `agent/modules/check-tests/module.md`, `agent/modules/run-tests/module.md`
- Create: `agent/modules/write-event-tests/module.md`, `agent/modules/evaluate-tests/module.md`
- Test: `tests/harness/test_entry.py`

**Interfaces:**
- Consumes: `bbtg-eval`의 명령 계약, Task 9의 도구 위치, 정책 요약의 평가 줄.
- Produces: 선언의 내용. 테스트는 아래 글자가 있는지를 본다(문장은 만드는 사람이 쓴다).

| 문서 | 들어 있어야 하는 것 |
|---|---|
| `test-definition.md` | 두 번째 정의의 제목 `이벤트 기반 동작 테스트`, 네 이벤트(시간, API 호출, 프로세스 실행, 비동기 메시지 수신), 프로세스 밖, DB의 실제값과 기대값 비교 |
| `write-event-tests` | `WireMock`, `Mountebank`, `bbyars/mountebank`, `@mbtest/mountebank`, `pjacoco 3.0`, `dev.testseam.pjacoco`, `BBTG_EVAL_COVERAGE_DIR`, 결과 파일의 이름(`#`와 `.exec`), 네 태그(`event-time` 등), 테스트 환경(저장소와 중간 장치, 대역과 stub), 설정을 넣어 곧 동작하게 한다는 규칙 |
| `evaluate-tests` | `bbtg-eval format`, `bbtg-eval full`, `bbtg-eval rules`, 종료 코드 0, 1, 2의 뜻, `bbtg-eval:ignore`, 검증을 약하게 만들지 않는다는 제약 |
| `main.md` | 역할이 "서비스와 배치 애플리케이션의 블랙박스 테스트", 이벤트 기반 동작 테스트를 커밋 전에 평가한다는 제약, 확인용 명령의 규칙이 컨테이너와 호스트로 나뉜 두 문장, "확인용 명령은 테스트를 돌리는 명령이고 평가 도구를 부르는 명령을 쓰지 않는다", 정적 검사 제약의 대상이 "REST Assured를 쓰는 테스트 코드" |
| `check-tests` | `use_when`에 `REST Assured` |
| `run-tests` | 호스트 실행, 한 번 돌고 끝나는 프로세스 |
| `analyze-target` | 받는 이벤트, 띄우는 방법 |

- [ ] **Step 1: 수용 테스트를 쓴다.** `test_req075_event_declarations_delivered`(여섯 경우. 저장소의 실제 `agent/` 폴더를 `project_root`로 삼는 `make_ctx(project_root=REPO_ROOT, policy_path=<임시 정책>)`로 진입점을 돌려 가짜 런타임이 받은 시스템 프롬프트와 첫 메시지를 본다. "어느 모듈도 다른 모듈의 이름을 적지 않는다"는 모든 `module.md`의 본문에 다른 모듈의 `name`이 없는 것으로 본다), `test_req092_named_tools_declared`(세 경우. 셋째는 `preload`).
- [ ] **Step 2: 실패를 확인한다.**
- [ ] **Step 3: 선언을 쓴다.** 번호 매긴 단계를 쓰지 않는다. 프레임워크나 브로커별 사용법, 지정한 도구의 쓰는 법을 적지 않는다. 새 모듈은 기존 모듈의 틀(목표, 받는 것, 돌려주는 것, 제약, 조건과 규칙)을 따른다. 글은 `writing-documentation` 스킬의 규칙으로 쓴다.
- [ ] **Step 4: `uv run pytest tests/harness -q` 통과를 확인한다.** 기존 선언 테스트(`tests/harness/test_modules.py`, `test_skill_contexts.py`)도 통과해야 한다.
- [ ] **Step 5: 매트릭스를 고쳐 커밋한다.**

```bash
git add agent tests/harness/test_entry.py
git commit -m "feat: declarations for event-driven tests, their evaluation, and the named tools"
```

---

### Task 15: 시험 대상 표를 읽는 실행기와 호스트 맥락의 안전 장치

**REQ-IDs:** REQ-088, REQ-095

**Files:**
- Create: `tests/judgement/event_targets.py`, `tests/judgement/event_runner.py`
- Test: `tests/harness/test_event_runner.py`

**Interfaces:**
- Produces:
  - `tests.judgement.event_targets.load_targets(path: Path) -> dict[str, Target]`. `Target(name, req, repo, commit, module, request, start, host_commands, host_ports, event_tag, fault, classes, patches, confirmed_by_user)`. `patches`는 없으면 빈 목록이고, 적힌 파일이 `fixtures/patches/`에 없으면 `TargetError`다. 출발점 사본은 `build_event_baseline.sh <대상 폴더> <저장소> <커밋> [패치...]`로 만든다(Task 1의 스크립트는 한 저장소만 다루므로 저장소를 인자로 받게 고친다. B5는 공개 저장소다). 실행기는 `BBTG_SANDBOX_IMAGE`가 있으면 정책의 이미지를 그 값으로 바꾼다. 빠진 항목, `^[0-9a-f]{40}$`에 맞지 않는 `commit`, 네 태그 밖의 `event_tag`에 `TargetError`(빠진 항목의 이름이 메시지에 있다).
  - `tests.judgement.event_runner.run_event_once(name: str, iteration: int, *, targets_path: Path = TARGETS, runtime=None, prepare=None) -> EventRun(status: str, problems: list[str], workdir: Path | None, base: str | None, record: dict | None)`. `status`는 `ran`, `not_started`, `environment_failure`. 순서: 표에서 항목을 읽는다(없거나 확정되지 않았으면 `TargetError`) → `host_commands`면 `host_ports` 가운데 잡힌 것이 있는지 본다(있으면 `not_started`와 이유) → Docker의 컨테이너(멈춘 것 포함), 네트워크, 볼륨의 목록을 적는다 → 출발점 사본을 만든다(`prepare`가 있으면 그것을 쓴다. 테스트용이다) → `harness.entry.run` → 목록을 다시 적어 늘어난 것을 `problems`에 넣는다.
  - `tests.judgement.event_runner.repeat_event(name: str, runs: int = 3, need: int = 2, resume: bool = False, **kwargs) -> list[dict]`. 순차로 돈다. 실행마다 결과 한 줄을 `tests/judgement/work/results/<맥락>.jsonl`에 쓴다(상태, 합격 여부, 작업 폴더, 출발 커밋, 만든 커밋, 비용). `resume`이면 그 파일의 줄을 그대로 두고 모자란 횟수만 돈다. `passed_runs(name: str) -> list[EventRun]`은 그 파일에서 합격한 실행을 읽어 검증해 돌려준다(Task 16이 쓴다). 호스트 맥락에서 실행 뒤에 늘어난 것이 있으면 그 실행을 불합격으로 적고 남은 실행을 돌리지 않으며(`SeriesStopped`), 아무것도 지우지 않는다. `environment_failure`는 합격 계산에서 빼고 한 번 다시 돌린다.
  - 환경 실패로 적는 조건(실행기가 스스로 가릴 수 있는 것만): 호스트 맥락의 실행이 커밋하지 못했고, 그 실행의 도구 호출 기록 가운데 호스트에서 돈 명령의 출력에 `port is already allocated`나 `address already in use`(대소문자 무시)가 표의 `host_ports` 가운데 한 포트 번호와 함께 있다. 이 조건에 맞지 않는 실패는 보통의 불합격이다. 사용자가 "다른 작업의 것"이라고 확인한 실행(REQ-080)은 사람이 결과 파일의 그 줄을 `environment_failure`로 고친 뒤 `repeat_event(resume=True)`로 모자란 횟수만 다시 돌린다.
  - `tests.judgement.event_runner.grade(run: EventRun, target: Target, fault: bool = False) -> dict`. 판단 기록에서 `kind == "commit"`인 마지막 줄의 `verify_command`와 `where`를 읽는다. 명령에 `bbtg-eval`이 들어 있으면 불합격이다. `where`가 `container`면 새 샌드박스 컨테이너(라벨 `bbtg-run=<grade-값>`, 끝나면 지움)에서, `host`면 호스트에서 `bbtg-eval full --base <base> --command <명령> --repeats 3 --json <파일>`을 돌린다(`fault`면 `--fault`를 더한다). 공통 판정 ①~⑤와 평가의 JSON을 돌려준다.
- 실행기는 시험 대상 표만 읽는다. 대상의 저장소, 커밋, 요청문을 코드에 적지 않는다.

- [ ] **Step 1: 수용 테스트를 쓴다.** `test_req095_targets_come_from_the_table`(네 경우. 넷째는 가짜 런타임과 `prepare`로 임시 git 저장소를 주고, 가짜 런타임이 받은 첫 메시지에 표의 요청문이 있는 것과 작업 폴더의 HEAD가 그 커밋인 것을 본다), `test_req088_host_runner_guards`(세 경우. `@pytest.mark.docker`. 포트는 테스트가 `socket`으로 잡는다. 남기는 컨테이너는 가짜 런타임의 스크립트가 `run_command(where="host")`로 `docker run -d --label bbtg-eval-test=<값>`을 불러 만든다. 실행기가 지우지 않은 것을 확인한 뒤 테스트가 그 라벨로 지운다). 단위 테스트 하나를 더한다: `::test_port_taken_after_the_check_is_an_environment_failure`(가짜 런타임의 첫 실행이 호스트 명령으로 `Bind for 0.0.0.0:<표의 포트> failed: port is already allocated`를 내고 커밋하지 않는다. 그 실행이 `environment_failure`로 적히고, 합격 계산에 들지 않으며, 대신하는 실행이 정확히 한 번 더 돈다).
- [ ] **Step 2: 실패를 확인하고 구현한다.**
- [ ] **Step 3: `uv run pytest tests/harness -q` 통과와 누수 0을 확인하고 매트릭스를 고쳐 커밋한다.** harness 층(REQ-070~078, 088, 089, 092, 093, 095)이 모두 🟢인지 본다.

```bash
git commit -am "test: event-context runner reads the targets table and guards host runs"
```

---

### Task 15b: 대상을 batch-samples에서 가져오고 결함을 정답지의 패치로 넣는다

**REQ-IDs:** REQ-080, REQ-084, REQ-086, REQ-095

사용자 결정(2026-12-23)으로 더한 작업이다. 요구사항명세의 "대상의 출처와 결함"과 REQ-080, REQ-084, REQ-086, REQ-095의 고친 본문이 기준이다. 새 REQ-ID는 만들지 않았다. 번호를 다른 세션과 함께 쓰고 있어 겹칠 수 있고, 바뀐 것이 네 요구사항의 원래 책임(표가 대상을 정한다, 결함을 잡는가, 호스트 맥락의 합격) 안에 있기 때문이다. 출발점 사본이 프로젝트 폴더만 담는 것은 "실행기가 표의 값대로 대상을 만든다"(REQ-095)의 일부로 본다.

**Files:**
- Modify: `tests/judgement/event_targets.py`, `tests/judgement/event_runner.py`, `tests/judgement/fixtures/build_event_baseline.sh`, `tests/judgement/fixtures/event-targets.yaml`, `tests/judgement/fixtures/patches/b4-scheduler.patch`, `tests/judgement/fixtures/requests/b5.txt`, `docs/checks/event-targets.md`, `tests/harness/test_event_runner.py`, 요구사항명세의 매트릭스(REQ-095 행과 Coverage)
- Delete: `tests/judgement/fixtures/patches/b5-build-without-errorprone.patch`

**Interfaces:**
- Consumes: Task 15의 `grade`가 쓰는 새 사본(`fresh_checkout`), 표준 출력으로 받는 평가(`--json -`), REQ-088의 장치(`guarded`), 의존성 캐시의 일회용 사본.
- Produces (Task 15의 Interfaces를 대체한다):
  - `Target`의 `fault` 대신 `fault_env: dict[str, str] | None`, `fault_patch: str | None`. 새 필드 `subdir: str`.
  - `load_answers(path: Path = TARGETS) -> Answers | None`, `Answers(repo: str, commit: str)`.
  - `build_event_baseline.sh <대상 폴더> <저장소> <커밋> <프로젝트 폴더 또는 -> [패치...]`.
  - `grade(run, target, fault=True, *, fetch_answers=None)`: 패치 결함이면 대조 평가와 결함 평가를 각 1회 돌리고 `fault: {"id", "outcome": "caught" | "not_caught" | "not_graded", "failed_tests", "reason", "json"}`을 돌려준다. 환경 변수 결함이면 Task 15의 경로(`--fault`) 그대로다.

- [ ] **Step 1: 수용 테스트를 먼저 쓴다(실패 확인).** `test_req095_targets_come_from_the_table`(커밋된 표가 새 값으로 읽힌다), `test_req095_baseline_holds_only_the_project_folder`(네트워크 없이 로컬 git 저장소로: 다른 폴더의 파일이 작업 폴더에도 git 객체에도 없다), `test_req095_patch_fault_needs_answers`, `test_req084_fault_patch_grade_*`(가짜 정답지로 잡았다, 잡지 못했다, 채점하지 못했다의 각 경우와 정답지·사본의 정리), `test_req080_run_that_names_the_answers_is_refused`.
- [ ] **Step 2: 구현한다.** 표의 `subdir`, `fault`의 두 형태(`env`, `patch`), 맨 위의 `answers`와 그 검증(패치 경로의 첫 폴더는 그 맥락의 `subdir`). 출발점 사본 스크립트의 프로젝트 폴더 인자. 결함 채점(대조 평가 → 패치 적용 → 결함 평가, REQ-088의 잠금 안에서, 정답지는 시작할 때 받아 끝날 때 지운다). B1~B5의 값을 재확인 결과로 바꾸고 `confirmed_by_user: true`로 둔다. 점검 문서에는 결함의 id만 적는다.
- [ ] **Step 3: 확인한다.** `BBTG_SANDBOX_IMAGE=bbtg-sandbox:batch uv run pytest tests/harness -q`가 모두 통과한다. `uv run pytest tests/judgement -q`가 수집된다. 남은 컨테이너, 네트워크, 볼륨, 잠금, 임시 정답지 폴더, 결함 사본이 없다. 정답지의 내용이 이 저장소에 들어오지 않았다. 매트릭스의 REQ-095를 🟢로 되돌리고 Coverage를 다시 센다.

Task 1, 15, 16의 본문에 남은 `SAMPLES_FAULTS`, `bbtg-batch-messaging-samples`, `Target`의 `fault` 필드, `grade`의 결함 경로(`--fault`, 반복 3회), 사본 스크립트의 인자는 이 작업 전의 기록이다. 지금의 값은 시험 대상 표와 위 Interfaces에 있다. Task 16은 B3~B5의 결함 채점도 돌려 측정값으로 보고한다(판정에는 쓰지 않는다).

### Task 16: 판단 층 — 이벤트 맥락 (비용 듦)

**REQ-IDs:** REQ-079, REQ-080, REQ-081, REQ-082, REQ-083, REQ-084, REQ-085, REQ-086

전제: Task 1의 대상이 사용자에게 확정됐다. 미루거나 뺀 맥락의 테스트는 쓰지 않고 요구사항명세를 고친다.

**Files:**
- Create: `tests/judgement/test_event_contexts.py`, `docs/checks/event-contexts.md`

**Interfaces:**
- Consumes: `repeat_event`, `grade`, 시험 대상 표.

- [ ] **Step 1: 수용 테스트를 쓴다.** `test_req079_api_triggered_batch`, `test_req080_message_on_compose`, `test_req081_process_run`, `test_req082_time_event`, `test_req083_non_boot_target`은 `repeat_event(<맥락>)` 뒤에 실행마다 `grade`를 불러 공통 판정 ①~⑤를 보고 3회 중 2회 이상을 단언한다. `test_req084_fault_caught`와 `test_req086_fault_caught_on_compose`는 `event_runner.passed_runs(<맥락>) -> list[EventRun]`으로 합격한 실행을 얻어 `grade(fault=True)`를 부른다(모델 비용 없음). `passed_runs`는 결과 파일(`tests/judgement/work/results/<맥락>.jsonl`)에서 합격한 줄을 읽고, 줄마다 작업 폴더가 있는지, 그 폴더의 출발 커밋이 지금의 시험 대상 표의 커밋과 같은지, 실행이 만든 커밋이 HEAD인지를 확인한다. 맞는 실행이 2개에 못 미치면 에이전트를 돌리지 않고, 먼저 돌려야 할 테스트의 이름을 적어 실패한다. 테스트의 순서에 기대지 않는다. 모두 `pytest.mark.judgement`다.
- [ ] **Step 2: B1을 1회 돌려 사용량을 잰다.** 시작 전에 사용자에게 알리고 승인받는다. `BBTG_JUDGEMENT=1 BBTG_REPEAT=1`로 한 번 돌린 비용과 시간을 재서, 전체(맥락 수 × 3회)의 예상 비용을 사용자에게 알리고 승인받는다.
- [ ] **Step 3: B1, B3, B4, B5를 순차로 돌린다.**
- [ ] **Step 4: B2를 돌린다.** 호스트 명령을 켠 실행이므로 시작 전에 사용자에게 다시 알린다. 다른 작업이 없는 때에 돌린다.
- [ ] **Step 5: 결함 주입 채점(REQ-084, REQ-086)을 돌린다.**
- [ ] **Step 6: REQ-085를 잰다.** 커밋한 실행마다, 커밋 요청 전에 `bbtg-eval`이 종료 코드 0이나 1로 끝난 `run_command` 기록이 있는지 세어 맥락별로 "평가한 실행 수 / 커밋한 실행 수"를 `docs/checks/event-contexts.md`에 적는다.
- [ ] **Step 7: 사람이 읽는 점검표를 맥락마다 1회분 읽어 같은 문서에 적는다.** 기대값이 계약에서 나왔는가, 이벤트를 대상이 실제로 받는 방식으로 일으켰는가, 대역과 설정 주입을 썼는가, 예외 주석의 수.
- [ ] **Step 8: 누수 0을 확인하고(호스트의 컨테이너, 네트워크, 볼륨이 실행 전과 같다) 매트릭스를 고쳐 커밋한다.** 합격 기준에 못 미친 맥락은 🟡로 두고 사용자에게 알린다. 선언을 고쳐 다시 재는 것은 사용자와 정한다.

```bash
git add tests/judgement/test_event_contexts.py docs/checks/event-contexts.md docs/superpowers/requirements
git commit -m "test: event contexts judged on a real runtime; results and measurements recorded"
```

---

### Task 16b: 대상의 결함 때문에 실패하는 테스트의 표시

**REQ-IDs:** REQ-130, REQ-131, REQ-132, REQ-133, REQ-134 (그리고 REQ-083을 다시 잰다)

사용자 결정(2026-12-24)으로 더한 작업이다. 설계 4.6과 요구사항명세의 "알려진 결함의 표시"가 기준이다.

**Files:**
- Create: `evaluator/structure/known_defect.py`(규칙 `known-defect-reason`과 표시한 테스트를 알아내는 함수), `tests/evaluator/test_known_defect.py`
- Modify: `evaluator/rules/config.yaml`, `evaluator/structure/__init__.py`, `evaluator/reports.py`(호출별 통과와 실패, failure와 error의 구분), `evaluator/runs.py`, `evaluator/findings.py`(이 규칙의 지적은 예외 주석으로 없애지 못함), `evaluator/output.py`, `evaluator/cli.py`(요약과 `rules`), `tests/evaluator/test_rules_config.py`(규칙 목록), `tests/evaluator/test_in_sandbox.py`와 `tests/evaluator/fixtures/maven-example/`(실제 Maven 프로젝트의 경우), `agent/context/test-definition.md`, `agent/modules/write-event-tests/module.md`, `agent/modules/evaluate-tests/module.md`, `agent/main.md`(기대가 맞고 대상이 틀린 경우의 문장 곁에 한 문장), `tests/harness/test_entry.py`, `tests/judgement/event_targets.py`, `tests/judgement/event_runner.py`, `tests/judgement/fixtures/event-targets.yaml`(b5만 `known_defects: allowed`. 2026-12-25에 b1, b3, b4도), `tests/harness/test_event_runner.py`(판정의 부분 집합을 단언하는 곳 포함), `tests/judgement/test_event_contexts.py`의 `COMMON_VERDICT_PARTS`, `tests/harness/test_event_contexts_wiring.py`, 요구사항명세의 매트릭스

**Interfaces:**
- Produces: 결과 JSON의 `known_defects: [{"test": "<클래스>#<메서드>", "reason": "...", "runs": [{"index": 1, "kind": "repeat", "failed": true}, ...]}]`. 실행별 `failed`와 `flaky`는 표시한 테스트를 담지 않는다. `Target.known_defects: "none" | "allowed"`. `grade`의 판정에 `no_unexpected_known_defects`.

- [ ] **Step 1: 수용 테스트를 먼저 쓴다(실패 확인).** 매트릭스에 적힌 이름 그대로다. 평가 도구의 테스트는 `tests/evaluator/fake_runner.py`의 방식으로 결과 보고서를 꾸민다.
- [ ] **Step 2: 평가 도구.** 표시한 테스트를 Java 소스에서 알아낸다(메서드와 클래스의 `@Tag`, 이유 주석). 규칙 `known-defect-reason`. 유효성에서 표시한 테스트의 실패를 떼어 `known_defects`로 보고하고, 통과하거나 건너뛴 표시는 미충족으로 한다. 결함 주입은 표시하지 않은 테스트만 센다. 요약과 `rules`에 나온다.
- [ ] **Step 3: 선언.** 정의, `write-event-tests`, `evaluate-tests`에 REQ-130의 문장을 제약과 규칙으로 넣는다. 방법은 적지 않는다.
- [ ] **Step 4: 판단 층.** 표의 `known_defects`, 판정의 다섯째 부분, 결함 채점이 표시한 테스트를 세지 않는 것.
- [ ] **Step 5: 확인한다.** `uv run pytest tests/evaluator -q`, `BBTG_SANDBOX_IMAGE=bbtg-sandbox:batch uv run pytest tests/harness -q`가 모두 통과한다. 평가 도구가 바뀌었으므로 이미지 `bbtg-sandbox:batch`를 다시 빌드한다. 매트릭스를 고친다.
- [ ] **Step 6: B5를 다시 잰다(비용 듦, 승인됨).** `BBTG_EVENT_FRESH=1`로 3회. 표시한 테스트의 수와 이름, 이유를 `docs/checks/event-contexts.md`에 적는다(측정). B1~B4는 선언에 문장이 더해졌지만 다시 재지 않는다(대상에 결함이 없어 그 문장이 쓰이지 않는다. main과 합친 뒤 다시 잴지와 함께 정한다).

### Task 16c: 원격 main과 합친다 (세 부분)

**REQ-IDs:** REQ-077, REQ-078, REQ-130, REQ-135, REQ-136, REQ-137 (그리고 main의 REQ-003, REQ-103, REQ-107, REQ-108, REQ-109와 맞춘다)

사용자 결정(2026-12-24)과 합치기 전 분석(`.superpowers/sdd/2026-12-22-batch-blackbox/merge-main-analysis.md`)이 기준이다. 요구사항명세의 "main과 합치면서 정한 것"을 따른다. 세 부분으로 나눠 부분마다 리뷰한다.

- [ ] **16c-1 합치기와 이름 맞추기.** `origin/main`(8c6c974)을 합친다. 충돌 17개를 분석의 2.1대로 푼다. 이 브랜치의 파일을 main의 이름에 맞춘다(스킬, `skill_exposure`, `harness/skills.py`). 두 선언을 `skills/write-event-tests/SKILL.md`, `skills/evaluate-tests/SKILL.md`로 옮긴다. 기본값은 main의 것이다(REQ-077). main의 문맥 파일(판단만 하는 메인, 작업 세션)에 이벤트 기반 동작 테스트의 내용을 넣는다. 무료 테스트 전체가 통과한다.
- [ ] **16c-2 결함의 규칙을 하나로.** main의 "따로 둔다"를 "표시하고 함께 돌린다"로 바꾼다(REQ-130). 허가의 조건을 지우고 결함은 항상 보고한다. manifest의 목록은 `known_defects`다. main의 REQ-108, REQ-109의 본문과 그 테스트, 판단 층의 결함 규칙을 맞춘다.
- [ ] **16c-3 호스트 확인과 평가의 세션.** 판단만 하는 메인의 호스트 확인(REQ-136), 호스트의 깨끗한 사본(REQ-135), 커밋 기록에 확인이 돈 곳과 깨끗한 실행의 결과, `evaluate-tests`의 `own-session`(REQ-137), 이벤트 맥락의 실행기가 합친 뒤의 기본값으로 도는 것.
- [ ] **확인.** 합친 Dockerfile로 이미지 `bbtg-sandbox:batch`를 다시 빌드한다. `tests/evaluator`와 `tests/harness` 전체가 통과하고 남은 컨테이너가 없다. 매트릭스를 고친다.
- [ ] **다시 잰다(비용 듦, 승인됨).** B1~B5를 3회씩 새로, 결함 채점, 그다음 Task 17.

### Task 17: 기존 맥락의 회귀 (비용 듦)

**REQ-IDs:** REQ-087

- [ ] **Step 1: 범위와 예상 비용을 사용자에게 알리고 승인받는다.** 맥락 10개 × 5회다. 앞선 측정의 실행당 비용을 `tests/judgement/work/results/`와 기존 문서에서 읽어 예상한다.
- [ ] **Step 2: 돌린다.** `BBTG_JUDGEMENT=1 BBTG_SANDBOX_IMAGE=bbtg-sandbox:batch uv run pytest tests/judgement/test_contexts.py tests/judgement/test_stability.py -q -s`. 순차다. 판단 층의 정책 파일이 이미지 이름을 `BBTG_SANDBOX_IMAGE`에서 읽도록 `tests/judgement/runner.py`의 `_policy_file`을 고친다(다른 행위는 그대로다).
- [ ] **Step 3: 재서 보고만 하는 것을 센다.** 이 실행들 가운데 `bbtg-eval`을 부른 실행의 수를 `docs/checks/event-contexts.md`에 적는다.
- [ ] **Step 4: 매트릭스를 고쳐 커밋한다.** 기준에 못 미치면 🟡로 두고 사용자에게 알린다.

---

### Task 18: 마무리 — 문서 동기화, 회귀, 리뷰

**REQ-IDs:** 없음 (완료의 정의를 확인한다)

- [ ] **Step 1: 문서를 맞춘다.** `README.md`(평가 도구의 쓰는 법: `uv run bbtg-eval ...`, 정책의 `evaluation`과 `execution.host_commands`의 넓어진 뜻, 지금의 기본값(메인은 판단만 하는 `judge_only`, 스킬은 `delegate`. 이 계획을 쓸 때는 `native_skill`이었고 2026-12-24에 main의 기본값으로 돌아왔다), 이미지 빌드 명령과 들어 있는 도구, 테스트를 돌리는 명령), 두 설계 문서, 두 요구사항명세. 글은 `writing-documentation` 스킬의 규칙으로 쓴다. README의 명령은 실제로 따라 해 본다.
- [ ] **Step 2: 회귀 전체를 돌린다.** `BBTG_SANDBOX_IMAGE=bbtg-sandbox:batch uv run pytest tests/harness tests/evaluator -q`. 결과를 그대로 적는다. 돌리지 못한 것이 있으면 무엇을 왜 못 돌렸는지 적는다.
- [ ] **Step 3: 누수 검증.** `docker ps -a --filter label=bbtg-run`, `--filter label=bbtg-eval-test`, `--filter label=bbtg-eval-run`, `--filter label=bbtg-eval-tool`이 모두 비고, 같은 라벨의 네트워크와 볼륨도 0이다.
- [ ] **Step 4: 매트릭스를 실제 테스트 결과와 대조한다.** 🟢인 REQ마다 그 이름의 테스트가 통과했는지 본다. Coverage 줄을 고친다.
- [ ] **Step 5: 코드 리뷰.** spec-compliance 리뷰(요구사항명세와 이 계획에 견줌)를 먼저, 그다음 `pr-review-toolkit:code-reviewer`를 돌린다. 지적마다 고치거나 한 줄 이유로 거절한다. 고친 뒤 영향받는 테스트를 다시 돌린다.
- [ ] **Step 6: 문서를 Drive와 Evernote에 다시 올리고, 인계를 `/Users/changjoonbaek/agentic-bbtg-fresh/.remember/remember.md`에 쓴다.** push와 PR은 사용자가 요청할 때 한다. 이미지 `bbtg-sandbox:local`을 새 Dockerfile로 다시 만드는 것도 사용자에게 묻는다.

## 완료의 정의

- 요구사항명세의 추적 매트릭스에서 미루지 않은 대상 요구사항이 모두 🟢이고, 각각이 그 이름의 통과한 테스트와 맞는다. 계획을 쓸 때는 48개(Must 47, 미연기 Should 1)였다. 2026-12-25의 매트릭스에서는 57개(Must 56, 미연기 Should 1)다. Task 1에서 사용자와 정해 미루거나 뺀 맥락(REQ-082, REQ-083, REQ-086이 그럴 수 있다)은 요구사항명세에 그렇게 적고 Coverage 줄의 분모를 고친다.
- 기존 harness 테스트가 모두 통과한다.
- 이 작업의 테스트가 띄운 컨테이너, 네트워크, 볼륨, 프로세스가 남아 있지 않다.
- README, 두 설계 문서, 두 요구사항명세가 바뀐 동작과 맞다.

## 리뷰 기록 (2026-12-22)

두 벤더가 읽었다. GPT(kiro, `gpt-5.6-terra`) 4건, Gemini(agy, `gemini-4-neon-high`) 11건. 둘 다 "조건부 승인"이었다.

| 지적 | 판정 | 반영 |
|---|---|---|
| GPT 1. REQ-069의 테스트를 Task 11까지 빨갛게 두면서 Task 5~10이 "통과"를 요구한다 | 받아들임 | Task 4 Step 1에 그 테스트를 빼고 돌리는 명령과 뜻을 적었다 |
| GPT 2. 확인과 기동 사이에 포트를 빼앗긴 실행을 환경 실패로 적는 방법이 없다 | 받아들임 | Task 15에 조건과 단위 테스트를 더했다. 실행기가 가리지 못하는 경우는 사람이 고쳐 이어 돌린다 |
| GPT 3. 결함 주입 테스트가 앞선 테스트의 순서에 기댄다 | 일부 받아들임 | `passed_runs`가 기록을 읽고 검증한다. 없으면 분명한 말로 실패한다. 모자란 실행을 스스로 돌리지는 않는다(비용이 드는 실행은 승인 뒤에만 돌린다) |
| GPT 4. Drive, Evernote 업로드와 인계 파일이 "worktree 안에서만"과 어긋난다 | 일부 받아들임 | 지우지 않았다. 둘 다 사용자가 따로 정해 둔 것이다. 전역 제약에 예외로 적었다 |
| Gemini 1. `request_commit`에 지금은 `where`가 없다 | 거절 | Task 12가 그 인자를 더하는 작업이고 그렇게 적혀 있다. 주지 않으면 행위가 같아 기존 호출이 깨지지 않는다 |
| Gemini 2. 초안과 최종본의 차이가 적혀 있지 않다 | 일부 받아들임 | 초안은 기준이 아니라고 Task 14에 적었다. 기준은 그 task의 표와 수용 테스트다 |
| Gemini 3. 기본값을 바꾸는 시점 | 거절 | Task 2(테스트가 `delegate`를 명시)가 Task 3(기본값 변경)보다 먼저인 것은 요구사항명세가 정한 순서다. Task 1과 2는 지금의 기본값으로 돈다 |
| Gemini 4. `evaluator/` 모듈 사이의 의존 | 받아들임 | 파일 구조에 의존 방향을 적었다 |
| Gemini 5. 이미지 크기와 `.dockerignore` | 거절 | Task 9에 이미 있다(README와 설계 4.2에 크기를 적고 `.dockerignore`를 만든다) |
| Gemini 6. tree-sitter-java가 새 문법을 읽는지 | 받아들임 | Task 6의 테스트가 record, sealed, 텍스트 블록, switch 식, 패턴을 본다 |
| Gemini 7. pjacoco가 케이스별 파일을 아예 내지 못하는 경우 | 받아들임 | Task 1 Step 6: 멈추고 사용자에게 묻는다 |
| Gemini 8. 오버로드된 도우미 | 받아들임 | Task 6에 단위 테스트를 더하고 한계를 규칙 설명에 적는다 |
| Gemini 9. 대상 48개가 줄 수 있다 | 받아들임 | 완료의 정의 |
| Gemini 10. 승인을 받는 방법 | 일부 받아들임 | 대화로 받고 `BBTG_JUDGEMENT=1`로 막혀 있다고 적었다. 표준 입력으로 묻는 코드는 두지 않는다 |
| Gemini 11. JaCoCo CLI의 확인 | 거절 | Task 9 Step 1의 수용 테스트가 이미지 안에서 `execinfo`를 부른다 |
