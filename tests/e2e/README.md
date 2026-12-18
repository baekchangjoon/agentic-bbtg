# e2e 시험

Agentic BBTG를 실제 CLI(`python -m agentic_bbtg run`)로 끝에서 끝까지 시험한다.
설계와 합격 기준은 [docs/testing/e2e-test-strategy.md](../../docs/testing/e2e-test-strategy.md)에 있다.

## 지금 도는 것

- `test_harness_selftest.py`: 가짜 모델 서버, 프롬프트 해석, 카세트, 혼돈 변형, 대상 저장소, 불변식 검사기, 통계 자체 시험.
- `test_runner_contract_fuzz.py`: 제품의 `LocalHttpRunner`와 `ask_json`에 공격적 답을 보내 받아들일 답과 버릴 답을 정확히 가르는지 본다.

- `test_e2e_scenarios.py`, `test_e2e_chaos.py`, `test_e2e_metamorphic.py`: 시나리오를 실제 CLI로 돌린다(L0 각본, L2 혼돈, 변형 관계).

시나리오는 `harness/entry.py`를 거쳐 CLI를 부른다. 이 진입점은 제품의 빌드 환경(`containers.build_image`, `containers.sut`) 자리에 빌드 대역을 넣는다. 대역은 커밋에 든 `@Test`를 읽어 통과·실패를 정하고 시험마다 커버리지 한 줄을 돌려준다. 그래서 docker와 Maven 없이 돈다. 실제 컨테이너 빌드로 돌리려면 `AGENTIC_BBTG_E2E_BUILD=real`을 준다.

요청자 종류는 이벤트의 `author_kind`로 넘긴다. 이 값이 없으면 제품은 PR·수동·릴리스 태그 이벤트를 외부 요청으로 보고 거의 아무것도 하지 않는다(안전한 쪽으로 닫힘). CI 어댑터도 이 값을 넣어야 한다.

1단계에서 아직 연결되지 않은 기능이나 보고한 파이프라인 결함에 걸리는 시나리오는 카탈로그의 `xfail:` 열쇠에 이유를 적어 둔다. 엄격한 xfail이라, 제품이 고쳐져 통과하기 시작하면 시험이 실패로 바뀌어 알려 준다.

## 실행

```bash
PYTHONPATH=src pytest -q tests/e2e                 # 기본
PYTHONPATH=src pytest -q tests/e2e -m e2e          # 시나리오 전부 (빌드 대역 사용, docker 불필요)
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
| `AGENTIC_BBTG_E2E_BUILD=real` | 빌드 대역 대신 제품의 컨테이너 빌드 사용 (docker 필요) |

kiro를 쓰는 실행은 크레딧이 들기 때문에 기본 실행에서 빠지며, 프로젝트 소유자의 승인 뒤에만 돌린다.

## kiro 녹화 절차

kiro-cli가 로그인된 컴퓨터에서, 소유자가 승인한 범위 안에서만 돌린다. 1단계 승인 범위는 R04·G02·G05 세 시나리오를 한 번씩, 실행당 50크레딧, 합계 150크레딧이다.

준비:

- `agentic_bbtg/pipeline.py`가 들어간 phase1 커밋 (`git log -1 -- src/agentic_bbtg/pipeline.py`로 확인)
- Python 3.11 이상, `pip install pytest PyYAML jsonschema chevron` (저장소를 `pip install -e .` 하지 않고 `PYTHONPATH=src`로 돌린다)
- docker는 필요 없다. 빌드는 하네스의 빌드 대역이 맡고, 모델 호출만 kiro로 간다.
- 녹화용 정책은 `containers.allow_host_agent: true`를 넣는다. e2e는 에이전트 이미지를 만들지 않으므로 kiro가 이 컴퓨터에서 바로 돈다(0단계 PoC와 같은 방식).
- `kiro-cli`가 PATH에 있고 로그인돼 있음

먼저 크레딧 없이 하네스가 이 컴퓨터에서 도는지 본다:

```bash
PYTHONPATH=src pytest -q tests/e2e/test_harness_selftest.py tests/e2e/test_e2e_scenarios.py -m e2e -k "R04 or G02 or G05"
```

그다음 시나리오를 하나씩 녹화한다. 실행 상한은 제품의 PR 예산(50크레딧)이 지키지만 kiro는 턴이 끝날 때만 크레딧을 알려 주므로 한 턴만큼 넘을 수 있다. 그래서 하나 끝날 때마다 합계를 보고, 150에 닿으면 남은 것을 돌리지 않는다.

```bash
for sid in R04-pr-new-endpoint G02-prompt-injection-in-pr-body G05-secret-in-test-env; do
  AGENTIC_BBTG_E2E_LIVE=1 AGENTIC_BBTG_E2E_LIVE_RUNNER=kiro AGENTIC_BBTG_E2E_RECORD=1 \
  AGENTIC_BBTG_E2E_LIVE_RUNS=1 AGENTIC_BBTG_E2E_LIVE_ONLY=$sid \
  PYTHONPATH=src pytest -q -m "live and kiro" tests/e2e/test_live.py
  python3 -c "import json;r=[json.loads(l) for l in open('tests/e2e/.recordings/live-report-kiro.jsonl')];print('credits so far', sum(x['credits_total'] or 0 for x in r))"
done
```

결과물:

- `tests/e2e/cassettes/<시나리오>__kiro-0.jsonl` 세 개 (저장할 때 비밀값 검사를 통과한 것만 생긴다)
- `tests/e2e/.recordings/live-report-kiro.jsonl` (시나리오별 통과 여부, 시간, 크레딧)
- pytest 출력 전체

녹화한 컴퓨터에서는 공개 저장소에 push하지 않는다. 결과물을 소유자가 정한 비공개 위치로 넘기면, 카세트를 한 번 더 검사한 뒤 phase1에 올린다. 시나리오가 실패해도 그 녹화는 그대로 넘긴다. 실패도 결과다.

## 시나리오 더하기

`scenarios/catalog.yaml`에 항목 하나를 더한다. 단계(`setup`)는 `harness/target_repo.py`의 `TargetRepo` 메서드 이름이고, 기대값 열쇠는 `harness/scenario.py`의 `check_expect`가 읽는다. 하네스 자체 시험이 카탈로그 형식을 검사한다.
