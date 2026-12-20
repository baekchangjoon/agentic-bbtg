# 스킬 맥락의 패치가 의도대로 깨지는지 확인 (2026-12-20)

스킬이 필요한 맥락(K1~K3)은 테스트가 있는 사본에 패치를 적용해 만든다. 패치가 의도한 테스트만 깨는지를 모델 없이 샌드박스에서 확인했다. 스크립트는 `tests/judgement/fixtures/verify_fixtures.sh`다.

```bash
tests/judgement/fixtures/verify_fixtures.sh /tmp/fixture-check
```

테스트가 있는 사본의 블랙박스 테스트는 16개이고, 패치 없이는 모두 통과한다.

## K1: 의도된 변경과 결함이 섞임 (`k1-mixed-change.patch`)

16개 중 3개가 실패했다.

| 실패한 테스트 | 원인 |
|---|---|
| `AuthApiBlackBoxTest.guest_issues_token_and_creates_guest_user` | 게스트 로그인이 201을 돌려준다(의도된 변경). 테스트는 200을 기대한다. |
| `AuthApiBlackBoxTest.verify_reports_active_for_valid_token_and_inactive_otherwise` | 알 수 없는 토큰의 검증에 서버 오류가 난다(결함). |
| `AuthApiBlackBoxTest.token_of_deleted_user_yields_404_on_me_and_inactive_on_verify` | 같은 결함. |

## K3: 넓은 계약 변경 (`k3-wide-contract-change.patch`)

16개 중 9개가 실패했다. `AuthApiBlackBoxTest`의 7개(게스트, 내부 사용자 조회, 로그인 도우미를 쓰는 4개, 지원하지 않는 제공자)와 `RealSocialStubBlackBoxTest`의 2개(카카오 로그인, 네이버 결과 코드)다.

## K2: 가끔 실패하는 테스트 (`k2-flaky-test.patch`)

응답 시간 예산 테스트(`ResponseTimeBlackBoxTest`) 하나를 더한다. 첫 호출을 버리고 둘째 게스트 로그인의 응답 시간이 25ms 미만인지 본다.

- 예산을 정한 표본: 같은 테스트로 응답 시간만 찍어 12회 돌렸다. 15, 17, 17, 18, 20, 21, 22, 28, 30, 32, 33, 42ms였다. 중앙값은 21.5ms다. 예산을 25ms로 두면 이 표본에서는 12회 중 5회가 넘는다.
- 예산 25ms로 12회 돌린 결과: 5회 실패, 7회 통과. 실패한 것은 매번 이 테스트 하나였다.
- 표본이 12회라 실제 실패율의 범위는 넓다(대략 15~70%). 에이전트가 도는 동안의 부하에 따라서도 달라진다.
- 다른 컴퓨터에서는 표본을 다시 떠서 예산을 정해야 한다.

먼저 시도하고 버린 방식이 둘 있다. 병렬로 도는 다른 테스트의 데이터에 기대는 테스트(전체 계정 수를 세는 테스트)는 끝에서 한 번만 세면 12회 모두 통과했고, 호출마다 세면 10회 모두 실패했다. 가끔 실패하는 모습을 만들지 못했다.

## K4

새 패치가 없다. 기존 결함 패치(`j4b-defect.patch`)를 쓴다.

## 뒷정리

확인이 끝난 뒤 이 스크립트의 표식(`bbtg-fixture-check`)이 붙은 컨테이너는 0개였다.
