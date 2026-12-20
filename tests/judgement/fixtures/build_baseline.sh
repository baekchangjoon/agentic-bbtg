#!/usr/bin/env bash
# 출발점 사본을 만든다: 대상 저장소를 원본에서 새로 받아, 다른 도구가 만든 블랙박스 테스트
# 폴더(graphrag-blackbox/)와 git 이력을 지우고, 그 상태를 첫 커밋으로 삼는다.
# 원격 저장소는 건드리지 않는다.
#
# auth-user에는 외부 호출 주소를 설정으로 바꿀 수 있게 하는 패치를 더한다
# (patches/baseline-external-urls.patch). 원본은 주소가 코드에 박혀 있어 서비스 밖의
# 테스트가 외부 호출을 대역으로 돌릴 수 없기 때문이다. 사용자가 2026-12-20에 정했다.
#
# 사용법: build_baseline.sh <dest> [repo-name] [commit]
set -euo pipefail

dest="${1:?usage: build_baseline.sh <dest> [repo-name] [commit]}"
repo="${2:-tainted-spring-auth-user}"
commit="${3:-c269e2a}"

if [ -e "$dest" ]; then
  echo "destination already exists: $dest" >&2
  exit 1
fi

git clone -q "https://github.com/baekchangjoon/${repo}.git" "$dest"
git -C "$dest" checkout -q "$commit"
rm -rf "$dest/graphrag-blackbox" "$dest/.git"

here="$(cd "$(dirname "$0")" && pwd)"
if [ "$repo" = "tainted-spring-auth-user" ]; then
  patch -d "$dest" -p1 -s < "$here/patches/baseline-external-urls.patch"
fi

git -C "$dest" init -q
# 이 컴퓨터의 git 훅이 만들 수 있는 색인 폴더는 대상 저장소의 것이 아니다.
rm -rf "$dest/.codegraph"
echo ".codegraph/" >> "$dest/.git/info/exclude"
git -C "$dest" add -A
git -C "$dest" -c user.name=bbtg -c user.email=bbtg@localhost commit -q -m "baseline: ${repo}@${commit} without graphrag-blackbox"
echo "baseline ready: $dest ($(git -C "$dest" rev-parse --short HEAD))"
