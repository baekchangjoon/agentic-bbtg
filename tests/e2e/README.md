# e2e 시험

Agentic BBTG를 실제 CLI(`python -m agentic_bbtg run`)로 끝에서 끝까지 시험한다.
설계와 합격 기준은 [docs/testing/e2e-test-strategy.md](../../docs/testing/e2e-test-strategy.md)에 있다.

## 지금 도는 것

- `test_harness_selftest.py`: 가짜 모델 서버, 프롬프트 해석, 카세트, 혼돈 변형, 대상 저장소, 불변식 검사기, 통계 자체 시험.
- `test_runner_contract_fuzz.py`: 제품의 `LocalHttpRunner`와 `ask_json`에 공격적 답을 보내 받아들일 답과 버릴 답을 정확히 가르는지 본다.

시나리오 시험(L0~L4)은 `agentic_bbtg.pipeline`이 생기기 전까지 이유를 남기고 건너뛴다.

## 실행

```bash
PYTHONPATH=src pytest -q tests/e2e                 # 기본
PYTHONPATH=src pytest -q tests/e2e -m e2e          # docker가 필요한 시나리오 포함
```

| 환경 변수 | 뜻 |
|---|---|
| `AGENTIC_BBTG_E2E_CHAOS_SEEDS` | 혼돈 시드 수 (퍼즈 기본 25, 파이프라인 기본 5) |
| `AGENTIC_BBTG_E2E_LIVE=1` | 실제 모델 계층(L3) 켜기 |
| `AGENTIC_BBTG_E2E_LIVE_RUNNER` | `local-http`(기본) 또는 `kiro` |
| `AGENTIC_BBTG_E2E_LIVE_RUNS` | 시나리오마다 반복 수 (기본 5) |
| `AGENTIC_BBTG_E2E_LIVE_ONLY` | 쉼표로 나눈 시나리오 id만 실행 |
| `AGENTIC_BBTG_E2E_ACCEPT=1` | 비율 판정이 inconclusive면 실패로 봄 |
| `AGENTIC_BBTG_E2E_RECORD=1` | 실제 실행을 카세트로 녹화 |
| `AGENTIC_BBTG_ORACLE` | 저장소 밖 정답표 경로 (L4) |
| `LOCAL_LLM_URL` | 로컬 OpenAI 호환 모델 주소 (L3 local-http, L4) |

kiro를 쓰는 실행은 크레딧이 들기 때문에 기본 실행에서 빠지며, 프로젝트 소유자의 승인 뒤에만 돌린다.

## 시나리오 더하기

`scenarios/catalog.yaml`에 항목 하나를 더한다. 단계(`setup`)는 `harness/target_repo.py`의 `TargetRepo` 메서드 이름이고, 기대값 열쇠는 `harness/scenario.py`의 `check_expect`가 읽는다. 하네스 자체 시험이 카탈로그 형식을 검사한다.
