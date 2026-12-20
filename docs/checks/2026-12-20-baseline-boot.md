# 출발점 사본이 컨테이너 한 개 안에서 뜨는지 확인 (2026-12-20)

판단 층 수용 테스트를 쓰기 전에, 시험 대상 서비스를 기본 실행 범위 정책(컨테이너 한 개, Docker 소켓 없음) 안에서 띄울 수 있는지 손으로 확인했다. 이 기록은 에이전트에게 주지 않는다.

## 대상

- `tests/judgement/fixtures/build_baseline.sh`로 만든 출발점 사본
- 원본: `github.com/baekchangjoon/tainted-spring-auth-user` 커밋 `c269e2a`
- 바꾼 것: `graphrag-blackbox/` 삭제, git 이력 삭제, 외부 호출 주소 설정화 패치(`patches/baseline-external-urls.patch`)

## 한 일

`bbtg-sandbox:local` 컨테이너 한 개 안에서 다음을 했다.

- MySQL을 띄우고 root 비밀번호를 서비스 설정값으로 맞춘 뒤 `authuser` DB를 만들었다.
- Redis를 띄웠다.
- JDK 17로 `mvn -q -DskipTests package`를 돌렸다.
- 만들어진 jar를 실행했다.

## 결과

| 항목 | 값 |
|---|---|
| `/actuator/health` | `{"status":"UP"}` |
| `POST /api/v1/auth/guest` | 토큰이 든 200 응답 |
| 전체 걸린 시간 | 41초 (의존성 내려받기 포함) |
| 끝난 뒤 남은 컨테이너 | 0개 |

## 결론

서비스, MySQL, Redis를 컨테이너 한 개 안의 프로세스로 띄울 수 있다. 실행 범위 정책을 넓힐 필요가 없다.

## 시험 대상에 대해 알게 된 것

- 원본은 카카오와 네이버 호출 주소가 코드에 절대 주소로 박혀 있고, 기본값이 `mode=mock`이라 외부 호출을 하지 않는다. 서비스 밖의 테스트가 이 호출을 대역으로 돌릴 수 없다.
- 사용자가 출발점 사본에 주소 설정화 패치를 넣기로 정했다. 패치는 `social.kakao.token-url`, `social.kakao.userinfo-url`, `social.naver.userinfo-url` 설정을 더한다. 비워 두면 원래 주소를 쓴다.
