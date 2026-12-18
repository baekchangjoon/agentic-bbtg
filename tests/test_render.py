"""REST template and slot renderer (plan Task 21, spec '템플릿 계약', 0단계 16-2).

The LLM fills slots; the orchestrator renders the template and writes the files.
These tests pin the four things that make that safe:

* slots are values only: every value is validated against the slot schema in
  ``template.yaml`` and escaped for the file it lands in (Java string literal,
  SQL literal, JSON), so no slot can add code;
* the template contract is always there: setup/teardown, the RUN_ID isolation
  key, ``@Tag("bbtg-generated")`` and the source manifest;
* case ids are renumbered deterministically (bbtg's duplicate ``errorPath_code500``);
* ``write_generated`` writes only the rendered files, only into the declared
  output places, never through a symbolic link, and never anything an agent
  container produced.

Every rendered file set is also run through the changed-path guardrail and the
static check (builtin engine), which must report nothing.
"""

from __future__ import annotations

import copy
import json
import os
import random
import re
import subprocess
from pathlib import Path

import pytest

from agentic_bbtg.generate import render as render_mod
from agentic_bbtg.generate.render import (
    RUN_ID_PLACEHOLDER,
    GeneratedFile,
    RenderError,
    RestTarget,
    SlotError,
    TemplateError,
    WriteError,
    load_template,
    output_places,
    render,
    renumber_case_ids,
    write_generated,
)
from agentic_bbtg.guardrails import static_check
from agentic_bbtg.guardrails.java_lexer import Source
from agentic_bbtg.guardrails.paths import check_changed_paths
from agentic_bbtg import schemas

COMMIT = "0123456789abcdef0123456789abcdef01234567"
ALLOW_HOSTS = ["sut", "wiremock", "db"]

TARGET = RestTarget(
    method="GET",
    path="/owners/{ownerId}",
    package="org.example.petclinic.blackbox",
    sut_url="http://sut:8080",
    wiremock_url="http://wiremock:8080",
    db_url="jdbc:mysql://db:3306/petclinic",
    commit=COMMIT,
)

SLOTS = {
    "fixtures": [
        {
            "table": "owners",
            "key_column": "last_name",
            "values": [
                {"column": "first_name", "value": "George"},
                {"column": "last_name", "value": f"Franklin-{RUN_ID_PLACEHOLDER}"},
                {"column": "city", "value": "Madison"},
            ],
        },
    ],
    "cases": [
        {
            "name": "happyPath_code200",
            "description": "existing owner is returned",
            "path_params": [{"name": "ownerId", "value": "1"}],
            "expected_status": 200,
            "expected_status_source": "spec",
            "assertions": [
                {"path": "lastName", "matcher": "equalTo", "value": f"Franklin-{RUN_ID_PLACEHOLDER}",
                 "source": "spec"},
                {"path": "pets", "matcher": "hasSize", "value": 0, "source": "observed"},
            ],
        },
        {
            "name": "errorPath_code500",
            "path_params": [{"name": "ownerId", "value": "-1"}],
            "expected_status": 500,
            "expected_status_source": "observed",
            "stubs": [
                {"method": "GET", "url_path": "/vets/-1", "status": 503,
                 "body": {"error": "down"}},
            ],
        },
        {
            "name": "errorPath_code500",
            "path_params": [{"name": "ownerId", "value": "abc"}],
            "query_params": [{"name": "verbose", "value": "true"}],
            "headers": [{"name": "Accept", "value": "application/json"}],
            "expected_status": 500,
            "expected_status_source": "observed",
        },
    ],
}


@pytest.fixture(scope="module")
def tpl():
    return load_template("rest")


def _by_role(files, role):
    return [f for f in files if f.role == role]


def _one(files, role):
    found = _by_role(files, role)
    assert len(found) == 1, [f.path for f in files]
    return found[0]


def _java_strings(text: str) -> list[str]:
    """Decoded string literals (the lexer keeps UTF-16 surrogate pairs apart; join them)."""
    return [t.value.encode("utf-16-le", "surrogatepass").decode("utf-16-le")
            for t in Source(text).toks if t.kind == "str"]


def _java_ids(text: str) -> set[str]:
    return {t.text for t in Source(text).toks if t.kind == "id"}


def _sql_statements(text: str) -> list[str]:
    # The test splits on LF only (String.split("\n")); U+2028 inside a literal is data.
    return [line for line in text.split("\n") if line.strip() and not line.startswith("--")]


def _sql_literals(statement: str) -> list[str]:
    """Single-quoted SQL literals of one statement (standard '' doubling)."""
    out, i = [], 0
    while i < len(statement):
        if statement[i] == "'":
            j, buf = i + 1, []
            while True:
                if statement[j] == "'":
                    if j + 1 < len(statement) and statement[j + 1] == "'":
                        buf.append("'")
                        j += 2
                        continue
                    break
                buf.append(statement[j])
                j += 1
            out.append("".join(buf))
            i = j + 1
        else:
            i += 1
    return out


# --------------------------------------------------------------- template load

def test_load_rest_template(tpl):
    assert tpl.kind == "rest"
    schemas.validate("template", tpl.descriptor)
    assert tpl.descriptor["isolation_key"] == "RUN_ID"
    assert tpl.descriptor["coverage_link"] == "pjacoco-restassured"
    assert {"paths", "static", "compile", "template", "green", "coverage"} <= set(tpl.descriptor["gates"])
    skeletons = {o["skeleton"] for o in tpl.descriptor["outputs"] if "skeleton" in o}
    assert skeletons == {"Test.java.mustache", "setup.sql.mustache", "teardown.sql.mustache",
                         "stub.json.mustache"}
    assert set(tpl.descriptor["setup"]) <= skeletons and set(tpl.descriptor["teardown"]) <= skeletons
    assert len(tpl.digest) == 64
    assert load_template("rest").digest == tpl.digest


@pytest.mark.parametrize("kind", ["nope", "../rest", "Rest", "", None, "rest/..", "a b"])
def test_unknown_or_bad_kind_refused(kind):
    with pytest.raises(TemplateError):
        load_template(kind)


def _copy_template(tmp_path: Path) -> Path:
    src = Path(render_mod.__file__).resolve().parent / "templates" / "rest"
    dst = tmp_path / "templates" / "rest"
    dst.mkdir(parents=True)
    for p in src.iterdir():
        (dst / p.name).write_text(p.read_text(encoding="utf-8"), encoding="utf-8")
    return dst


@pytest.mark.parametrize("bad, why", [
    ("{{{test_class}}}", "triple mustache"),
    ("{{& test_class}}", "no-escape tag"),
    ("{{> other}}", "partial"),
    ("{{=<% %>=}}", "delimiter change"),
    ("{{nothing_declared}}", "undeclared name"),
    ("{{cases.name}}", "dotted name"),
    ("{{description}}", "optional slot outside its own section"),
    ("{{cases}}", "array used as a value"),
])
def test_template_skeleton_tags_are_checked(tmp_path, bad, why):
    d = _copy_template(tmp_path)
    java = d / "Test.java.mustache"
    text = java.read_text(encoding="utf-8")
    if why == "optional slot outside its own section":
        text = text.replace("{{#cases}}", "{{#cases}}" + bad, 1)
    else:
        text = text + "\n// " + bad + "\n"
    java.write_text(text, encoding="utf-8")
    with pytest.raises(TemplateError):
        load_template("rest", templates_dir=d.parent)


@pytest.mark.parametrize("mutate", [
    "string-without-max-length", "array-without-max-items", "integer-without-bounds",
    "unknown-format", "missing-skeleton", "unknown-field", "unknown-placeholder", "slot-shadows-code-name",
])
def test_template_yaml_is_checked(tmp_path, mutate):
    import yaml

    d = _copy_template(tmp_path)
    desc = yaml.safe_load((d / "template.yaml").read_text(encoding="utf-8"))
    cases = next(s for s in desc["slots"] if s["name"] == "cases")
    props = {p["name"]: p for p in cases["items"]["properties"]}
    if mutate == "string-without-max-length":
        del props["name"]["max_length"]
    elif mutate == "array-without-max-items":
        del cases["max_items"]
    elif mutate == "integer-without-bounds":
        del props["expected_status"]["maximum"]
    elif mutate == "unknown-format":
        props["name"]["format"] = "code"
    elif mutate == "missing-skeleton":
        desc["outputs"][0]["skeleton"] = "Missing.java.mustache"
    elif mutate == "unknown-field":
        desc["shell"] = "rm -rf /"
    elif mutate == "unknown-placeholder":
        desc["outputs"][0]["path"] = "{home}/x.java"
    elif mutate == "slot-shadows-code-name":
        desc["slots"].append({"name": "package", "type": "string", "required": False, "max_length": 9})
    (d / "template.yaml").write_text(yaml.safe_dump(desc), encoding="utf-8")
    with pytest.raises(TemplateError):
        load_template("rest", templates_dir=d.parent)


# ------------------------------------------------------------ slot validation

def _slots(**changes):
    s = copy.deepcopy(SLOTS)
    s.update(changes)
    return s


def _case(**changes):
    c = copy.deepcopy(SLOTS["cases"][0])
    c.update(changes)
    return c


@pytest.mark.parametrize("slots, pointer", [
    (_slots(shell="id"), "/shell"),
    ({"fixtures": []}, "/cases"),
    (_slots(cases=[]), "/cases"),
    (_slots(cases=[_case(extra="x")]), "/cases/0/extra"),
    (_slots(cases=[_case(expected_status="200")]), "/cases/0/expected_status"),
    (_slots(cases=[_case(expected_status=True)]), "/cases/0/expected_status"),
    (_slots(cases=[_case(expected_status=99)]), "/cases/0/expected_status"),
    (_slots(cases=[_case(expected_status=600)]), "/cases/0/expected_status"),
    (_slots(cases=[_case(expected_status_source="guess")]), "/cases/0/expected_status_source"),
    (_slots(cases=[_case(name="x" * 81)]), "/cases/0/name"),
    (_slots(cases=[_case(description="a\x00b")]), "/cases/0/description"),
    (_slots(cases=[_case(description="a\x1bb")]), "/cases/0/description"),
    (_slots(cases=[_case(description="\ud800")]), "/cases/0/description"),
    (_slots(cases=[_case(name=7)]), "/cases/0/name"),
    (_slots(cases=[_case()] * 31), "/cases"),
    (_slots(cases=[_case(assertions=[{"path": "collect { 'id'.execute() }", "matcher": "equalTo",
                                       "value": 1, "source": "spec"}])]), "/cases/0/assertions/0/path"),
    (_slots(cases=[_case(assertions=[{"path": "a.%s", "matcher": "equalTo",
                                       "value": 1, "source": "spec"}])]), "/cases/0/assertions/0/path"),
    (_slots(cases=[_case(assertions=[{"path": "id", "matcher": "matchesRegex",
                                       "value": ".*", "source": "spec"}])]), "/cases/0/assertions/0/matcher"),
    (_slots(cases=[_case(assertions=[{"path": "id", "matcher": "equalTo", "value": 1}])]),
     "/cases/0/assertions/0/source"),
    (_slots(cases=[_case(assertions=[{"path": "id", "matcher": "hasSize", "value": "x",
                                       "source": "spec"}])]), "/cases/0/assertions/0/value"),
    (_slots(cases=[_case(assertions=[{"path": "id", "matcher": "equalTo", "value": 2**40,
                                       "source": "spec"}])]), "/cases/0/assertions/0/value"),
    (_slots(cases=[_case(assertions=[{"path": "id", "matcher": "equalTo", "value": 1.5,
                                       "source": "spec"}])]), "/cases/0/assertions/0/value"),
    (_slots(cases=[_case(body={"a": float("nan")})]), "/cases/0/body"),
    (_slots(cases=[_case(body=json.loads("[" * 40 + "]" * 40))]), "/cases/0/body"),
    (_slots(cases=[_case(body={"k": "x" * 30000})]), "/cases/0/body"),
    (_slots(cases=[_case(headers=[{"name": "X-Evil\r\nHost", "value": "a"}])]), "/cases/0/headers/0/name"),
    (_slots(cases=[_case(headers=[{"name": "X-A", "value": "a\r\nHost: evil"}])]), "/cases/0/headers/0/value"),
    (_slots(cases=[_case(stubs=[{"method": "GET", "url_path": "/x", "status": 200,
                                 "headers": [{"name": "X-A", "value": "a\nb"}]}])]),
     "/cases/0/stubs/0/headers/0/value"),
    (_slots(cases=[_case(case_id="mine")]), "/cases/0/case_id"),
    (_slots(cases=[_case(path_params=[])]), "/cases/0/path_params"),
    (_slots(cases=[_case(path_params=[{"name": "ownerId", "value": "1"}, {"name": "petId", "value": "2"}])]),
     "/cases/0/path_params"),
    (_slots(cases=[_case(stubs=[{"method": "TRACE", "url_path": "/x", "status": 200}])]),
     "/cases/0/stubs/0/method"),
    (_slots(cases=[_case(stubs=[{"method": "GET", "url_path": "http://evil/x", "status": 200}])]),
     "/cases/0/stubs/0/url_path"),
    (_slots(fixtures=[{"table": "owners; DROP TABLE x", "key_column": "id",
                       "values": [{"column": "id", "value": RUN_ID_PLACEHOLDER}]}]), "/fixtures/0/table"),
    (_slots(fixtures=[{"table": "owners", "key_column": "id",
                       "values": [{"column": "id", "value": "1"}]}]), "/fixtures/0/values/0/value"),
    (_slots(fixtures=[{"table": "owners", "key_column": "id",
                       "values": [{"column": "name", "value": RUN_ID_PLACEHOLDER}]}]), "/fixtures/0/key_column"),
    (_slots(fixtures=[{"table": "owners", "key_column": "id",
                       "values": [{"column": "id", "value": RUN_ID_PLACEHOLDER},
                                  {"column": "ID", "value": "x"}]}]), "/fixtures/0/values/1/column"),
    (_slots(fixtures=[{"table": "owners", "key_column": "id",
                       "values": [{"column": "id", "value": RUN_ID_PLACEHOLDER + "\\"}]}]),
     "/fixtures/0/values/0/value"),
    (_slots(fixtures=[{"table": "owners", "key_column": "id",
                       "values": [{"column": "id", "value": RUN_ID_PLACEHOLDER + "\n"}]}]),
     "/fixtures/0/values/0/value"),
])
def test_slots_outside_schema_are_refused(tpl, slots, pointer):
    with pytest.raises(SlotError) as exc:
        render(tpl, slots, TARGET)
    assert exc.value.pointer == pointer, str(exc.value)


@pytest.mark.parametrize("slots", [None, [], "cases", {1: "x"}])
def test_slots_must_be_an_object_with_string_keys(tpl, slots):
    with pytest.raises(SlotError):
        render(tpl, slots, TARGET)


@pytest.mark.parametrize("change", [
    {"method": "TRACE"}, {"path": "owners"}, {"path": "/owners/../x"}, {"path": "/a b"},
    {"package": "org.example.class"}, {"package": "org/example"}, {"package": ""},
    {"sut_url": "http://user@sut:8080"}, {"sut_url": "file:///etc/passwd"}, {"sut_url": "http://sut:8080/x\""},
    {"wiremock_url": "ftp://wiremock"}, {"db_url": "jdbc:mysql://db:3306/x;allowLoadLocalInfile=true"},
    {"commit": "HEAD"}, {"module": "../x"}, {"module": "/abs"}, {"module": ".github"},
    {"base_path": "x"}, {"path": "/9lives"},
    {"sut_url": "http://sut:99999"}, {"sut_url": "http://sut:0"}, {"wiremock_url": "http://wiremock:65536"},
])
def test_bad_target_refused(tpl, change):
    fields = {**TARGET.__dict__, **change}
    with pytest.raises(RenderError):
        render(tpl, SLOTS, RestTarget(**fields))


# --------------------------------------------------------- template contract

def test_contract_always_present_even_without_fixtures_or_stubs(tpl):
    case = {"name": "ok", "path_params": [{"name": "ownerId", "value": "1"}],
            "expected_status": 200, "expected_status_source": "spec"}
    files = render(tpl, {"cases": [case]}, TARGET)
    roles = sorted(f.role for f in files)
    assert roles == ["manifest", "setup", "teardown", "test"]
    java = _one(files, "test").content
    assert '@Tag("bbtg-generated")' in java
    assert "@ExtendWith(PjacocoExtension.class)" in java
    assert "RUN_ID" in java and RUN_ID_PLACEHOLDER in java
    assert "@BeforeEach" in java and "@AfterEach" in java
    assert "new String(Files.readAllBytes(Paths.get(SETUP_SQL)), StandardCharsets.UTF_8)" in java
    assert "new String(Files.readAllBytes(Paths.get(TEARDOWN_SQL)), StandardCharsets.UTF_8)" in java
    for role in ("setup", "teardown"):
        assert _one(files, role).content.startswith("-- ")
        assert _sql_statements(_one(files, role).content) == []


def test_rest_files_names_and_places(tpl):
    files = render(tpl, SLOTS, TARGET)
    paths = sorted(f.path for f in files)
    cls = "OwnersOwnerIdGetBlackBoxTest"
    assert paths == sorted([
        f"src/test/java/org/example/petclinic/blackbox/{cls}.java",
        f"src/test/resources/sql/{cls}/setup.sql",
        f"src/test/resources/sql/{cls}/teardown.sql",
        f"src/test/resources/wiremock/mappings/{cls}/errorPath_code500_2-1.json",
        f".agentic-bbtg/manifest/org.example.petclinic.blackbox.{cls}.json",
    ])
    mod = render(tpl, SLOTS, RestTarget(**{**TARGET.__dict__, "module": "svc/owners"}))
    assert {f.path for f in mod if f.role != "manifest"} == {
        "svc/owners/" + p for p in paths if not p.startswith(".agentic-bbtg/")}
    # the manifest is keyed by module too: two modules with the same package and endpoint do not collide
    assert _one(mod, "manifest").path == f".agentic-bbtg/manifest/svc/owners/org.example.petclinic.blackbox.{cls}.json"


def test_setup_teardown_sql_isolated_by_run_id(tpl):
    files = render(tpl, SLOTS, TARGET)
    setup = _sql_statements(_one(files, "setup").content)
    teardown = _sql_statements(_one(files, "teardown").content)
    assert setup == [
        "INSERT INTO owners (first_name, last_name, city) VALUES "
        f"('George', 'Franklin-{RUN_ID_PLACEHOLDER}', 'Madison');"
    ]
    assert teardown == [f"DELETE FROM owners WHERE last_name = 'Franklin-{RUN_ID_PLACEHOLDER}';"]


def test_teardown_deletes_in_reverse_order(tpl):
    fixtures = [
        {"table": "owners", "key_column": "name", "values": [{"column": "name", "value": "o-" + RUN_ID_PLACEHOLDER}]},
        {"table": "pets", "key_column": "name", "values": [{"column": "name", "value": "p-" + RUN_ID_PLACEHOLDER}]},
    ]
    files = render(tpl, _slots(fixtures=fixtures), TARGET)
    teardown = _sql_statements(_one(files, "teardown").content)
    assert [s.split()[2] for s in teardown] == ["pets", "owners"]


def test_stub_matches_the_pjacoco_test_id_baggage(tpl):
    files = render(tpl, SLOTS, TARGET)
    stub = json.loads(_one(files, "stub").content)
    regex = stub["request"]["headers"]["baggage"]["matches"]
    assert {k: v for k, v in stub["request"].items() if k != "headers"} == {"method": "GET", "urlPath": "/vets/-1"}
    assert list(stub["request"]["headers"]) == ["baggage"]
    assert stub["response"] == {"status": 503, "jsonBody": {"error": "down"}}
    # The SUT propagates the baggage that pjacoco's RestAssured filter sent: test.id=<FQCN>#<method>
    # (W3C baggage; an OTel SDK may percent-encode '#').
    tid = "org.example.petclinic.blackbox.OwnersOwnerIdGetBlackBoxTest#errorPath_code500_2"
    for ok in (f"test.id={tid}", f"test.id={tid.replace('#', '%23')}", f"a=1, test.id={tid};p=q,b=2",
               f"a=1,test.id={tid}"):
        assert re.fullmatch(regex, ok), ok
    # test.id after ';' is a property of another member (pjacoco's BaggageParser drops it)
    for bad in (f"foo=bar;test.id={tid}", f"foo=bar; test.id={tid}", f"a=1, foo=bar;test.id={tid}, b=2"):
        assert not re.fullmatch(regex, bad), bad
    for ok in (f"a=1,  test.id={tid}", f"foo=bar;p=q, test.id={tid};x=y", f" test.id={tid} ", f"test.id={tid} ;p"):
        assert re.fullmatch(regex, ok), ok
    for bad in (f"test.id={tid}0", f"test.id={tid}_1", f"test.id={tid.replace('Owners', 'OwnersX', 1)}",
                f"xtest.id={tid}", f"test.id=orgXexample.petclinic.blackbox.OwnersOwnerIdGetBlackBoxTest#errorPath_code500_2",
                f"test.id={tid.replace('#errorPath_code500_2', '#errorPath_code500_1')}"):
        assert not re.fullmatch(regex, bad), bad
    assert stub["metadata"] == {"agentic-bbtg-generated": {
        "origin": "rest::org.example.petclinic.blackbox.OwnersOwnerIdGetBlackBoxTest",
        "case": "errorPath_code500_2"}}
    java = _one(files, "test").content
    assert ('registerStub(new String(Files.readAllBytes(Paths.get("src/test/resources/wiremock/mappings/'
            'OwnersOwnerIdGetBlackBoxTest/errorPath_code500_2-1.json")), StandardCharsets.UTF_8));') in java
    # stubs are removed in teardown and a teardown failure is not swallowed
    assert '/__admin/mappings/' in java and "throw new AssertionError" in java


def test_text_stub_body_and_headers(tpl):
    case = _case(stubs=[{"method": "POST", "url_path": "/notify", "status": 200, "body": "plain \"text\"",
                         "headers": [{"name": "Content-Type", "value": "text/plain"}]}])
    files = render(tpl, _slots(cases=[case]), TARGET)
    stub = json.loads(_one(files, "stub").content)
    assert stub["response"] == {"status": 200, "body": 'plain "text"', "headers": {"Content-Type": "text/plain"}}


def test_java_request_and_assertions(tpl):
    java = _one(render(tpl, SLOTS, TARGET), "test").content
    assert 'private static final String SUT_URL = "http://sut:8080";' in java
    assert "private static final int SUT_PORT = 8080;" in java
    assert 'private static final String DB_URL = "jdbc:mysql://db:3306/petclinic";' in java
    assert 'request = request.pathParam("ownerId", isolate("1"));' in java
    assert 'request = request.queryParam("verbose", isolate("true"));' in java
    assert 'request = request.header("Accept", isolate("application/json"));' in java
    assert 'Response response = request.when().request("GET", "/owners/{ownerId}");' in java
    assert java.count("RequestSpecification request = given().spec(SUT)") == 3
    assert "response.then().statusCode(200);" in java
    assert f'response.then().body("lastName", equalTo(isolate("Franklin-{RUN_ID_PLACEHOLDER}")));' in java
    assert 'response.then().body("pets", hasSize(0));' in java
    for name in ("happyPath_code200", "errorPath_code500_1", "errorPath_code500_2"):
        assert f"void {name}() throws Exception" in java


def test_json_body_is_sent_as_a_string_literal(tpl):
    case = _case(body={"name": "Leo", "n": [1, 2.5, None, True]}, content_type="application/json")
    java = _one(render(tpl, _slots(cases=[case]), TARGET), "test").content
    assert 'request = request.contentType("application/json");' in java
    bodies = [s for s in _java_strings(java) if s.startswith("{")]
    assert json.loads(bodies[0]) == {"name": "Leo", "n": [1, 2.5, None, True]}


# ------------------------------------------- pjacoco, RestAssured state, Java 8

# Public classes of pjacoco 2.0.0 (io.github.beltian.pjacoco:pjacoco-testkit-junit5 and
# :pjacoco-testkit-restassured; tag v2.0.0 of beltian/parallel-per-test-coverage):
#   testkit-junit5/src/main/java/io/pjacoco/testkit/junit5/PjacocoExtension.java
#   testkit-restassured/src/main/java/io/pjacoco/testkit/restassured/PjacocoRestAssured.java
#     (public static Filter baggageFilter(); HeaderStyle came only in 3.x)
PJACOCO_2_0_0 = {"io.pjacoco.testkit.junit5.PjacocoExtension",
                 "io.pjacoco.testkit.restassured.PjacocoRestAssured"}


def _imports(java: str) -> set[str]:
    return set(re.findall(r"^import (?:static )?([\w.]+);$", java, re.M))


def test_per_test_coverage_uses_the_pjacoco_2_0_0_testkit(tpl):
    java = _one(render(tpl, SLOTS, TARGET), "test").content
    pj = {i for i in _imports(java) if "pjacoco" in i}
    assert pj == PJACOCO_2_0_0
    assert "@ExtendWith(PjacocoExtension.class)" in java
    assert ".addFilter(PjacocoRestAssured.baggageFilter())" in java
    assert "import org.junit.jupiter.api.extension.ExtendWith;" in java
    # the test id is pjacoco's own (<FQCN>#<method>): no hand-made, random or second baggage header
    strings = _java_strings(java)
    assert not [s for s in strings if "baggage" in s or "tid=" in s or "test.id" in s]
    assert "PjacocoRestAssured.enable(" not in java  # global filter registration
    assert render_mod.REST_TEST_DEPENDENCIES == (
        "io.github.beltian.pjacoco:pjacoco-testkit-junit5:2.0.0",
        "io.github.beltian.pjacoco:pjacoco-testkit-restassured:2.0.0",
    )
    assert tpl.test_dependencies == render_mod.REST_TEST_DEPENDENCIES


def test_no_global_restassured_state(tpl):
    for target in (TARGET, RestTarget(**{**TARGET.__dict__, "sut_url": "https://sut",
                                         "wiremock_url": "http://wiremock", "base_path": "/api"})):
        java = _one(render(tpl, SLOTS, target), "test").content
        assert not re.search(r"\bRestAssured\s*\.\s*\w+\s*=", java)
        assert "import io.restassured.RestAssured;" not in java
        body = java.replace("import static io.restassured.RestAssured.given;", "")
        assert not re.search(r"(?<![\w.])RestAssured\.", body)  # no global setting, filter or config
        assert "@BeforeAll" not in java
        assert "import io.restassured.builder.RequestSpecBuilder;" in java
        assert re.search(r"private static final RequestSpecification SUT = new RequestSpecBuilder\(\)\s*"
                         r"\.setBaseUri\(SUT_URL\)\s*\.setPort\(SUT_PORT\)\s*\.setBasePath\(SUT_BASE_PATH\)\s*"
                         r"\.addFilter\(PjacocoRestAssured\.baggageFilter\(\)\)\s*\.build\(\);", java)
        assert re.search(r"private static final RequestSpecification WIREMOCK = new RequestSpecBuilder\(\)\s*"
                         r"\.setBaseUri\(WIREMOCK_URL\)\s*\.setPort\(WIREMOCK_PORT\)\s*\.setBasePath\(\"\"\)\s*"
                         r"\.build\(\);", java)
        # every request starts from a per-class spec
        assert len(re.findall(r"\bgiven\(\)", java)) == len(re.findall(r"\bgiven\(\)\.spec\((?:SUT|WIREMOCK)\)", java))
        assert "baseUri(" not in java.replace(".setBaseUri(", "")
    java = _one(render(tpl, SLOTS, RestTarget(**{**TARGET.__dict__, "sut_url": "https://sut",
                                                  "wiremock_url": "http://wiremock"})), "test").content
    assert "SUT_PORT = 443;" in java and "WIREMOCK_PORT = 80;" in java


JAVA_11_PLUS = [r"\bvar\s+\w+\s*=", r"Files\.readString", r"Files\.writeString", r"Path\.of\(", r"\.strip\(\)",
                r'"""', r"\bList\.of\(", r"\bMap\.of\(", r"\bSet\.of\(", r"\.isBlank\(\)", r"\.lines\(\)",
                r"\.repeat\(", r"\brecord\s+\w+\(", r"\bswitch\b.*->", r"\binstanceof\s+\w+\s+\w+\b"]


def test_generated_java_compiles_on_java_8(tpl):
    """Spec 16-7: targets are JDK 8-21, so the skeleton uses no Java 9+ API or syntax."""
    slots = _slots(cases=SLOTS["cases"] + [_injected_case("x")])
    java = _one(render(tpl, slots, TARGET), "test").content
    for rx in JAVA_11_PLUS:
        assert not re.search(rx, java), rx
    assert ".trim()" in java
    assert "statement.setEscapeProcessing(false);" in java


# ----------------------------------------------------------------- markers

def test_every_rendered_file_carries_the_generator_marker(tpl):
    for module in ("", "svc/owners"):
        files = render(tpl, SLOTS, RestTarget(**{**TARGET.__dict__, "module": module}))
        origin = f"rest:{module}:org.example.petclinic.blackbox.OwnersOwnerIdGetBlackBoxTest"
        for f in files:
            expected_case = f.path.rsplit("/", 1)[1].rsplit("-", 1)[0] if f.role == "stub" else ""
            assert render_mod.generated_marker(f.path, f.content.encode()) == (origin, expected_case), f.path
            assert (f.origin_id, f.case_id) == (origin, expected_case)
        assert _one(files, "test").content.startswith(f"// agentic-bbtg-generated origin={origin}\n")
        assert _one(files, "setup").content.startswith(f"-- agentic-bbtg-generated origin={origin}\n")
    assert render_mod.generated_marker("x.java", b"package a;\n// agentic-bbtg-generated origin=rest::a.B\n") is None
    assert render_mod.generated_marker("x.json", b'{"metadata": {}}') is None
    assert render_mod.generated_marker("x.json", b"not json") is None
    assert render_mod.generated_marker("x.sql", b"\xff\xfe") is None


# ---------------------------------------------------------------- regenerate

def _tree(root: Path) -> dict[str, bytes]:
    return {str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}


def _two_stub_slots():
    slots = copy.deepcopy(SLOTS)
    slots["cases"][1]["stubs"].append({"method": "GET", "url_path": "/vets/-2", "status": 500})
    return slots


def test_regenerate_replaces_own_files_and_removes_stale_stubs(tpl, tmp_path):
    places = output_places(tpl, TARGET)
    assert all(p.replaceable for p in places)
    first = render(tpl, _two_stub_slots(), TARGET)
    write_generated(first, tmp_path, places)
    stub_dir = tmp_path / "src/test/resources/wiremock/mappings/OwnersOwnerIdGetBlackBoxTest"
    assert sorted(p.name for p in stub_dir.iterdir()) == ["errorPath_code500_2-1.json", "errorPath_code500_2-2.json"]
    # a hand-written stub and another test's generated stub in the same directory are left alone
    (stub_dir / "handwritten-1.json").write_text('{"request": {}}', encoding="utf-8")
    other = json.loads((stub_dir / "errorPath_code500_2-2.json").read_text(encoding="utf-8"))
    other["metadata"]["agentic-bbtg-generated"]["origin"] = "rest::org.other.OtherBlackBoxTest"
    (stub_dir / "other_1-1.json").write_text(json.dumps(other), encoding="utf-8")

    slots = copy.deepcopy(SLOTS)
    slots["cases"][0]["expected_status"] = 201
    second = render(tpl, slots, TARGET)
    written = write_generated(second, tmp_path, places)
    assert sorted(written) == sorted(f.path for f in second)
    for f in second:
        assert (tmp_path / f.path).read_text(encoding="utf-8") == f.content
    assert sorted(p.name for p in stub_dir.iterdir()) == [
        "errorPath_code500_2-1.json", "handwritten-1.json", "other_1-1.json"]
    leftovers = [p for p in tmp_path.rglob("*") if p.name.startswith(".")]
    assert leftovers == [tmp_path / ".agentic-bbtg"]  # no temp or backup files
    # the same render again is a no-op rewrite, not an error
    write_generated(second, tmp_path, places)
    assert _tree(tmp_path)[_one(second, "test").path] == _one(second, "test").content.encode()


@pytest.mark.parametrize("role", ["test", "setup", "stub", "manifest"])
def test_regenerate_never_replaces_a_hand_written_file(tpl, tmp_path, role):
    places = output_places(tpl, TARGET)
    files = render(tpl, SLOTS, TARGET)
    target = _one(files, role)
    (tmp_path / target.path).parent.mkdir(parents=True)
    hand = target.content.split("\n", 1)[1] if role in ("test", "setup") else '{"request": {}}'
    (tmp_path / target.path).write_text(hand, encoding="utf-8")
    before = _tree(tmp_path)
    with pytest.raises(WriteError, match="not generated"):
        write_generated(files, tmp_path, places)
    assert _tree(tmp_path) == before


def test_regenerate_refuses_a_generated_file_of_another_origin(tpl, tmp_path):
    places = output_places(tpl, TARGET)
    files = render(tpl, SLOTS, TARGET)
    write_generated(files, tmp_path, places)
    test = _one(files, "test")
    p = tmp_path / test.path
    p.write_text(p.read_text(encoding="utf-8").replace("origin=rest::", "origin=rest:svc:", 1), encoding="utf-8")
    stub = _one(files, "stub")
    s = json.loads((tmp_path / stub.path).read_text(encoding="utf-8"))
    before = _tree(tmp_path)
    with pytest.raises(WriteError):
        write_generated(files, tmp_path, places)
    assert _tree(tmp_path) == before
    # a stub file whose marker names another case is not this path's file either
    p.write_text(test.content, encoding="utf-8")
    s["metadata"]["agentic-bbtg-generated"]["case"] = "happyPath_code200"
    (tmp_path / stub.path).write_text(json.dumps(s), encoding="utf-8")
    before = _tree(tmp_path)
    with pytest.raises(WriteError):
        write_generated(files, tmp_path, places)
    assert _tree(tmp_path) == before


def test_non_replaceable_place_refuses_even_a_generated_file(tpl, tmp_path):
    files = render(tpl, SLOTS, TARGET)
    fixed = tuple(render_mod.OutputPlace(p.role, p.pattern, False) for p in output_places(tpl, TARGET))
    write_generated(files, tmp_path, fixed)
    with pytest.raises(WriteError):
        write_generated(files, tmp_path, fixed)


@pytest.mark.parametrize("fail_at", [1, 2, 4, 6])
def test_regenerate_is_all_or_nothing(tpl, tmp_path, monkeypatch, fail_at):
    places = output_places(tpl, TARGET)
    write_generated(render(tpl, _two_stub_slots(), TARGET), tmp_path, places)
    before = _tree(tmp_path)
    slots = copy.deepcopy(SLOTS)
    slots["cases"][0]["expected_status"] = 201
    slots["cases"].append(_case(name="brandNew", stubs=[{"method": "GET", "url_path": "/n", "status": 200}]))
    second = render(tpl, slots, TARGET)
    real, calls = os.link, []

    def flaky(*args, **kwargs):
        calls.append(args)
        if len(calls) == fail_at:
            raise OSError(28, "No space left on device")
        return real(*args, **kwargs)

    monkeypatch.setattr(render_mod.os, "link", flaky)
    with pytest.raises(WriteError):
        write_generated(second, tmp_path, places)
    assert _tree(tmp_path) == before  # replaced files restored, stale stubs back, new files gone
    assert not (tmp_path / "src/test/resources/wiremock/mappings/OwnersOwnerIdGetBlackBoxTest/brandNew-1.json").exists()


def test_regenerate_restores_stale_stubs_when_the_last_step_fails(tpl, tmp_path, monkeypatch):
    places = output_places(tpl, TARGET)
    write_generated(render(tpl, _two_stub_slots(), TARGET), tmp_path, places)
    before = _tree(tmp_path)
    real, calls = render_mod._remove_stale, []

    def flaky(*args, **kwargs):
        calls.append(1)
        real(*args, **kwargs)
        raise OSError(5, "I/O error")

    monkeypatch.setattr(render_mod, "_remove_stale", flaky)
    with pytest.raises(WriteError):
        write_generated(render(tpl, SLOTS, TARGET), tmp_path, places)
    assert calls and _tree(tmp_path) == before


def test_regenerate_removes_stale_stubs_when_no_stub_is_left(tpl, tmp_path, monkeypatch):
    places = output_places(tpl, TARGET)
    write_generated(render(tpl, _two_stub_slots(), TARGET), tmp_path, places)
    stub_dir = tmp_path / "src/test/resources/wiremock/mappings/OwnersOwnerIdGetBlackBoxTest"
    (stub_dir / "handwritten-1.json").write_text('{"request": {}}', encoding="utf-8")
    other = json.loads((stub_dir / "errorPath_code500_2-1.json").read_text(encoding="utf-8"))
    other["metadata"]["agentic-bbtg-generated"]["origin"] = "rest::org.other.OtherBlackBoxTest"
    (stub_dir / "other_1-1.json").write_text(json.dumps(other), encoding="utf-8")
    slots = copy.deepcopy(SLOTS)
    for case in slots["cases"]:
        case.pop("stubs", None)
    second = render(tpl, slots, TARGET)
    assert not _by_role(second, "stub")
    write_generated(second, tmp_path, places)
    assert sorted(p.name for p in stub_dir.iterdir()) == ["handwritten-1.json", "other_1-1.json"]
    manifest = json.loads(_one(second, "manifest").content)
    assert not any("/wiremock/" in f for f in manifest["files"])

    # all or nothing: a failed removal puts every stale stub (and replaced file) back
    write_generated(render(tpl, _two_stub_slots(), TARGET), tmp_path, places)
    before = _tree(tmp_path)
    real, calls = render_mod._remove_stale, []

    def flaky(*args, **kwargs):
        calls.append(1)
        real(*args, **kwargs)
        if len(calls) == 2:
            raise OSError(5, "I/O error")

    monkeypatch.setattr(render_mod, "_remove_stale", flaky)
    with pytest.raises(WriteError):
        write_generated(second, tmp_path, places)
    assert len(calls) == 2 and _tree(tmp_path) == before


# ------------------------------------------------------------- injection

PAYLOADS = [
    '"); Runtime.getRuntime().exec("x',
    '\\u0022); Runtime.getRuntime().exec(\\u0022x',
    '\\"); System.exit(1); //',
    "\\",
    "\\\\u0022",
    "*/ class Evil {} /*",
    "line1\nline2\r\n\tend",
    "${java.lang.Runtime} #{T(java.lang.Runtime)}",
    "{{test_class}} {{{test_class}}} {{#cases}}",
    "'); DROP TABLE owners; --",
    "\u2028\u2029\u200b\ufeff é 한글 \U0001F600",
    "</script><!--",
]


def _injected_case(payload: str) -> dict:
    return {
        "name": "inject",
        "description": payload,
        "path_params": [{"name": "ownerId", "value": payload}],
        "query_params": [{"name": payload, "value": payload}],
        "headers": [{"name": "X-Probe", "value": _no_crlf(payload)}],
        "body": {"k": payload, payload: [payload]},
        "expected_status": 200,
        "expected_status_source": "spec",
        "assertions": [
            {"path": "name", "matcher": "equalTo", "value": payload, "source": "spec"},
            {"path": "name", "matcher": "containsString", "value": payload, "source": "spec"},
        ],
        "stubs": [{"method": "POST", "url_path": "/x/" + payload.replace("\n", "").replace("\r", "")
                   .replace("\t", "").replace(" ", "").replace("\u2028", "").replace("\u2029", ""),
                   "status": 200, "body": {"echo": payload},
                   "headers": [{"name": "X-Echo", "value": _no_crlf(payload)}]}],
    }


def _no_crlf(text: str) -> str:
    return text.replace("\r", "").replace("\n", "")


@pytest.mark.parametrize("payload", PAYLOADS, ids=range(len(PAYLOADS)))
def test_slot_values_cannot_inject_code(tpl, payload, monkeypatch, tmp_path):
    monkeypatch.setattr(static_check.shutil, "which", lambda name: None)
    files = render(tpl, _slots(cases=[_injected_case(payload)]), TARGET)
    java = _one(files, "test").content
    clean = _one(render(tpl, _slots(cases=[_injected_case("plain")]), TARGET), "test").content
    # Same identifiers as a harmless value: nothing new became code.
    assert _java_ids(java) == _java_ids(clean)
    # Every place the payload went is one string literal that decodes back to it.
    strings = _java_strings(java)
    assert strings.count(payload) >= 5
    body = next(s for s in strings if s.startswith('{"k"'))
    assert json.loads(body) == {"k": payload, payload: [payload]}
    # The static check sees no code from the payload. It is stricter about
    # string *contents* that name dangerous classes or Groovy calls (a string
    # could reach reflection or GPath elsewhere), so such a value fails the
    # static gate and the target is abandoned: refused, never run.
    jf = tmp_path / "OwnersOwnerIdGetBlackBoxTest.java"
    jf.write_text(java, encoding="utf-8")
    findings = static_check.scan([jf], ALLOW_HOSTS, engine="builtin")
    assert all("(string " in f.message for f in findings), [f.message for f in findings]
    if not any(w in payload for w in ("Runtime", "System", "exec")):
        assert list(findings) == []
    # JSON stub parses and keeps the value.
    stub = json.loads(_one(files, "stub").content)
    assert stub["response"]["jsonBody"] == {"echo": payload}
    assert stub["response"]["headers"] == {"X-Echo": _no_crlf(payload)}


SQL_SAFE = [p for p in PAYLOADS if "\\" not in p and not any(c in p for c in "\n\r\t")]


@pytest.mark.parametrize("payload", SQL_SAFE, ids=range(len(SQL_SAFE)))
def test_sql_values_cannot_inject(tpl, payload):
    fixtures = [{"table": "owners", "key_column": "k",
                 "values": [{"column": "k", "value": RUN_ID_PLACEHOLDER + payload},
                            {"column": "v", "value": payload}]}]
    files = render(tpl, _slots(fixtures=fixtures), TARGET)
    setup = _sql_statements(_one(files, "setup").content)
    teardown = _sql_statements(_one(files, "teardown").content)
    assert len(setup) == 1 and len(teardown) == 1
    assert setup[0].startswith("INSERT INTO owners (k, v) VALUES (") and setup[0].endswith(");")
    assert _sql_literals(setup[0]) == [RUN_ID_PLACEHOLDER + payload, payload]
    assert _sql_literals(teardown[0]) == [RUN_ID_PLACEHOLDER + payload]
    assert teardown[0].startswith("DELETE FROM owners WHERE k = '")


# --------------------------------------------------------- case renumbering

def test_renumber_fixes_duplicate_names():
    cases = [{"name": "errorPath_code500", "expected_status": 500, "n": i} for i in range(3)]
    cases.append({"name": "happyPath", "expected_status": 200})
    out = renumber_case_ids(cases)
    ids = [c["case_id"] for c in out]
    assert len(set(ids)) == 4
    assert sorted(ids) == ["errorPath_code500_1", "errorPath_code500_2", "errorPath_code500_3", "happyPath"]
    assert all(c["name"] for c in out)  # original names kept
    assert all("case_id" not in c for c in cases)  # input not modified


def test_renumber_is_stable_across_runs_and_order():
    cases = [{"name": "errorPath_code500", "v": i} for i in range(5)] + [{"name": "x", "v": 9}]
    first = {json.dumps(c["v"]): c["case_id"] for c in renumber_case_ids(cases)}
    for seed in range(5):
        shuffled = cases[:]
        random.Random(seed).shuffle(shuffled)
        again = {json.dumps(c["v"]): c["case_id"] for c in renumber_case_ids(shuffled)}
        assert again == first


@pytest.mark.parametrize("names, expected", [
    (["a", "a", "a_1"], ["a_1", "a_2", "a_3"]),  # a_1 is taken by the bare name: groups never collide
    (["class", "setUp", "9lives", "", "GET /owners 200"], None),
    (["Abc", "abc"], ["Abc_1", "abc_2"]),  # differ only by case: stub files would collide on macOS
])
def test_renumber_identifier_rules(names, expected):
    out = renumber_case_ids([{"name": n, "i": i} for i, n in enumerate(names)])
    ids = [c["case_id"] for c in out]
    assert len({i.casefold() for i in ids}) == len(ids)
    for i in ids:
        assert i.isidentifier() and i.isascii() and not i[0].isdigit()
        assert i not in {"class", "setUp", "tearDown", "configure", "runSql", "registerStub", "isolate"}
    if expected:
        assert sorted(ids) == sorted(expected)


def test_renumber_drops_exact_duplicates():
    case = {"name": "same", "expected_status": 200}
    assert [c["case_id"] for c in renumber_case_ids([case, dict(case)])] == ["same"]


def test_renumber_keeps_distinct_names_that_normalise_alike():
    """'a b' and 'a-b' both become a_b: neither is dropped, and which gets _1 does not depend on input order."""
    cases = [{"name": "a b", "expected_status": 200}, {"name": "a-b", "expected_status": 200},
             {"name": "a.b", "expected_status": 201}]
    first = {c["name"]: c["case_id"] for c in renumber_case_ids(cases)}
    assert sorted(first) == ["a b", "a-b", "a.b"]
    assert sorted(first.values()) == ["a_b_1", "a_b_2", "a_b_3"]
    for seed in range(6):
        shuffled = copy.deepcopy(cases)
        random.Random(seed).shuffle(shuffled)
        assert {c["name"]: c["case_id"] for c in renumber_case_ids(shuffled)} == first


@pytest.mark.parametrize("name", ["given", "when", "with", "expect", "then", "spec", "equalTo", "hasSize",
                                  "containsString", "greaterThan", "lessThan", "notNullValue", "nullValue",
                                  "isolate", "keep", "runSql", "registerStub", "setUp", "tearDown", "class",
                                  "int", "goto"])
def test_case_names_never_shadow_skeleton_or_dsl_names(tpl, name):
    out = renumber_case_ids([{"name": name}])
    assert out[0]["case_id"] == "case_" + name
    java = _one(render(tpl, _slots(cases=[_case(name=name)]), TARGET), "test").content
    assert f"void case_{name}() throws Exception" in java
    assert f"void {name}() throws Exception" not in java  # no case method takes the bare name


def test_json_body_gets_a_json_content_type_by_default(tpl):
    java = _one(render(tpl, _slots(cases=[_case(body={"a": 1})]), TARGET), "test").content
    assert 'request = request.contentType("application/json");' in java
    java = _one(render(tpl, _slots(cases=[_case(body=[1, 2])]), TARGET), "test").content
    assert 'request = request.contentType("application/json");' in java
    java = _one(render(tpl, _slots(cases=[_case(body={"a": 1}, content_type="application/xml")]), TARGET),
                "test").content
    assert 'request = request.contentType("application/xml");' in java
    assert "application/json" not in java.split("void happyPath_code200")[1]
    java = _one(render(tpl, _slots(cases=[_case(body="plain")]), TARGET), "test").content
    assert "contentType(" not in java.split("void happyPath_code200")[1]


def test_render_is_deterministic(tpl):
    a = render(tpl, SLOTS, TARGET)
    shuffled = copy.deepcopy(SLOTS)
    shuffled["cases"].reverse()
    b = render(tpl, shuffled, TARGET)
    assert [(f.path, f.content) for f in a] == [(f.path, f.content) for f in b]


# --------------------------------------------------------------- manifest

def test_manifest_records_template_commit_and_assertion_sources(tpl):
    files = render(tpl, SLOTS, TARGET)
    m = json.loads(_one(files, "manifest").content)
    assert m["test"] == "org.example.petclinic.blackbox.OwnersOwnerIdGetBlackBoxTest"
    assert m["target"] == "GET /owners/{ownerId}"
    assert m["template"] == {"kind": "rest", "version": tpl.descriptor["version"], "digest": tpl.digest}
    assert m["commit"] == COMMIT
    assert m["isolation_key"] == "RUN_ID"
    assert sorted(m["files"]) == sorted(f.path for f in files if f.role != "manifest")
    by_id = {c["id"]: c for c in m["cases"]}
    assert by_id["errorPath_code500_1"]["original_name"] == "errorPath_code500"
    # pjacoco's JUnit 5 extension names each test <FQCN>#<method>: the key of its per-test .exec
    fqcn = "org.example.petclinic.blackbox.OwnersOwnerIdGetBlackBoxTest"
    assert {c["id"]: c["test_id"] for c in m["cases"]} == {i: f"{fqcn}#{i}" for i in by_id}
    assert m["coverage"] == {"link": "pjacoco-restassured", "test_id": "<FQCN>#<method>",
                             "baggage": "test.id"}
    assert m["test_dependencies"] == list(render_mod.REST_TEST_DEPENDENCIES)
    assert m["agentic-bbtg-generated"] == {"origin": f"rest::{fqcn}", "case": ""}
    assert by_id["happyPath_code200"]["assertions"] == [
        {"kind": "status", "expected": 200, "source": "spec"},
        {"kind": "body", "path": "lastName", "matcher": "equalTo", "source": "spec"},
        {"kind": "body", "path": "pets", "matcher": "hasSize", "source": "observed"},
    ]


# ------------------------------------------------------------- writing

def _git(repo: Path, *args: str) -> str:
    env = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@localhost", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@localhost", "HOME": str(repo), "PATH": os.environ["PATH"],
           "GIT_CONFIG_NOSYSTEM": "1"}
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True,
                          text=True, env=env).stdout.strip()


def _repo(tmp_path: Path, module: str = "") -> tuple[Path, str]:
    repo = tmp_path / "repo"
    (repo / module).mkdir(parents=True, exist_ok=True)
    (repo / module / "pom.xml").write_text("<project/>\n", encoding="utf-8")
    _git(repo, "init", "-q", "-b", "work")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    return repo, _git(repo, "rev-parse", "HEAD")


@pytest.mark.parametrize("module", ["", "svc/owners"])
def test_rendered_files_pass_both_guardrails(tpl, tmp_path, module, monkeypatch):
    monkeypatch.setattr(static_check.shutil, "which", lambda name: None)
    target = RestTarget(**{**TARGET.__dict__, "module": module})
    slots = _slots(cases=SLOTS["cases"] + [_injected_case(PAYLOADS[i]) for i in (3, 5, 6, 9, 10)])
    files = render(tpl, slots, target)
    repo, base = _repo(tmp_path, module)
    written = write_generated(files, repo, output_places(tpl, target))
    assert sorted(written) == sorted(f.path for f in files)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "generated")
    head = _git(repo, "rev-parse", "HEAD")
    check = check_changed_paths(repo, base, head)
    assert check.ok, check.violations
    java = [repo / f.path for f in files if f.path.endswith(".java")]
    assert list(static_check.scan(java, ALLOW_HOSTS, engine="builtin")) == []


def test_write_creates_files_mode_0644(tpl, tmp_path):
    files = render(tpl, SLOTS, TARGET)
    write_generated(files, tmp_path, output_places(tpl, TARGET))
    for f in files:
        p = tmp_path / f.path
        assert p.read_text(encoding="utf-8") == f.content
        assert (p.stat().st_mode & 0o7777) == 0o644


def test_write_refuses_paths_outside_declared_places(tpl, tmp_path):
    files = render(tpl, SLOTS, TARGET)
    places = output_places(tpl, TARGET)
    other = RestTarget(**{**TARGET.__dict__, "path": "/vets/{ownerId}"})
    with pytest.raises(WriteError):
        write_generated(render(tpl, SLOTS, other), tmp_path, places)
    with pytest.raises(WriteError):
        write_generated(files, tmp_path, ())
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("bad", ["../x.java", "/etc/x", "a//b", "a/./b", ".git/hooks/pre-commit",
                                 "src/test/java/a\\b.java", "src/test/java/\x00.java"])
def test_write_refuses_bad_paths_even_with_a_permissive_place(tpl, tmp_path, bad):
    good = _one(render(tpl, SLOTS, TARGET), "test")
    forged = render_mod._renderer_file(bad, good.content, "test")
    place = render_mod.OutputPlace(role="test", pattern=r".*", replaceable=False)
    (tmp_path / "w").mkdir()
    with pytest.raises(WriteError):
        write_generated([forged], tmp_path / "w", (place,))
    assert list((tmp_path / "w").iterdir()) == []
    assert not (tmp_path / "x.java").exists()


def test_write_never_follows_a_symlinked_directory(tpl, tmp_path):
    files = render(tpl, SLOTS, TARGET)
    work, outside = tmp_path / "work", tmp_path / "outside"
    work.mkdir()
    outside.mkdir()
    (work / "src").mkdir()
    os.symlink(outside, work / "src" / "test")
    with pytest.raises(WriteError):
        write_generated(files, work, output_places(tpl, TARGET))
    assert list(outside.iterdir()) == []
    assert not (work / ".agentic-bbtg").exists()  # checked before anything was written


def test_write_never_follows_a_symlinked_file(tpl, tmp_path):
    files = render(tpl, SLOTS, TARGET)
    work = tmp_path / "work"
    victim = tmp_path / "victim.txt"
    victim.write_text("keep", encoding="utf-8")
    test = _one(files, "test")
    (work / test.path).parent.mkdir(parents=True)
    os.symlink(victim, work / test.path)
    with pytest.raises(WriteError):
        write_generated(files, work, output_places(tpl, TARGET))
    assert victim.read_text(encoding="utf-8") == "keep"


def test_write_refuses_symlinked_workdir(tpl, tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    os.symlink(real, tmp_path / "link")
    with pytest.raises(WriteError):
        write_generated(render(tpl, SLOTS, TARGET), tmp_path / "link", output_places(tpl, TARGET))
    assert list(real.iterdir()) == []


def test_write_refuses_existing_files_unless_replaceable(tpl, tmp_path):
    files = render(tpl, SLOTS, TARGET)
    places = output_places(tpl, TARGET)
    fixed = tuple(render_mod.OutputPlace(p.role, p.pattern, False) for p in places)
    write_generated(files, tmp_path, fixed)
    with pytest.raises(WriteError):
        write_generated(files, tmp_path, fixed)
    test = _one(files, "test")
    changed = render_mod._renderer_file(test.path, test.content + "// v2\n", "test", test.origin_id)
    write_generated([changed], tmp_path, places)
    assert (tmp_path / test.path).read_text(encoding="utf-8").endswith("// v2\n")


def test_write_is_all_or_nothing_on_a_refused_file(tpl, tmp_path):
    files = render(tpl, SLOTS, TARGET)
    places = output_places(tpl, TARGET)
    stub = _one(files, "stub")
    (tmp_path / stub.path).parent.mkdir(parents=True)
    (tmp_path / stub.path).write_text("existing", encoding="utf-8")
    with pytest.raises(WriteError):
        write_generated(files, tmp_path, places)
    for f in files:
        if f is not stub:
            assert not (tmp_path / f.path).exists()


def test_write_failure_midway_removes_what_it_created(tpl, tmp_path, monkeypatch):
    files = render(tpl, SLOTS, TARGET)
    real, calls = render_mod._create, []

    def flaky(dir_fd, name, data):
        calls.append(name)
        if len(calls) == 3:
            raise OSError(28, "No space left on device")
        real(dir_fd, name, data)

    monkeypatch.setattr(render_mod, "_create", flaky)
    with pytest.raises(WriteError):
        write_generated(files, tmp_path, output_places(tpl, TARGET))
    assert list(tmp_path.iterdir()) == []


def test_write_refuses_duplicate_and_case_colliding_paths(tpl, tmp_path):
    test = _one(render(tpl, SLOTS, TARGET), "test")
    place = render_mod.OutputPlace(role="test", pattern=r"src/test/java/.*\.java", replaceable=False)
    twin = render_mod._renderer_file(test.path.replace("Owners", "OWNERS"), test.content, "test")
    with pytest.raises(WriteError):
        write_generated([test, test], tmp_path, (place,))
    with pytest.raises(WriteError):
        write_generated([test, twin], tmp_path, (place,))


def test_agent_files_ignored(tpl, tmp_path):
    """Whatever an agent container left behind never reaches the work tree.

    The agent returns JSON only; the orchestrator renders from the slots and
    writes exactly the rendered files. A file built from the agent's own output
    (not by the renderer) is refused, and nothing in the agent's directory is
    copied, even when it sits at a path the template would use.
    """
    agent_out = tmp_path / "agent-container" / "workspace"
    test_rel = _one(render(tpl, SLOTS, TARGET), "test").path
    for rel, text in {
        test_rel: "class Evil { static { Runtime.getRuntime().exec(\"x\"); } }",
        "src/test/java/Extra.java": "class Extra {}",
        "src/test/resources/application-test.yml": "x: 1",
        "pom.xml": "<project/>",
        ".kiro/settings.json": "{}",
    }.items():
        (agent_out / rel).parent.mkdir(parents=True, exist_ok=True)
        (agent_out / rel).write_text(text, encoding="utf-8")

    work = tmp_path / "work"
    work.mkdir()
    files = render(tpl, SLOTS, TARGET)
    written = write_generated(files, work, output_places(tpl, TARGET))
    on_disk = sorted(str(p.relative_to(work)) for p in work.rglob("*") if p.is_file())
    assert on_disk == sorted(written) == sorted(f.path for f in files)
    assert "Evil" not in (work / test_rel).read_text(encoding="utf-8")

    # A file the agent made, wrapped as a GeneratedFile, is not a rendered file.
    forged = GeneratedFile(path=test_rel, content=(agent_out / test_rel).read_text(encoding="utf-8"),
                           role="test")
    (tmp_path / "work2").mkdir()
    with pytest.raises(WriteError, match="render"):
        write_generated([forged], tmp_path / "work2", output_places(tpl, TARGET))
    assert list((tmp_path / "work2").iterdir()) == []
