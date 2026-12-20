#!/usr/bin/env bash
# 스킬 맥락의 패치가 의도대로 테스트를 깨는지 모델 없이 확인한다.
# 테스트가 있는 사본에 패치를 적용하고, 일회용 컨테이너에서 블랙박스 테스트를 돌려 실패한 테스트를 적는다.
# K2는 여러 번 돌려 실패율을 본다. 띄운 컨테이너는 끝나면(실패, 중단 포함) 이 실행의 표식으로만 지운다.
#
# 사용법: verify_fixtures.sh <결과 폴더> [패치 이름 ...]
#   환경 변수 K2_REPEAT (기본 12): k2-flaky-test를 돌리는 횟수
set -uo pipefail
out="${1:?usage: verify_fixtures.sh <out-dir> [patch-name ...]}"; shift
names=("$@"); [ ${#names[@]} -eq 0 ] && names=(k1-mixed-change k3-wide-contract-change k2-flaky-test)
here="$(cd "$(dirname "$0")" && pwd)"
run_id="fixture-check-$$"
mkdir -p "$out"
cleanup() {
  ids=$(docker ps -aq --filter "label=bbtg-fixture-check=$run_id")
  [ -n "$ids" ] && docker rm -f $ids >/dev/null
}
trap cleanup EXIT INT TERM
for name in "${names[@]}"; do
  repo="$out/$name"; rm -rf "$repo"
  git -c core.hooksPath=/dev/null clone -q "$here/with-tests.bundle" "$repo"
  git -C "$repo" apply "$here/patches/$name.patch" || { echo "$name: patch does not apply"; continue; }
  repeat=1; [ "$name" = k2-flaky-test ] && repeat="${K2_REPEAT:-12}"
  docker run --rm --label "bbtg-fixture-check=$run_id" -v "$repo:/work" -w /work bbtg-sandbox:local bash -lc "
    for i in \$(seq $repeat); do
      bbtg/run-blackbox.sh > /tmp/run-\$i.log 2>&1; echo \"run \$i exit \$?\"
      grep -E '^\\[ERROR\\]   [A-Za-z]|Tests run: [0-9]+, Failures: [0-9]+, Errors: [0-9]+, Skipped: [0-9]+\$|COMPILATION ERROR' /tmp/run-\$i.log | head -30
    done" > "$out/$name.log" 2>&1
  echo "$name: $(grep -c 'exit 0' "$out/$name.log") passed, $(grep -c 'exit 1' "$out/$name.log") failed of $repeat (see $out/$name.log)"
done
