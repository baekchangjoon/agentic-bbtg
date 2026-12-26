"""Structure rules: checks that need more than one pattern.

Each entry maps a rule id to (description, check function). A check function takes
`(selection, cwd, config, command)` and returns findings, or raises ToolError when it cannot be
sure. The modules of the rules never import `evaluator.config`, which imports this table.
"""
from __future__ import annotations

from typing import Callable

from evaluator.structure import db_compare, event_declared, suspected_defect, out_of_process, parallel_on

RULES: dict[str, tuple[str, Callable | None]] = {
    "out-of-process": (
        "테스트는 대상을 프로세스 밖에서 부른다. HTTP, 메시지, 파일, DB처럼 대상이 실제로 받는 통로로만 "
        "자극하고, 대상의 클래스를 직접 만들거나 부르지 않는다. 테스트와 도우미가 모든 src/main/java, "
        "src/main/kotlin 아래의 클래스를 가져오거나, 같은 패키지에서 이름으로 쓰거나, 전체 이름으로 쓰면 지적한다.",
        out_of_process.check,
    ),
    "db-compare": (
        "DB를 바꾸는 동작을 검증하는 테스트는 DB를 직접 조회해 그 결과를 기대값과 단언으로 견준다. 테스트 파일과, "
        "그것이 부르는 평가 대상의 도우미와 상위 클래스의 메서드(세 단계까지)에 조회와 단언이 모두 있어야 한다. "
        "주석은 보지 않는다. 메서드는 이름으로만 이어서 오버로드를 가리지 않는다(같은 이름의 메서드 하나가 "
        "조회하면 다른 것을 불러도 조회로 본다).",
        db_compare.check,
    ),
    "parallel-on": (
        "JUnit의 병렬 실행을 켠다. 테스트는 서로의 데이터를 건드리지 않아 함께 돌아도 결과가 같다. "
        "enabled=true이고 mode.default나 mode.classes.default가 concurrent여야 한다. 값은 JUnit이 따르는 순서로 "
        "정한다: Maven은 Surefire, Failsafe의 configurationParameters, --command의 -D, systemPropertyVariables, "
        "Gradle은 빌드 파일의 systemProperty, 마지막으로 junit-platform.properties. 프로필 안의 설정, "
        "Gradle 명령의 -D, ${...} 값은 켠 것으로 보지 않는다.",
        parallel_on.check,
    ),
    "event-declared": (
        "테스트마다 어떤 종류의 이벤트로 대상을 자극하는지 JUnit의 @Tag(event-time, event-api, event-process, "
        "event-message 가운데 하나)로 적는다. 메서드나 그 클래스(@Nested면 감싼 클래스도)에 문자열 하나로 단다.",
        event_declared.check,
    ),
    "suspected-defect-reason": (
        "대상의 결함 때문에 실패하는 테스트는 그 테스트들만 든 구체 클래스를 따로 두고 표시한다. 표시는 그 클래스의 "
        "@Tag(\"suspected-defect\")와 클래스 선언 바로 위(애너테이션이 있으면 애너테이션들의 위나 사이)의 이유 주석 "
        "`// bbtg-eval:suspected-defect <이유>`(500자까지, 제어 문자나 줄을 나누는 문자 없이)이고, 그 클래스의 이름(감싼 "
        "클래스에 달면 그 안의 @Nested 클래스의 이름)으로 실행되는 테스트는 모두 표시한 테스트다. 상위 타입의 표시는 "
        "물려받지 않고, 이름이 다른 클래스와 겹치면 표시가 아니고 평가는 미충족이다. 표시한 테스트는 함께 돌고 단언의 실패로 끝나야 하며, "
        "전체 평가는 그 실패를 실패로 세지 않고 suspected_defects로 따로 보고한다. 이유가 없거나 한도를 넘는 클래스 표시, "
        "메서드에 단 태그, 추상 클래스나 인터페이스에 단 표시를 지적한다. 이 규칙의 지적은 예외 주석으로 없앨 수 없다.",
        suspected_defect.check,
    ),
    "coverage-per-test": (
        "실행된 테스트 케이스마다 커버리지 결과 파일이 있다. 방식이 threshold면 합친 줄 커버리지가 "
        "기준값 이상이다.",
        None,
    ),
}
