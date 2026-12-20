# 사전 실험: 정책 문서와 도구만으로 에이전트 하나에게 맡기기

설계를 쓰기 전에 전제 하나를 확인하는 실험이다. 버릴 코드이고 테스트가 없다.

**확인하려는 것**

1. 렌더러와 게이트의 고정 경로 없이, 에이전트가 테스트를 직접 쓰고 실행해서 통과시킬 수 있는가.
2. 같은 요청이라도 저장소의 맥락이 다르면 에이전트가 다른 행위를 고르는가
   (새 과제면 생성 후 실행, 전에 다룬 과제면 실행만).

**원칙**

에이전트에게 요청, 맥락, 목표, 제약, 규칙만 준다. 무엇을 어떤 순서로 할지는 에이전트가 정한다.
코드는 순서나 행위를 정하지 않는다.

## 파일

| 파일 | 내용 |
|---|---|
| `policy.md` | 에이전트에게 주는 전부. 요청, 맥락, 목표, 제약, 규칙, 도구 |
| `tools_server.py` | 도구 셋의 실행부 (stdio MCP 서버, 표준 라이브러리만). `exec`, `record`, `finish` |
| `run_spike.py` | 진입점. 환경 준비, 에이전트 실행, 커밋 전 최종 확인, 커밋, 정리 |

## 누가 무엇을 정하는가

| 주체 | 정하는 것 |
|---|---|
| 에이전트 | 이번 요청에 무엇을 할지, 대상과 순서, 테스트를 어떻게 만들지, 언제 멈출지 |
| 사람 | `--request`에 원하는 행위를 적으면 에이전트가 따른다 |
| 설정 | 되돌리기 어려운 행위를 실행할지 알리기만 할지 (`--irreversible act\|notify`), 상한 |
| 코드 | 환경 준비, 도구 실행, 아래의 제한, 기록 |

## 코드가 거는 제한

- 파일 쓰기는 작업 폴더 안에서만 된다. kiro 프로필의 `toolsSettings.write.allowedPaths`로 건다.
  `write`를 `allowedTools`에 넣으면 이 제한이 풀린다(실측). 그래서 넣지 않는다.
- 명령은 빌드 컨테이너 안에서만 실행된다. 프로필에 호스트 셸 도구가 없고, `exec`는 `docker exec`다.
- `exec` 60회, 전체 25분.
- `finish` 뒤에 실행기가 에이전트가 적은 확인 명령을 한 번 더 돌린다. 적힌 테스트 클래스마다 보고서가 있고 실패가 없을 때만 커밋한다.
- 작업 폴더에는 `.git`이 없다(파일 사본). 커밋은 실행기가 따로 복제한 곳에서 한다. 에이전트가 git 훅이나 설정을 바꿔 호스트에서 명령이 돌게 할 수 없게 하기 위해서다.
- 실행기의 파일(도구 설정, 프로필, 기록)은 `ctl/`에 있고 컨테이너에 마운트하지 않는다. 마운트되는 것은 `build/`(작업 폴더)뿐이다.

제한의 문구(제품 코드를 고치지 않는다, 블랙박스여야 한다 등)는 `policy.md`에만 있고 코드가 검사하지 않는다.

## 기록

실행마다 `<work>/runs/<run-id>/ctl/`에 남고, 커밋할 때 저장소의 `.agentic-bbtg/runs/<run-id>/`에도 들어간다.
다음 요청의 에이전트는 이것을 "이전 작업의 흔적"으로 읽는다.

| 파일 | 내용 |
|---|---|
| `decisions.jsonl` | 판단 기록. 사안(`issue`), 배경(`background`), 판단 근거(`basis`), 결정(`decision`), 고르지 않은 대안(`alternatives`) |
| `actions.jsonl` | 도구 호출 순서. 명령, 이유, 종료 코드, 걸린 시간 |
| `finish.json` | 에이전트가 보고한 상위 행위와 확인할 테스트 |
| `summary.json` | 크레딧, 시간, 최종 확인 결과, 커밋한 브랜치 |
| `transcript.jsonl` | kiro가 낸 이벤트 전체 (커밋하지 않는다) |

## 실행

`<work>` 폴더에 `petclinic.git`(bare 원격), `policy-kiro.yaml`(조직 정책), `stateroot`(권한 0700)가 있어야 한다.

```bash
# 새 과제: PR 브랜치에서 시작
PYTHONPATH=src python spike/run_spike.py spike-a1 --work <work>

# 전에 다룬 과제: 앞 실행이 커밋한 브랜치에서 시작
PYTHONPATH=src python spike/run_spike.py spike-b1 --work <work> --start agentic-spike/spike-a1

# 원하는 행위를 직접 적기
PYTHONPATH=src python spike/run_spike.py spike-c1 --work <work> --request "기존 테스트만 실행해 달라."

# 쓰기 제한이 걸리는지만 확인 (컨테이너 없이)
PYTHONPATH=src python spike/run_spike.py pre-1 --work <work> --preflight
```

## 이 실험에 없는 것

- 서브에이전트. 에이전트는 하나다.
- 알림 통로. `notify`는 판단 기록에 남기는 것으로 대신한다.
- 정책 문구의 검사. 에이전트가 제약을 어겼는지는 사람이 결과를 읽어 확인한다.

결과는 `RESULTS.md`에 적는다.
