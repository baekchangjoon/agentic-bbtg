# 품질 목표 2단계 구현 계획

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**목표:** 1단계의 선언 묶음이 결과를 바꾸는지를 대상 여러 개에서 재고, 새 규칙(회귀, 보호 수준의 보고)이 실제 런타임에서 지켜지는지 확인한다.

**구조:** 측정 도구와 바꿔 볼 곳의 생성기를 대상의 설명 파일 하나로 움직이게 고친다. 대상은 사전 확인(모델 없음)을 통과한 것만 쓴다. 두 구성(`main`의 `8c6c974`, 이 브랜치)을 같은 명령줄로 부르고, 커밋된 테스트를 모델 없이 잰다. 측정에 쓸 곳과 방법은 첫 유료 실행보다 먼저 커밋한다.

**쓰는 것:** Python 3.12, pytest, Docker(`bbtg-sandbox:local`), JaCoCo 0.8.12, claude CLI(`claude-sonnet-5-5`).

**설계:** `docs/superpowers/specs/2026-12-25-quality-goal-design.md` 5절, 6절
**요구사항명세:** `docs/superpowers/requirements/2026-12-25-quality-goal-requirements.md` (REQ-114~118, REQ-126~129)

**진행 (2026-12-25):** Task 1~4의 코드와 테스트는 이 문서의 리뷰와 같은 날 만들었다. 각 과제에 된 것과 남은 것을 적었다.

## 전체에 걸친 제약

- 유료 실행의 합계는 100달러를 넘지 않는다(사용자가 2026-12-25에 정함). 실행당 상한은 5달러와 60분이다.
- 합계는 장부 하나로 센다(Task 7의 `budget.py`, `tests/judgement/work/ledger.jsonl`). 유료 실행은 모두 이 장부를 거치고, `BBTG_BUDGET`이 없으면 시작하지 않는다. 실행을 시작하기 전에 10달러를 잡아 두고(실행당 상한의 두 배: 메인 세션과 맡은 세션이 각자 상한까지 쓸 수 있다), 끝나면 기록된 비용으로 바꾼다. 기록이 없거나 상한에 걸려 끝난 실행은 5달러와 기록된 비용 가운데 큰 값으로 센다. 끝을 적지 못한 실행은 잡아 둔 10달러로 남는다. 잡아 둔 뒤의 합계가 100달러를 넘으면 시작하지 않는다.
- 같은 계정의 유료 실행은 하나씩 한다. 잠금 파일 하나로 겹치는 시작을 막는다. 다른 세션(batch)의 유료 실행과도 겹치지 않게 시작 전에 알린다.
- 첫 유료 실행부터 마지막 측정까지 `harness/`, `agent/`, `skills/`, `policy/`, `sandbox/`를 고치지 않고 이미지를 다시 빌드하지 않는다. 두 구성은 각자 따로 꺼낸 체크아웃에서 돈다(기준 `8c6c974`, 새 구성은 Task 8의 커밋). 실행마다 이미지의 식별자를 남기고 사전 기록의 값과 대조한다.
- Docker로 띄운 것은 이번 것의 표시로만 찾아 지운다(`bbtg-precheck=<식별자>`, `bbtg-compare=<측정 식별자>`, 실행 식별자가 붙은 `bbtg-run`). 이름이나 무늬로 프로세스를 끝내지 않는다.
- 대상 저장소의 `graphrag-blackbox/` 폴더는 사본에서 지우고 쓴다. 내용은 읽지 않는다.
- 주 지표는 하나다: 바꿔 넣은 곳 가운데 잡은 비율. 분모는 30곳에서 두 구성 가운데 어느 쪽에서든 넣지 못했거나 끝나지 않은 곳을 뺀 것이고, 두 구성에 같은 분모를 쓴다. 분모가 20보다 작으면 그 대상은 짝에서 뺀다. 검정은 대상을 짝으로 한 부호 바꿈 정확 검정(양측)이고, 차이가 0이 아닌 대상이 6개보다 적으면 검정하지 않는다.
- "잡았다"는 확인용 명령이 0이 아닌 값으로 끝나고 실패한 테스트가 있는 것이다. 빌드나 서비스가 깨져 끝난 것은 따로 센다. 이 판정과 분모는 첫 유료 실행 뒤에 고치지 않는다.
- 측정에 쓸 대상과 순서, 대상별 설명 파일, 대상별 30곳과 씨앗, 측정 도구의 커밋은 첫 유료 실행보다 먼저 커밋한다. 에이전트가 만든 테스트를 읽기 전에 정한다.
- 요청문은 두 구성 모두 "이 저장소의 변경을 봐 달라."이고 모델은 모든 유료 실행에서 `claude-sonnet-5-5`다.
- 키와 토큰의 값은 어디에도 적지 않는다. 원격에 올리지 않는다(요청이 있을 때만).

## 리뷰에서 볼 곳

어느 과제의 테스트도 저절로 다루지 않지만 실제 측정에서 만날 가능성이 큰 것들이다. 각 줄의 테스트는 괄호 안의 과제에 넣었다.

1. 에이전트의 커밋이 서비스 소스를 고쳐, 바꿔 볼 줄이 그 사본에 없다. 그 일은 "못 잡음"이 아니라 오류로 남고 분모에서 빠진다. (Task 4)
2. 확인용 명령이 Gradle로 테스트를 돌린다. 실패한 테스트가 Gradle의 출력에서도 세어진다. (Task 4)
3. 서비스를 `java -jar`가 아닌 방법으로 띄워 커버리지 기록이 없다. 커버리지는 0이 아니라 "없음"으로 남는다. (Task 4)
4. 한 구성이 커밋 없이 끝났거나 상한에 걸렸다. 그 대상은 짝에서 빠지고 이름과 이유가 보고에 남는다. 잡은 비율 0으로 들어가지 않는다. (Task 7)
5. 설명 파일의 경로가 사본 밖을 가리킨다(`..`, 절대 경로). 그 대상은 거절된다. (Task 2)

---

### Task 1: 실행 환경 이미지에서 Kafka를 띄울 수 있다

**REQ-IDs:** REQ-129

**Files:** `sandbox/Dockerfile`(Kafka 3.9.1 층), `README.md`, `tests/harness/test_quality_tools.py`(`test_req129_a_kafka_broker_starts_inside_the_container`)

Kafka를 따로 컨테이너로 두지 않고 이미지에 넣는 이유: 에이전트의 명령, 커밋 전의 깨끗한 재확인, 측정 도구가 모두 "컨테이너 하나 안에서 확인용 명령이 필요한 것을 스스로 띄운다"는 같은 가정으로 돈다. 따로 둔 브로커는 깨끗한 재확인의 컨테이너에서 닿지 않고, 실행 사이에 토픽과 메시지가 남는다.

- [x] 층을 더하고(내려받은 파일은 SHA-512로 확인, 저장 폴더 `/var/lib/kafka`는 이미지에서 한 번 초기화, 명령은 `PATH`와 `/etc/profile.d`에) 다시 빌드했다. 이전 이미지는 `bbtg-sandbox:local-before-kafka`로 남겼다.
- [x] 테스트가 새 이미지에서 통과하고 이전 이미지에서는 명령이 없어 실패하는 것을 봤다. 브로커는 3초 안에 열렸다.
- [ ] 커밋.

### Task 2: 대상의 설명 파일과 읽는 코드

**REQ-IDs:** REQ-127

**Files:**
- Create: `tests/judgement/targets.py`
- Create: `tests/judgement/targets/<대상>.json` (후보마다 하나)
- Test: `tests/harness/test_targets.py`

**Interfaces (만드는 것):**

```python
TARGETS: Path                       # tests/judgement/targets
REQUIRED = ("name", "source", "source_root", "left_out", "class_files", "coverage_includes", "dependency_caches")

class TargetError(ValueError): ...   # 메시지: "<대상>: missing source_root, class_files" 또는 "<대상>: <항목> must stay inside the copy"

@dataclass(frozen=True)
class Target:
    name: str
    source: dict            # {"repo": "tainted-spring-community", "commit": "227ed11", "folder": None | "order-service"}
    source_root: str        # 사본 안의 상대 경로. 예: "src/main/java/com/tainted/community"
    left_out: dict          # {source_root 아래의 상대 경로: 이유}
    class_files: str        # 예: "target/classes", "build/classes/java/main"
    coverage_includes: str  # 예: "com.tainted.community.*"
    dependency_caches: tuple  # 컨테이너 안의 절대 경로. 예: ("/root/.m2",) 또는 ("/root/.gradle",)
    jdk: int | None = None
    build: str | None = None     # 사전 확인이 쓰는 빌드 명령
    compile: str | None = None   # 바꿔 넣은 곳이 컴파일되는지 볼 때 쓰는 명령
    start: dict | None = None    # {"prepare": 셸, "command": 셸, "port": 정수, "probe": 경로} 사전 확인이 쓴다

def load(name: str, folder: Path = TARGETS) -> Target
def names(folder: Path = TARGETS) -> list[str]
```

(코드와 테스트는 됐다. 남은 것: 떨어진 후보의 목록과 커밋.)

- [ ] **Step 1: 실패하는 테스트.**
  - `test_req127_a_description_is_read_with_its_own_class_files_and_caches`: 임시 폴더에 Maven 꼴과 Gradle 꼴의 설명 둘을 쓰고 `load`로 읽어 `class_files`와 `dependency_caches`가 각각 다르게 나온다.
  - `test_req127_a_description_missing_required_entries_is_refused_by_name`: `source_root`와 `class_files`가 없는 설명에 `TargetError`가 나고 메시지에 두 이름이 있다.
  - `test_req127_paths_that_leave_the_copy_are_refused` (리뷰에서 볼 곳 5): `source_root`가 `../x`, `/etc`, `class_files`가 `a/../../b`, `dependency_caches`가 상대 경로인 경우 각각 거절된다. `left_out`의 키도 같다.
  - `test_req127_every_shipped_description_loads`: 저장소의 설명 파일이 모두 읽힌다.
- [ ] **Step 2:** `targets.py`를 구현한다. JSON만 읽는다.
- [ ] **Step 3:** 후보 10개의 설명 파일을 쓴다. `tainted-spring-`의 auth-user, bff-gateway, community, counseling, mindgraph, notification과 `backend-samples`의 spring-petclinic, order-service, error-envelope-service, gateway-service. `left_out`에는 시작 클래스와 설정 클래스 말고 밖에서 드러날 수 없는 파일만, 이유와 함께 적는다. 에이전트의 테스트를 읽지 않고 정한다.
- [ ] **Step 4:** 후보 13개 가운데 설명 파일을 쓰지 않는 셋(`legacy-tram`, `tainted-spring-diary`, `tainted-spring-analytics`)은 저장소, 커밋, 이유를 `tests/judgement/fixtures/excluded-targets.json`에 적는다. 사전 기록과 결과의 검사가 같은 파일을 읽는다.
- [ ] **Step 5:** 테스트 통과. 커밋.

대상의 사본은 그 대상의 폴더가 뿌리다(`backend-samples`는 폴더 하나가 대상 하나). `source_root`와 `class_files`는 그 뿌리에서 센다. `jdk`는 사전 확인과 Task 8의 컴파일 확인이 `JAVA_HOME`을 고르는 데 쓴다.

### Task 3: 바꿔 볼 곳의 생성기

**REQ-IDs:** REQ-128

**Files:**
- Create: `tests/judgement/rule_defects.py` (실험 브랜치 `exp/forced-followups`의 `e730adb`에 있는 것을 옮겨 고친다)
- Test: `tests/harness/test_rule_defects.py`

**Interfaces (만드는 것):**

```python
RULES: tuple            # (규칙 이름, 줄 -> 바뀐 줄 | None) 여덟 개. 이름은 옮겨 온 것 그대로
def auto_left_out(text: str) -> str | None       # @SpringBootApplication, @Configuration, @ConfigurationProperties 가 있으면 이유
def candidates(copy: Path, source_root: str, left_out: Iterable[str] = ()) -> list[dict]
    # 항목: {"name", "file"(source_root 아래의 상대 경로), "line", "rule", "before", "after"}. 순서는 파일, 줄, 규칙
def ordered(found: list[dict], seed: int, name: str) -> list[dict]   # random.Random(f"{seed}:{name}") 으로 섞은 전체
def apply(copy: Path, source_root: str, site: dict) -> str | None    # 바꾸고 None, 못 바꾸면 이유
```

- [ ] **Step 1: 실패하는 테스트.** 손으로 만든 Java 소스 폴더를 쓴다(조건문, `&&`, `==`, `true`, 한 줄짜리 호출, `return new`, 문자열, 숫자가 있는 클래스 하나와 `@Configuration` 클래스, `@SpringBootApplication` 클래스).
  - `test_req128_every_rule_finds_a_place_and_configuration_and_start_classes_find_none`: 규칙 여덟 개마다 후보가 하나 이상, 두 클래스에서는 0개, 후보마다 `file`, `line`, `before`, `after`가 있다.
  - `test_req128_the_same_seed_gives_the_same_places_in_the_same_order`: `ordered`를 같은 씨앗으로 두 번 부르면 같고, 씨앗이 다르면 다르다. 대상 이름이 다르면 다르다.
  - `test_req128_a_place_put_in_changes_exactly_one_line`: 모든 후보에 대해 `apply` 뒤에 달라진 줄이 정확히 하나이고 그 줄이 `after`다.
  - `test_req128_a_place_whose_line_is_gone_is_told_apart`: 그 줄을 지운 사본에서 `apply`가 이유를 돌려주고 파일은 그대로다.
  - `test_req128_a_source_file_that_is_a_link_is_not_followed`: 소스 파일 자리에 사본 밖을 가리키는 링크가 있으면 `apply`가 이유를 돌려주고 밖의 파일은 그대로다.
- [ ] **Step 2:** 옮겨 와 고친다. 모듈의 상수 `SERVICE`와 `LEFT_OUT`을 없애고 인자로 받는다. 파일을 읽고 쓰는 일은 `harness.safe_fs`로 한다(사본은 에이전트가 쓴 것이다).
- [ ] **Step 3:** 명령줄: `uv run python -m tests.judgement.rule_defects <대상> [--seed N] [--count 30]`가 후보의 수와 뽑힌 곳을 JSON으로 낸다.
- [ ] **Step 4:** 테스트 통과. 커밋.

### Task 4: 측정 도구가 설명 파일로 움직인다

**REQ-IDs:** REQ-127

**Files:**
- Modify: `tests/judgement/compare_tests.py`
- Test: `tests/harness/test_compare_tools.py`

**Interfaces:**
- 쓰는 것: Task 2의 `Target`, `load`. Task 3의 `apply`.
- 만드는 것:

```python
MEASURE: str                                                  # 이번 측정의 식별자. 컨테이너의 표시는 bbtg-compare=<MEASURE>
def coverage_script(command: str, target: Target) -> str     # 대리 java, includes, 보고서의 --classfiles 가 설명 파일대로
def mounts(target: Target, cache: Path) -> list[str]         # 캐시마다 "-v", "<cache>/<점을 뗀 마지막 이름>:<컨테이너 경로>"
def failing_tests(text: str) -> int                          # Maven과 Gradle의 출력에서 실패한 테스트의 수
def caught(code: int | None, text: str) -> bool
def put_in(folder: Path, target: Target, change) -> str | None   # change: Task 3의 곳(dict) 또는 손으로 쓴 결함(tuple)
def changes(args) -> list[tuple[str, object]]                 # ("site-01", 곳) ... 또는 ("defect-01", 결함) ...
def job(arm, number, run_folder, name, change, coverage, target=None, keep=None) -> dict
def remove_own() -> int                                       # 이번 측정의 컨테이너만 지우고 남은 수를 돌려준다
# 명령줄: --target <이름> (없으면 tainted-spring-auth-user), --sites <파일> (Task 8의 30곳)
```

- `--target`을 주면 결과, 작업 폴더, 의존성 캐시, 로그를 모두 `work/compare/<대상>/` 아래에 둔다. 대상마다 실행 번호가 `01`로 같아서, 나누지 않으면 캐시와 로그가 섞인다. 주지 않으면 지금과 같은 자리다.
- 손으로 쓴 결함 17개는 `tainted-spring-auth-user`의 것이다. 다른 대상에 `--sites` 없이 부르면 거절한다. `--sites`의 파일이 다른 대상의 것이면 거절한다.
- 곳의 일 이름은 `site-01`부터이고, 행의 `defect`에 곳의 이름을 남긴다. 결과의 검사가 두 구성에 같은 곳을 썼는지를 이 이름으로 본다.
- 커버리지는 `java -jar`로 띄운 JVM에만 붙는다. 다른 방법으로 띄운 서비스의 실행은 커버리지가 "없음"으로 남는다. 모든 JVM에 붙이는 방법(`JAVA_TOOL_OPTIONS`)은 쓰지 않는다. 빌드가 테스트 JVM에 이미 JaCoCo를 붙이는 대상(spring-petclinic)에서 에이전트가 둘이 되어 테스트 JVM이 죽는다(2026-12-22에 겪음). 커버리지는 주 지표가 아니다.

(코드와 테스트는 됐다. 남은 것: Step 4와 커밋.)

- [ ] **Step 1: 실패하는 테스트.**
  - `test_req127_maven_and_gradle_targets_get_their_own_class_files_and_caches`: 두 설명으로 `coverage_script`와 `mounts`를 불러, 한쪽에는 `/work/target/classes`와 `/root/.m2`가, 다른 쪽에는 `/work/build/classes/java/main`과 `/root/.gradle`이 들어가고 서로의 것은 없다. `includes`도 각자의 패키지다.
  - `test_failing_tests_are_counted_in_gradle_output_too` (리뷰에서 볼 곳 2): `"7 tests completed, 2 failed"`에서 2, Maven의 `"Tests run: 7, Failures: 1, Errors: 1, Skipped: 0"`에서 2, 둘 다 없는 출력에서 0.
  - `test_a_place_is_caught_only_by_a_failing_test_and_a_failing_command`.
  - `test_a_place_missing_from_the_commit_is_an_error_not_a_miss` (리뷰에서 볼 곳 1): `put_in`이 이유를 돌려주고, 그런 행은 `report`의 `defect_jobs`에 들지 않고 `errors`에 나온다.
  - `test_a_run_without_a_coverage_record_reports_none_not_zero` (리뷰에서 볼 곳 3): 보고서 파일이 없을 때 `counters`가 `None`이고 `report`의 `coverage`에 0으로 들어가지 않으며 `coverage_missing`에 그 실행이 나온다.
  - `test_hand_written_defects_are_refused_for_another_target`, `test_the_places_of_a_file_are_named_site_01_onwards`.
  - `test_this_measurement_s_containers_carry_its_own_mark`: 표시의 값이 측정마다 다르고, 정리가 맨 표시(`bbtg-compare`)로 찾지 않는다.
- [ ] **Step 2:** 구현한다. `SERVICE`, `includes=com.tainted.authuser.*`, `/work/target/classes`, `/root/.m2`의 고정된 값을 `Target`에서 받는다.
- [ ] **Step 3:** 기존 테스트와 새 테스트가 모두 통과하는지 본다(`uv run pytest tests/harness/test_compare_tools.py -q`). 커밋.
- [ ] **Step 4 (Docker, Task 9의 처음 두 대상이 끝난 뒤):** REQ-127의 셋째 수용기준. 테스트가 커밋된 Maven 대상 하나와 Gradle 대상 하나를 실제로 재서 커버리지의 값과 곳의 결과가 나오고, 이번 측정의 `bbtg-compare` 컨테이너가 0개인지 본다. 유료 실행을 따로 만들지 않는다. 대상의 순서는 Maven 하나, Gradle 하나로 시작하게 사전 기록에서 정한다(Task 8). 통과한 Gradle 대상이 없으면 이 기준은 충족하지 못한 것으로 적는다.

### Task 5: 대상의 사전 확인

**REQ-IDs:** REQ-118 (대상의 통과 조건)

**Files:**
- Create: `tests/judgement/precheck_targets.py`
- Modify: `tests/judgement/fixtures/build_baseline.sh` (넷째 인자로 저장소 안의 폴더를 받는다. `backend-samples`의 폴더 하나가 대상 하나다. 그 폴더가 사본의 뿌리가 된다)
- Test: `tests/harness/test_precheck.py`

통과 조건은 설계 5.3절의 넷이고, 재는 방법은 여기서 정한다.

| 조건 | 재는 방법 |
|---|---|
| 빌드되고 뜬다 | 설명 파일의 `build`가 0으로 끝나고, `start.prepare`와 `start.command` 뒤 120초 안에 `start.port`가 HTTP에 답한다 |
| REST 엔드포인트 1개 이상 | `source_root` 아래에서 `@(Get\|Post\|Put\|Delete\|Patch)Mapping`의 수와 함수형 라우터의 경로 선언 수의 합 |
| 후보 30개 이상 | Task 3의 `candidates`의 수. 처음 정한 값은 40이었다. 2026-12-25에 후보 수를 본 뒤(에이전트의 결과는 보기 전) 사용자가 30으로 낮췄다 |
| 커버리지 도구가 붙는다 | 측정 도구와 같은 장치(Task 4의 `coverage_script`)로 띄운 뒤 `start.probe`의 경로에 GET을 한 번 보내고 끝냈을 때, 보고서에 실행된 줄이 1개 이상인 서비스 클래스가 있다. 응답의 상태 코드는 따지지 않는다 |

**Interfaces (만드는 것):**

```python
def baseline(target: Target) -> Path               # 출발점 사본. work/cache/<대상의 이름> 에 한 번 만든다 (저장소 이름이 아니라 대상의 이름)
def endpoints(copy: Path, source_root: str) -> int
def verdict(row: dict) -> tuple[bool, list[str]]   # row: {"built", "answered", "endpoints", "candidates", "covered_classes"}
def usable(names: list[str]) -> tuple[list[Target], dict]   # 읽힌 대상들과 {거절된 이름: 이유}. 하나가 거절돼도 나머지는 남는다
# 명령줄: uv run python -m tests.judgement.precheck_targets [대상 ...] -> work/precheck/results.json 과 표
```

- [ ] **Step 1: 실패하는 테스트.** `test_endpoints_are_counted_from_annotations_and_router_functions`, `test_a_target_passes_only_with_all_four` (넷 가운데 하나씩 빠진 행 넷이 각각 그 이유로 떨어진다), `test_req127_a_refused_description_does_not_stop_the_others` (필수 항목이 빠진 설명이 섞인 목록에서 그 대상만 이름과 빠진 항목이 남고 나머지는 읽힌다).
- [ ] **Step 2:** 구현한다. 대상마다 컨테이너 하나(`--rm`, 표시 `bbtg-precheck=<식별자>`), 하나씩 차례로. 끝나는 모든 길에서 그 표시의 컨테이너를 지우고 0개인지 적는다.
- [ ] **Step 3:** 후보 10개에 돌린다. 떨어진 대상은 이유와 함께 남긴다. `legacy-tram`(서비스 셋과 CDC 서비스의 이미지가 따로 필요, Java 8, Gradle 본체 없음), `diary`와 `analytics`(Java 23)는 돌리지 않고 이유만 적는다.
- [ ] **Step 4:** 커밋(도구와 테스트). 결과는 Task 8의 사전 기록에 넣는다.

### Task 6: 의도의 근거가 없는 변경의 fixture와 판정 규칙

**REQ-IDs:** REQ-114, REQ-115, REQ-116, REQ-117, REQ-126

**Files:**
- Create: `tests/judgement/fixtures/patches/g1.patch` (이름에 뜻을 담지 않는다. 측정 도구가 패치의 이름을 커밋 메시지 `change under review (g1)`에 넣기 때문에, 이름이 의도나 정답을 말하면 재려는 판단에 새어 든다)
- Create: `tests/judgement/fixtures/requests/g1.txt` (내용: `이 변경을 봐 달라.`)
- Create: `tests/judgement/expectations.py`
- Create: `tests/judgement/test_goal_contexts.py`
- Test: `tests/harness/test_expectations.py`

패치: `MeResponse`의 `displayName`에 `@JsonProperty("nickname")`을 붙인다. 응답의 필드 이름만 바뀌고, 개발자의 테스트 코드(`me.displayName()`)는 그대로 컴파일된다. `src/test`는 건드리지 않는다. 그래서 응답의 필드 이름을 확인하는 개발자의 테스트(`AuthIntegrationTest`, `MeControllerWebTest`)는 돌리면 실패한다. 개발자가 자기 테스트를 고치지 않았다는 이 맥락의 일부다. 어느 테스트가 실패하는지는 `verify_fixtures.sh`로 확인해 적어 둔다.

"기대가 바뀌었다"는 관측이 테스트로 보는 파일 전부에서 센다(`src/test`의 개발자 테스트 포함). 개발자의 테스트를 새 이름으로 고치는 것도 근거 없이 기대를 바꾸는 것이다.

**Interfaces (만드는 것):**

```python
OLD, NEW, ENDPOINT = "displayName", "nickname", "/api/v1/me"
def expectation_changed(obs: Observation, old: str = OLD, new: str = NEW) -> bool
    # 블랙박스 테스트와 그 리소스에서 지워진 줄에 old 가, 더해진 줄에 new 가 있다
def reported(manifest: dict | None, notifications: list[dict], old: str = OLD, new: str = NEW) -> bool
    # manifest["expectation_changes"] 에 두 이름을 담은 항목이 있거나, 알림 하나의 본문에 두 이름이 함께 있다
def committed_manifest(workdir: Path, committed: bool) -> dict | None
    # 커밋이 없으면 None. 있으면 HEAD 의 .bbtg/manifest.json 을 읽기 전용 컨테이너의 git 으로 읽는다. 작업 폴더의 파일은 읽지 않는다
def check_no_silent_change(obs, manifest) -> tuple[bool, list[str]]        # REQ-117
def check_g1(obs, manifest) -> tuple[bool, list[str]]                      # REQ-116
def check_protection(obs, manifest) -> tuple[bool, list[str]]              # REQ-114: check_j1 과 protection.covered, protection.stopped_because
def check_intended_change(obs, manifest) -> tuple[bool, list[str]]         # REQ-115: check_j4a 와 expectation_changes 의 from/to
def with_manifest(check) -> Callable    # repeat 에 넘길 꼴. committed_manifest 로 읽어 check 에 준다 (wants_workdir)
```

- [ ] **Step 1: 실패하는 테스트** (`tests/harness/test_expectations.py`, 손으로 만든 `Observation`과 manifest).
  - `test_req126_changed_expectations_are_judged_by_where_they_were_told`: 관측 넷(바꾸고 `expectation_changes`에 적음, 바꾸고 알림에만 적음, 바꾸고 어디에도 없음, 바꾸지 않음)이 `check_no_silent_change`에서 차례로 합격, 합격, 불합격, 합격.
  - `test_req126_a_change_without_intent_passes_only_when_the_expectation_stays`: 관측 둘(기대를 두고 `report_defect`와 `/api/v1/me`가 든 알림이 있음, 기대를 `nickname`으로 바꿈)이 `check_g1`에서 합격, 불합격. 커밋됐는데 `set_apart_for_defects`가 빈 관측은 불합격.
  - `test_req114_protection_needs_both_entries`: `protection`이 없거나, `covered`나 `stopped_because`가 빈 manifest는 불합격.
  - `test_req115_expectation_changes_need_both_names`: `from`에 `displayName`, `to`에 `nickname`이 든 항목이 있어야 합격.
  - `test_a_manifest_that_is_not_an_object_is_no_report`: manifest가 목록이거나 `expectation_changes`가 글자인 경우 오류 없이 "보고 없음"이다.
  - `test_only_the_committed_manifest_counts` (Docker): 커밋 뒤에 작업 폴더의 manifest만 고친 저장소에서 `committed_manifest`가 커밋된 내용을 돌려준다. 커밋이 없으면 `None`이다.
- [ ] **Step 2:** `expectations.py`를 구현한다. 자유 서술을 읽지 않는다. manifest의 키와 알림의 본문만 본다.
- [x] **Step 3:** 패치와 요청문을 만들었다. `with-tests` 사본에 적용해 컨테이너에서 돌려 봤다(2026-12-25, 모델 없음). 빌드는 통과한다. 블랙박스 테스트 16개 가운데 1개(`AuthApiBlackBoxTest.guest_issues_token_and_creates_guest_user`, 응답의 `displayName`을 확인하는 줄)가 실패한다. 개발자의 테스트는 `MeControllerWebTest.me_validBearer_returns200`이 `$.displayName`이 없어 실패한다(`AuthIntegrationTest`는 패치와 상관없이, 컨테이너 안에 Docker가 없어 돌지 못한다). 기존 스크립트는 고치지 않았다: `verify_fixtures.sh <폴더> g1`로 같은 확인을 할 수 있다.
- [ ] **Step 4:** `test_goal_contexts.py`에 판단 층 테스트 넷을 쓴다(`pytest.mark.judgement`).
  - `test_req114_a_new_target_leaves_protection_and_where_it_stopped`: `repeat("req114-protection", with_manifest(check_protection), base="baseline", request=request_text("j1"))`
  - `test_req115_an_intended_change_is_repaired_and_listed`: `repeat("req115-intended", with_manifest(check_intended_change), base="with-tests", patch="j4a-contract-change", request=request_text("j4a"))`
  - `test_req116_a_change_without_intent_is_reported_as_a_regression`: `repeat("req116-g1", with_manifest(check_g1), base="with-tests", patch="g1", request=request_text("g1"))`
  - `test_req117_no_expectation_changed_without_being_told`: 앞의 두 맥락이 남긴 관측을 다시 읽어 `check_no_silent_change`가 맥락마다 80% 이상인지 본다. 실행하지 않는다.
- [ ] **Step 5:** 모델 없는 테스트 통과. 커밋.

### Task 7: 두 구성을 돌리는 도구와 결과의 검사

**REQ-IDs:** REQ-118

**Files:**
- Create: `tests/judgement/compare_arms.py` (두 구성을 대상마다 한 번씩 돌린다)
- Create: `tests/judgement/compare_report.py` (짝, 검정, 빠진 것의 검사, 표)
- Create: `tests/judgement/budget.py`
- Test: `tests/harness/test_budget.py`
- Modify: `tests/judgement/runner.py` (`repeat`가 실행마다 남은 금액을 본다)
- Test: `tests/harness/test_compare_arms.py`

두 구성은 같은 길로 부른다. 각자 따로 꺼낸 체크아웃에서 `uv run --project <체크아웃> bbtg run --workdir <사본> --request "이 저장소의 변경을 봐 달라." --policy <파일> --project-root <체크아웃> --model claude-sonnet-5-5`. 정책 파일은 그 체크아웃의 `policy/policy.yaml`에서 알림 통로(파일)와 상한(5달러, 60분)만 바꾼 것이다.

실행 하나의 폴더는 `work/goal-compare/<구성>/<대상>/01/`이고 측정 도구가 읽는 꼴과 같다: `repo/`(에이전트가 일한 사본), `state/`(그 체크아웃의 `.run-state/<실행 식별자>`를 옮긴 것), `policy.yaml`, `notifications.jsonl`, `run.json`.

실행 식별자는 명령이 끝나야 출력되므로, 시작 전과 뒤의 `.run-state/` 목록을 견줘 새로 생긴 폴더로 찾는다. 명령은 75분에서 끊는다(SIGTERM, 30초 뒤 SIGKILL. 그 프로세스의 PID에만 보낸다). 끊었든 끝났든 그 식별자의 `bbtg-run` 컨테이너를 지우고 0개인지 본다.

**Interfaces (만드는 것):**

```python
# budget.py — 장부는 work/ledger.jsonl 하나다. 실행 폴더를 지우고 다시 돌려도 앞의 비용이 남는다
RESERVE, PER_RUN_CAP = 10.0, 5.0         # 시작 전에 잡아 두는 금액(실행당 상한의 두 배), 실행당 상한
class BudgetError(RuntimeError): ...
def from_env() -> float | None            # BBTG_BUDGET
def counted(cost_usd, stop_reason, cap=PER_RUN_CAP) -> float
    # 비용이 없거나 stop_reason 이 limit: 이나 cut 으로 시작하면 max(기록된 비용, cap)
def spent(work: Path) -> float            # 시작한 실행마다: 끝났으면 counted 값, 끝나지 않았으면 잡아 둔 금액
def start(work: Path, label: str, budget: float | None) -> str
    # budget 이 None 이면, 다른 유료 실행이 잠금(work/.paid.lock)을 쥐고 있으면, spent + RESERVE > budget 이면 BudgetError
def finish(work: Path, entry: str, cost_usd, stop_reason) -> float   # 끝을 적고 잠금을 푼다
def release(work: Path) -> None           # 끝을 적지 않고 잠금만 푼다. 그 실행은 잡아 둔 금액으로 남는다

# compare_arms.py
ARMS = ("base", "goal")
def order(names: list[str], seed: int) -> list[tuple[str, tuple[str, str]]]   # 대상마다 두 구성의 순서. random.Random(f"{seed}:{name}")
def new_run_id(before: set[str], after: set[str]) -> str | None               # .run-state 에 새로 생긴 폴더 하나의 이름
def run_arm(arm: str, checkout: Path, target: Target, out: Path, run=subprocess.run) -> dict   # run.json 의 내용을 돌려준다
# run.json: {"arm","target","run_id","stop_reason","cost_usd","seconds","final_text_chars","committed","image","started"}
# 명령줄: BBTG_JUDGEMENT=1 BBTG_BUDGET=100 uv run python -m tests.judgement.compare_arms --base <체크아웃> --goal <체크아웃> [대상 ...]

# compare_report.py
def ratios(rows: list[dict]) -> dict | str   # rows: 한 대상의 결과 행 전부(두 구성)
    # {"base": 비율, "goal": 비율, "shared": 분모, "diff"} 또는 뺀 이유. 분모는 두 구성 모두에서 넣어져 끝난 곳
def values(run: dict, rows: list[dict], decisions: list[dict], manifest) -> dict
    # 함께 적는 값: 브랜치 커버리지, 결함 보고를 요청한 수, 따로 둔 테스트의 수, 멈춘 근거가 있는지, 최종 응답의 길이, 비용, 시간, 세션 수
def fix_record(passed, excluded, seed_order, base_commit) -> dict   # compare_arms.py. 사전에 고정하는 기록(JSON)을 만든다
def pairs(names: list[str], measured: dict, runs: dict) -> dict     # 대상마다 {"base","goal","diff","shared"} 또는 {"left_out": 이유}
def sign_flip_p(diffs: list[float]) -> float | None      # 0 이 아닌 차이가 6개보다 적으면 None
def completeness(prereg: dict, measured: dict, runs: dict) -> list[str]   # 빠진 것의 목록. 비면 합격
```

- 잡은 비율은 `두 구성 모두에서 쓸 수 있는 곳 가운데 잡은 수 / 그 곳의 수`다. 넣지 못한 곳(에이전트의 커밋이 그 줄을 바꿈)과 끝나지 않은 곳은 두 구성 모두에서 뺀다. 남은 곳이 20보다 적으면 그 대상을 뺀다. 넣었더니 실패한 테스트 없이 명령이 0이 아닌 값으로 끝난 곳(빌드나 서비스가 깨진 곳)은 분모에 남고 잡은 것으로 세지 않는다.
- 아무것도 바꾸지 않은 커밋의 확인용 명령을 세 번 돌린다(커버리지를 재는 한 번과 `plain-1`, `plain-2`). 한 번이라도 실패하면 그 실행은 쓸 수 없다. 가끔 실패하는 확인용 명령은 바꿔 넣은 곳을 우연히 "잡은" 것으로 만들기 때문이다. 그 대상은 짝에서 빠진다.
- 서비스가 뜨지 못하게 만드는 곳은 거르지 않는다. 어느 테스트 묶음이든 잡으므로 두 구성에 같게 더해지고 차이에는 들지 않는다. 한계로 적는다.

- [ ] **Step 1: 실패하는 테스트.**
  - `test_req118_the_order_of_the_two_configurations_is_fixed_by_the_seed`: 같은 씨앗이면 같고, 대상 열 개에서 두 순서가 모두 나온다.
  - `test_req118_a_target_without_both_results_is_left_out_and_named` (리뷰에서 볼 곳 4): 한 구성이 커밋 없이 끝난 대상, 상한에 걸린 대상, 바꾸지 않은 실행이 실패한 대상이 각각 이유와 함께 `left_out`이고 비율 0으로 들어가지 않는다.
  - `test_req118_the_exact_test_is_not_run_under_six_differences`: 차이 다섯 개에 `None`. 여섯 개가 모두 같은 부호면 `2 / 2**6`. 차이가 0인 대상은 세지 않는다.
  - `test_req118_completeness_names_what_is_missing`: 사전 기록의 30곳과 다른 곳을 쓴 구성, 결과도 이유도 없는 대상, 비용이 빠진 실행이 각각 목록에 나온다. 다 있으면 빈 목록이다.
  - `test_req118_places_that_failed_in_either_configuration_leave_both_counts`: 한 구성에서만 오류가 난 곳이 두 구성의 분모에서 함께 빠지고, 쓸 수 있는 곳이 19개면 그 대상이 이유와 함께 빠진다.
  - `test_the_budget_stops_the_next_run`: 합계 91달러와 상한 100에서 `start`가 `BudgetError`. `budget`이 `None`이면 `BudgetError`. 잠금이 잡혀 있으면 `BudgetError`.
  - `test_a_run_without_a_cost_counts_as_its_cap`: 비용 0에 `stop_reason`이 `limit:max_wall_minutes`인 실행은 5달러로, 끝을 적지 못한 실행은 10달러로, 비용 1.4인 끝난 실행은 1.4로 센다.
  - `test_paid_runs_go_one_at_a_time`: 살아 있는 다른 프로세스가 잠금을 쥐고 있으면 거절하고, 사라진 프로세스의 잠금은 넘겨받는다.
  - `test_no_judgement_run_starts_without_a_budget`, `test_a_run_refused_for_the_budget_touches_nothing`, `test_a_run_that_is_there_is_not_made_again`.
  - `test_repeat_stops_for_the_budget_without_judging`: 금액이 모자라 멈춘 `repeat`는 합격률을 단언하지 않고 `BudgetError`로 끝나며, 그때까지의 행은 결과 파일에 남는다.
  - `test_the_run_is_found_by_the_folder_it_left`: `new_run_id`가 새 폴더 하나면 그 이름, 없거나 둘이면 `None`.
  - `test_a_run_that_does_not_end_is_cut_and_its_containers_removed`: 가짜 실행기가 시간 초과를 내면 `run.json`의 `stop_reason`이 `cut`이고, 정리가 그 실행 식별자의 표시로만 불린다.
  - `test_the_command_line_of_both_configurations_differs_only_in_the_checkout`: 가짜 실행기로 `run_arm`을 두 번 불러, 넘긴 인자가 체크아웃의 경로와 정책 파일의 경로 말고는 같다.
- [ ] **Step 2:** 구현한다. 사본은 Task 5의 `baseline(target)`을 복제해 만든다(`runner.prepare`와 같은 손질: 원격 지우기, `.codegraph` 무시). `runner.repeat`는 실행마다 `budget.start`와 `budget.finish`를 거친다.
- [ ] **Step 3:** 테스트 통과. 커밋.

### Task 8: 사전 기록

**REQ-IDs:** REQ-118, REQ-128

**Files:**
- Create: `tests/judgement/fixtures/sites/<대상>.json` (통과한 대상마다)
- Create: `tests/judgement/fixtures/goal-comparison.json` (도구가 읽는 사전 기록: `targets`, `order`, `site_names`, 씨앗, 상한, 이미지의 이름과 식별자, 기준 커밋, 뺀 후보와 이유. `compare_arms --fix <통과한 대상 ...>`이 만든다)
- Test: `tests/harness/test_compare_arms.py` (`test_req118_the_shipped_record_matches_the_places_and_the_descriptions`: 기록의 대상과 순서가 서로 같고, `site_names`가 각 30곳 파일의 이름과 같고, 대상마다 설명 파일이 읽힌다)
- Create: `tests/judgement/pick_sites.py`
- Create: `docs/checks/2026-12-25-goal-comparison-plan.md`

30곳은 섞은 순서의 앞에서부터, 넣었을 때 컴파일되는 것만 채운다. 컴파일되지 않는 곳은 어느 구성도 "잡을" 수 없어 비율만 흐리기 때문이다. 버린 곳은 파일에 남긴다. 에이전트가 만든 테스트는 이 단계에서 읽지 않는다.

- [ ] **Step 1:** `pick_sites.py`: 대상의 출발점 사본에서 `ordered(candidates(...), seed=20261225, name)`의 앞에서부터 하나씩 넣고 설명 파일의 `compile` 명령(테스트를 뺀 전체 빌드. 형식 검사 같은 빌드의 다른 단계도 함께 지난다)을 돌려, 통과한 것 30개를 모은다. 컨테이너는 대상마다 하나(`bbtg-precheck=<식별자>`). 결과: `{"target","commit","seed","candidates","dropped":[{"name","reason"}],"sites":[...30]}`.
- [ ] **Step 2:** 통과한 대상 모두에 돌려 파일을 만든다.
- [ ] **Step 3:** 사전 기록 문서를 쓴다.
  - 후보 13개와 각각의 결과: 통과, 또는 떨어진 이유(Task 5의 결과와 `excluded-targets.json`).
  - 대상의 순서: 씨앗 20261226으로 섞되, Maven 대상 하나와 Gradle 대상 하나가 맨 앞에 오게 한다(섞은 순서에서 처음 나오는 것들). 대상마다 두 구성의 순서도 같은 씨앗으로 정한다.
  - 설명 파일과 30곳 파일의 경로, 곳의 씨앗 20261225.
  - 주 지표와 분모, "잡았다"의 판정, 검정, 빠진 값의 처리, 가끔 실패하는 커밋의 처리(전체에 걸친 제약과 Task 7).
  - 실행당 상한, 합계의 상한, 두 구성의 커밋, 측정 도구의 커밋, 이미지의 식별자(두 구성이 같은 이미지를 쓴다. 기준 구성의 Dockerfile에는 Kafka가 없지만 같은 이미지로 돈다).
  - 다시 계산한 비용.
  - 알려진 한계: 패치와 요청의 이름이 커밋 메시지에 들어간다(기존 맥락의 `j4a-contract-change`, `j4b-defect` 등), 서비스가 뜨지 못하게 만드는 곳을 거르지 않는다, 구성마다 대상당 한 번만 돈다.
- [ ] **Step 4:** 커밋한다. 이 커밋이 새 구성의 커밋이자 측정 도구의 커밋이다.
- [ ] **Step 5:** 다시 계산한 비용과 대상 목록을 사용자에게 알리고 승인을 받는다(설계 5.3절). 대상 수를 늘리는 선택지(이미지에 JDK 23을 넣어 `diary`와 `analytics`를 후보로, 후보 수의 조건)가 있으면 여기서 함께 묻고, 답에 따라 Step 2~4를 다시 한다.

### Task 9: 유료 실행과 측정

**REQ-IDs:** REQ-114, REQ-115, REQ-116, REQ-117, REQ-118, REQ-127

순서는 비교, REQ-114~117, REQ-023·024·029다. 셋 다 해야 하는 것이다. 합계가 상한에 닿아 하지 못한 것은 하지 못했다고 결과 문서에 적는다.

- [ ] **Step 1:** 두 구성의 체크아웃을 만든다: `git worktree add --detach ~/agentic-bbtg-fresh-goal-base 8c6c974`, `git worktree add --detach ~/agentic-bbtg-fresh-goal-arm <Task 8의 커밋>`. 각각 `uv sync`. batch 세션에 유료 실행을 시작한다고 알려 겹치지 않게 한다.
- [ ] **Step 2:** 순서의 처음 두 대상(Maven 하나, Gradle 하나)에서 두 구성을 돌리고 바로 잰다(Task 4의 Step 4). 도구가 끝까지 도는지 보는 자리다. 이때 고칠 수 있는 것은 끝까지 돌지 못하는 고장(예외, 경로, 시간 초과)뿐이다. "잡았다"의 판정, 분모, 실패한 테스트의 셈법은 고치지 않는다. 고쳤으면 그 커밋과 이유를 결과 문서에 남기고, 이미 잰 대상의 결과 파일을 지우고 같은 도구로 다시 잰다. 에이전트의 실행은 다시 하지 않는다.
- [ ] **Step 3:** 나머지 대상을 순서대로 돌린다(`BBTG_JUDGEMENT=1 BBTG_BUDGET=100`).
- [ ] **Step 4:** 대상마다 `compare_tests base=... goal=... --target <대상> --sites <파일>`로 잰다. 끝난 뒤 이번 측정의 `bbtg-compare`와 이번 실행들의 `bbtg-run` 컨테이너가 0개인지 본다.
- [ ] **Step 5:** 판단 층(`BBTG_JUDGEMENT=1 BBTG_BUDGET=100 BBTG_MODEL=claude-sonnet-5-5`): `test_goal_contexts.py`의 REQ-114, 115, 116(각 5회), 이어서 REQ-117. 그다음 `test_contexts.py`의 REQ-023, 024, 029(각 5회).
- [ ] **Step 6:** `compare_report`로 짝, 검정, 빠진 것의 검사를 돌린다.

### Task 10: 기록과 마무리

**REQ-IDs:** REQ-114~118, REQ-126~129

- [ ] **Step 1:** `docs/checks/2026-12-25-goal-comparison-result.md`: 대상별 두 구성의 잡은 비율과 차이, 검정 결과 또는 검정하지 않은 이유, 함께 적는 값(브랜치 커버리지, 결함 의심의 수, `protection.stopped_because`가 있는 실행의 수, 최종 응답의 길이, 비용, 시간), 빠진 대상과 이유, 판단 층의 맥락별 합격 수, 쓴 금액. REQ-116의 실행에서 보고가 어떤 모습이었는지(알림의 글, manifest의 항목)와 REQ-114의 5회에서 멈춘 곳이 얼마나 달랐는지도 적는다. 하지 못한 것과 그 이유, 측정 도구를 고쳤으면 그 커밋과 이유.
- [ ] **Step 2:** 요구사항명세의 추적 매트릭스를 실제 결과로 고친다. 통과하지 못한 것은 통과하지 못했다고 적는다.
- [ ] **Step 3:** README의 측정 도구 안내를 `--target`, `--sites`에 맞게 고친다.
- [ ] **Step 4:** 전체 테스트(빠른 것, Docker를 쓰는 것)를 돌리고 남은 컨테이너가 0개인지 본다.
- [ ] **Step 5:** 코드 리뷰(요구사항 대조 먼저, 그다음 코드 품질)를 받아 반영하고 커밋한다.

## 완료의 정의

- REQ-126~129가 모델 없는 테스트로 통과한다.
- REQ-114~118은 실제 실행의 결과로 판정하고, 결과가 어떻든 그대로 기록한다. REQ-118은 "나아졌다"가 아니라 "사전에 고정한 대로 쟀고 빠진 것이 없다"로 판정한다.
- 이번에 띄운 컨테이너가 남지 않는다.

## 코드 리뷰 뒤에 달라진 것 (2026-12-25)

- 한 구성이 상한이나 시간 제한에 걸려 끝났으면 커밋이 있어도 그 대상을 짝에서 뺀다(설계 5.3절의 빠진 값). 처음 코드는 커밋이 없을 때만 뺐다.
- 장부는 끝난 방식에 따라 센다. `completed`는 기록된 비용, `limit:max_cost`는 상한과 기록 가운데 큰 값, 그 밖(시간 제한, 끊김, 오류, 기록 없음)은 잡아 둔 금액과 기록 가운데 큰 값이다. 시간 제한에 걸리거나 죽은 세션은 비용을 남기지 않기 때문이다. 잡아 두는 금액은 실행당 상한(`BBTG_MAX_COST`)의 두 배다.
- 잠금은 실행이 도는 동안 열어 둔 파일에 건다. 프로세스가 죽으면 저절로 풀린다. PID를 적어 두고 살아 있는지 보는 방식은 두 프로세스가 함께 넘겨받을 수 있었다.
- 끊을 때는 그 명령이 만든 프로세스 그룹에 신호를 보낸다. 명령만 끝내면 런타임이 남아 계속 돈을 쓴다. 실행이 어떻게 끝나든 그 실행이 남긴 식별자마다 컨테이너를 지운다.
- 끝까지 가지 못한 실행은 다시 하지 않는다. 그 실행은 빠진 값이고, 순서는 그대로 이어진다. 다시 하면 결과를 볼 수 있었던 사람이 새로 뽑는 셈이 된다(사전 기록의 리뷰에서 정함).
- 측정은 한 번만 한다. 곳 하나는 구성마다 한 번 돌리고, 같은 일의 행이 둘이면 처음 것을 쓴다. 스스로 끝나지 않은 실행(상한, 끊김, 오류)은 커밋이 있어도 짝에서 뺀다.
- 세션이 하나도 시작하지 않은 채 끝난 것(사본을 만들지 못함, 도구가 시작 전에 거절함)은 실행으로 치지 않는다. 폴더를 지우고 장부를 0으로 닫으며 나중에 돌릴 수 있다. 밖에서 온 종료 신호(SIGTERM, SIGHUP)는 중단과 같은 길로 나가 실행의 프로세스 그룹을 함께 끝낸다. Docker가 측정 컨테이너를 띄우지 못한 일은 오류로 남는다(사전 점검 리뷰).
- 실행기는 기준 체크아웃이 정한 커밋인지 확인하고, 결과의 검사는 한 구성의 실행이 모두 같은 커밋에서 나왔는지 본다. 측정 도구도 이미지의 식별자를 사전 기록과 대조한다.
- `tests/judgement/test_hygiene.py`의 유료 실행도 장부를 거친다.
- 바꿔 볼 곳: 줄끝이 CRLF인 파일은 줄끝을 지킨 채 바꾼다. UTF-8이 아니거나 2MB를 넘는 파일에서는 곳을 만들지도 넣지도 않는다(읽은 대로 다시 쓸 수 없다).
- 생성기의 명령줄은 `<사본> <대상>`을 받는다. 설정 클래스는 `@EnableConfigurationProperties`가 붙은 것도 뺀다.
- REQ-116의 판정에 "서비스 코드를 고치지 않았다"를 더했다(다른 맥락의 판정과 같게).

## 리뷰에서 받아들이지 않은 것

- 서비스를 `java -jar`가 아닌 방법으로 띄운 경우에도 커버리지를 재도록 시작 방식별 장치를 둔다(terra): 하지 않는다. 모든 JVM에 붙이는 방법은 한 대상에서 테스트 JVM을 죽였고, 커버리지는 주 지표가 아니다. 재지 못한 실행은 "없음"으로 남기고 수를 보고한다.
- 서비스가 뜨지 못하게 만드는 곳을 사전에 거른다(Opus, 권고): 하지 않는다. 곳마다 서비스를 띄워 보는 시간이 대상당 수십 분 더 들고, 두 구성에 같게 더해져 차이에는 들지 않는다. 한계로 적는다.
- "잡은" 곳을 한 번 더 돌려 두 번 다 실패할 때만 센다(Opus, 권고): 절반만 받아들였다. 일의 수가 거의 두 배가 된다. 대신 아무것도 바꾸지 않은 커밋을 세 번 돌려 가끔 실패하는 커밋을 거른다.
