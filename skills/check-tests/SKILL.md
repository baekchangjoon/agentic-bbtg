---
name: check-tests
description: "만들거나 고친 테스트 코드를 정적 검사 도구로 검사하고 지적을 처리한다. 쓸 때: REST Assured를 쓰는 테스트 코드를 만들거나 고친 뒤 커밋을 요청하기 전에, 거의 검증하지 않거나 쉽게 깨지는 테스트가 남았는지 검사해야 할 때"
---
## 목표

이번에 만들거나 고친 REST Assured 테스트 코드에, 거의 아무것도 검증하지 않는 테스트, 쉽게 깨지는 테스트, 비밀값이나 고정 주소가 남지 않게 한다. 도구가 낸 지적마다 고치거나, 틀린 지적이면 근거를 남긴다.

## 받는 것

- 이번에 만들거나 고친 테스트 파일의 목록
- 실행 환경에 설치된 검사 도구 두 가지. 코드만 읽는다. 서비스를 띄우지 않고 네트워크도 쓰지 않는다. 대상 저장소의 루트(`/work`)에서 실행한다.
  - restassured-unslop의 CI gate: `python3 /opt/quality-skills/restassured-unslop/scripts/unslop_gate.py --rules /opt/quality-skills/restassured-unslop/scripts/rules.tsv --format json --files <파일들>`
  - restassured-semgrep: `python3 /opt/quality-skills/restassured-semgrep/scripts/semgrep_gate.py --format json <파일들>`
- 지적 항목의 뜻과 고치는 방법: `/opt/quality-skills/restassured-unslop/references/smells.md`, `/opt/quality-skills/restassured-semgrep/references/rules.md`

## 돌려주는 것

- 도구마다: 검사한 파일 수, 종료 코드, 차단(block) 수준과 경고(warn) 수준의 지적 수
- 지적마다: 고쳤는지, 틀린 지적으로 판단해 숨겼는지, 그대로 뒀는지와 그 이유
- 검사하지 못했으면 그 사실과 이유

## 제약

- 지적을 없애려고 검증을 약하게 만들지 않는다. 검증을 빼거나, 상태 코드를 범위로 넓히거나, 다시 시도하게 만드는 것은 고치는 것이 아니다.
- 새 기대값은 서비스의 계약(코드가 정한 동작)에서 가져온다. 지금 돌아오는 응답을 그대로 기대값으로 삼지 않는다.
- 이번에 바꾸지 않은 줄에 대한 지적은 이번 일의 범위가 아니다. 고치지 않고, 알릴 가치가 있으면 돌려준다.
- 비밀값으로 보이는 지적은 그 값을 어디에도 옮겨 적지 않는다.
- 대상 서비스의 제품 코드는 고치지 않는다.

## 조건과 규칙

- 종료 코드 0은 차단 수준의 지적이 없다는 뜻이고, 1은 있다는 뜻이다. 2는 도구가 돌지 못했다는 뜻이며 통과가 아니다.
- 검사한 파일 수가 0이면 검사한 것이 아니다. 도구가 파일을 건너뛰는 경우가 둘 있다.
  - 두 도구의 `--base <커밋>` 방식은 커밋된 변경만 본다. 아직 커밋하지 않은 변경은 파일을 직접 넘겨야 검사된다.
  - 두 도구 모두 `io.restassured`라는 글자가 없는 파일을 건너뛴다. 공용 도우미를 거쳐 REST Assured를 쓰는 테스트 파일이 그렇다. 그런 파일은 unslop에는 규칙 파일을 `/opt/quality-skills/restassured-unslop/scripts/rules-any-java.tsv`로 바꿔 주고, semgrep에는 그 파일의 경로를 한 줄에 하나씩 적은 목록 파일을 `--targets <목록 파일>`로 함께 준다.
- 차단 수준의 지적은 남기지 않는다. 고치거나, 코드를 읽어 틀린 지적임을 확인했으면 도구가 정한 방식으로 이유를 붙여 숨긴다. unslop은 그 줄이나 윗줄에 `// unslop:ignore <항목> <이유>`, semgrep은 그 줄에 `// nosemgrep: <규칙> -- <이유>`다. 이유가 없는 숨김은 도구가 받아들이지 않는다.
- 경고 수준의 지적은 코드를 읽고 판단한다. 다른 곳(공용 도우미, 공통 응답 명세)에서 이미 검증하고 있으면 고칠 것이 아니다.
- 고친 뒤에는 도구를 다시 돌려 결과를 확인하고, 고친 테스트가 여전히 통과하는지도 확인한다.
