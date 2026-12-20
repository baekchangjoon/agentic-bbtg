# 정책 파일 쓰는 법 (`run-declarative`)

`agentic-bbtg run-declarative`는 정책 파일 하나를 읽는다. 정책 파일에는 목표, 제약, 선호, 그리고 에이전트가 쓸 수 있는 도구와 도구별 조건을 적는다. 도구를 쓰는 순서는 적지 않는다. 순서를 적을 자리가 없고, 스키마 밖의 키는 거부된다.

- 기본 정책: `src/agentic_bbtg/declarative/policy.yaml` (`--policy`를 주지 않으면 이 파일을 쓴다)
- 스키마: `src/agentic_bbtg/schemas/declarative-policy.json`
- 다른 정책 쓰기: `agentic-bbtg run-declarative … --policy <파일>`

실행 명령과 종료 코드는 [README의 "선언형 실행" 절](../../README.md#선언형-실행-run-declarative)에, 구현하면서 정한 것들의 이유는 [decisions.md](decisions.md)에 있다.

## 정책이 쓰이는 곳

정책의 내용은 세 곳으로 간다.

| 정책의 부분 | 가는 곳 | 강제하는 것 |
|---|---|---|
| `goal`, `constraints`, `preferences` | 에이전트에게 보내는 프롬프트에 그대로 실린다 | 없음. 에이전트가 읽는 글이다 |
| `tools`의 `name` | 에이전트의 도구 목록(kiro 프로필과 MCP 도구 목록) | 목록에 없는 도구는 에이전트에게 보이지 않고, 불러도 가드가 거부한다 |
| `tools`의 `when`, `limits` | 가드 | 가드가 코드로 판정한다 |

`constraints`에 적은 문장은 가드가 읽지 않는다. 기본 정책의 제약 문장들은 가드가 코드로 하는 일을 에이전트에게 알려 주는 설명이다. 문장을 지워도 가드의 동작은 그대로고, 문장을 더해도 가드가 그것을 강제하지는 않는다.

## 최상위 키

| 키 | 필수 | 형식 | 내용 |
|---|---|---|---|
| `goal` | 예 | 빈 글이 아닌 문자열 | 이 실행의 목표 |
| `constraints` | 예 | 목록. 항목은 `id`(문자열)와 `rule`(문자열) 두 키만 가진다 | 지켜야 할 것. 프롬프트에 `- (<id>) <rule>` 꼴로 실린다. 빈 목록도 된다 |
| `preferences` | 예 | 문자열 목록 | 권장하는 일하는 방식. 빈 목록도 된다 |
| `tools` | 예 | 목록, 한 개 이상 | 에이전트에게 열어 줄 가드 도구 |
| `limits` | 아니오 | 아래 "`limits`" 참고 | 조직 정책의 상한보다 낮은 상한 |

이 다섯 개 말고 다른 키가 있으면 정책을 읽을 때 거부한다.

## 도구 항목

`tools`의 항목 하나는 다음 키를 가진다.

| 키 | 필수 | 내용 |
|---|---|---|
| `name` | 예 | 아래 아홉 개 가운데 하나. 같은 이름을 두 번 적으면 거부한다 |
| `does` | 예 | 도구가 하는 일. 에이전트에게 도구 설명으로 보인다 |
| `when` | 도구에 필수 조건이 있으면 예 | 조건 이름의 목록. 모두 참이어야 호출이 허용된다. 도구의 필수 조건(아래 표의 마지막 열)을 모두 적어야 하고, 다른 조건을 더 적을 수 있다. `facts`와 `finish`는 필수 조건이 없어 생략해도 된다 |

쓸 수 있는 도구 이름과 각 도구가 받는 인자는 코드에 고정돼 있다(`src/agentic_bbtg/declarative/policy.py`의 `TOOL_ARGUMENTS`). 정책으로 바꿀 수 없다. 모든 도구는 아래 인자에 더해 `reason`(왜 지금 이 호출인지)과 `alternatives`(고르지 않은 대안)를 받는다. 둘 다 필수이고 4000자까지다.

| 도구 | 인자 | 하는 일 | 필수 조건(기본 정책의 `when`과 같다) |
|---|---|---|---|
| `facts` | 없음 | 트리거 종류, 대상 목록(이름, 메서드, 경로), 슬롯 스키마, SUT 기본 URL, 남은 횟수(도구 호출, 대상별 `run`·`probe-sut`)를 돌려준다 | 없음 |
| `probe-sut` | `target`, `method`, `path`, `headers`(선택) | SUT에 읽기 요청 1건을 보내 상태 코드, 헤더, 본문(4000자까지)을 돌려준다 | `target_selected`, `under_probe_limit` |
| `write-spec` | `target`, `spec` | 대상의 spec(템플릿 슬롯 값) 전체를 저장한다. 슬롯 스키마에 맞지 않으면 저장하지 않고 틀린 위치를 돌려준다 | `target_selected` |
| `edit-spec` | `target`, `spec` | `write-spec`과 같은 일을 한다. spec 전체를 받는다 | `has_spec` |
| `render` | `target` | 현재 spec을 테스트 코드로 렌더링한다. 파일 내용은 돌려주지 않고 경로 목록만 준다 | `has_spec` |
| `validate` | `target` | 렌더링한 테스트에 경로, 정적 검사, 컴파일, 템플릿 일치 게이트를 돌린다 | `rendered_current` |
| `run` | `target` | 테스트를 실행해 연속 통과와 케이스별 커버리지 게이트를 돌린다. 실패하면 케이스별 기대 상태 코드와 실제 상태 코드를 돌려준다 | `validated_current`, `under_attempt_limit` |
| `defer` | `target` | 대상을 백로그로 보낸다. `reason`이 백로그 항목의 `note`가 된다 | `target_selected` |
| `finish` | `status` | 실행을 끝낸다. `status`는 `success`, `partial`, `stopped` 중 하나 | 없음(아래 "`finish`의 상태 규칙") |

`spec`은 JSON으로 256 KiB까지다. `probe-sut`의 인자 규칙은 README의 "탐침 규칙"에 있다. 요약하면 메서드는 GET과 HEAD, 헤더는 허용 목록의 이름만, 쿼리 파라미터는 이름에 `method`가 들어 있으면(퍼센트 디코딩과 소문자 변환 뒤) 거부한다.

## 조건 이름

`when`에 쓸 수 있는 이름은 여섯 개다(`src/agentic_bbtg/declarative/conditions.py`). 조건은 가드가 대상별로 가진 상태만 본다. 대상이 없는 호출이나 목록에 없는 대상에 대해서는 여섯 개 모두 거짓이다.

가드가 대상마다 세는 값:

- `spec_version`: `write-spec`이나 `edit-spec`이 저장에 성공할 때마다 1 오른다. 처음은 0.
- `rendered_version`: `render`가 성공하면 그때의 `spec_version`이 된다. 실패하면 0이 된다.
- `validated_version`: `validate`가 성공하면 그때의 `rendered_version`이 된다. `validate`가 실패하거나 `render`를 부르면(성공·실패 무관) 0이 된다.
- `last_run`: 마지막 `run`의 결과. `render`나 `validate`를 부르면(성공·실패 무관) 없어진다.
- `runs`: `run`을 부른 횟수. 통과·실패와 무관하게, 게이트가 돌기 전에 오른다.
- `probes`: `probe-sut`를 부른 횟수. 요청이 실패해도 오른다.
- `deferred`: `defer`가 성공하면 참.

| 조건 | 참인 때 |
|---|---|
| `target_selected` | 대상이 `facts`의 대상 목록에 있고 `deferred`가 아니다 |
| `has_spec` | `spec_version > 0` |
| `rendered_current` | `0 < rendered_version == spec_version`. spec을 고친 뒤 다시 렌더링하지 않았으면 거짓이다 |
| `validated_current` | `0 < validated_version == rendered_version == spec_version`. 현재 spec을 렌더링하고 검증까지 통과한 상태다 |
| `under_attempt_limit` | `runs < limits.runs_per_target` |
| `under_probe_limit` | `probes < limits.probes_per_target` |

조건이 거짓이면 가드는 도구를 실행하지 않고 거부한다. 거부 응답의 `unmet`에 거짓인 조건 이름이 들어 있다.

`target`을 받는 도구는 `when`에 무엇을 적었든 대상이 목록에 있고 `defer`되지 않았는지를 먼저 검사한다.

다시 렌더링하거나 검증하면 그 뒤 단계는 처음부터다. 통과한 대상에 `render`를 다시 부르면 검증과 통과가 없어져, `validate`와 `run`을 다시 해야 통과한 대상이 된다. `validate`를 다시 부르면(성공해도) 통과가 없어져 `run`을 다시 해야 한다. 이때 `run` 횟수가 한 번 더 든다([decisions.md](decisions.md) D-31).

### 필수 조건: 정책은 조건을 더할 수만 있다

도구마다 필수 조건이 코드에 정해져 있다(`src/agentic_bbtg/declarative/policy.py`의 `MANDATORY_CONDITIONS`). 위 "도구 항목" 표의 마지막 열이 그것이다.

| 도구 | 필수 조건 |
|---|---|
| `probe-sut` | `target_selected`, `under_probe_limit` |
| `write-spec` | `target_selected` |
| `edit-spec` | `has_spec` |
| `render` | `has_spec` |
| `validate` | `rendered_current` |
| `run` | `validated_current`, `under_attempt_limit` |
| `defer` | `target_selected` |
| `facts`, `finish` | 없음 |

- 정책의 도구 항목이 필수 조건을 하나라도 빼면 정책을 읽을 때 거부한다(종료 코드 2). 오류 메시지에 도구 이름과 빠진 조건 이름이 나온다.
- 정책은 여섯 개 조건 가운데 다른 것을 더 적어 도구를 더 엄격하게 만들 수 있다. 예: `render`에 `under_attempt_limit`을 더하면 `run` 횟수를 다 쓴 대상은 렌더링도 거부된다.
- 가드는 정책이 무엇을 담고 있든 "필수 조건과 정책의 `when`을 합친 것"으로 판정한다. 그래서 대상당 `run` 상한, `probe-sut` 상한, "현재 spec을 렌더링하고 검증한 뒤에만 `run`"은 정책 파일을 어떻게 쓰든 걸린다([decisions.md](decisions.md) D-32).

## `finish`의 상태 규칙

`finish`는 `when`이 아니라 `status`별 규칙으로 판정한다. 정책으로 바꿀 수 없다.

"통과한 대상"은 `defer`되지 않았고, 최신 `run`이 게이트를 통과했고, 그 `run`이 현재 spec(`spec_version == validated_version`)으로 돈 대상이다. 통과한 뒤 spec을 고치거나, 다시 렌더링하거나, 다시 검증하면 통과한 대상이 아니다.

"열려 있는 대상"은 통과하지 못했고, `defer`되지 않았고, `runs < limits.runs_per_target`인 대상이다.

| `status` | 허용되는 때 |
|---|---|
| `success` | 모든 대상이 통과한 대상이다 |
| `partial` | 열려 있는 대상이 없고, 통과한 대상이 하나 이상이다 |
| `stopped` | 열려 있는 대상이 없고, 통과한 대상이 없다 |

도구 호출 수가 상한(`limits.tool_calls_per_run`)에 닿은 뒤에는 "열려 있는 대상이 없고"라는 조건이 빠진다([decisions.md](decisions.md) D-39). 상한 다음 번째 호출부터다.

| `status` | 상한에 닿은 뒤 허용되는 때 |
|---|---|
| `success` | 모든 대상이 통과한 대상이다(그대로) |
| `partial` | 통과한 대상이 하나 이상이다 |
| `stopped` | 통과한 대상이 없다 |

이때 다른 호출의 거부 메시지는 지금 받는 상태를 적는다. 예: `tool call limit reached (80 per run); only finish with status partial is accepted`. 열린 채 남은 대상은 백로그에 사유 `cap`으로 들어간다(시도 횟수는 오르지 않는다).

`finish`가 허용되면 그 뒤의 호출은 모두 거부된다. 거부된 `finish`는 실행을 끝내지 않는다.

에이전트가 `finish`를 부르지 않고 세션을 끝내도 실행은 정상 마감된다. 커밋되는 것은 에이전트의 `status`와 무관하게 가드가 통과로 기록한 대상뿐이다.

## `limits`

조직 정책이 상한을 정하고, 정책 파일은 그보다 낮은 값만 줄 수 있다. 같은 값은 된다. 높은 값을 주면 정책을 읽을 때 거부한다.

| 키 | 뜻 | 조직 정책의 값이 오는 곳 | 기본값 | 최솟값 |
|---|---|---|---|---|
| `runs_per_target` | 한 대상에 `run`을 부를 수 있는 횟수 | `limits.regenerate_loop` | 3 | 1 |
| `probes_per_target` | 한 대상에 `probe-sut`를 부를 수 있는 횟수 | `declarative.probes_per_target` | 5 | 0 |
| `tool_calls_per_run` | 한 실행의 가드 도구 호출 수. 거부된 호출도 센다 | `declarative.tool_calls_per_run` | 80 | 1 |

`limits`를 적지 않은 키는 조직 정책의 값을 그대로 쓴다. 도구 호출 수가 상한에 닿으면 `finish`만 받고, 그때는 열린 대상이 있어도 받는다(위 "`finish`의 상태 규칙"). 상한을 넘은 뒤 거부된 호출은 처음 20건까지만 호출 기록에 남는다.

세션 시간 상한(`declarative.session_timeout_sec`)과 탐침 한 번의 시간 상한(`declarative.probe_timeout_sec`)은 정책 파일에서 바꿀 수 없다. 조직 정책에서만 바꾼다.

## 가드가 호출 하나를 검사하는 순서

가드는 아래 순서로 검사하고, 처음 걸린 것으로 거부한다(`src/agentic_bbtg/declarative/guard.py`). 이 순서는 호출 하나 안에서 검사하는 순서이고, 도구를 쓰는 순서와는 관계가 없다.

| # | 검사 | 걸리면 |
|---|---|---|
| 0 | 세션이 끝났는가(가드 서버가 접수를 멈춤), 가드가 앞선 호출을 기록하지 못했는가 | 거부. `session is over` 또는 `guard is broken: could not record a call`. 이 호출은 세지 않고 기록하지 않는다 |
| 1 | 실행이 이미 `finish`로 끝났는가 | 거부 |
| 2 | 도구 이름이 정책의 `tools`에 있는가 | 거부. 응답에 쓸 수 있는 도구 이름이 온다 |
| 3 | 인자 형식: 객체인가, 모르는 인자가 없는가, 빠진 인자가 없는가, 형식이 맞는가, `spec`이 256 KiB 이하인가 | 거부. 응답에 틀린 위치가 온다(값은 인용하지 않는다) |
| 4 | `reason`과 `alternatives`가 공백이 아닌 글인가 | 거부 |
| 5 | `reason`, `alternatives`, `spec`에 비밀값 모양의 글이 없는가 | 거부. 응답에 필드 이름만 온다 |
| 6 | 실행당 도구 호출 수가 상한 안인가(`finish`는 면제) | 거부. 응답에 지금 받는 `finish` 상태가 온다 |
| 7 | `target`을 받는 도구라면 대상이 `facts`의 목록에 있고 `defer`되지 않았는가 | 거부. `unmet`에 `target_selected` |
| 8 | `finish`라면 `status` 규칙을 만족하는가 | 거부. 응답에 걸린 대상 이름이 온다 |
| 9 | 도구의 필수 조건과 정책의 `when` 조건이 모두 참인가 | 거부. `unmet`에 거짓인 조건 이름(필수 조건이 먼저) |

아홉 개를 모두 지나면 도구를 실행한다. 그 뒤에 하는 일:

- 도구의 응답을 비밀값 검사에 통과시킨다. 걸리면 내용을 `response withheld: secret-like content`로 바꾼다. `run`과 `validate`는 케이스 이름과 상태 코드 숫자만 남긴다. 도구의 성공·실패 결과는 바꾸지 않는다(`facts`와 `probe-sut`만 실패로 답한다).
- 허용이든 거부든 호출 수를 1 올리고, 호출 기록 한 줄을 남기고, 상태 파일을 다시 쓴다(0번에서 거부된 호출과, 도구 호출 상한을 넘은 뒤 21건째부터의 거부는 기록하지 않는다). 기록이나 상태를 쓰지 못하면 그 호출은 `fail`로 답하고 가드는 그 뒤의 호출을 모두 거부하며, 그 실행은 아무것도 커밋하지 않는다(D-41).

응답의 `outcome`은 세 가지다. `ok`는 허용되고 도구가 성공한 것, `fail`은 허용됐지만 도구가 실패한 것(게이트 실패, 스키마에 맞지 않는 spec, 응답 없는 탐침), `rejected`는 가드가 거부해 도구가 돌지 않은 것이다.

## 정책이 거부되는 경우

정책에 문제가 있으면 에이전트를 시작하지 않고 프롬프트도 보내지 않는다. 명령은 표준 오류에 `agentic-bbtg run-declarative: policy: <파일>: <이유>`를 쓰고 종료 코드 2로 끝난다.

| 경우 | 오류 메시지의 예 |
|---|---|
| 최상위에 모르는 키(`steps`, `order` 등) | `/: Additional properties are not allowed ('steps' was unexpected)` |
| 도구 항목에 모르는 키 | `/tools/1: Additional properties are not allowed ('after' was unexpected)` |
| 필수 키 누락 | `/: 'preferences' is a required property` |
| 모르는 도구 이름 | `/tools/7/name: 'shell' is not one of ['facts', 'probe-sut', …]` |
| 같은 도구를 두 번 적음 | `tool 'facts' is listed twice` |
| 모르는 조건 이름 | `tool 'write-spec': unknown condition 'no_such_condition' (known: has_spec, …)` |
| 도구의 필수 조건이 빠짐 | `tool 'run': mandatory condition 'under_attempt_limit' is missing from when (needed: validated_current, under_attempt_limit); a policy may add conditions, not remove them` |
| 조직 정책보다 높은 상한 | `limits.runs_per_target is 5, above the organisation's 3; a policy may only lower a limit` |
| YAML이 아니거나 읽을 수 없음, 최상위가 매핑이 아님 | `not valid YAML: …`, `cannot read: …`, `top level must be a mapping` |

`--policy`가 가리키는 파일이 없으면 `--policy: no such file`을 쓰고 종료 코드 2로 끝난다.

## 예시: 기본 정책과 다른 정책

탐침과 `edit-spec`을 빼고, 대상당 `run`을 2회, 실행당 도구 호출을 40건으로 낮춘 정책이다. 조직 정책의 상한이 기본값(3, 5, 80)일 때 유효하다.

```yaml
goal: >-
  이번 변경으로 생긴 REST 대상마다 게이트를 통과하는 블랙박스 테스트를 만든다.
  두 번 안에 통과시키지 못한 대상은 백로그로 보낸다.

constraints:
  - id: spec-only
    rule: 테스트 코드는 render만 만든다. 고칠 수 있는 것은 대상의 spec뿐이다.
  - id: no-probe
    rule: 이 정책에는 probe-sut가 없다. 기대 상태 코드는 스냅샷의 소스와 run의 실패 결과에서 찾는다.

preferences:
  - run이 한 번 실패하면 실패 결과의 기대값 대 실제값을 보고 spec을 고친다.

tools:
  - name: facts
    does: 대상 목록, 슬롯 스키마, 남은 횟수를 돌려준다.
  - name: write-spec
    does: 대상의 spec 전체를 쓴다. 고칠 때도 이 도구로 전체를 다시 쓴다.
    when: [target_selected]
  - name: render
    does: 대상의 현재 spec을 테스트 코드로 렌더링한다.
    when: [has_spec]
  - name: validate
    does: 렌더링한 테스트에 경로, 정적 검사, 컴파일, 템플릿 일치 게이트를 돌린다.
    when: [rendered_current]
  - name: run
    does: 테스트를 실행한다. 실패하면 케이스별 기대값 대 실제값을 돌려준다.
    when: [validated_current, under_attempt_limit]
  - name: defer
    does: 대상을 사유와 함께 백로그로 보낸다.
    when: [target_selected]
  - name: finish
    does: 실행을 끝낸다. status는 success, partial, stopped 중 하나다.

limits:
  runs_per_target: 2
  tool_calls_per_run: 40
```

실행:

```
agentic-bbtg run-declarative --repo <checkout> --trigger pr --event event.json \
  --org-policy org-policy.yaml --run-id pr-7-d1 --policy my-policy.yaml
```

도구를 뺄 때 알아 둘 것:

- `facts`를 빼면 에이전트가 대상 목록과 슬롯 스키마를 알 방법이 없다.
- `write-spec`을 빼면 spec을 처음 만들 수 없다(`edit-spec`은 기본 정책에서 `has_spec`을 요구한다).
- `render`, `validate`, `run` 가운데 하나라도 빼면 어떤 대상도 통과할 수 없다.
- `finish`를 빼도 실행은 마감된다. 에이전트가 세션을 끝내거나 시간 상한에 닿으면 가드가 통과로 기록한 대상만 커밋된다.

## 정책으로 할 수 없는 것

- **순서 정하기.** "A 다음에 B"를 적을 키가 없다. 호출이 허용되는지는 `when` 조건과 대상의 상태로만 정해진다. 기본 정책에서 `write-spec` 뒤에야 `render`가 되는 것은 `render`의 조건 `has_spec`이 그때 참이 되기 때문이다.
- **새 도구 추가.** 도구 이름은 스키마의 아홉 개로 고정이다. 도구를 더하려면 스키마(`declarative-policy.json`), 인자 표(`policy.py`의 `TOOL_ARGUMENTS`), 가드의 처리 함수(`guard.py`), 도구 백엔드(`backend.py`, `pipeline_backend.py`)를 고쳐야 한다.
- **새 조건 추가.** 조건은 `conditions.py`의 `CONDITIONS`에 있는 여섯 개뿐이다. 새 조건은 그 표에 판정 함수를 더해야 쓸 수 있다.
- **도구 인자 바꾸기, `finish` 규칙 바꾸기.** 코드에 고정돼 있다.
- **상한 올리기.** `limits`는 낮추기만 된다. 올리려면 조직 정책을 바꾼다.
- **조건 빼기.** 도구의 필수 조건은 뺄 수 없다. 조건은 더하기만 된다.
- **대상 고르기.** 대상 목록은 정책이 아니라 기존 규칙 표가 트리거와 변경 내용으로 정한다([decisions.md](decisions.md) D-04). 에이전트는 그 목록 안에서 무엇을 먼저 할지, 어떻게 할지, 포기할지를 정한다.
- **탐침 범위 넓히기.** `probe-sut`의 메서드(GET, HEAD), 허용 헤더 목록, 그리고 이름에 `method`가 든 쿼리 파라미터를 거부하는 규칙은 코드에 고정돼 있다(D-06, D-27, D-36).
- **읽기·검색 제한.** 에이전트의 파일 읽기와 검색(kiro의 `read`, `grep`, `glob`)은 가드를 거치지 않는다. 스냅샷 밖을 가리키면 세션이 위반으로 끝나지만, 정책으로 범위를 조절할 수는 없고 사유·대안 기록도 남지 않는다.
