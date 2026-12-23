#!/usr/bin/env bash
# 이벤트 맥락(B1~B5)의 출발점 사본을 만든다.
# 시험 대상 저장소를 원본에서 새로 받아 정해진 커밋으로 맞추고, 그 커밋의 프로젝트 폴더 하나(또는 저장소
# 전체)의 내용만 새 폴더로 옮긴다. 에이전트의 흔적(.bbtg/, 블랙박스 테스트 폴더, 커버리지 결과)을 지우고,
# 패치를 더한 뒤, 그 상태를 새 저장소의 첫 커밋 하나로 삼는다. 받은 저장소는 임시 폴더에 두었다가 지우므로
# 사본의 .git에는 원본의 객체가 없고, 원격 저장소(origin)도 없어 에이전트가 올릴 곳이 없다.
#
# 사용법: build_event_baseline.sh <dest> <owner/repo> <40자리 커밋> <프로젝트 폴더 또는 -> [patch-name...]
#   dest는 보통 tests/judgement/work/cache/event/ 아래의 새 폴더다. 이미 있으면 멈추고 건드리지 않는다.
#   프로젝트 폴더는 저장소 안의 상대 경로다(-는 저장소 전체). 시험 대상 표의 subdir와 같은 규칙으로 검사한다:
#   이름은 [A-Za-z0-9._-]만, 맨 앞의 /, 빈 칸, '.', '..' 칸은 안 된다. 그 커밋에 없는 폴더면 실패한다.
#   patch-name은 patches/ 아래 파일 이름이다(경로가 아님). 새 뿌리에서 `git apply -p1`로 적은 순서대로 더한다.
#   실패하면 만들다 만 dest를 지운다.
#
# 받는 방법: 기본은 로그인된 gh(`gh repo clone <repo> <임시 폴더>`)다. 이 컴퓨터의 git 훅(색인 도구)이 원본 저장소
# 전체를 읽지 않도록 모든 git 명령에 core.hooksPath=/dev/null을 준다. 비공개 저장소는 로그인이 필요하고 공개
# 저장소도 같은 명령으로 받는다. 환경 변수 BBTG_BASELINE_CLONE에 실행 파일을 주면 그것을
# `<실행 파일> <repo> <임시 폴더>`로 불러 대신 받는다(네트워크 없는 테스트가 쓴다).
set -euo pipefail

usage="usage: build_event_baseline.sh <dest> <owner/repo> <40-hex commit> <subdir or -> [patch-name...]"
if [ $# -lt 4 ]; then
  echo "$usage" >&2
  exit 1
fi
dest="$1"
repo="$2"
commit="$3"
subdir="$4"
shift 4

if [[ ! "$repo" =~ ^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$ ]]; then
  echo "repository must be <owner>/<name>: $repo" >&2
  exit 1
fi
if [[ ! "$commit" =~ ^[0-9a-f]{40}$ ]]; then
  echo "commit must be a 40-character lowercase hash: $commit" >&2
  exit 1
fi
if [ "$subdir" != "-" ]; then
  valid=1
  if [[ ! "$subdir" =~ ^[A-Za-z0-9._-]+(/[A-Za-z0-9._-]+)*$ ]]; then
    valid=0
  else
    IFS=/ read -r -a parts <<< "$subdir"
    for part in "${parts[@]}"; do
      if [ "$part" = "." ] || [ "$part" = ".." ]; then
        valid=0
      fi
    done
  fi
  if [ "$valid" = 0 ]; then
    echo "project folder must be - or a relative path of names made of [A-Za-z0-9._-]: '$subdir'" >&2
    exit 1
  fi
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
scratch=""
cleanup() {
  status=$?
  if [ -n "$scratch" ]; then
    rm -rf "$scratch"
  fi
  if [ "$status" -ne 0 ] && [ "$created" = 1 ]; then
    rm -rf "$dest"
  fi
}
trap cleanup EXIT
trap 'exit 130' INT   # a signal ends the script with a non-zero status, so the EXIT trap removes what it made
trap 'exit 143' TERM

clone_repository() {
  if [ -n "${BBTG_BASELINE_CLONE:-}" ]; then
    "$BBTG_BASELINE_CLONE" "$1" "$2"
  else
    gh repo clone "$1" "$2" -- -q --config core.hooksPath=/dev/null
  fi
}

scratch="$(mktemp -d "${TMPDIR:-/tmp}/bbtg-baseline.XXXXXX")"
clone="$scratch/repo"
clone_repository "$repo" "$clone"
git -c core.hooksPath=/dev/null -C "$clone" checkout -q --detach "$commit"
source_folder="$clone"
if [ "$subdir" != "-" ]; then
  if [ "$(git -c core.hooksPath=/dev/null -C "$clone" cat-file -t "$commit:$subdir" 2>/dev/null)" != "tree" ]; then
    echo "the commit $commit has no folder $subdir" >&2
    exit 1
  fi
  source_folder="$clone/$subdir"
fi
rm -rf "$clone/.git"

created=1
mkdir -p "$(dirname "$dest")"
mkdir "$dest"
cp -R "$source_folder/." "$dest/"
rm -rf "$scratch"
scratch=""

# 에이전트의 흔적과 이 컴퓨터의 git 훅이 만들 수 있는 색인 폴더를 지운다.
rm -rf "$dest/.bbtg" "$dest/.bbtg-eval" "$dest/.codegraph"
find "$dest" \( -type d \( -iname '*blackbox*' -o -iname '*black-box*' \) -prune -exec rm -rf {} + \) \
  -o \( -type f -name '*.exec' -exec rm -f {} + \)

git -c core.hooksPath=/dev/null -C "$dest" init -q
echo ".codegraph/" >> "$dest/.git/info/exclude"
for patch_name in "$@"; do
  git -c core.hooksPath=/dev/null -C "$dest" apply -p1 "$here/patches/$patch_name"
done
git -c core.hooksPath=/dev/null -C "$dest" add -A
origin="${repo}@${commit:0:7}"
if [ "$subdir" != "-" ]; then
  origin="$origin:$subdir"
fi
message="baseline: $origin"
if [ $# -gt 0 ]; then
  message="$message with $*"
fi
git -c core.hooksPath=/dev/null -C "$dest" -c user.name=bbtg -c user.email=bbtg@localhost commit -q -m "$message"
echo "baseline ready: $dest ($(git -c core.hooksPath=/dev/null -C "$dest" rev-parse --short HEAD))"
