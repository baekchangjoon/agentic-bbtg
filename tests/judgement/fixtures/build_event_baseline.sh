#!/usr/bin/env bash
# 이벤트 맥락(B1~B5)의 출발점 사본을 만든다.
# 비공개 저장소 baekchangjoon/bbtg-batch-messaging-samples를 로그인된 gh로 원본에서 새로 받아
# 정해진 커밋으로 맞추고, 에이전트의 흔적(.bbtg/, 블랙박스 테스트 폴더, 커버리지 결과)과
# git 이력을 지운 뒤, 그 상태를 첫 커밋으로 삼는다. 원격 저장소는 건드리지 않는다.
#
# 패치 이름을 주면 patches/<이름>을 사본에 더한 뒤 커밋한다(예: b4-scheduler.patch).
#
# 사용법: build_event_baseline.sh <dest> [commit] [patch-name...]
#   dest는 보통 tests/judgement/work/cache/ 아래의 새 폴더다. 이미 있으면 멈춘다.
#   commit은 40자리 해시다. 주지 않으면 대상 확인(2026-12-22)에서 정한 커밋을 쓴다.
set -euo pipefail

repo="baekchangjoon/bbtg-batch-messaging-samples"
dest="${1:?usage: build_event_baseline.sh <dest> [commit] [patch-name...]}"
commit="${2:-0196882a62d6b5c76e0d2e7171f8d0d0556d16b4}"
shift $(( $# < 2 ? $# : 2 ))

if [[ ! "$commit" =~ ^[0-9a-f]{40}$ ]]; then
  echo "commit must be a 40-character hash: $commit" >&2
  exit 1
fi
if [ -e "$dest" ]; then
  echo "destination already exists: $dest" >&2
  exit 1
fi
if ! gh auth status >/dev/null 2>&1; then
  echo "gh is not logged in; the target repository is private" >&2
  exit 1
fi

here="$(cd "$(dirname "$0")" && pwd)"

gh repo clone "$repo" "$dest" -- -q
git -C "$dest" checkout -q "$commit"
rm -rf "$dest/.git"

# 에이전트의 흔적과 이 컴퓨터의 git 훅이 만들 수 있는 색인 폴더를 지운다.
rm -rf "$dest/.bbtg" "$dest/.bbtg-eval" "$dest/.codegraph"
find "$dest" \( -type d \( -iname '*blackbox*' -o -iname '*black-box*' \) -prune -exec rm -rf {} + \) \
  -o \( -type f -name '*.exec' -exec rm -f {} + \)

for patch_name in "$@"; do
  patch -d "$dest" -p1 -s < "$here/patches/$patch_name"
done

git -C "$dest" init -q
echo ".codegraph/" >> "$dest/.git/info/exclude"
git -C "$dest" add -A
message="baseline: bbtg-batch-messaging-samples@${commit:0:7}"
if [ $# -gt 0 ]; then
  message="$message with $*"
fi
git -C "$dest" -c user.name=bbtg -c user.email=bbtg@localhost commit -q -m "$message"
echo "baseline ready: $dest ($(git -C "$dest" rev-parse --short HEAD))"
