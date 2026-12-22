#!/usr/bin/env bash
# 평가 대상의 출발점 사본을 만든다. 원본은 eval/work/src/backend-samples 에 받아 둔 저장소다.
# 저장소의 폴더 하나가 대상 하나다. 폴더들은 서로 의존하지 않고 따로 빌드한다.
#   spring-petclinic, order-service, gateway-service, error-envelope-service, legacy-tram
# 사본은 폴더의 내용을 그대로 옮긴 것이다. 더하는 것은 하나뿐이다.
#   원본 저장소 루트의 .gitignore 가 그 폴더에 적용하던 규칙. 사본에 .gitignore 가 없으면 그대로 두고,
#   있으면(spring-petclinic) 그 파일을 그대로 쓴다.
# 사본마다 git 이력 없이 첫 커밋 하나로 시작한다. 원격 저장소는 건드리지 않는다.
#
# 사용법: eval/build_targets.sh [대상 이름 ...]
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
root="$here/work/src/backend-samples"; out="$here/work/baseline"
names=("$@"); [ ${#names[@]} -eq 0 ] && names=(spring-petclinic order-service gateway-service error-envelope-service legacy-tram)
[ -d "$root/.git" ] || { echo "missing clone: $root" >&2; exit 1; }
rev=$(git -C "$root" -c core.hooksPath=/dev/null rev-parse --short HEAD)
mkdir -p "$out"

for name in "${names[@]}"; do
  dest="$out/$name"
  [ -e "$dest" ] && { echo "exists, skipped: $dest"; continue; }
  git -C "$root" -c core.hooksPath=/dev/null cat-file -e "HEAD:$name" 2>/dev/null || { echo "unknown target: $name" >&2; exit 1; }
  mkdir -p "$dest"
  git -C "$root" -c core.hooksPath=/dev/null archive HEAD "$name" | tar -x -C "$dest" --strip-components=1
  find "$dest" -type d -name graphrag-blackbox -prune -exec rm -rf {} +
  [ -e "$dest/.gitignore" ] || git -C "$root" -c core.hooksPath=/dev/null show HEAD:.gitignore > "$dest/.gitignore"
  git -C "$dest" -c core.hooksPath=/dev/null init -q
  rm -rf "$dest/.codegraph"
  git -C "$dest" add -A
  git -C "$dest" -c core.hooksPath=/dev/null -c user.name=bbtg -c user.email=bbtg@localhost \
    commit -q -m "baseline: backend-samples@$rev $name"
  echo "baseline ready: $dest ($(git -C "$dest" rev-parse --short HEAD), $(git -C "$dest" ls-files | wc -l | tr -d ' ') files)"
done
