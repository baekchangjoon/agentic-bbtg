# 기준 테스트 결과 (분기 시점)

선언형 변형 작업을 시작하기 전, 분기 시점 커밋에서 기존 테스트가 어떤 상태였는지 적은 문서다.
REQ-027의 "분기 시점에 통과하던 테스트"는 이 문서의 실패 목록에 없는 테스트를 뜻한다.

## 대상과 환경

| 항목 | 값 |
|---|---|
| 커밋 | `eba129f` (`eba129f13373ffd654dfa54bf3dbab34b16cea5f`) |
| 측정일 | 2026-12-20 |
| 실행 위치 | `/Users/changjoonbaek/agentic-bbtg-declarative-baseline` (`eba129f`에 detached로 만든 별도 worktree) |
| Python | 3.12.13 (`/Users/changjoonbaek/agentic-bbtg-declarative/.venv`, `/opt/homebrew/bin/python3.12`로 생성, `pip install -e '.[test]'`) |
| OS, 파일 시스템 | macOS (Darwin 27.0.0), APFS(대소문자 구분 안 함) |
| git | 2.45.0 |

본 체크아웃(`agentic-bbtg-declarative`)에서는 다른 작업자가 소스를 고치고 있었기 때문에, 기준 측정은 별도 worktree에서 했다.
인터프리터는 본 체크아웃의 `.venv`를 빌려 썼고, `PYTHONPATH=src`로 기준 worktree의 소스를 먼저 읽게 했다.
같은 환경에서 `import agentic_bbtg; print(agentic_bbtg.__file__)`를 실행해
`/Users/changjoonbaek/agentic-bbtg-declarative-baseline/src/agentic_bbtg/__init__.py`가 나오는 것을 확인했다(editable 설치 쪽이 아니다).

## 명령

```sh
cd /Users/changjoonbaek/agentic-bbtg-declarative-baseline

env -u SECRETARY_ROOT GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1 PYTHONPATH=src \
  /Users/changjoonbaek/agentic-bbtg-declarative/.venv/bin/pytest -q --ignore=tests/e2e -rfEsxX

env -u SECRETARY_ROOT GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1 PYTHONPATH=src \
  /Users/changjoonbaek/agentic-bbtg-declarative/.venv/bin/pytest -q tests/e2e -rfEsxX
```

`-rfEsxX`는 실패·건너뜀·xfail 목록을 요약에 찍기 위한 옵션이며 선택되는 테스트는 바꾸지 않는다.
`-m`은 건드리지 않았다. `pyproject.toml`의 기본값 `not docker and not semgrep and not kiro and not bbtg and not maven`이 그대로 적용됐다.
kiro-cli와 docker는 실행하지 않았다.

환경 변수를 두는 이유:

- `GIT_CONFIG_GLOBAL=/dev/null`, `GIT_CONFIG_NOSYSTEM=1`: 이 Mac의 전역 git 설정(`core.hooksPath` 등)이 테스트가 만드는 임시 저장소에 끼어들지 않게 한다.
- `env -u SECRETARY_ROOT`: 이 변수가 설정돼 있으면 기존 테스트가 떨어진다.
- 두 가지를 빼면 기존 테스트 64건이 떨어진다(계획서의 실측 I-18, I-19).

## 결과

| 묶음 | passed | failed | skipped | deselected | xfailed | xpassed | error | 걸린 시간 |
|---|---|---|---|---|---|---|---|---|
| `--ignore=tests/e2e` | 3184 | 5 | 5 | 28 | 0 | 0 | 0 | 1078.22초 (17분 58초) |
| `tests/e2e` | 65 | 1 | 8 | 77 | 1 | 0 | 0 | 133.98초 (2분 13초) |
| 합계 | 3249 | 6 | 13 | 105 | 1 | 0 | 0 | 약 20분 12초 |

## 실패한 테스트 (6건)

여섯 건 모두 한 번씩 따로 다시 돌렸고, 모두 다시 실패했다. 우연히 떨어진 것이 아니라 이 Mac의 환경 때문에 항상 떨어진다.

| # | 테스트 id | 원인 |
|---|---|---|
| 1 | `tests/test_snapshot.py::test_bypass_attempt_is_blocked[more-agent-configs]` | 픽스처가 `.github/…`와 `.GitHub/Agents/x.md`를 함께 둔다. APFS는 대소문자를 구분하지 않아 둘이 같은 디렉터리가 되고, `.github/workflows/ci.yml`은 남아야 하므로 `.GitHub`이 "남아 있다"고 판정된다(`AssertionError: .GitHub`). |
| 2 | `tests/test_acceptance.py::test_criterion_2_every_bypass_attempt_is_blocked` | 1번과 같은 픽스처를 쓴다. 차단 483/484, 떨어진 한 건이 T16 `more-agent-configs`다. |
| 3 | `tests/test_kiro_adapter.py::test_cancel_then_kill_process_group` | 테스트의 `alive()`가 `/proc/<pid>/stat`을 읽는다. macOS에는 `/proc`이 없어 살아 있는 프로세스도 죽은 것으로 나온다. 취소 전 `assert alive(agent_pid)`에서 떨어진다. |
| 4 | `tests/test_snapshot.py::test_partial_clone_never_fetches` | 기대하는 오류 문구는 `could not fetch` 또는 `lazy fetching disabled`인데, git 2.45.0은 `no blob: <sha> missing`만 낸다. git 버전에 따라 문구가 다른 것으로 보인다(추정). |
| 5 | `tests/test_snapshot.py::test_cat_file_errors_are_surfaced` | 4번과 같다. 기대 `no blob.*could not fetch`, 실제 `no blob <sha> (<sha> missing)`. |
| 6 | `tests/e2e/test_harness_selftest.py::test_invariants_pass_on_a_clean_run_and_catch_violations` | 임시 저장소의 작업 브랜치에 `.codegraph/.gitignore`가 커밋돼 불변식 I1에 걸린다. 아래 설명 참고. |

### 6번의 원인: 전역 post-checkout 훅

- `tests/e2e/harness/target_repo.py`의 `git_env()`는 `GIT_`으로 시작하는 환경 변수를 모두 지운 뒤 자기 값을 넣는다. 이때 `GIT_CONFIG_GLOBAL=/dev/null`도 지워진다(`GIT_CONFIG_NOSYSTEM=1`은 다시 넣는다).
- 그래서 e2e 하네스가 부르는 git은 `~/.gitconfig`를 읽고, 거기 있는 `core.hooksPath = ~/.config/git/hooks`가 적용된다.
- 그 디렉터리의 `post-checkout` 훅은 브랜치 체크아웃 때 `.codegraph`가 없으면 `codegraph init`을 실행한다.
- `_fake_run`의 `git checkout -B agentic-bbtg/work/<run>`에서 훅이 돌아 `.codegraph/.gitignore`와 `codegraph.db`가 생기고, 이어지는 `git add -A`가 `.codegraph/.gitignore`를 커밋한다(`.gitignore` 내용이 `*`와 `!.gitignore`라서 db는 빠진다).
- 빈 임시 저장소에서 확인했다. `GIT_CONFIG_GLOBAL`을 지우고 `git checkout -B`를 하면 `.codegraph/`가 생기고, `/dev/null`로 두면 생기지 않는다.
- `init.templateDir`은 설정돼 있지 않다. 템플릿이 아니라 훅이 만든다.

## 건너뛴 테스트 (13건)

| 위치 | 수 | 사유 |
|---|---|---|
| `tests/test_gates.py:999` | 1 | setsid not on this machine |
| `tests/test_scenario_fixtures.py:238` | 1 | spec copy is git-ignored |
| `tests/test_schemas.py:227` | 1 | `docs/spec/design-r142.md`가 git-ignored라 공개 체크아웃에 없음 |
| `tests/test_snapshot.py:545` | 1 | no /proc/self/fd |
| `tests/test_snapshot.py:587` | 1 | bind mount needs root |
| `tests/e2e/test_e2e_replay.py:50` | 1 | 녹화된 cassette가 아직 없음 |
| `tests/e2e/test_e2e_scenarios.py:19` | 1 | not implemented yet: `agentic_bbtg.confirm` |
| `tests/e2e/test_live.py:92` | 5 | 실제 모델 실행은 비용이 들어 `AGENTIC_BBTG_E2E_LIVE=1`이 필요 |
| `tests/e2e/test_live.py:92` | 1 | not implemented yet: `agentic_bbtg.confirm` |

xfail 1건: `tests/e2e/test_e2e_scenarios.py::test_scenario_scripted[C04-slow-model-timeout]`
(실행기 타임아웃 때 결정 기록이 남지 않는 기존 결함 I3, 2026-12-18 보고).

## 불안정한 테스트

이번 측정에서는 보지 못했다. 실패 6건은 재실행에서도 같은 자리에서 같은 메시지로 떨어졌다.
전체를 여러 번 돌려 찾아보지는 않았으므로, 통과한 테스트 가운데 불안정한 것이 없다고 확인한 것은 아니다.

## 남은 프로세스

두 묶음과 재실행이 끝난 뒤 `ps`에서 기준 worktree 경로, pytest 임시 디렉터리(`pytest-of-changjoonbaek`), `fake_acp_agent`를 찾았고 0건이었다.
docker 컨테이너는 띄우지 않았다.

## 비교할 때 주의할 점

- 걸린 시간은 다른 작업자가 같은 기기를 쓰는 중에 잰 값이다. 이전 측정은 약 15분이었다.
- 실패 6건은 모두 macOS, 이 기기의 git 버전, 전역 git 훅 때문이며 제품 코드의 결함으로 보이는 것은 없다. Linux CI에서는 결과가 다를 수 있다.
- 6번은 하네스가 `GIT_CONFIG_GLOBAL`을 지우기 때문에 생긴다. 같은 하네스를 쓰는 새 테스트(`tests/declarative/` 포함)가 임시 저장소에서 브랜치를 체크아웃하고 `git add -A`를 하면 같은 파일이 섞여 들어갈 수 있다.
- 전체 출력은 기준 worktree의 `.baseline-out/`(추적하지 않음)에 있다: `unit.txt`, `e2e.txt`, `rerun-unit.txt`, `rerun-e2e.txt`.

## 구현 뒤 비교 (2026-12-20, 커밋 `85a2009`)

선언형 변형을 구현한 뒤 같은 환경 변수와 같은 인터프리터로 본 체크아웃(`/Users/changjoonbaek/agentic-bbtg-declarative`)에서 두 묶음을 다시 돌렸다. 요약 옵션은 `-rf`만 썼다.

| 묶음 | passed | failed | skipped | deselected | xfailed | 걸린 시간 | 기준 대비 |
|---|---|---|---|---|---|---|---|
| `--ignore=tests/e2e` | 3544 | 5 | 5 | 28 | 0 | 1214.13초 (20분 14초) | passed +360. `tests/declarative` 358건과 새 스키마 때문에 늘어난 기존 파라미터 테스트 2건 |
| `tests/e2e` | 67 | 1 | 8 | 77 | 1 | 141.90초 (2분 22초) | passed +2. `test_harness_selftest.py::test_minimal_instances_are_valid`가 스키마마다 한 건이고 스키마가 2개 늘었다(20건 → 22건) |

실패한 테스트는 6건이고 위 "실패한 테스트 (6건)" 표의 6건과 id가 모두 같다. 새로 실패한 테스트는 0건이다(결정 D-18의 기준 충족).

끝난 뒤 `ps`에서 `scripted_agent`, `mcp_proxy`, `e2e_entry`, `fake_acp_agent`를 찾았고 0건이었다. `/tmp`, `/private/tmp`, `$TMPDIR` 바로 아래에 `abg-*`, `abt-*`, `agentic-bbtg-guard-*` 디렉터리도 0건이었다. 같은 시간에 다른 작업자(코드 리뷰)가 `tests/declarative`를 따로 돌리고 있었으므로 걸린 시간은 참고값이다.

### 다시 잰 값 (2026-12-20, 작업 트리, `a1018d4` + 미커밋 수정)

코드 품질 리뷰의 지적을 반영한 뒤(결정 D-39~D-46) 같은 환경 변수와 같은 인터프리터로 본 체크아웃에서 두 묶음을 다시 돌렸다. 요약 옵션은 `-rf`를 썼다.

| 묶음 | passed | failed | skipped | deselected | xfailed | 걸린 시간 | 기준 대비 |
|---|---|---|---|---|---|---|---|
| `--ignore=tests/e2e` | 3611 | 5 | 5 | 28 | 0 | 1253.10초 (20분 53초) | passed +427. `tests/declarative` 425건과 새 스키마 때문에 늘어난 기존 파라미터 테스트 2건 |
| `tests/e2e` | 67 | 1 | 8 | 77 | 1 | 125.97초 (2분 6초) | passed +2. 커밋 `85a2009` 때와 같다 |

실패한 테스트는 6건이고 위 "실패한 테스트 (6건)" 표의 6건과 id가 모두 같다. 새로 실패한 테스트는 0건이다(결정 D-18의 기준 충족).

끝난 뒤 `ps`에서 `scripted_agent`, `mcp_proxy`, `e2e_entry`, `fake_acp_agent`를 찾았고 0건이었다. `/tmp`, `/private/tmp`, `$TMPDIR` 바로 아래에 `abg-*`, `abt-*`, `agentic-bbtg-guard-*` 디렉터리도 0건이었다.

