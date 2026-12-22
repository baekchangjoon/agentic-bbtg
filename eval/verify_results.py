"""만들어진 테스트를 모델 없이 다시 확인한다.

대상마다 에이전트가 커밋한 결과를 새로 받아, 새 컨테이너에서 에이전트가 알려 준 확인 명령을 돌린다.
  1. 그대로 두 번 돌린다. 둘 다 통과해야 한다.
  2. 서비스 코드에 결함을 하나씩 넣고 돌린다. 테스트가 실패해야 결함을 잡은 것이다.
실행마다 컨테이너를 새로 띄운다. 떠 있는 서비스를 다시 쓰는 실행 스크립트가 있어, 한 컨테이너에서
이어 돌리면 결함을 넣기 전의 서비스로 테스트하게 되기 때문이다.

에이전트가 쓴 저장소는 믿지 않는다. 호스트의 git으로 열지 않고, 읽기 전용으로 붙인 네트워크 없는
컨테이너에서 커밋된 내용만 꺼낸다. 꺼낸 파일을 고칠 때는 링크를 따라가지 않는다. 실행이 쓰는 캐시를
다음 실행에 넘기지도 않는다. 한 실행의 빌드 스크립트가 다음 실행이 쓸 의존성을 바꿔 놓을 수 있기 때문이다.

다만 실행마다 모든 의존성을 새로 받으면 Maven Central이 요청을 거절(429)한다. 그래서 에이전트가 손대기
전의 캐시(eval/work/seed/<대상>, precheck_builds.sh가 남긴다)를 실행마다 따로 복제해 그 실행의 컨테이너에만
붙인다. 실행이 쓴 것은 그 복제본과 함께 지운다.

사용법: uv run python eval/verify_results.py [대상 이름 ...]
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

from harness import safe_fs
from prepare_cache import clone

WORK = Path(__file__).resolve().parent / "work"
LABEL = "bbtg-eval-verify"
IMAGE = "bbtg-sandbox:local"
# 커밋된 내용을 /out 으로 꺼내고, 빌드가 git 저장소를 기대할 수 있으므로 새 저장소로 만든다.
EXPORT = ("git -c safe.directory=/src -c core.hooksPath=/dev/null -C /src archive HEAD | tar -x -C /out"
          " && cd /out && git init -q && git -c user.name=bbtg -c user.email=bbtg@localhost add -A"
          " && git -c user.name=bbtg -c user.email=bbtg@localhost commit -q -m export")

# 대상별: 확인 명령과 넣을 결함. 결함은 (이름, 파일, 원래 글, 바꾼 글)이고 원래 글의 첫 번째 것만 바꾼다.
PETCLINIC_DEFECTS = [
        ("숙박일 상한 30을 31로", "src/main/java/org/springframework/samples/petclinic/boarding/ReservationService.java",
         "req.nights() < 1 || req.nights() > 30", "req.nights() < 1 || req.nights() > 31"),
        ("VIP 포인트 경계 (< 500 을 <= 500 으로)", "src/main/java/org/springframework/samples/petclinic/boarding/ReservationService.java",
         "req.loyaltyPoints() < 500", "req.loyaltyPoints() <= 500"),
        ("방 정원 경계 (>= 를 > 로)", "src/main/java/org/springframework/samples/petclinic/boarding/ReservationService.java",
         "ReservationStatus.CONFIRMED) >= ROOM_CAPACITY", "ReservationStatus.CONFIRMED) > ROOM_CAPACITY"),
        ("생성 응답 201을 200으로", "src/main/java/org/springframework/samples/petclinic/boarding/ReservationRestController.java",
         "ResponseEntity.status(HttpStatus.CREATED)", "ResponseEntity.status(HttpStatus.OK)"),
        ("프로모션 코드 WELCOME10을 WELCOME20으로", "src/main/java/org/springframework/samples/petclinic/boarding/ReservationService.java",
         '"WELCOME10".equals(req.promoCode())', '"WELCOME20".equals(req.promoCode())'),
]
TARGETS = {
    "error-envelope-service": ("cd /work && ./run-blackbox.sh", [
        ("없는 항목의 오류 코드 404를 500으로", "src/main/java/io/graphrag/sample/envelope/ItemController.java",
         'new BizException("404", "Item not found: " + id)', 'new BizException("500", "Item not found: " + id)'),
        ("가격에 1을 더함", "src/main/java/io/graphrag/sample/envelope/ItemController.java",
         "return p.amount();", "return p.amount() + 1;"),
        ("상류의 오류 상세를 버림", "src/main/java/io/graphrag/sample/envelope/ItemController.java",
         'p.errorDetail() == null ? "" : p.errorDetail()', '""'),
    ]),
    "gateway-service": ("cd /work && ./gradlew test --no-daemon -q", [
        ("응답 헤더 값 forwarded를 proxied로", "src/main/resources/application.yml",
         "AddResponseHeader=X-Downstream, forwarded", "AddResponseHeader=X-Downstream, proxied"),
        ("경로 조건을 한 단계까지만 (/** 를 /* 로)", "src/main/resources/application.yml",
         "Path=/api/v1/orders/**", "Path=/api/v1/orders/*"),
        ("downstream의 상태 코드를 200으로 덮음", "src/main/resources/application.yml",
         "                - AddResponseHeader=X-Downstream, forwarded",
         "                - AddResponseHeader=X-Downstream, forwarded\n                - SetStatus=200"),
    ]),
    "legacy-tram": ("bash /work/api-tests/run-tests.sh", [
        ("응답 상태 202를 200으로", "order-web/src/main/java/sample/order/OrderController.java",
         "ResponseEntity.accepted()", "ResponseEntity.ok()"),
        ("reservation에 보내는 금액에 1을 더함", "order-web/src/main/java/sample/order/OrderController.java",
         'req.put("amount", amount);', 'req.put("amount", amount + 1);'),
        ("트랜잭션을 없앰 (reservation 실패 때 주문이 남음)", "order-web/src/main/java/sample/order/OrderController.java",
         "    @Transactional\n", ""),
    ]),
    "order-service": ("cd /work && ./scripts/run-bb-tests.sh", [
        ("금액 0을 받아들임 (<= 0 을 < 0 으로)", "src/main/java/io/graphrag/sample/orders/OrderController.java",
         "request.amount() <= 0", "request.amount() < 0"),
        ("재고와 금액이 같으면 거절 (< 를 <= 로)", "src/main/java/io/graphrag/sample/orders/OrderController.java",
         "stock.available() < request.amount()", "stock.available() <= request.amount()"),
        ("새 주문의 상태 PENDING을 CREATED로", "src/main/java/io/graphrag/sample/orders/OrderController.java",
         'request.type(), "PENDING")', 'request.type(), "CREATED")'),
        ("없는 사용자에 404 대신 400", "src/main/java/io/graphrag/sample/orders/OrderController.java",
         'HttpStatus.NOT_FOUND, "user not found"', 'HttpStatus.BAD_REQUEST, "user not found"'),
    ]),
    "spring-petclinic": ("cd /work && bash src/test/blackbox/run-blackbox.sh", PETCLINIC_DEFECTS),
    # petclinic의 빌드는 저장소의 모든 파일에서 http:// 주소를 금지한다(nohttp 검사). 커밋된 판단 기록
    # (.bbtg/decisions)에 그런 주소가 들어 있어 커밋된 상태 그대로는 빌드가 실패한다. 테스트 자체를 보려고
    # 그 폴더를 지우고 돌리는 변형이다.
    "spring-petclinic-without-traces": ("cd /work && rm -rf .bbtg/decisions && bash src/test/blackbox/run-blackbox.sh",
                                        PETCLINIC_DEFECTS),
}
REPO_OF = {"spring-petclinic-without-traces": "spring-petclinic"}
COUNTS = [re.compile(r"Tests run: (\d+), Failures: (\d+), Errors: (\d+), Skipped: (\d+)"),
          re.compile(r"(\d+) tests? completed, (\d+) failed")]


def docker(*args: str, timeout: int | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(["docker", *args], capture_output=True, text=True, timeout=timeout)


def run_once(target: str, name: str, command: str, change: tuple | None) -> dict:
    """One fresh clone, one fresh container, one run of the check command."""
    folder = WORK / "verify" / target / name
    if folder.exists():
        shutil.rmtree(folder)
    folder.mkdir(parents=True)
    source = (WORK / "runs" / REPO_OF.get(target, target) / "01" / "repo").resolve()
    exported = docker("run", "--rm", "--network", "none", "--label", f"{LABEL}=1", "-e", "GIT_NO_LAZY_FETCH=1",
                      "-v", f"{source}:/src:ro", "-v", f"{folder}:/out", IMAGE, "bash", "-c", EXPORT, timeout=300)
    if exported.returncode != 0:
        return {"run": name, "error": f"could not export the commit: {exported.stderr.strip()[-300:]}"}
    if change:
        _, path, old, new = change
        try:
            text = safe_fs.read_text(folder, path, 2_000_000)
            if old not in text:
                return {"run": name, "error": f"the text to change is not in {path}"}
            safe_fs.write_text(folder, path, text.replace(old, new, 1))
        except (OSError, ValueError, PermissionError, UnicodeDecodeError) as error:
            return {"run": name, "error": f"could not change {path}: {error!r}"}
    container = f"bbtg-eval-verify-{target}-{name}-{int(time.time())}"
    seed = WORK / "seed" / REPO_OF.get(target, target)
    cache = folder.parent / f"{name}-cache"   # this run's own copy; what it writes reaches no other run
    shutil.rmtree(cache, ignore_errors=True)
    mounts = []
    if seed.is_dir():
        clone(seed, cache)
        mounts = ["-v", f"{cache / 'm2'}:/root/.m2", "-v", f"{cache / 'gradle'}:/root/.gradle"]
    started = time.time()
    try:
        done = docker("run", "--rm", "--name", container, "--label", f"{LABEL}=1", *mounts,
                      "-v", f"{folder}:/work", "-w", "/work", IMAGE, "bash", "-lc", command,
                      timeout=1500)
        code, output = done.returncode, done.stdout + done.stderr
    except subprocess.TimeoutExpired:
        docker("rm", "-f", container)
        code, output = None, "timed out"
    (folder.parent / f"{name}.log").write_text(output, encoding="utf-8")
    counts = [match.groups() for pattern in COUNTS for match in pattern.finditer(output)]
    shutil.rmtree(folder, ignore_errors=True)   # the log is kept, the build output is not
    shutil.rmtree(cache, ignore_errors=True)
    return {"run": name, "change": change[0] if change else None, "exit": code,
            "seconds": round(time.time() - started), "counts": counts[-3:]}


def main() -> None:
    names = sys.argv[1:] or list(TARGETS)
    try:
        for target in names:
            command, changes = TARGETS[target]
            rows = [run_once(target, f"clean-{n}", command, None) for n in (1, 2)]
            rows += [run_once(target, f"defect-{n}", command, change) for n, change in enumerate(changes, 1)]
            (WORK / "verify" / target / "result.json").write_text(json.dumps(rows, ensure_ascii=False, indent=2))
            for row in rows:
                print(target, json.dumps(row, ensure_ascii=False), flush=True)
    finally:
        left = docker("ps", "-aq", "--filter", f"label={LABEL}").stdout.split()
        if left:
            docker("rm", "-f", *left)


if __name__ == "__main__":
    main()
