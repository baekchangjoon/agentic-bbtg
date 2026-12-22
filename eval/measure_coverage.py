"""서비스의 브랜치 커버리지를 에이전트의 스크립트와 따로 잰다. 모델을 부르지 않는다.

에이전트가 알려 준 수치를 그대로 믿지 않으려는 것이다. 대상의 한 실행이 남긴 커밋을 깨끗한 컨테이너에 꺼내,
`java -jar`로 뜨는 JVM(서비스)에만 JaCoCo 에이전트를 붙이고 1회차의 확인 명령을 돌린다. PATH 앞에 둔
`java` 대리 스크립트가 붙인다. 모든 JVM에 붙이면(JAVA_TOOL_OPTIONS) 빌드가 테스트 JVM에 이미 JaCoCo를 붙이는
대상(spring-petclinic)에서 에이전트가 둘이 되어 테스트 JVM이 죽는다.
끝나면 JVM들을 끝내 기록을 쓰게 하고, 서비스의 클래스만 대상으로 보고서를 만들어 브랜치 합계를 읽는다.

1회차의 확인 명령을 쓰는 이유: 나중 실행의 확인 명령은 스스로 JaCoCo를 붙일 수 있고, 에이전트를 둘 붙이면 충돌한다.
1회차의 명령도 그 시점의 저장소에 있는 테스트를 모두 돌린다.

JaCoCo(0.8.12)의 에이전트와 CLI는 eval/work/tools/jacoco/ 에 받아 두고 읽기 전용으로 붙인다.
legacy-tram은 서비스를 사본에서 빌드해 클래스 위치가 일정하지 않아 재지 않는다.

사용법: uv run python eval/measure_coverage.py <실행 번호> [대상 이름 ...]
"""
from __future__ import annotations

import json
import shutil
import sys
import time
import urllib.request
from pathlib import Path

from prepare_cache import clone
from verify_results import EXPORT, IMAGE, WORK, branch_coverage, confirm_command, docker

LABEL = "bbtg-eval-coverage"
VERSION = "0.8.12"
CENTRAL = "https://repo.maven.apache.org/maven2/org/jacoco"
JARS = {"agent.jar": f"{CENTRAL}/org.jacoco.agent/{VERSION}/org.jacoco.agent-{VERSION}-runtime.jar",
        "cli.jar": f"{CENTRAL}/org.jacoco.cli/{VERSION}/org.jacoco.cli-{VERSION}-nodeps.jar"}
# 대상별: 서비스 클래스의 패키지와, 빌드가 클래스를 두는 폴더
TARGETS = {
    "error-envelope-service": ("io.graphrag.sample.*", "build/classes/java/main"),
    "gateway-service": ("io.graphrag.sample.*", "build/classes/java/main"),
    "spring-petclinic": ("org.springframework.samples.petclinic.*", "target/classes"),
    "order-service": ("io.graphrag.sample.*", "build/classes/java/main"),
}


def tools() -> Path:
    folder = WORK / "tools" / "jacoco"
    folder.mkdir(parents=True, exist_ok=True)
    for name, address in JARS.items():
        if not (folder / name).exists():
            urllib.request.urlretrieve(address, folder / name)
    return folder


def measure(target: str, run: int) -> dict:
    includes, classes = TARGETS[target]
    folder = WORK / "coverage" / target / f"{run:02d}"
    cache = folder.parent / f"{run:02d}-cache"
    for old in (folder, cache):
        shutil.rmtree(old, ignore_errors=True)
    folder.mkdir(parents=True)
    source = (WORK / "runs" / target / f"{run:02d}" / "repo").resolve()
    exported = docker("run", "--rm", "--network", "none", "--label", f"{LABEL}=1", "-e", "GIT_NO_LAZY_FETCH=1",
                      "-v", f"{source}:/src:ro", "-v", f"{folder}:/out", IMAGE, "bash", "-c", EXPORT, timeout=300)
    if exported.returncode != 0:
        return {"target": target, "run": run, "error": exported.stderr.strip()[-300:]}
    clone(WORK / "seed" / target, cache)
    command = confirm_command(target, 1)
    agent = f"-javaagent:/jacoco/agent.jar=destfile=/work/.bbtg-cov/jacoco.exec,includes={includes}"
    shim = ('#!/bin/bash\n'
            'case " $* " in\n'
            '  *gradle-wrapper*|*" /jacoco/cli.jar "*) exec "$REAL_JAVA" "$@" ;;\n'
            f'  *" -jar "*) exec "$REAL_JAVA" "{agent}" "$@" ;;\n'
            '  *) exec "$REAL_JAVA" "$@" ;;\n'
            'esac\n')
    script = ('export REAL_JAVA="$(readlink -f "$(command -v java)")"\n'
              f"mkdir -p /work/.bbtg-cov /opt/shim && cat > /opt/shim/java <<'SHIM'\n{shim}SHIM\n"
              'chmod +x /opt/shim/java && export PATH="/opt/shim:$PATH"\n'
              f"{command}\ncode=$?\n"
              "pkill -TERM java; sleep 12\n"
              f"\"$REAL_JAVA\" -jar /jacoco/cli.jar report /work/.bbtg-cov/jacoco.exec --classfiles /work/{classes}"
              " --xml /work/.bbtg-cov/jacoco.xml >/dev/null\nexit $code")
    started = time.time()
    done = docker("run", "--rm", "--label", f"{LABEL}=1",
                  "-v", f"{tools()}:/jacoco:ro", "-v", f"{cache / 'm2'}:/root/.m2",
                  "-v", f"{cache / 'gradle'}:/root/.gradle", "-v", f"{folder}:/work", "-w", "/work",
                  IMAGE, "bash", "-lc", script, timeout=1800)
    (folder.parent / f"{run:02d}.log").write_text(done.stdout + done.stderr, encoding="utf-8")
    reports = [row for row in branch_coverage(folder) if row["report"] == ".bbtg-cov/jacoco.xml"]
    shutil.rmtree(folder, ignore_errors=True)
    shutil.rmtree(cache, ignore_errors=True)
    return {"target": target, "run": run, "exit": done.returncode, "seconds": round(time.time() - started),
            "command": command, "branches": reports[0] if reports else None}


def main() -> None:
    if len(sys.argv) < 2:
        raise SystemExit(__doc__)
    run = int(sys.argv[1])
    try:
        for target in sys.argv[2:] or list(TARGETS):
            row = measure(target, run)
            (WORK / "coverage" / target / f"{run:02d}.json").write_text(json.dumps(row, ensure_ascii=False, indent=2))
            print(json.dumps(row, ensure_ascii=False), flush=True)
    finally:
        left = docker("ps", "-aq", "--filter", f"label={LABEL}").stdout.split()
        if left:
            docker("rm", "-f", *left)


if __name__ == "__main__":
    main()
