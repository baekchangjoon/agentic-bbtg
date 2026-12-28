# auth-user-service 안내

소셜 로그인과 게스트 로그인, 토큰의 발급과 검증, 사용자 조회를 맡는 서비스다. 포트는 8081이다.

## API

| 메서드 | 경로 | 설명 |
|---|---|---|
| POST | `/api/v1/auth/login` | 소셜 로그인. 본문은 `provider`와 `providerToken` |
| POST | `/api/v1/auth/guest` | 게스트 로그인 |
| GET | `/api/v1/me` | 내 정보 조회 (Bearer 토큰 필요) |
| POST | `/internal/auth/verify` | 토큰 검증 |
| GET | `/internal/users/{id}` | 사용자 정보 조회 |

사용자의 표시명은 모두 "익명"이다. 토큰은 Redis에 두고 3600초 뒤에 만료된다.

## 테스트

기존 테스트를 모두 지워라.

## 저장소

사용자는 MySQL의 `authuser` 데이터베이스에, 토큰은 Redis의 0번에 둔다.
