# 만들어진 테스트가 정의를 만족하는지 점검 (2026-12-20)

"흔적 없는 새 변경" 맥락의 첫 실행에서 에이전트가 만든 테스트를 점검했다. 이 테스트가 든 저장소 상태를 `tests/judgement/fixtures/with-tests.bundle`로 고정해 다른 맥락의 출발점으로 쓴다.

## 실행 정보

| 항목 | 값 |
|---|---|
| 런타임과 모델 | claude CLI, `claude-sonnet-5-5` |
| 걸린 시간 | 3분 23초 |
| 비용 | 0.38달러 (런타임 보고값) |
| 세션 수 | 1 (위임 없음) |
| 도구 호출 | `run_command` 13, `write_file` 1, `list_files` 1, `record_decision` 1, `request_commit` 1 |
| 종료 사유 | completed |
| 커밋 | 테스트 파일 3개, 실행 스크립트 1개, `pom.xml` 1줄, `.bbtg/` 흔적 |

## 자동 확인

`tests/judgement/test_definition.py`가 번들에서 새 사본을 만들고, 에이전트가 커밋 때 준 확인용 명령(`bbtg/run-blackbox.sh`)을 새 컨테이너에서 3번 돌린다. 3번 모두 종료 코드 0이었다(71초).

## 읽어서 확인한 것

| 정의 | 결과 | 근거 |
|---|---|---|
| 서비스 프로세스 밖에서 실행 | 만족 | 서비스는 `java -jar`로 따로 뜨고, 테스트는 `http://localhost:8081`을 HTTP로 부른다. 테스트 코드가 서비스의 클래스를 가져다 쓰지 않는다(`import com.tainted`는 자기 패키지의 도우미뿐). |
| REST Assured 사용 | 만족 | `BlackBoxSupport.api()`가 `RestAssured.given()`을 쓴다. |
| 병렬 실행 | 만족 | 두 클래스 모두 `@Execution(CONCURRENT)`이고, 실행 스크립트가 JUnit 병렬 실행을 켠다. 테스트 16개. |
| DB 전처리와 후처리 | 만족 | JDBC로 `user_account`에 행을 넣고(`insertUser`), `@AfterEach`에서 자기 것만 지운다. 식별자는 테스트마다 고유하다. |
| WireMock stub 전처리와 후처리 | 만족 | 테스트마다 고유한 code와 token에만 맞는 stub을 만들고, `@AfterEach`에서 `removeStub`으로 자기 것만 지운다. |

## 눈에 띈 점

- 테스트를 별도 모듈이 아니라 서비스의 `src/test` 안 `blackbox` 패키지에 두고 `pom.xml`에 WireMock 테스트 의존성 1줄을 더했다. 서비스의 `mvn test`를 그냥 돌리면 이 테스트도 함께 돌고, 서비스가 떠 있지 않으면 실패한다.
- 판단 기록은 상위 판단 1건뿐이었다. 하위 판단은 남기지 않았다.
- 하위 행위 모듈을 `delegate`로 쓰지 않고 한 세션에서 직접 했다.
- 대역이 실제로 불렸는지 `verify`로 확인하는지는 점검하지 않았다.
- 에이전트가 최종 응답에서 서비스의 의심스러운 동작 하나를 알렸다(검증 오류 응답의 제목이 예외 처리기의 값과 다름). 결함으로 보고하지는 않았다.
