# 세션 인계 문서 (2026-12-20 22:40 KST 기준)

다음 세션이 이 문서만 읽고 이어갈 수 있게 쓴다. 저장소는 `/Users/changjoonbaek/agentic-bbtg-fresh`이다.

## 1. 가장 먼저 할 일

1. 생성된 테스트 검사 결과(5절)를 `docs/checks/`에 문서로 남기고 커밋한다. 아직 문서로 쓰지 않았다. 쓰면 Drive와 Evernote에 올린다.
2. 사용자 결정을 받는다(6절).

돌고 있는 백그라운드 작업은 없다. 남은 컨테이너도 없다(`docker ps -a --filter label=bbtg-run` 결과 0개).

## 2. 사용자가 준 지시 (계속 유효)

- `BRIEF.md`(저장소 루트, 사용자 파일, 수정 금지)를 따른다. 제1원칙: 에이전트에게 요청·맥락·목표·제약·정책만 주고, 무엇을 할지와 어떻게 할지는 에이전트가 정한다. 이 원칙을 좁히거나 미루는 결정은 문서에 묻지 말고 사용자에게 한 문장으로 따로 확인받는다.
- 읽지도, 복사하지도, 의존하지도 않는 것: 이 컴퓨터의 `~/agentic-bbtg*` 폴더들(작업 폴더 `~/agentic-bbtg-fresh`만 예외), `~/github_bbtg`, GitHub `baekchangjoon/agentic-bbtg`와 `baekchangjoon/bbtg`의 기존 브랜치. 기존 작업이 만든 컨테이너 이미지, 저장소 사본, 측정 폴더, 설정 파일도 쓰지 않는다. 세션에 보이는 `bbtg:*` 스킬도 기존 작업의 것이므로 쓰지 않는다.
- 런타임 전역 설정(`~/.kiro`, `~/.claude` 등)을 바꾸지 않는다.
- 비용이 드는 실행은 하기 전에 예상 비용을 알리고 승인받는다. 같은 계정의 실행은 순차로 한다.
- 키와 토큰 값은 어디에도 적지 않는다. 공개 저장소 push는 사용자가 요청할 때만 한다.
- 대상 저장소의 `graphrag-blackbox/` 폴더는 사본에서 지우고 쓴다(내용은 읽지 않는다).
- 전역 지침: 한국어로 답하고, 문서도 한국어로 쓴다. md 문서를 만들거나 크게 고치면 Drive(`~/Library/CloudStorage/GoogleDrive-*/내 드라이브/Markdown/agentic-bbtg-fresh/`에 복사)와 Evernote(`node ~/.claude/bin/evernote-upload.mjs <파일> --notebook agentic-bbtg-fresh`)에 올린다.

## 3. 저장소 상태

| 브랜치 | 내용 |
|---|---|
| `main` | 문서 커밋 3개 |
| `feat/initial-build` | 완성본. HEAD `41b63f1`. GitHub `baekchangjoon/agentic-bbtg`의 새 브랜치 `fresh/initial-build`로 push했다(PR 없음) |
| `exp/skills` (현재) | `feat/initial-build`에서 분기. 실험 커밋 `0582ca6`, `8cccd4b`. **push하지 않았다** |

- 커밋되지 않은 것: 없음.
- `feat/initial-build`를 `main`에 합치지 않았다(사용자 결정 대기).
- 테스트: `uv run pytest tests/harness -q` → 118개 통과(`exp/skills`, Docker 필요, 약 6분). Docker 없이: `-m "not docker"` → 99개.
- 요구사항 매트릭스 36/36 green: `docs/superpowers/requirements/2026-12-20-agentic-blackbox-requirements.md`
- 읽을 문서: `README.md`, `docs/superpowers/specs/2026-12-20-agentic-blackbox-design.md`, `docs/decisions/2026-12-20-development-decisions.md`, `docs/checks/`의 기록들.

## 4. 스킬 비교 실험 (끝남)

질문: 하위 행위 선언(모듈)을 스킬 형태로 주면 에이전트가 불러 쓰는가.

- 구현: 정책 `agent.module_exposure` = `delegate`(기본, 기준) | `native_skill`(S1, 런타임 스킬. 임시 플러그인 폴더에 `SKILL.md` 생성, `--plugin-dir`) | `skill_tool`(S2, `load_skill` 도구) | `preload`(S3, 본문 9개를 첫 메시지에 넣음)
- 관련 코드: `harness/policy.py`, `harness/context.py`, `harness/modules.py`, `harness/runtime/claude_cli.py`, `harness/tools/{specs,executor}.py`, `agent/context/modules-*.md`, 모듈 frontmatter의 `use_when`, 테스트 `tests/harness/test_exposure.py`
- 실행 도구: `tests/judgement/test_skill_experiment.py`, 집계 `tests/judgement/experiment.py`
- 결과 문서: `docs/checks/2026-12-20-skills-experiment-notes.md`, `docs/checks/skills-experiment.md` (Drive, Evernote 업로드 완료)
- 실행: claude CLI, `claude-sonnet-5-5`, 맥락 5개 × 변형 3개 × 3회 = 45회, 7.28달러. 기준은 앞서 잰 25회.

| 변형 | 합격 | 선언을 불러온 실행 | 평균 비용(달러) |
|---|---|---|---|
| 기준 | 25/25 | 0/25 | 0.13 |
| S2 | 15/15 | 9/15 | 0.13 |
| S1 | 15/15 | 15/15 | 0.18 |
| S3 | 15/15 | 해당 없음 | 0.17 |

- 불러온 32회 중 24회가 `read-traces`다. 실패 원인 판별, 수리, 삭제와 격리, 보고는 0회, 테스트 작성은 1회였다.
- 별도 세션 위임은 어느 방식에서도 0회였다.
- 변형당 3회라, 뚜렷한 것은 불러온 비율의 차이뿐이다.

이 세션의 누적 모델 비용은 약 14달러다(초기 구축 약 7달러 + 실험 7.28달러).

## 5. 생성된 테스트 검사 (실행 끝남, 문서 미작성)

대상: 새 변경 맥락(J1)의 실행 14개. 폴더는 기준 `tests/judgement/work/req022-j1/01~05`, 변형 `tests/judgement/work/exp-<변형>-j1/01~03`이고, 각 폴더의 `repo/`가 생성 결과다.

### 5.1 형태

| 변형 | 테스트 수 (실행별) | 위치 | 서비스 `pom.xml` 수정 |
|---|---|---|---|
| 기준 | 8, 19, 30, 11, 20 | 전부 서비스 `src/test` 안 | 2/5 |
| S2 | 15, 17, 21 | `src/test` 안 2, 별도 모듈 1 | 0/3 |
| S1 | 31, 22, 30 | 전부 `src/test` 안 | 3/3 |
| S3 | 20, 31, 25 | 별도 모듈 2, `src/test` 안 1 | 1/3 |

### 5.2 quality-skills 검사 (끝남)

- 도구: `github.com/baekchangjoon/quality-skills` 커밋 `b4bb5bb`. 사본은 `/private/tmp/claude-501/s/415797277518/scratchpad/qs/repo` (없으면 다시 받는다).
- 돌린 것: restassured-unslop CI gate, junit-unslop CI gate, restassured-semgrep(Semgrep 1.189.0). 각 실행이 더한 줄만 본다.
- 안 돌린 것: PMD 단계(테스트 클래스패스 빌드 필요), openapi-contract-filter(대상에 OpenAPI 명세 없음), LLM이 판단하는 수정·리뷰 모드.
- 실행 방법: 이미지 `bbtg-qs:local`(이 세션에서 만듦. Dockerfile은 `tests/judgement/work/quality-check/Dockerfile`), 스크립트 `tests/judgement/work/quality-check/check.sh`, 네트워크 없이 읽기 전용으로 실행.
- 결과 원본: `tests/judgement/work/quality-check/out/<변형>-<번호>/{ra-unslop,junit-unslop,semgrep}.json` (git 무시 폴더)

차단 수준 지적은 2건이고, 코드를 읽어 보니 둘 다 오탐이다.

- S1 01번 E7: 후처리에서 이미 없는 stub을 지울 때의 예외를 무시하는 코드.
- S3 03번 E4: `ValidatableResponse`를 돌려주는 도우미 메서드. 단언은 호출하는 쪽에 있다.

경고 수준 지적 합계:

| 규칙 | 기준 (테스트 88개) | S2 (53개) | S1 (83개) | S3 (76개) |
|---|---|---|---|---|
| 상태 코드만 확인 (E1, 정규식) | 17 | 3 | 4 | 5 |
| 상태 코드만 확인 (Semgrep) | 6 | 0 | 0 | 3 |
| 문자열 contains 단언 (E5) | 0 | 5 | 7 | 2 |
| 고정 대기 (W13) | 4 | 0 | 1 | 1 |
| 하드코딩 URL (S21) | 5 | 3 | 3 | 3 |
| 비밀값 리터럴 의심 (S19) | 2 | 0 | 1 | 1 |
| 그 밖 | 1 | 1 | 0 | 0 |

기준의 E1 17건은 5회 중 2회에 몰려 있다. 변형의 효과인지 실행 간 편차인지 이 표본으로는 가를 수 없다.

### 5.3 유효성 재실행 (끝남, 22:32)

각 실행이 커밋할 때 쓴 확인 명령을 새 컨테이너에서 2회씩 다시 돌렸다. 모델 비용은 없다.

- **14개 실행 모두 2회씩 통과했다(28회 중 28회, 종료 코드 0).** 1회에 40~139초 걸렸다.
- 스크립트: `tests/judgement/work/quality-check/validity.py`. 결과 원본: 같은 폴더의 `validity.json`, `validity.log` (git 무시 폴더).

| 변형 | 번호 | 실행된 테스트 수 (실패, 오류, 건너뜀) |
|---|---|---|
| 기준 | 01, 04 | 출력 끝부분에 수가 남지 않음 (종료 코드 0) |
| 기준 | 02, 03, 05 | 19, 30, 20 (모두 0, 0, 0) |
| S2 | 01 | 출력 끝부분에 수가 남지 않음 (종료 코드 0) |
| S2 | 02, 03 | 21, 21 (모두 0, 0, 0) |
| S1 | 01 | 출력 끝부분에 수가 남지 않음 (종료 코드 0) |
| S1 | 02 | 22 (0, 0, **건너뜀 2**) |
| S1 | 03 | 30 (0, 0, 0) |
| S3 | 01, 02, 03 | 20, 31, 25 (모두 0, 0, 0) |

- 수가 남지 않은 4개는 실행 스크립트가 테스트 뒤에 DB 정리 출력을 길게 내서, 저장한 끝 1500자에 Maven 요약이 들어가지 않은 것이다. 통과 여부는 종료 코드로만 확인했다. 수까지 확인하려면 `validity.py`의 `tail` 길이를 늘려 다시 돌린다.
- S1 02번의 건너뜀 2개는 에이전트가 서비스 결함으로 판단해 이유를 적고 `@Disabled`로 격리한 테스트다(`AuthApiIT.java` 281, 289행. 검증 실패 응답의 title이 `Validation failed`가 아니라 `Bad Request`로 나온다는 내용). 이 판단이 옳은지는 확인하지 않았다.
- S2 02번은 `@Test`가 17개인데 21개가 실행됐다. 매개변수 테스트로 보이나 확인하지 않았다.

확인하지 않은 것: 결함을 넣었을 때 테스트가 실패하는지. 계약 변경·결함·삭제 맥락에서 고친 테스트.

## 6. 사용자 결정 대기

- **모듈을 주는 방식.** 사용자는 "현재까지 결과로는 S1을 선택해야 할 것 같다"고 했다. 확정 지시는 아직 없다.
  - 사용자는 agentskills.io에 상시 로드와 선택 로드가 있다고 봤으나, home과 specification 페이지를 확인한 결과 명세에는 상시 로드 옵션이 없다. 시작 때는 `name`과 `description`만, 본문은 활성화될 때 올라간다. 이 사실은 사용자에게 알렸다.
  - 내가 제안한 대안: S1을 기본으로 하되, 규칙이 반드시 적용돼야 하는 스킬(이번에 한 번도 안 불린 작성·판별·수리·삭제·보고)은 harness가 첫 메시지에 본문을 넣는 혼합 방식. 사용자 답 대기.
  - 기본값을 바꾸면 기능 변경이다. 설계 문서와 요구사항명세에 먼저 반영하고(REQ 추가) 구현한다.
- **`feat/initial-build`를 `main`에 합칠지**, `exp/skills`를 GitHub에 올릴지.
- **PMD 단계와 결함 주입까지 돌릴지.** 모델 비용은 없고 시간이 든다.
- 내가 던진 열린 질문: 어떤 스킬을 상시 로드로 둘지, 테스트 수 편차(8~30개)를 줄이는 것이 목표인지.

## 7. 알려진 공백 (고치지 않고 기록한 것)

- 비용 상한이 세션마다 따로 적용돼 합계가 (위임 깊이 + 1)배까지 갈 수 있다.
- 종료 신호를 받으면 샌드박스 컨테이너가 남을 수 있다. 멈춘 컨테이너를 다시 쓰지 못한다.
- 컨테이너에 자원 상한이 없다.
- 자세한 내용: 요구사항명세의 "알려진 공백" 절, `docs/decisions/2026-12-20-development-decisions.md`.

## 8. 실행 환경 메모

- 판단 층 실행: `BBTG_JUDGEMENT=1 BBTG_MODEL=claude-sonnet-5-5 BBTG_MAX_COST=5 BBTG_MAX_MINUTES=40 uv run pytest tests/judgement/... -q -s` (모델 비용이 든다. 승인 후 실행)
- 샌드박스 이미지: `bbtg-sandbox:local`. 실행 컨테이너 label은 `bbtg-run=<실행 id>`. 정리는 이 label로만 한다.
- 작업 장부: `.superpowers/sdd/2026-12-20-agentic-blackbox/progress.md` (git 무시, Task 1~13 완료)
- 이전 대화 전문: `/Users/changjoonbaek/.claude/projects/-Users-changjoonbaek-agentic-bbtg-fresh/004079f5-8f81-4ff3-ab1b-abf6682ce6ce.jsonl`
