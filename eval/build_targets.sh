#!/usr/bin/env bash
# 평가 대상의 출발점 사본을 만든다. 원본은 eval/work/src 아래에 받아 둔 두 저장소다.
#   spring-petclinic                         이미 있는 서비스 밖 REST Assured 테스트 폴더(src/test/.../api)를 지운다
#   order-service, gateway-service,
#   error-envelope-service                   graph-rag-test-generator의 samples 하위 모듈을 단독 Gradle 프로젝트로 만든다
#   legacy-tram                              samples/legacy-tram 폴더를 그대로 쓴다 (서비스 3개)
# 사본마다 git 이력 없이 첫 커밋 하나로 시작한다. 원격 저장소는 건드리지 않는다.
#
# 사용법: eval/build_targets.sh [대상 이름 ...]
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
src="$here/work/src"; out="$here/work/baseline"
names=("$@"); [ ${#names[@]} -eq 0 ] && names=(spring-petclinic order-service gateway-service error-envelope-service legacy-tram)
mkdir -p "$out"

finish() {   # <dest> <message>
  git -C "$1" -c core.hooksPath=/dev/null init -q
  rm -rf "$1/.codegraph"; echo ".codegraph/" >> "$1/.git/info/exclude"
  git -C "$1" add -A
  git -C "$1" -c core.hooksPath=/dev/null -c user.name=bbtg -c user.email=bbtg@localhost commit -q -m "$2"
  echo "baseline ready: $1 ($(git -C "$1" rev-parse --short HEAD), $(git -C "$1" ls-files | wc -l | tr -d ' ') files)"
}

for name in "${names[@]}"; do
  dest="$out/$name"
  [ -e "$dest" ] && { echo "exists, skipped: $dest"; continue; }
  mkdir -p "$dest"
  case "$name" in
    spring-petclinic)
      rev=$(git -C "$src/spring-petclinic" rev-parse --short HEAD)
      git -C "$src/spring-petclinic" archive HEAD | tar -x -C "$dest"
      rm -rf "$dest/src/test/java/org/springframework/samples/petclinic/api"
      finish "$dest" "baseline: spring-petclinic@$rev without src/test/.../api (existing black-box tests)" ;;
    order-service|gateway-service|error-envelope-service)
      root="$src/graph-rag-test-generator"; rev=$(git -C "$root" rev-parse --short HEAD)
      git -C "$root" archive HEAD "samples/$name" gradlew gradlew.bat gradle | tar -x -C "$dest"
      mv "$dest/samples/$name"/* "$dest/"; rm -rf "$dest/samples"
      # 원본에서는 루트 빌드가 주던 것: 저장소, Java 17, JUnit Platform
      cat > "$dest/settings.gradle.kts" <<KTS
rootProject.name = "$name"

dependencyResolutionManagement {
    repositories {
        mavenCentral()
    }
}
KTS
      cat >> "$dest/build.gradle.kts" <<'KTS'

// 단독 프로젝트로 떼어 내며 더한 것. 원본에서는 루트 빌드의 subprojects 블록이 주던 설정이다.
java {
    toolchain {
        languageVersion = JavaLanguageVersion.of(17)
    }
}

tasks.withType<Test>().configureEach {
    useJUnitPlatform()
}
KTS
      finish "$dest" "baseline: graph-rag-test-generator@$rev samples/$name as a standalone project" ;;
    legacy-tram)
      root="$src/graph-rag-test-generator"; rev=$(git -C "$root" rev-parse --short HEAD)
      git -C "$root" archive HEAD samples/legacy-tram | tar -x -C "$dest"
      mv "$dest/samples/legacy-tram"/* "$dest/"; rm -rf "$dest/samples"
      finish "$dest" "baseline: graph-rag-test-generator@$rev samples/legacy-tram" ;;
    *) echo "unknown target: $name" >&2; exit 1 ;;
  esac
done
