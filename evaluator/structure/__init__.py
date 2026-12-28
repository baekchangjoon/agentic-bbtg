"""Structure rules: checks that need more than one pattern.

Each entry maps a rule id to (description, check function). A check function takes
`(selection, cwd, config, command)` and returns findings, or raises ToolError when it cannot be
sure. The modules of the rules never import `evaluator.config`, which imports this table.
"""
from __future__ import annotations

from typing import Callable

from evaluator.structure import db_compare, event_declared, suspected_defect, out_of_process, parallel_on, rest_fixtures

RULES: dict[str, tuple[str, Callable | None]] = {
    "out-of-process": (
        "테스트는 대상을 프로세스 밖에서 부른다. HTTP, 메시지, 파일, DB처럼 대상이 실제로 받는 통로로만 "
        "자극하고, 대상의 클래스를 직접 만들거나 부르지 않는다. 테스트와 도우미가 모든 src/main/java, "
        "src/main/kotlin 아래의 클래스를 가져오거나, 같은 패키지에서 이름으로 쓰거나, 전체 이름으로 쓰면 지적한다.",
        out_of_process.check,
    ),
    "db-compare": (
        "DB를 바꾸는 동작을 검증하는 이벤트 기반 동작 테스트는 DB를 직접 조회해 그 결과를 기대값과 단언으로 견준다. "
        "테스트가 모두 @Tag(rest-api)에만 닿는 파일(REST Assured API 테스트만 든 파일)에는 걸지 않는다. 이벤트 태그에 "
        "닿는 테스트나 태그가 없는 테스트가 하나라도 섞인 파일에는 건다. 테스트 파일과, "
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
        "테스트마다 종류를 JUnit의 @Tag로 적는다. REST Assured API 테스트는 rest-api, 이벤트 기반 동작 테스트는 "
        "대상을 자극하는 이벤트의 종류(event-time, event-api, event-process, event-message 가운데 하나)다. "
        "메서드나 그 클래스(@Nested면 감싼 클래스도)에 문자열 하나로 단다.",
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
    "rest-db-fixture": (
        "REST Assured API 테스트(@Tag(rest-api))가 든 파일이 DB에 행을 넣거나 바꾸면(insert, update, merge, replace), "
        "지우거나 되돌리는 SQL(delete, truncate, update)이 테스트 뒤에 도는 곳에 있어야 한다. 테스트 뒤에 도는 곳은 "
        "@AfterEach와 @AfterAll 메서드, 파일이 이름을 쓰는 확장의 afterEach와 afterAll, finally 블록, 그것들이 "
        "부르는 평가 대상 메서드(세 단계까지), 그런 메서드가 있을 때 닿는 코드의 람다다. 그 파일의 클래스가 물려받는 "
        "상위 클래스의 파일도 본다(평가 대상에 없으면 작업 폴더에서 읽는다). 파일 단위로 보므로 같은 파일의 다른 "
        "종류 테스트가 쓴 것도 함께 본다. 주석은 보지 않는다.",
        rest_fixtures.check_db,
    ),
    "rest-stub-fixture": (
        "REST Assured API 테스트(@Tag(rest-api))가 든 파일이 WireMock stub을 등록하면(stubFor, givenThat, WireMock의 "
        "register, 관리 API /__admin/mappings로의 POST), stub을 지우는 호출(resetAll, removeStub, WireMock의 reset이나 "
        "stop, 관리 API의 삭제나 reset 등)이 테스트 뒤에 도는 곳에 있어야 한다. 테스트 뒤에 도는 곳과 상위 클래스를 "
        "보는 방식은 rest-db-fixture와 같다. WireMock의 JUnit 5 확장(WireMockExtension, @WireMockTest)을 쓰면 "
        "후처리가 있는 것으로 본다.",
        rest_fixtures.check_stub,
    ),
    "coverage-per-test": (
        "실행된 테스트 케이스마다 실행 기록이 든 커버리지 결과 파일이 있다. 실행 기록이 없는 결과 파일은 "
        "pjacoco가 옆에 낸 같은 이름의 .json과 함께 읽는다. @Tag(rest-api)만 단 테스트에서 classCount와 "
        "recordedProbes가 0이고 droppedProbes가 없으며 keySource에 control 말고 다른 것이 있으면 통과다. "
        "droppedProbes가 1 이상이면 커버리지를 잃은 것으로 지적한다. 방식이 threshold면 합친 줄 커버리지가 "
        "기준값 이상이다.",
        None,
    ),
}
