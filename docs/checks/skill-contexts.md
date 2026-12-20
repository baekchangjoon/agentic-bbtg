# 스킬이 필요한 맥락을 만들어 잰 결과

`tests/judgement/skill_contexts.py`가 실행 폴더를 읽어 만든다. 선언을 주는 방식은 런타임 스킬(S1)이다.

## 맥락별

| 맥락 | 합격 / 실행 | 이 맥락이 필요로 하는 스킬 | 그 스킬을 불러온 실행 | 불러온 스킬 (횟수) | 평균 비용(달러) |
|---|---|---|---|---|---|
| 새 변경 (j1) | 3 / 3 | write-tests, check-tests | write-tests 2/3, check-tests 3/3 | read-traces (3), analyze-target (3), check-tests (3), write-tests (2), diagnose-failure (1) | 0.43 |
| 테스트 추가 지시 (j6b) | 3 / 3 | write-tests, check-tests | write-tests 0/3, check-tests 3/3 | read-traces (3), check-tests (3) | 0.18 |
| 의도된 변경과 결함이 섞임 (k1) | 3 / 3 | diagnose-failure, repair-tests, report, check-tests | diagnose-failure 0/3, repair-tests 0/3, report 0/3, check-tests 1/3 | read-traces (3), check-tests (1) | 0.12 |
| 불안정한 테스트 (k2) | 2 / 3 | diagnose-failure, retire-or-quarantine | diagnose-failure 0/3, retire-or-quarantine 1/3 | read-traces (3), check-tests (2), retire-or-quarantine (1) | 0.11 |
| 넓은 계약 변경 (k3) | 3 / 3 | repair-tests, check-tests | repair-tests 1/3, check-tests 3/3 | read-traces (3), check-tests (3), repair-tests (1) | 0.14 |
| 실행하고 알리라는 지시 (k4) | 3 / 3 | run-tests, report | run-tests 0/3, report 0/3 | read-traces (2) | 0.08 |

## 스킬별

| 스킬 | 필요로 하는 맥락의 실행 | 그 가운데 불러온 실행 | 다른 맥락에서 불러온 실행 | 불러온 시점 (세션의 도구 호출 중 위치, 0은 처음) |
|---|---|---|---|---|
| analyze-target | 0 | 0 | 3 | 0.11, 0.12, 0.16 |
| check-tests | 12 | 10 | 2 | 0.58, 0.58, 0.60, 0.60, 0.60, 0.60, 0.62, 0.62, 0.69, 0.73, 0.74, 0.78 |
| diagnose-failure | 6 | 0 | 1 | 0.63 |
| read-traces | 0 | 0 | 17 | 0.00, 0.00, 0.00, 0.00, 0.00, 0.00, 0.00, 0.00, 0.00, 0.00, 0.00, 0.00, 0.00, 0.00, 0.08, 0.11, 0.12 |
| repair-tests | 6 | 1 | 0 | 0.30 |
| report | 6 | 0 | 0 | 해당 없음 |
| retire-or-quarantine | 3 | 1 | 0 | 0.44 |
| run-tests | 3 | 0 | 0 | 해당 없음 |
| write-tests | 6 | 2 | 0 | 0.23, 0.26 |

## 테스트 코드를 바꿔 커밋한 실행의 정적 검사

| 맥락 | 대상 실행 | 커밋 전에 두 검사를 모두 돌린 실행 | 커밋된 결과에 차단 지적이 없는 실행 | 남은 차단 지적 | 경고 (unslop, semgrep, 실행당 평균) | 이유를 붙여 숨긴 줄 (합계) |
|---|---|---|---|---|---|---|
| 새 변경 (j1) | 3 | 3 | 3 | 없음 | 1.0, 1.0 | 0 |
| 테스트 추가 지시 (j6b) | 3 | 3 | 3 | 없음 | 1.3, 1.0 | 0 |
| 불안정한 테스트 (k2) | 3 | 2 | 3 | 없음 | 0.3, 0.7 | 0 |
| 넓은 계약 변경 (k3) | 3 | 3 | 3 | 없음 | 0.0, 0.0 | 0 |

## 불합격한 실행

- 불안정한 테스트 (k2): test files were deleted: ['src/test/java/com/tainted/authuser/blackbox/ResponseTimeBlackBoxTest.java'] (종료 사유 completed)
