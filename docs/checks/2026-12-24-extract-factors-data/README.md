# 측정 스크립트와 결과 (2026-12-23 ~ 12-24)

`docs/checks/2026-12-23-extract-factors-main-line-comparison.md`의 수가 나온 곳이다.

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

## 알아 둘 것

- 결함 검출은 구성 넷을 함께 돌렸다. 같은 이름의 컨테이너가 겹쳐 docker가 실행 하나를 거절했고(종료 코드 125), 그 실행만 `repair`로 다시 돌렸다.
- 단언을 세는 방법은 한 번 고쳤다. 처음에는 요청 쪽의 `.body(...)`와 `.header(...)`까지 응답의 확인으로 셌다. 여기 있는 `static` 결과는 고친 뒤의 것이다.
- **대상 저장소의 사본은 에이전트가 쓴 것이라 믿지 않는다.** 호스트의 git으로 열지 않고, 커밋된 내용만 컨테이너에서 꺼낸다. 정적 검사는 네트워크가 없는 컨테이너에서 사본을 읽기 전용으로 붙이고, 검사하는 Python은 사본 밖(`/tmp`)에서 격리 모드(`-I`)로 돈다. 사본에 `json.py` 같은 파일이 있어도 불리지 않는다.
- **커버리지와 결함 검출의 컨테이너에는 네트워크가 있다.** 에이전트가 알려 준 확인용 명령을 그대로 돌리는데, 그 명령은 의존성을 내려받게 되어 있어 네트워크를 끊으면 돌지 않는다. 컨테이너는 한 번 쓰고 버리고, 이 실행만의 의존성 캐시 사본과 꺼낸 커밋만 붙인다. 호스트의 자격 증명이나 다른 폴더는 붙이지 않는다. 그래도 그 명령은 에이전트가 쓴 코드이므로, 밖으로 나가는 통신이 문제가 되는 환경에서는 패키지 저장소만 허용하는 네트워크에서 돌려야 한다.
- `summary.json`에는 측정한 컴퓨터의 경로가 들어 있다.
