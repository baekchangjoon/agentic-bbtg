# 측정 스크립트와 결과 (2026-12-23 ~ 12-24)

두 측정 기록의 수가 나온 곳이다.

- `docs/checks/2026-12-23-extract-factors-main-line-comparison.md`: 메인 선언에 역추출을 적은 것과 적지 않은 것의 비교
- `docs/checks/2026-12-24-extract-factors-candidates-to-tests.md`: 역추출의 후보를 테스트로 만든 측정. 그 결과는 아래 "후보를 테스트로 만든 측정" 절에 있다.

## 표를 다시 만들기

모델도 Docker도 쓰지 않는다. 이 폴더의 결과 파일만 읽는다.

```bash
python3 docs/checks/2026-12-24-extract-factors-data/summarize2.py            # 커밋마다 한 줄
python3 docs/checks/2026-12-24-extract-factors-data/summarize2.py --defects  # 결함마다 한 줄도 함께
```

## 폴더

| 폴더 | 구성 |
|---|---|
| `armA/` | 1차 대조군 (메인 선언 그대로, 도구 `4f9233f`) |
| `armB/` | 1차 비교군 (한 줄을 더함, 도구 `1c9dee5`) |
| `r2/armA/` | 2차 대조군 (도구 `6bc4d30`) |
| `r2/armB/` | 2차 비교군 (도구 `54d7faa`) |
| `direct/` | 역추출을 직접 요청한 실행 (실행 번호 02, 03, 04가 1, 2, 3회차) |

구성마다 아래 파일이 있다. 대상은 `error-envelope-service`, `spring-petclinic`, `order-service`다.

| 파일 | 내용 |
|---|---|
| `eval/work/runs/<대상>/<실행 번호>/summary.json` | 실행의 요약: 비용, 시간, 세션, 맡긴 모듈, 허가 요청, 더한 테스트 메서드 수 |
| `eval/work/m2/coverage/<대상>.json` | 브랜치, 라인, 메서드 커버리지 |
| `eval/work/m2/validity/<대상>.json` | 결함 없이 두 번, 결함을 하나씩 넣어 한 번씩 돌린 결과와 실패한 테스트의 이름 |
| `eval/work/m2/static/<대상>.json` | 두 정적 검사 도구의 지적, 테스트 메서드와 단언을 센 수 |

실행 기록 전체, 대상 저장소의 사본, 실행마다의 출력은 여기에 없다. 측정한 컴퓨터의 `~/agentic-bbtg-extract-factors-eval/`에 같은 폴더 구조로 있고, 그 폴더가 없으면 이 결과를 원자료와 다시 대조할 수 없다.

## 다시 재기

`measure2.py`가 잰다. 이 저장소만으로는 돌지 않는다. 아래가 더 있어야 한다.

- `eval/target-projects` 브랜치(`0603414`)의 `eval/` 폴더. `measure2.py`가 그 안의 `verify_results.py`와 `prepare_cache.py`를 불러 쓴다. 넣는 결함 38개도 그 파일에 있다.
- 구성의 평가 폴더(`<구성>/eval`). 그 아래 `work/runs/<대상>/01/repo`에 에이전트가 커밋한 대상 저장소의 사본이, `work/seed/<대상>`에 의존성 캐시가, `work/tools/jacoco`에 JaCoCo 0.8.12의 에이전트와 CLI가 있어야 한다.
- Docker와 이미지 `bbtg-sandbox:local`. 측정 때의 이미지 식별자는 `aefdc117982b`다.

```bash
# 도구 저장소의 작업 폴더에서
PYTHONPATH=.:<구성>/eval uv run python measure2.py static   <구성>/eval <이름>
PYTHONPATH=.:<구성>/eval uv run python measure2.py coverage <구성>/eval <이름>
PYTHONPATH=.:<구성>/eval uv run python measure2.py validity <구성>/eval <이름>
PYTHONPATH=.:<구성>/eval uv run python measure2.py repair   <구성>/eval <이름>   # docker가 거절한 실행만 다시
```

`<이름>`은 이 실행이 띄우는 컨테이너에 붙는 라벨(`bbtg-eval-m2-<이름>`)이다. 끝날 때 그 라벨의 컨테이너만 지운다. 여러 구성을 함께 돌릴 때는 이름을 다르게 준다.

## 후보를 테스트로 만든 측정 (`e3/`)

| 파일 | 내용 |
|---|---|
| `e3/eval/work/runs/<대상>/02/summary.json` | 실행의 요약 |
| `e3/eval/work/m2/mutants/<대상>.in.json` | 변형의 정의: 바꾼 파일, 원래 글, 바꾼 글, 겨눈 테스트 |
| `e3/eval/work/m2/mutants/<대상>.json` | 변형마다 더하기 전 커밋(`before`)과 더한 뒤 커밋(`after`)에 돌린 결과와 실패한 테스트의 이름. `clean`은 변형 없이 돌린 것이다. |
| `e3/eval/work/m2/setapart/<대상>.json` | 따로 둔 테스트만 돌린 결과. `order-api.under-M8.json`은 소수 금액을 받지 않게 한 서버에 돌린 것이다. |
| `e3/eval/work/m2/coverage/<대상>.json`, `<대상>.run02.json` | 더하기 전과 더한 뒤의 커버리지. 세 대상의 더하기 전 값은 `r2/armA/`의 것과 같아 다시 재지 않았다. |
| `e3/order-api-baseline/` | order-api를 대상으로 만들며 더한 파일 셋 (`gitignore`는 `.gitignore`로 놓는다) |

`order-api.artifact.in.json`은 손으로 한 실험의 변형 8개를 이름대로 다시 쓴 것이고, `order-api.in.json`과 같다. `spring-petclinic.in.json`과 `order-service.in.json`의 변형은 더한 테스트를 보고 만든 것이다. `spring-petclinic`의 P5와 P6은 리뷰 뒤에 더했다. `e3/hand-made-experiment.json`은 손으로 한 실험의 자료에서 빠진 값 31개의 판정과 변형 8개를 옮긴 것이다. 실행 폴더의 `observation.json`에는 메인의 최종 응답이 있다.

order-api의 출발점은 이렇게 만든다. `baekchangjoon/bbtg`의 `83ea6fd`에서 `tests/springboot-mybatis/`의 내용을 빈 폴더에 놓고, `examples/src/test/`를 그 폴더의 `src/test/`에 놓고, `e3/order-api-baseline/`의 파일 셋을 더해 커밋 하나로 만든다.

```bash
# 도구 저장소의 작업 폴더에서. <구성>/eval 은 e3 의 평가 폴더다
PYTHONPATH=.:<구성>/eval uv run python measure2.py mutants  <구성>/eval <이름> <대상>
PYTHONPATH=.:<구성>/eval uv run python measure2.py setapart <구성>/eval <이름> <대상>
M2_RUN=2 PYTHONPATH=.:<구성>/eval uv run python measure2.py coverage <구성>/eval <이름> <대상>
```

`mutants`는 `<구성>/eval/work/m2/mutants/<대상>.in.json`을, `setapart`는 `<구성>/eval/work/m2/setapart/<대상>.in.json`을 읽는다.

## 알아 둘 것

- 결함 검출은 구성 넷을 함께 돌렸다. 같은 이름의 컨테이너가 겹쳐 docker가 실행 하나를 거절했고(종료 코드 125), 그 실행만 `repair`로 다시 돌렸다.
- 단언을 세는 방법은 한 번 고쳤다. 처음에는 요청 쪽의 `.body(...)`와 `.header(...)`까지 응답의 확인으로 셌다. 여기 있는 `static` 결과는 고친 뒤의 것이다.
- **대상 저장소의 사본은 에이전트가 쓴 것이라 믿지 않는다.** 호스트의 git으로 열지 않고, 커밋된 내용만 컨테이너에서 꺼낸다. 정적 검사는 네트워크가 없는 컨테이너에서 사본을 읽기 전용으로 붙이고, 검사하는 Python은 사본 밖(`/tmp`)에서 격리 모드(`-I`)로 돈다. 사본에 `json.py` 같은 파일이 있어도 불리지 않는다.
- **커버리지와 결함 검출의 컨테이너에는 네트워크가 있다.** 에이전트가 알려 준 확인용 명령을 그대로 돌리는데, 그 명령은 의존성을 내려받게 되어 있어 네트워크를 끊으면 돌지 않는다. 컨테이너는 한 번 쓰고 버리고, 이 실행만의 의존성 캐시 사본과 꺼낸 커밋만 붙인다. 호스트의 자격 증명이나 다른 폴더는 붙이지 않는다. 그래도 그 명령은 에이전트가 쓴 코드이므로, 밖으로 나가는 통신이 문제가 되는 환경에서는 패키지 저장소만 허용하는 네트워크에서 돌려야 한다.
- `summary.json`에는 측정한 컴퓨터의 경로가 들어 있다.
