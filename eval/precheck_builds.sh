#!/usr/bin/env bash
# 출발점 사본이 실행 환경(sandbox 이미지)에서 빌드되는지 모델 없이 확인한다.
# 사본은 읽기 전용으로 붙이고 컨테이너 안에서 복사해 빌드한다. 컨테이너는 --rm 으로 끝나면 사라진다.
# legacy-tram은 빌드하지 않고, 빌드에 필요한 것이 실행 환경에 있는지만 적는다.
#
# 대상의 전용 캐시(eval/work/cache/<대상>, eval/prepare_cache.py가 만든다)를 생성 실행과 같은 자리에 붙인다.
# 빌드가 통과하면 그때의 캐시를 eval/work/seed/<대상> 으로 복제해 둔다. 재확인(verify_results.py)은 실행마다
# 이 복제본을 다시 복제해 쓴다. 에이전트가 손대기 전의 것이라 에이전트가 쓴 빌드 스크립트의 영향을 받지 않는다.
#
# 사용법: eval/precheck_builds.sh
set -uo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
base="$here/work/baseline"; logs="$here/work/precheck"; cache="$here/work/cache"; seed="$here/work/seed"
mkdir -p "$logs" "$seed"

check() {   # <대상> <컨테이너 안에서 돌릴 명령>
  local started; started=$(date +%s)
  local mounts=()
  if [ -d "$cache/$1/m2" ] && [ -d "$cache/$1/gradle" ]; then
    mounts=(-v "$cache/$1/m2:/root/.m2" -v "$cache/$1/gradle:/root/.gradle")
  fi
  docker run --rm --label bbtg-eval-precheck=1 -v "$base/$1:/src:ro" "${mounts[@]}" bbtg-sandbox:local \
    bash -c "cp -r /src /w && cd /w && $2" > "$logs/$1.log" 2>&1
  local code=$?
  # 빌드가 통과했을 때만 남긴다. 실패한 빌드가 남긴 것은 반쯤 받은 것일 수 있다
  if [ $code -eq 0 ] && [ ${#mounts[@]} -gt 0 ] && [ ! -e "$seed/$1" ]; then
    if [ "$(uname)" = Darwin ]; then cp -cR "$cache/$1" "$seed/$1"; else cp -R "$cache/$1" "$seed/$1"; fi
  fi
  echo "$1 exit=$code $(( $(date +%s) - started ))s seed=$([ -d "$seed/$1" ] && echo yes || echo none)"
}

check spring-petclinic "./mvnw -q -B -DskipTests package"
check order-service "./gradlew --no-daemon -q build"
check gateway-service "./gradlew --no-daemon -q build"
check error-envelope-service "./gradlew --no-daemon -q build"
check legacy-tram "ls gradlew */gradlew; which gradle docker; ls /usr/lib/jvm"
echo "leftover containers: $(docker ps -aq --filter label=bbtg-eval-precheck=1 | wc -l | tr -d ' ')"
