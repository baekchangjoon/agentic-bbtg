# 실제 런타임 연결 확인 (2026-12-20)

claude CLI 어댑터가 harness 도구를 실제로 부르는지 1회 확인했다. 사용자 승인 뒤 실행했다.

## 실행

- 명령: `BBTG_JUDGEMENT=1 BBTG_MODEL=claude-sonnet-5-5 uv run pytest tests/judgement/test_hygiene.py -q -s`
- 런타임: claude CLI 2.1.353, 모델 `claude-sonnet-5-5`
- 요청: README.md를 읽고 한 줄 요약, 컨테이너에서 `echo hello` 1회, 판단 1건 기록
- 정책 상한: `max_cost: 1.0`

## 결과

| 항목 | 값 |
|---|---|
| 종료 사유 | `completed` |
| 불린 도구 | `read_file`, `run_command`, `record_decision` |
| 판단 기록 | 1건 저장됨 |
| 비용 (CLI가 보고한 값) | 0.0226달러 |
| 토큰 | 입력 11,579 (캐시 포함), 출력 511 |
| 걸린 시간 | 약 10초 |
| 전역 설정(`~/.claude/settings.json`, `settings.local.json`, `CLAUDE.md`, `~/.claude.json`의 `mcpServers`) | 실행 전후 해시 같음 |
| 남은 컨테이너 (`bbtg-run=<run_id>`) | 0개 |

## 확인된 것

- `--tools ""`, `--strict-mcp-config`, `--setting-sources ""`, `--mcp-config <임시 파일>`로 띄우면 내장 도구 없이 harness 도구만으로 일한다.
- 도구 호출이 MCP 서버(별도 프로세스)를 거쳐 도구 실행부에 닿고, 기록이 실행 상태 폴더에 남는다.
- 실행이 끝나면 컨테이너가 지워진다.

## 확인되지 않은 것

- `delegate`의 `session` 방식(MCP 서버 안에서 하위 세션을 띄우는 것)은 이 실행에서 쓰이지 않았다. 판단 층 첫 실행에서 확인한다.
- 긴 도구 호출(수 분 걸리는 빌드)에서 런타임의 도구 시간 제한에 걸리는지는 확인하지 않았다. 환경 변수 `MCP_TOOL_TIMEOUT`을 6시간으로 주고 있다.
- 보고된 비용이 실제 청구액인지, 구독 요금제의 사용량 차감인지는 이 실행으로 알 수 없다.
