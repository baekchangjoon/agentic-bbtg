"""대상마다 전용 의존성 캐시 폴더를 만든다. 생성 실행이 이것을 컨테이너의 ~/.m2, ~/.gradle 에 붙여 쓴다.

캐시 없이 깨끗한 컨테이너에서 빌드를 수십 번 반복하면 Maven Central이 요청을 거절(429)한다.
이 컴퓨터의 ~/.m2 와 ~/.gradle 을 그대로 붙이지는 않는다. 에이전트가 돌린 빌드가 개인 캐시에 쓰게 되고,
개인 캐시에는 공개 저장소에서 받지 않은 것(직접 설치한 산출물, 사내 저장소의 산출물)이 섞여 있기 때문이다.
그래서 공개 저장소에서 받은 것만 골라 복제한다.

  ~/.m2/repository      _remote.repositories 의 출처가 모두 central 인 버전 폴더만
  ~/.m2/wrapper/dists   대상이 쓰는 Maven 배포본만
  ~/.gradle/caches/modules-2   잠금 파일과 gc.properties, 제외할 그룹을 뺀 전부
  ~/.gradle/wrapper/dists      대상이 쓰는 Gradle 배포본만

macOS에서는 APFS 복제(clonefile)를 써서 디스크를 거의 쓰지 않는다. 복제본에 쓴 것은 원본에 닿지 않는다.

    eval/work/cache/_host/        골라낸 것 한 벌
    eval/work/cache/<대상>/{m2,gradle}   대상마다 그 한 벌의 복제. 실행이 여기에 쓴다

사용법: uv run python eval/prepare_cache.py [대상 이름 ...]
"""
from __future__ import annotations

import ctypes
import shutil
import sys
from pathlib import Path

WORK = Path(__file__).resolve().parent / "work"
TARGETS = ["spring-petclinic", "order-service", "gateway-service", "error-envelope-service", "legacy-tram"]
MAVEN_DISTS = ["apache-maven-3.9.11"]
GRADLE_DISTS = ["gradle-8.14.3-bin", "gradle-9.2.1-bin"]
SKIP_GRADLE_GROUPS = {"io.github.beltian.pjacoco"}   # 이 컴퓨터에서 한 다른 작업의 산출물


def clone(source: Path, dest: Path) -> None:
    """Copies a file or a whole folder. On macOS the copy shares blocks until one side changes."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    if sys.platform == "darwin":
        libc = ctypes.CDLL("libc.dylib", use_errno=True)
        if libc.clonefile(str(source).encode(), str(dest).encode(), 0) == 0:
            return
    if source.is_dir():
        shutil.copytree(source, dest, symlinks=True)
    else:
        shutil.copy2(source, dest)


def only_from_central(marker: Path) -> bool:
    origins = [line.split(">", 1)[1].rstrip("=\n") for line in marker.read_text(errors="replace").splitlines()
               if ">" in line and not line.startswith("#")]
    return bool(origins) and all(origin == "central" for origin in origins)


def pick_from_host(dest: Path) -> dict:
    home = Path.home()
    counts = {"maven_taken": 0, "maven_left": 0, "gradle_groups_taken": 0, "gradle_groups_left": 0}
    repository = home / ".m2/repository"
    for marker in repository.rglob("_remote.repositories"):
        folder = marker.parent
        if only_from_central(marker):
            clone(folder, dest / "m2/repository" / folder.relative_to(repository))
            counts["maven_taken"] += 1
        else:
            counts["maven_left"] += 1
    # version lists Maven keeps per artifact and per plugin group, as received from central
    for listing in repository.rglob("maven-metadata-central.xml"):
        for extra in (listing, listing.with_name(listing.name + ".sha1"), listing.with_name("resolver-status.properties")):
            target = dest / "m2/repository" / extra.relative_to(repository)
            if extra.is_file() and not target.exists():
                clone(extra, target)
    for name in MAVEN_DISTS:
        if (home / ".m2/wrapper/dists" / name).is_dir():
            clone(home / ".m2/wrapper/dists" / name, dest / "m2/wrapper/dists" / name)
    modules = home / ".gradle/caches/modules-2"
    if modules.is_dir():
        for entry in modules.iterdir():
            if entry.name.endswith(".lock") or entry.name == "gc.properties":
                continue
            if entry.name != "files-2.1":
                clone(entry, dest / "gradle/caches/modules-2" / entry.name)
                continue
            for group in entry.iterdir():
                if group.name in SKIP_GRADLE_GROUPS:
                    counts["gradle_groups_left"] += 1
                    continue
                clone(group, dest / "gradle/caches/modules-2/files-2.1" / group.name)
                counts["gradle_groups_taken"] += 1
    for name in GRADLE_DISTS:
        if (home / ".gradle/wrapper/dists" / name).is_dir():
            clone(home / ".gradle/wrapper/dists" / name, dest / "gradle/wrapper/dists" / name)
    for lock in [*dest.rglob("*.lock"), *dest.rglob("*.lck")]:
        lock.unlink()
    (dest / "m2").mkdir(parents=True, exist_ok=True)
    (dest / "gradle").mkdir(parents=True, exist_ok=True)
    return counts


def main() -> None:
    names = sys.argv[1:] or TARGETS
    host = WORK / "cache" / "_host"
    if not host.exists():
        print("picked from the host caches:", pick_from_host(host), flush=True)
    for name in names:
        dest = WORK / "cache" / name
        if dest.exists():
            print(f"exists, skipped: {dest}")
            continue
        clone(host, dest)
        print(f"cache ready: {dest}")


if __name__ == "__main__":
    main()
