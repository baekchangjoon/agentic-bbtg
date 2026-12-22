"""Structure rules: checks that need more than one pattern. Their ids and descriptions live here.

Each entry maps a rule id to (description, check function). Check functions are attached by the
tasks that implement them; until then the entry holds None.
"""
from __future__ import annotations

from typing import Callable

RULES: dict[str, tuple[str, Callable | None]] = {
    "out-of-process": (
        "테스트는 대상을 프로세스 밖에서 부른다. HTTP, 메시지, 파일, DB처럼 대상이 실제로 받는 통로로만 "
        "자극하고, 대상의 클래스를 직접 만들거나 부르지 않는다.",
        None,
    ),
    "db-compare": (
        "DB를 바꾸는 동작을 검증하는 테스트는 DB를 직접 조회해 그 결과를 기대값과 단언으로 견준다.",
        None,
    ),
    "parallel-on": (
        "JUnit의 병렬 실행을 켠다. 테스트는 서로의 데이터를 건드리지 않아 함께 돌아도 결과가 같다.",
        None,
    ),
    "event-declared": (
        "테스트마다 어떤 종류의 이벤트로 대상을 자극하는지 `event-` 로 시작하는 @Tag로 적는다.",
        None,
    ),
    "coverage-per-test": (
        "실행된 테스트 케이스마다 커버리지 결과 파일이 있다. 방식이 threshold면 합친 줄 커버리지가 "
        "기준값 이상이다.",
        None,
    ),
}
