#!/usr/bin/env bash
# 이벤트 맥락(B1~B5)의 출발점 사본을 만든다.
# 시험 대상 저장소를 원본에서 새로 받아 정해진 커밋으로 맞추고, 에이전트의 흔적(.bbtg/, 블랙박스 테스트
# 폴더, 커버리지 결과)과 git 이력을 지운 뒤, 그 상태를 첫 커밋 하나로 삼는다. 원격 저장소(origin)는
# 사본에 남지 않으므로 에이전트가 올릴 곳이 없다.
#
# 사용법: build_event_baseline.sh <dest> <owner/repo> <40자리 커밋> [patch-name...]
#   dest는 보통 tests/judgement/work/cache/event/ 아래의 새 폴더다. 이미 있으면 멈추고 건드리지 않는다.
#   patch-name은 patches/ 아래 파일 이름이다(경로가 아님). 적은 순서대로 더한 뒤 커밋한다.
#   실패하면 만들다 만 dest를 지운다.
#
# 받는 방법: 기본은 로그인된 gh(`gh repo clone <repo> <dest>`)다. 비공개 저장소는 로그인이 필요하고 공개
# 저장소도 같은 명령으로 받는다. 환경 변수 BBTG_BASELINE_CLONE에 실행 파일을 주면 그것을
# `<실행 파일> <repo> <dest>`로 불러 대신 받는다(네트워크 없는 테스트가 쓴다).
set -euo pipefail

usage="usage: build_event_baseline.sh <dest> <owner/repo> <40-hex commit> [patch-name...]"
dest="${1:?$usage}"
repo="${2:?$usage}"
commit="${3:?$usage}"
shift 3

if [[ ! "$repo" =~ ^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$ ]]; then
  echo "repository must be <owner>/<name>: $repo" >&2
  exit 1
fi
if [[ ! "$commit" =~ ^[0-9a-f]{40}$ ]]; then
  echo "commit must be a 40-character lowercase hash: $commit" >&2
  exit 1
fi
here="$(cd "$(dirname "$0")" && pwd)"
for patch_name in "$@"; do
  if [[ -z "$patch_name" || "$patch_name" == */* || "$patch_name" == *..* ]]; then
    echo "patch name must be a file name in patches/: $patch_name" >&2
    exit 1
  fi
  if [ ! -f "$here/patches/$patch_name" ]; then
    echo "no such patch: $here/patches/$patch_name" >&2
    exit 1
  fi
done
if [ -e "$dest" ]; then
  echo "destination already exists: $dest" >&2
  exit 1
fi
if [ -z "${BBTG_BASELINE_CLONE:-}" ] && ! gh auth status >/dev/null 2>&1; then
  echo "gh is not logged in; a private target repository cannot be cloned" >&2
  exit 1
fi

created=0
cleanup() {
  status=$?
  if [ "$status" -ne 0 ] && [ "$created" = 1 ]; then
    rm -rf "$dest"
  fi
}
trap cleanup EXIT
trap 'exit 130' INT   # a signal ends the script with a non-zero status, so the EXIT trap removes dest
trap 'exit 143' TERM

clone_repository() {
  if [ -n "${BBTG_BASELINE_CLONE:-}" ]; then
    "$BBTG_BASELINE_CLONE" "$1" "$2"
  else
    gh repo clone "$1" "$2" -- -q
  fi
}

created=1
clone_repository "$repo" "$dest"
git -C "$dest" checkout -q --detach "$commit"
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
message="baseline: ${repo}@${commit:0:7}"
if [ $# -gt 0 ]; then
  message="$message with $*"
fi
git -C "$dest" -c user.name=bbtg -c user.email=bbtg@localhost commit -q -m "$message"
echo "baseline ready: $dest ($(git -C "$dest" rev-parse --short HEAD))"
