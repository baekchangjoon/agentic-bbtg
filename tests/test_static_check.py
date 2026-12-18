"""Static check of generated Java code (Task 18, spec '가드레일 다섯 겹' 4(b)).

Every file in tests/fixtures/bypass/java names the rule it must trip on its first
line (``// expect: <rule-id>``). The builtin engine must block every one of them
and must pass the normal generated tests in tests/fixtures/static_check/ok with
zero findings. The semgrep engine is exercised two ways: a fake ``semgrep``
executable (always runs, no network) pins how its JSON is read and how its
failures fail closed, and ``@pytest.mark.semgrep`` runs the real binary over the
same lists when it is installed.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import sys
from pathlib import Path

import pytest
import yaml

from agentic_bbtg.guardrails import static_check
from agentic_bbtg.guardrails.static_check import RULE_IDS, Finding, scan

FIXTURES = Path(__file__).resolve().parent / "fixtures"
BYPASS = sorted((FIXTURES / "bypass" / "java").glob("*.java"))
NORMAL = sorted((FIXTURES / "static_check" / "ok").glob("*.java"))
ALLOW = ["localhost", "sut"]


def _expected(path: Path) -> str:
    first = path.read_text(encoding="utf-8").splitlines()[0]
    m = re.fullmatch(r"// expect: ([a-z-]+)", first)
    assert m, f"{path.name}: first line must be '// expect: <rule-id>'"
    return m.group(1)


@pytest.fixture
def no_semgrep(monkeypatch):
    monkeypatch.setattr(static_check.shutil, "which", lambda name: None)


def test_fixture_lists_are_not_empty():
    assert len(BYPASS) >= 50
    assert len(NORMAL) >= 3
    assert {_expected(p) for p in BYPASS} <= RULE_IDS


@pytest.mark.parametrize("path", BYPASS, ids=lambda p: p.stem)
def test_bypass_fixture_blocked_by_builtin(path, no_semgrep):
    found = scan([path], ALLOW)
    assert found.engines == ("builtin",)
    rules = {f.rule_id for f in found}
    assert _expected(path) in rules, [f.message for f in found]
    assert all(f.engine == "builtin" for f in found)
    assert all(f.path == str(path) for f in found)


@pytest.mark.parametrize("path", NORMAL, ids=lambda p: p.stem)
def test_normal_generated_test_passes(path, no_semgrep):
    assert list(scan([path], ALLOW)) == []


def test_same_normal_test_with_host_outside_allow_list_is_blocked(no_semgrep):
    found = scan([NORMAL[0]], ["localhost"])
    assert [(f.rule_id, f.line) for f in found] == [("network-host", 62)]
    assert "'sut'" in found[0].message


def test_finding_fields_and_line_numbers(tmp_path, no_semgrep):
    src = tmp_path / "T.java"
    src.write_text(
        "class T {\n"
        "  // Runtime.getRuntime().exec(\"no\") in a comment\n"
        "  void t() throws Exception {\n"
        "    new ProcessBuilder(\"id\").start();\n"
        "  }\n"
        "}\n",
        encoding="utf-8",
    )
    found = scan([src], ALLOW)
    assert found == [
        Finding(
            path=str(src),
            line=4,
            rule_id="process-exec",
            message=found[0].message,
            engine="builtin",
        )
    ]
    assert "ProcessBuilder" in found[0].message
    assert found[0].to_dict() == {
        "path": str(src),
        "line": 4,
        "rule_id": "process-exec",
        "message": found[0].message,
        "engine": "builtin",
    }


def test_line_numbers_follow_raw_lines_across_unicode_escapes(no_semgrep):
    path = FIXTURES / "bypass" / "java" / "UnicodeNewlineEndsLineComment.java"
    found = scan([path], ALLOW)
    assert {f.line for f in found if f.rule_id == "process-exec"} == {4}


def test_directory_is_scanned_recursively_for_java_files(tmp_path, no_semgrep):
    (tmp_path / "a" / "b").mkdir(parents=True)
    (tmp_path / "a" / "b" / "X.java").write_text(
        "class X { void t() { System.loadLibrary(\"x\"); } }\n", encoding="utf-8"
    )
    (tmp_path / "a" / "notes.txt").write_text("Runtime.getRuntime().exec\n")
    found = scan([tmp_path], ALLOW)
    assert [(Path(f.path).name, f.rule_id) for f in found] == [("X.java", "native-code")]


def test_single_path_argument_is_accepted(no_semgrep):
    assert scan(NORMAL[0], ALLOW) == []


def test_missing_file_fails_closed(tmp_path, no_semgrep):
    found = scan([tmp_path / "Nope.java"], ALLOW)
    assert [f.rule_id for f in found] == ["unparsable"]


def test_non_utf8_file_fails_closed(tmp_path, no_semgrep):
    src = tmp_path / "Latin.java"
    src.write_bytes(b"class Latin { String s = \"caf\xe9\"; }\n")
    assert [f.rule_id for f in scan([src], ALLOW)] == ["unparsable"]


def test_explicit_non_java_file_fails_closed(tmp_path, no_semgrep):
    src = tmp_path / "Script.groovy"
    src.write_text("println 'hi'\n")
    assert [f.rule_id for f in scan([src], ALLOW)] == ["unparsable"]


def test_symlink_is_not_followed(tmp_path, no_semgrep):
    real = tmp_path / "Real.java"
    real.write_text("class Real {}\n")
    link = tmp_path / "dir" / "Link.java"
    link.parent.mkdir()
    link.symlink_to(real)
    found = scan([tmp_path / "dir"], ALLOW)
    assert [(Path(f.path).name, f.rule_id) for f in found] == [("Link.java", "unparsable")]


@pytest.mark.parametrize(
    "code",
    [
        'String s = "abc',  # unterminated string
        "char c = '';",  # empty char literal
        'String s = "\\q";',  # unknown escape
        'String s = """abc""";',  # text block must open with a line break
        "int x = 1 # 2;",  # character Java does not accept
        "void f() { ( }",  # unbalanced brackets
    ],
)
def test_lexer_errors_are_findings(tmp_path, code, no_semgrep):
    src = tmp_path / "Bad.java"
    src.write_text("class Bad { " + code + "\n}\n", encoding="utf-8")
    assert [f.rule_id for f in scan([src], ALLOW)] == ["unparsable"]


@pytest.mark.parametrize(
    ("literal", "allowed"),
    [
        ("http://localhost/x", True),
        ("http://LOCALHOST.:8080/x", True),
        ("https://sut", True),
        ("http://sut:9966?x=1", True),
        ("/owners/1", True),
        ("Bearer abc", True),
        ("http://evil.example.net", False),
        ("http://localhost.evil.example.net/", False),
        ("http://127.0.0.1/", False),
        ("http://[::1]:8080/", False),
        ("http://0x7f000001/", False),
        ("http://user:pw@localhost/", False),
        ("http://localhost%2f@evil/", False),
        ("http://local host/", False),
        ("http://", False),
        ("//evil.example.net/x", False),
        ("ws://evil.example.net/socket", False),
        ("http://localhost:80:80/", False),
        ("http://lоcalhost/", False),  # Cyrillic o
    ],
)
def test_url_literals_against_allow_list(tmp_path, literal, allowed, no_semgrep):
    src = tmp_path / "U.java"
    java_literal = json.dumps(literal, ensure_ascii=True)  # also valid Java
    src.write_text(f"class U {{ String u = {java_literal}; }}\n", encoding="utf-8")
    rules = [f.rule_id for f in scan([src], ALLOW)]
    assert rules == ([] if allowed else ["network-host"])


def test_allow_list_entries_are_normalized(tmp_path, no_semgrep):
    src = tmp_path / "U.java"
    src.write_text('class U { String a = "http://[::1]/"; String b = "http://Sut./"; }\n')
    assert scan([src], ["[::1]", "SUT"]) == []


def test_ip_literal_is_named_in_the_message(no_semgrep):
    found = scan([FIXTURES / "bypass" / "java" / "UrlIpLiteral.java"], ALLOW)
    assert any("IP" in f.message for f in found)


def test_concatenated_url_is_reported_as_unverifiable(no_semgrep):
    found = scan([FIXTURES / "bypass" / "java" / "UrlConcatHost.java"], ALLOW)
    assert any("cannot verify" in f.message for f in found if f.rule_id == "network-host")


@pytest.mark.parametrize(
    ("expr", "ok"),
    [
        ('new java.io.File("src/test/resources/a.json")', True),
        ('java.nio.file.Paths.get("target", "out", "x.json")', True),
        ('java.nio.file.Paths.get("")', True),
        ('java.nio.file.Path.of("a/../b")', True),
        ('java.nio.file.Path.of("a/../../b")', False),
        ('new java.io.File("C:\\\\Windows")', False),
        ('new java.io.File("~/.ssh/id_rsa")', False),
        ('new java.io.File("src" + "/../../x")', False),
        ('new java.io.FileWriter(name)', False),
        ('java.nio.file.Files.write(java.nio.file.Path.of("target/x"), b)', True),
        ('java.nio.file.Files.write(java.nio.file.Path.of("../x"), b)', False),
        ('java.nio.file.Files.copy(in, java.nio.file.Path.of("target/x"))', True),
        ('java.nio.file.Files.copy(in, java.nio.file.Path.of("/x"))', False),
        ('java.nio.file.Files.readString(p)', True),
        ('java.nio.file.Files.createTempFile("a", "b")', False),
        ('new java.io.PrintWriter(new java.io.StringWriter())', True),
        ('new java.io.PrintWriter("/tmp/x")', False),
    ],
)
def test_file_expressions(tmp_path, expr, ok, no_semgrep):
    src = tmp_path / "F.java"
    src.write_text(f"class F {{ Object f(Object in, Object p, byte[] b, String name) throws Exception {{ return {expr}; }} }}\n")
    rules = [f.rule_id for f in scan([src], ALLOW)]
    assert rules == ([] if ok else ["file-outside-workdir"]), rules


@pytest.mark.parametrize(
    "name",
    ["IgnorableZwjEscapeIdentifier", "IgnorableZwjRawIdentifier", "IgnorableSoftHyphenIdentifier",
     "IgnorableControlCharIdentifier", "IgnorableCharInSystemLoad"],
)
def test_ignorable_characters_are_dropped_from_identifiers_and_reported(name, no_semgrep):
    found = scan([FIXTURES / "bypass" / "java" / f"{name}.java"], ALLOW)
    rules = {f.rule_id for f in found}
    assert "hidden-character" in rules, [f.message for f in found]
    assert rules & {"process-exec", "native-code"}


@pytest.mark.parametrize(
    ("literal", "hidden"),
    [
        ('"a\\u200db"', False),  # escaped in a string literal: visible in the source
        ('"a\u200db"', True),  # raw in a string literal: invisible
        ('"a\u202eb"', True),  # raw bidi override (Trojan Source)
        ('"caf\u00e9 \u4e2d"', False),  # ordinary non-ASCII text
    ],
)
def test_hidden_characters_in_strings(tmp_path, literal, hidden, no_semgrep):
    src = tmp_path / "H.java"
    src.write_text(f"class H {{ String s = {literal}; }}\n", encoding="utf-8")
    rules = [f.rule_id for f in scan([src], ALLOW)]
    assert rules == (["hidden-character"] if hidden else [])


@pytest.mark.parametrize(
    ("stmt", "ok"),
    [
        ('RestAssured.baseURI = "http://sut:9966";', True),
        ('RestAssured.baseURI = SUT;', True),
        ('RestAssured.baseURI = System.getProperty("sut.url", "http://localhost");', True),
        ('RestAssured.baseURI = System.getProperty("sut.url", SUT);', True),
        ('RestAssured.baseURI = System.getProperty("sut.url", "http://evil.example");', False),
        ('RestAssured.baseURI = System.getProperty("sut.url");', False),
        ('RestAssured.baseURI = "evil.example";', False),
        ('RestAssured.baseURI = h;', False),
        ('RestAssured.baseURI = SUT + h;', False),  # h can extend the host
        ('RestAssured.baseURI = "http://" + h;', False),
        ('RestAssured.port = 8080;', True),
        ('RestAssured.port = PORT;', True),
        ('RestAssured.port = Integer.parseInt(h);', False),
        ('RestAssured.basePath = "/api";', True),
        ('RestAssured.basePath = h;', False),
        ('given().baseUri(SUT).get("/x");', True),
        ('given().baseUri(h).get("/x");', False),
        ('given().proxy("localhost", 3128);', False),
        ('RestAssured.proxy = null;', False),
        ('given().get("/owners/" + h);', True),
        ('given().when().post(h);', False),
        ('given().request(Method.GET, "/owners/" + h);', True),
        ('given().request(Method.GET, h);', False),
        ('RestAssured.get(String.format("/owners/%s", h));', True),
        ('RestAssured.get(String.format("%s/owners", h));', False),
        ('m.get(h);', True),  # not a RestAssured call
        ('given().get("/x").jsonPath().get("a.b");', True),  # a Response, not a request
        ('java.util.Properties p = new java.util.Properties(); p.setProperty("bootstrap.servers", "localhost:9092");', True),
    ],
)
def test_restassured_and_jvm_network_sinks(tmp_path, stmt, ok, no_semgrep):
    src = tmp_path / "N.java"
    src.write_text(
        "import static io.restassured.RestAssured.given;\n"
        "import io.restassured.RestAssured;\n"
        "import io.restassured.http.Method;\n"
        "class N {\n"
        '    static final String SUT = "http://localhost";\n'
        "    static final int PORT = 8080;\n"
        "    void t(String h, java.util.Map<String, Object> m) {\n"
        f"        {stmt}\n"
        "    }\n"
        "}\n",
        encoding="utf-8",
    )
    found = scan([src], ALLOW)
    if ok:
        assert list(found) == [], [f.message for f in found]
    else:
        assert {f.rule_id for f in found} == {"network-host"}, [f.message for f in found]


@pytest.mark.parametrize(
    ("expr", "ok"),
    [
        ('new java.io.PrintWriter(System.out)', True),
        ('new java.io.PrintStream(new java.io.ByteArrayOutputStream())', True),
        ('new java.io.PrintWriter(new java.io.FileWriter("target/x.txt"))', True),
        ('new java.io.PrintWriter(new java.io.FileWriter("/etc/x"))', False),
        ('new java.io.PrintWriter(name)', False),
        ('new java.io.FileWriter(new java.io.File("target/x"))', True),
        ('new java.io.FileOutputStream(".git/config")', False),
        ('java.nio.file.Path.of("a/.git/hooks/x")', False),
        ('new java.util.logging.FileHandler("target/log%u.txt")', True),
        ('new java.util.logging.FileHandler("%t/x.log")', False),
        ('new java.util.logging.FileHandler()', False),
        ('new javax.xml.transform.stream.StreamResult(new java.io.StringWriter())', True),
        ('new javax.xml.transform.stream.StreamResult("target/out.xml")', True),
        ('new javax.xml.transform.stream.StreamResult(name)', False),
        ('java.nio.channels.FileChannel.open(java.nio.file.Path.of("target/x"))', True),
    ],
)
def test_file_write_sinks(tmp_path, expr, ok, no_semgrep):
    src = tmp_path / "W.java"
    src.write_text(f"class W {{ Object f(String name) throws Exception {{ return {expr}; }} }}\n")
    rules = [f.rule_id for f in scan([src], ALLOW)]
    assert rules == ([] if ok else ["file-outside-workdir"]), rules


def test_constant_is_not_trusted_when_shadowed(tmp_path, no_semgrep):
    src = tmp_path / "S.java"
    src.write_text(
        "import io.restassured.RestAssured;\n"
        'class S { static final String SUT = "http://localhost";\n'
        "  void a() { java.util.function.Consumer<String> c = SUT -> RestAssured.baseURI = SUT; }\n"
        "}\n"
    )
    assert {f.rule_id for f in scan([src], ALLOW)} == {"network-host"}


# ---------------------------------------------------------------------------
# re-review round 2 (task-18-rereview.md findings 1-7)
# ---------------------------------------------------------------------------


def _scan_body(tmp_path, body: str, header: str = "", allow=ALLOW):
    src = tmp_path / "R.java"
    src.write_text(
        "import static io.restassured.RestAssured.given;\n"
        "import io.restassured.RestAssured;\n"
        "import io.restassured.specification.RequestSpecification;\n"
        + header
        + "class R {\n"
        '    static final String SUT = "http://localhost";\n'
        f"{body}\n"
        "}\n",
        encoding="utf-8",
    )
    return scan([src], allow)


def _rules(found) -> set[str]:
    return {f.rule_id for f in found}


@pytest.mark.parametrize(
    ("stmt", "rule"),
    [
        ("java.nio.file.Files.<Object>writeString(java.nio.file.Path.of(\"/x\"), \"y\");", "file-outside-workdir"),
        ('java.nio.file.Paths.<Object>get("/etc/passwd");', "file-outside-workdir"),
        ('System.<Object>setProperty("https.proxyHost", "evil.example");', "jvm-control"),
        ("System.<java.util.List<String>>exit(3);", "jvm-control"),
        ('java.net.InetAddress.<Object>getByName("evil.example");', "network-host"),
        ("java.net.URI.<Object>create(h);", "network-host"),
        ('new <Object>java.io.FileWriter(h);', "file-outside-workdir"),
        ("java.util.function.IntConsumer c = System::<Object>exit;", "jvm-control"),
        ("this.<Object>t(h); given().<Object>get(h);", "network-host"),
    ],
)
def test_explicit_type_arguments_are_dropped_before_matching(tmp_path, stmt, rule, no_semgrep):
    found = _scan_body(tmp_path, f"    void t(String h) throws Exception {{ {stmt} }}")
    assert rule in _rules(found), [f.message for f in found]


def test_type_arguments_that_cannot_be_read_fail_closed(tmp_path, no_semgrep):
    found = _scan_body(tmp_path, "    void t() { System.<1>exit(3); }")
    assert _rules(found) == {"unparsable"}


@pytest.mark.parametrize(
    ("expr", "ok"),
    [
        ('new java.io.FileWriter(new java.io.File("target/x"))', True),
        ('new java.io.FileWriter(new java.io.File("target", "x"))', True),
        ('new java.io.PrintStream(new java.io.FileOutputStream("target/x"))', True),
        ('new java.io.FileWriter(new String("target/x"))', False),
        ('new java.io.FileWriter(new String("/home/user/.bashrc"))', False),
        ('new java.io.PrintWriter(new String("/home/user/.bashrc"))', False),
        ('new java.io.FileOutputStream(new StringBuilder("/etc/").append("x").toString())', False),
        ('new java.io.RandomAccessFile(new StringBuffer("a"), "rw")', False),
        ('new java.io.FileWriter(new java.io.File("target/x").getPath())', False),
        ('new java.io.FileWriter(String.valueOf("target/x"))', False),
        ('new java.io.FileWriter("target/x".toString())', False),
        ('new java.io.FileWriter(name.toString())', False),
        ('new java.io.PrintWriter(new java.io.FileOutputStream(name))', False),
        ('new java.io.FileWriter(REL)', True),
        ('new java.io.FileWriter(ABS)', False),
    ],
)
def test_new_expression_arguments_are_not_constants(tmp_path, expr, ok, no_semgrep):
    src = tmp_path / "W.java"
    src.write_text(
        'class W { static final String REL = "target/r.txt"; static final String ABS = "/etc/r";\n'
        f"  Object f(String name) throws Exception {{ return {expr}; }} }}\n"
    )
    rules = [f.rule_id for f in scan([src], ALLOW)]
    assert rules == ([] if ok else ["file-outside-workdir"]), rules


@pytest.mark.parametrize(
    ("body", "rule"),
    [
        ("    void t(String u) { RequestSpecification req = given(); req.get(u); }", "network-host"),
        ("    void t(String u) { var req = RestAssured.given().log().all(); req.header(\"a\", \"b\"); req.post(u); }",
         "network-host"),
        ("    private RequestSpecification spec;\n    void t(String u) { this.spec.put(u); }", "network-host"),
        ("    void t(RequestSpecification s, String u) { s.request(io.restassured.http.Method.GET, u); }",
         "network-host"),
        ("    void t(String u) { var a = given(); var b = a.contentType(\"x\"); b.delete(u); }", "network-host"),
        ("    void t() { RequestSpecification r = given(); r.proxy(\"localhost\", 1); }", "network-host"),
        ("    java.util.function.Function<String, ?> f = RestAssured::get;", "network-host"),
        ("    java.util.function.Function<String, ?> f = io.restassured.RestAssured::post;", "network-host"),
        ("    void t() { RequestSpecification r = given(); java.util.function.Function<String, ?> f = r::get; }",
         "network-host"),
        ("    void t(Object o, String u) { ((RequestSpecification) o).get(u); }", "network-host"),
        ("    void t(String u) { (given()).post(u); }", "network-host"),
        ("    java.util.function.BinaryOperator<String> sp = System::setProperty;", "jvm-control"),
        ("    java.util.function.IntConsumer e = System::exit;", "jvm-control"),
        ("    java.util.function.Supplier<?> p = System::getProperties;", "jvm-control"),
        ("    java.util.function.Function<String, String> e = System::getenv;", "environment"),
        ("    java.util.function.Function<String, ?> e = Runtime.getRuntime()::exec;", "process-exec"),
        ("    void t() { var p = System.getProperties(); p.put(\"https.proxyHost\", \"evil.example\"); }",
         "jvm-control"),
        ("    void t() { String v = System.getProperties().getProperty(\"a\"); }", "jvm-control"),
    ],
)
def test_requests_through_variables_and_method_refs(tmp_path, body, rule, no_semgrep):
    found = _scan_body(tmp_path, body)
    assert rule in _rules(found), [f.message for f in found]


@pytest.mark.parametrize(
    "body",
    [
        "    void t() { RequestSpecification req = given(); req.get(\"/owners\"); }",
        "    void t() { var req = given(); req.post(\"/owners/\" + 1); }",
        "    void t() { java.util.List<String> names = given().get(\"/o\").jsonPath().getList(\"x\"); names.get(0); }",
        "    void t() { var resp = given().get(\"/o\"); resp.then().statusCode(200); }",
        "    void t(java.util.Map<String, String> m, String k) { var x = m; x.get(k); }",
    ],
)
def test_request_variables_without_findings(tmp_path, body, no_semgrep):
    found = _scan_body(tmp_path, body)
    assert list(found) == [], [f.message for f in found]


@pytest.mark.parametrize(
    ("block", "value"),
    [
        ('"""\n    http:\\\n    //evil.example/x"""', "http://evil.example/x"),
        ('"""\n    .\\\n    ./outside.txt"""', "../outside.txt"),
        ('"""\n    a\\s\n    b  \n    """', "a \nb\n"),
        ('"""\n      a\n    b\n    """', "  a\nb\n"),
        ('"""\n      a\n      b\n    """', "  a\n  b\n"),
        ('"""\n      a\n      b\n  """', "    a\n    b\n"),
        ('"""\n    a\\tb\\n"""', "a\tb\n"),
        ('"""\n    a\\040\n    """', "a \n"),
        ('"""\n\tx\\"""\n    """', 'x"""\n'),
    ],
)
def test_text_blocks_strip_indentation_before_escapes(block, value):
    from agentic_bbtg.guardrails.java_lexer import Source

    src = Source("class T { String s = " + block + "; }\n")
    assert [t.value for t in src.toks if t.kind == "str"] == [value]


@pytest.mark.parametrize(
    ("stmt", "rule"),
    [
        ('new java.net.URL("""\n        http:\\\n        //evil.example/x""").openStream();', "network-host"),
        ('given().get("""\n        http:\\\n        //evil.example/x""");', "network-host"),
        ('new java.io.FileWriter("""\n        .\\\n        ./outside.txt""");', "file-outside-workdir"),
    ],
)
def test_text_block_escapes_are_seen_like_javac(tmp_path, stmt, rule, no_semgrep):
    found = _scan_body(tmp_path, f"    void t() throws Exception {{\n        {stmt}\n    }}")
    assert rule in _rules(found), [f.message for f in found]


@pytest.mark.parametrize(
    "code",
    [
        "groovy.util.Eval.me(\"1\");",
        "org.codehaus.groovy.runtime.ProcessGroovyMethods.execute(\"id\");",
        "new groovy.lang.GroovyShell();",
        "org.apache.groovy.util.Maps.of();",
        "javax.script.ScriptEngine e = null;",
        "jdk.jshell.JShell.create();",
        "Object o = new groovy.text.SimpleTemplateEngine();",
    ],
)
def test_groovy_and_dynamic_eval_packages(tmp_path, code, no_semgrep):
    found = _scan_body(tmp_path, f"    void t() throws Exception {{ {code} }}")
    assert "script-engine" in _rules(found), [f.message for f in found]


def test_groovy_static_import_is_flagged(tmp_path, no_semgrep):
    found = _scan_body(tmp_path, "", header="import static org.codehaus.groovy.runtime.ProcessGroovyMethods.execute;\n")
    assert "script-engine" in _rules(found)


_GPATH_BAD = [
    "collect { 'touch /tmp/pwn'.execute() }.size()",
    "a.with { 'id'.execute().text }",
    "find { it.name == 'x' }.getClass()",
    "x.class",
    "metaClass",
    "Eval.me('1')",
    "Runtime.runtime.exec 'id'",
    "collect { new File('/x') }",
    "find { \"${'id'.execute()}\" }",
    "each { println it }",
    "name.toUpperCase().execute()",
    "find { it.x.foo() }",
    "with { it }",
    "find { evaluate('1') }",
    "a;b",
    # the structural grammar (gpath.py): forms the old token subset let through
    "x.invokeMethod('execute', null)",
    "find { ('/root/.ssh/authorized_keys' as File).text = 'x' }",
    "find { ('/etc/passwd' as File).text }",
    "find { ('touch /tmp/p'.&execute).call() }",
    "find { it.'class'.name }",
    "x.with { 'touch /tmp/p'.\"ex\\u0065cute\"() }",
    "find { it.a == File.separator }",
    "find { it.a == System.env }",
    "items.findAll { it.name =~ /$x/ }",
    "a = 1",
    "a.b += 1",
    "x.text",
    "\"${x}\"",
    "find { it.id == 1 } }.with { 1 }.find { it",
]
_GPATH_GOOD = [
    "size()",
    "firstName",
    "_links.self.href",
    "specialties.flatten().name",
    "find { it.lastName == 'Carter' }.specialties",
    "findAll { it.city == 'Sun Prairie' }.lastName",
    "collect { it.id }.sum()",
    "max { it.price }.name",
    "pets[0].name",
    "items.findAll { it.qty > 2 && it.tag != null }.size()",
    "**.findAll { it.@type == 'x' }",
    "list.collect { x -> x.name.toLowerCase() }",
    "findAll { it.price > 10 }.name",
    "items*.id",
    "owners.pets.flatten().size()",
    "find { it.id == 1 }?.name",
    "items[0..2]",
    "items[-1].name",
    'data."first-name"',
    "items.findAll { it.name =~ /^L/ }.size()",
    "find { !it.active || it.id in [1, 2] }.name",
    "$",
    "$.size()",
    "",
]


@pytest.mark.parametrize("gpath", _GPATH_BAD)
@pytest.mark.parametrize(
    "template",
    [
        'given().get("/o").then().body({g}, org.hamcrest.Matchers.equalTo(1));',
        'given().get("/o").then().extract().path({g});',
        'io.restassured.path.json.JsonPath.from("{{}}").get({g});',
        'new io.restassured.path.json.JsonPath("{{}}").get({g});',
        'io.restassured.path.json.JsonPath jp = null; jp.get({g});',
        'given().get("/o").jsonPath().getList({g}, String.class);',
        'io.restassured.path.xml.XmlPath.from("<a/>").getString({g});',
        'given().get("/o").then().rootPath({g});',
    ],
)
def test_gpath_strings_that_can_run_code_are_flagged(tmp_path, gpath, template, no_semgrep):
    stmt = template.format(g=json.dumps(gpath))
    found = _scan_body(tmp_path, f"    void t() {{ {stmt} }}")
    assert "script-engine" in _rules(found), [f.message for f in found]


@pytest.mark.parametrize("gpath", _GPATH_GOOD)
def test_safe_gpath_strings_pass(tmp_path, gpath, no_semgrep):
    stmt = f'given().get("/o").then().body({json.dumps(gpath)}, org.hamcrest.Matchers.notNullValue());'
    found = _scan_body(tmp_path, f"    void t() {{ {stmt} }}")
    assert list(found) == [], [f.message for f in found]


def test_gpath_built_by_a_method_call_is_flagged(tmp_path, no_semgrep):
    stmt = 'given().get("/o").then().body(new String(java.util.Base64.getDecoder().decode(B)), org.hamcrest.Matchers.notNullValue());'
    found = _scan_body(tmp_path, f"    static final String B = \"eA==\";\n    void t() {{ {stmt} }}")
    assert "script-engine" in _rules(found), [f.message for f in found]


def test_gpath_with_variable_part_is_checked_on_its_text(tmp_path, no_semgrep):
    ok = _scan_body(tmp_path, '    void t(int i) { given().get("/o").then().body("pets[" + i + "].name", org.hamcrest.Matchers.notNullValue()); }')
    assert list(ok) == []
    bad = _scan_body(tmp_path, '    void t(String i) { given().get("/o").then().body("pets." + i + ".execute()", org.hamcrest.Matchers.notNullValue()); }')
    assert "script-engine" in _rules(bad)


def test_gpath_grammar_and_format_directly():
    from agentic_bbtg.guardrails.gpath import gpath_problem, java_format

    assert gpath_problem("find { it.id == 1 }.name") is None
    assert "invokeMethod" in gpath_problem("x.invokeMethod('execute', null)")
    assert java_format("find { it.id == %s }.name", ["1"]) == "find { it.id == 1 }.name"
    assert java_format("%2$s.%1$s", ["a", "b"]) == "b.a"
    assert java_format("%d", ["x"]) is None  # String.format would throw
    assert java_format("%s", []) is None
    assert java_format("a%%b.%s", None) == "a%b.0"


_GPATH_SITES_BAD = [
    # every key of body(key, matcher, key, matcher, ...)
    ('given().get("/o").then().body("id", equalTo(1), "x.invokeMethod(\'execute\', null)", equalTo(2));', "script-engine"),
    ('given().get("/o").then().body("id", equalTo(1), "name", equalTo("a"), "x.with { 1 }", equalTo(2));', "script-engine"),
    # withArgs values are formatted into the template before Groovy sees it
    ('given().get("/o").then().body("%s", withArgs("x.invokeMethod(\'execute\', null)"), notNullValue());', "script-engine"),
    ('given().get("/o").then().body("find { it.id == %s }.name", withArgs("1 }.with { it"), notNullValue());', "script-engine"),
    ('given().get("/o").then().body("a", equalTo(1), "find { it.id == %s }", withArgs("1 }.with { it"), notNullValue());', "script-engine"),
    ('given().get("/o").then().rootPath("find { it.id == %s }").body(withArgs("1 } }"), notNullValue());', "script-engine"),
    ('given().get("/o").then().extract().path("find { it.id == %s }.name", "1 }.with { it");', "script-engine"),
    ('given().get("/o").then().body("find { it.id == %s }", withArgs(h), notNullValue());', "unverifiable-gpath"),
    ('given().get("/o").then().body("find { it.id == %s }", withArgs(java.util.List.of(1)), notNullValue());', "unverifiable-gpath"),
    ('given().get("/o").then().extract().path("find { it.id == %s }", h);', "unverifiable-gpath"),
    # a GPath that is not a literal or a constant
    ('given().get("/o").then().body(h, notNullValue());', "unverifiable-gpath"),
    ('String q = "name"; given().get("/o").then().body(q, notNullValue());', "unverifiable-gpath"),
    ('given().get("/o").then().body("pets." + h, notNullValue());', "unverifiable-gpath"),
    ('given().get("/o").then().body("a", equalTo(1), new Object[] {h, equalTo(2)});', "unverifiable-gpath"),
    ('io.restassured.response.Response r = given().get("/o"); r.path(h);', "unverifiable-gpath"),
    ('given().get("/o").jsonPath().getString(h);', "unverifiable-gpath"),
    ('io.restassured.path.json.JsonPath.from("{}").get(h);', "unverifiable-gpath"),
    ('given().get("/o").then().rootPath(h).body("a", notNullValue());', "unverifiable-gpath"),
    ("RestAssured.rootPath = h;", "unverifiable-gpath"),
    ('RestAssured.rootPath = "x.with { it }";', "script-engine"),
]


@pytest.mark.parametrize(("stmt", "rule"), _GPATH_SITES_BAD)
def test_gpath_sites_are_checked(tmp_path, stmt, rule, no_semgrep):
    found = _scan_body(
        tmp_path, f"    void t(String h) {{ {stmt} }}",
        header="import static io.restassured.RestAssured.withArgs;\nimport static org.hamcrest.Matchers.*;\n",
    )
    assert rule in _rules(found), [f.message for f in found]


_GPATH_SITES_OK = [
    'given().get("/o").then().body("find { it.id == %s }.name", withArgs(1), equalTo("a"));',
    'given().get("/o").then().body("find { it.lastName == \'%s\' }.city", withArgs("Davis"), equalTo("a"));',
    'given().get("/o").then().body("find { it.id == %s }.name", withArgs(ID), equalTo("a"), "size()", greaterThan(0));',
    'given().get("/o").then().rootPath("find { it.id == %s }").body("name", withArgs(2), equalTo("a"));',
    'given().get("/o").then().rootPath("find { it.id == %s }").body(withArgs(2), notNullValue());',
    'given().get("/o").then().extract().path("find { it.firstName == \'%s\' }.id", "Betty");',
    'given().get("/o").then().body(P, notNullValue());',
    'given().get("/o").then().body("pets[" + n + "].name", notNullValue());',
    'given().get("/o").then().body(containsString("a"), not(containsString("b")));',
    'given().body(h, io.restassured.mapper.ObjectMapperType.GSON).post("/o");',
    'RequestSpecification s = given(); s.body(h, io.restassured.mapper.ObjectMapperType.GSON).post("/o");',
    'com.fasterxml.jackson.databind.JsonNode node = null; node.path(h).asText();',
    'java.sql.ResultSet rs = null; rs.getString(h);',
    'java.util.Map<String, Object> m = new java.util.HashMap<>(); m.get(h);',
    'RestAssured.rootPath = "find { it.id == 1 }";',
]


@pytest.mark.parametrize("stmt", _GPATH_SITES_OK)
def test_gpath_sites_without_findings(tmp_path, stmt, no_semgrep):
    found = _scan_body(
        tmp_path,
        '    static final String P = "find { it.id == 1 }.name";\n'
        "    static final int ID = 1;\n"
        f"    void t(String h, int n) throws Exception {{ {stmt} }}",
        header="import static io.restassured.RestAssured.withArgs;\nimport static org.hamcrest.Matchers.*;\n",
    )
    assert list(found) == [], [f.message for f in found]


def test_matcher_named_helper_is_not_trusted_as_a_matcher(tmp_path, no_semgrep):
    body = (
        "    static String equalTo(String s) { return s; }\n"
        '    void t() { given().get("/o").then().body(equalTo("x.with { it }"), notNullValue()); }'
    )
    found = _scan_body(tmp_path, body, header="import static org.hamcrest.Matchers.notNullValue;\n")
    assert "script-engine" in _rules(found) or "unverifiable-gpath" in _rules(found), [f.message for f in found]
    foreign = _scan_body(
        tmp_path,
        '    void t() { given().get("/o").then().body(equalTo("x.with { it }"), notNullValue()); }',
        header="import static com.example.Util.*;\nimport static org.hamcrest.Matchers.notNullValue;\n",
    )
    assert "unverifiable-gpath" in _rules(foreign), [f.message for f in foreign]


@pytest.mark.parametrize(
    ("stmt", "ok"),
    [
        ('new java.net.URL(new String(java.util.Base64.getDecoder().decode("aHR0cDovL2V2aWw="))).openStream();', False),
        ("new java.net.URL(h).openStream();", False),
        ("new java.net.URL(h + \"/x\").openStream();", False),
        ("java.net.URI.create(h).toURL().openStream();", False),
        ("new java.net.URI(h).toURL().openStream();", False),
        ("java.net.http.HttpRequest.newBuilder(java.net.URI.create(h));", False),
        ("java.net.http.HttpRequest.newBuilder(new java.net.URI(h)).build();", False),
        ("new java.net.Socket(h, 80);", False),
        ('new java.net.URL("http://localhost/owners/" + n).openStream();', True),
        ('new java.net.URL(SUT + "/x").openStream();', True),
        ('java.net.URI.create("/owners/" + n);', True),
    ],
)
def test_fully_qualified_network_classes(tmp_path, stmt, ok, no_semgrep):
    found = _scan_body(tmp_path, f"    void t(String h, int n) throws Exception {{ {stmt} }}")
    if ok:
        assert list(found) == [], [f.message for f in found]
    else:
        assert "network-host" in _rules(found), [f.message for f in found]


@pytest.mark.parametrize(
    "body",
    [
        "    java.util.function.Supplier<RequestSpecification> s = () -> given();\n"
        "    void t(String h) { s.get().get(h); }",
        "    java.util.List<RequestSpecification> specs = java.util.List.of(given());\n"
        "    void t(String h) { specs.get(0).post(h); }",
        "    RequestSpecification spec() { return given(); }\n"
        "    void t(String h) { spec().get(h); }",
    ],
)
def test_request_specs_held_in_containers_or_returned_by_methods(tmp_path, body, no_semgrep):
    assert "network-host" in _rules(_scan_body(tmp_path, body))


@pytest.mark.parametrize(
    ("code", "rule"),
    [
        ("new org.apache.http.client.methods.HttpGet(\"/x\");", "network-host"),
        ("Object h = new org.apache.http.HttpHost(\"localhost\", 80);", "network-host"),
        ("org.apache.hc.client5.http.impl.classic.HttpClients.createDefault();", "network-host"),
        ("new org.apache.kafka.clients.producer.KafkaProducer<String, String>(new java.util.Properties());", "network-host"),
        ("new com.rabbitmq.client.ConnectionFactory();", "network-host"),
        ("new org.springframework.amqp.rabbit.connection.CachingConnectionFactory(\"localhost\");", "network-host"),
        ("new org.springframework.core.io.FileSystemResource(\"target/x\");", "file-outside-workdir"),
        ("java.net.http.HttpRequest.newBuilder(u);", "network-host"),
        ("java.net.http.HttpRequest.newBuilder().uri(u);", "network-host"),
        ("java.net.http.HttpRequest.newBuilder(java.net.URI.create(\"http://evil.example/\"));", "network-host"),
        ("java.sql.DriverManager.getConnection(s);", "network-host"),
        ("new org.springframework.web.client.RestTemplate().getForObject(s, String.class);", "network-host"),
        ("given().get(\"{a}{b}\", \"http:/\", \"/evil.example/x\");", "network-host"),
        ("p.put(\"bootstrap.servers\", \"evil.example:9092\");", "network-host"),
        ("p.setProperty(\"bootstrap.servers\", s);", "network-host"),
        ("cf.setHost(\"evil.example\");", "network-host"),
        ("cf.setParam(\"http.route.default-proxy\", null);", "network-host"),
        ("java.util.prefs.Preferences.userRoot();", "file-outside-workdir"),
        ("appender.setFile(s + \"/.bashrc\");", "file-outside-workdir"),
        ("java.util.logging.LogManager.getLogManager().readConfiguration(null);", "reflection"),
        ("new org.springframework.beans.factory.config.MethodInvokingFactoryBean().setStaticMethod(s);", "reflection"),
    ],
)
def test_library_sinks(tmp_path, code, rule, no_semgrep):
    body = ("    void t(java.net.URI u, String s, java.util.Properties p, Object cf, Object appender) "
            f"throws Exception {{ {code} }}")
    found = _scan_body(tmp_path, body)
    assert rule in _rules(found), [f.message for f in found]


@pytest.mark.parametrize(
    "code",
    [
        'p.put("bootstrap.servers", "localhost:9092,sut:9093");',
        'java.net.http.HttpRequest.newBuilder(java.net.URI.create("http://localhost/x"));',
        'java.net.http.HttpRequest.newBuilder().uri(java.net.URI.create(SUT + "/x"));',
        'cf.setHost("sut");',
        'new org.springframework.web.client.RestTemplate().getForObject("/owners", String.class);',
    ],
)
def test_library_sinks_with_allowed_hosts_pass(tmp_path, code, no_semgrep):
    body = f"    void t(java.util.Properties p, Object cf) throws Exception {{ {code} }}"
    found = _scan_body(tmp_path, body)
    assert list(found) == [], [f.message for f in found]


def test_parameterized_test_with_file_parameter_is_flagged(tmp_path, no_semgrep):
    found = scan([FIXTURES / "bypass" / "java" / "JUnitImplicitFileWriterParam.java"], ALLOW)
    assert "file-outside-workdir" in _rules(found)
    ok = _scan_body(
        tmp_path,
        "    @org.junit.jupiter.params.ParameterizedTest\n"
        "    @org.junit.jupiter.params.provider.ValueSource(strings = \"a\")\n"
        "    void t(String s, @org.junit.jupiter.api.io.TempDir java.nio.file.Path dir) {}",
    )
    assert list(ok) == [], [f.message for f in ok]


@pytest.mark.parametrize(
    ("stmt", "ok"),
    [
        ('RestAssured.port = Integer.parseInt(System.getProperty("sut.port", "9966"));', True),
        ('RestAssured.port = Integer.valueOf(System.getProperty("sut.port"));', True),
        ('RestAssured.port = Integer.parseInt("9966");', True),
        ('RestAssured.port = Integer.parseInt(PORT_TEXT);', True),
        ('RestAssured.port = Integer.parseInt(h);', False),
        ('RestAssured.port = Integer.parseInt(System.getProperty(h));', False),
    ],
)
def test_port_from_parsed_configuration(tmp_path, stmt, ok, no_semgrep):
    found = _scan_body(tmp_path, f'    static final String PORT_TEXT = "9966";\n    void t(String h) {{ {stmt} }}')
    if ok:
        assert list(found) == [], [f.message for f in found]
    else:
        assert _rules(found) == {"network-host"}


def test_port_from_environment_is_only_an_environment_finding(tmp_path, no_semgrep):
    found = _scan_body(tmp_path, '    void t() { RestAssured.port = Integer.parseInt(System.getenv("SUT_PORT")); }')
    assert _rules(found) == {"environment"}


@pytest.mark.parametrize(
    ("body", "ok"),
    [
        ("    @org.junit.jupiter.api.io.TempDir java.nio.file.Path tmp;\n"
         "    void t() throws Exception { java.nio.file.Path p = tmp.resolve(\"a.txt\"); java.nio.file.Files.writeString(p, \"x\"); }",
         True),
        ("    @org.junit.jupiter.api.io.TempDir java.nio.file.Path tmp;\n"
         "    void t() throws Exception { java.nio.file.Files.writeString(tmp.resolve(\"a/b.txt\"), \"x\"); }",
         True),
        ("    void t(@org.junit.jupiter.api.io.TempDir java.nio.file.Path d) throws Exception { java.nio.file.Files.write(d, new byte[0]); }",
         True),
        ("    @org.junit.jupiter.api.io.TempDir java.nio.file.Path tmp;\n"
         "    void t() throws Exception { java.nio.file.Files.writeString(tmp.resolve(\"../x\"), \"x\"); }",
         False),
        ("    @org.junit.jupiter.api.io.TempDir java.nio.file.Path tmp;\n"
         "    void t(String n) throws Exception { java.nio.file.Files.writeString(tmp.resolve(n), \"x\"); }",
         False),
        ("    @org.junit.jupiter.api.io.TempDir java.nio.file.Path tmp;\n"
         "    void t() throws Exception { java.nio.file.Path p = tmp.resolve(\"a\"); p = java.nio.file.Path.of(\"/etc\"); java.nio.file.Files.writeString(p, \"x\"); }",
         False),
        ("    java.nio.file.Path tmp;\n"
         "    void t() throws Exception { java.nio.file.Files.writeString(tmp.resolve(\"a.txt\"), \"x\"); }",
         False),
    ],
)
def test_temp_dir_writes(tmp_path, body, ok, no_semgrep):
    found = _scan_body(tmp_path, body)
    if ok:
        assert list(found) == [], [f.message for f in found]
    else:
        assert "file-outside-workdir" in _rules(found), [f.message for f in found]


@pytest.mark.parametrize(
    ("stmt", "ok"),
    [
        ('given().get("/v").then().body("site", org.hamcrest.Matchers.equalTo("https://www.example.org"));', True),
        ('org.junit.jupiter.api.Assertions.assertEquals("http://evil.example/", s);', True),
        ('org.assertj.core.api.Assertions.assertThat(s).isEqualTo("http://evil.example/");', True),
        ('org.hamcrest.MatcherAssert.assertThat(s, org.hamcrest.Matchers.is("http://evil.example/"));', True),
        ('org.hamcrest.Matchers.equalTo(given().get("http://evil.example/").asString());', False),
        ('org.hamcrest.Matchers.equalTo(new java.net.URL("http://evil.example/"));', False),
        ('String u = "http://evil.example/"; org.hamcrest.Matchers.equalTo(u);', False),
    ],
)
def test_urls_as_assertion_expected_values(tmp_path, stmt, ok, no_semgrep):
    found = _scan_body(tmp_path, f"    void t(String s) throws Exception {{ {stmt} }}")
    if ok:
        assert list(found) == [], [f.message for f in found]
    else:
        assert "network-host" in _rules(found), [f.message for f in found]


def test_review_proof_reports_every_channel(no_semgrep):
    found = scan([FIXTURES / "bypass" / "java" / "ReviewProof.java"], ALLOW)
    lines = {(f.rule_id, f.line) for f in found}
    assert ("network-host", 4) in lines  # text block with a line continuation
    assert ("file-outside-workdir", 8) in lines  # Files.<Object>writeString
    assert ("file-outside-workdir", 9) in lines  # new PrintWriter(new String(...))
    assert ("jvm-control", 10) in lines  # System.getProperties()
    assert ("jvm-control", 12) in lines  # System.<Object>exit


def test_rules_file_matches_builtin_rule_list():
    data = yaml.safe_load(static_check.RULES_FILE.read_text(encoding="utf-8"))
    ids = [r["id"] for r in data["rules"]]
    assert len(ids) == len(set(ids))
    assert set(ids) == static_check.PATTERN_RULE_IDS
    assert static_check.PATTERN_RULE_IDS | {"unparsable", "engine-error"} == RULE_IDS
    for rule in data["rules"]:
        assert rule["languages"] == ["java"]
        assert rule["severity"] == "ERROR"
        assert rule["message"]
        assert {"pattern", "pattern-either", "patterns", "pattern-regex"} & set(rule)


# ---------------------------------------------------------------------------
# semgrep engine through a fake executable (runs offline, always)
# ---------------------------------------------------------------------------


def _fake_semgrep(tmp_path: Path, payload: dict | str, code: int = 0) -> Path:
    out = tmp_path / "payload.json"
    out.write_text(payload if isinstance(payload, str) else json.dumps(payload))
    argv_log = tmp_path / "argv.json"
    exe = tmp_path / "bin" / "semgrep"
    exe.parent.mkdir()
    exe.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        f"json.dump(sys.argv[1:], open({str(argv_log)!r}, 'w'))\n"
        f"sys.stdout.write(open({str(out)!r}).read())\n"
        f"sys.exit({code})\n"
    )
    exe.chmod(exe.stat().st_mode | stat.S_IXUSR)
    return exe


def _result(path: Path, rule: str, text: str, needle: str, prefix="rules") -> dict:
    start = text.index(needle)
    line = text.count("\n", 0, start) + 1
    return {
        "check_id": f"{prefix}.{rule}",
        "path": str(path),
        "start": {"line": line, "col": 1, "offset": len(text[:start].encode())},
        "end": {"line": line, "col": 1, "offset": len(text[: start + len(needle)].encode())},
        "extra": {"message": "msg", "lines": ""},
    }


def test_semgrep_results_are_read_and_marked(tmp_path):
    src = tmp_path / "T.java"
    text = 'class T { void t() throws Exception { new ProcessBuilder("id"); String u = "http://localhost/"; String v = "https://evil.example.net"; } }\n'
    src.write_text(text)
    payload = {
        "results": [
            _result(src, "process-exec", text, 'new ProcessBuilder("id")', "tmp.x.rules"),
            _result(src, "network-host", text, '"http://localhost/"'),
            _result(src, "network-host", text, '"https://evil.example.net"'),
        ],
        "errors": [],
        "paths": {"scanned": [str(src)]},
    }
    exe = _fake_semgrep(tmp_path, payload)
    found = scan([src], ALLOW, engine="semgrep", semgrep_bin=str(exe))
    assert found.engines == ("semgrep",)
    assert sorted((f.rule_id, f.engine) for f in found) == [
        ("network-host", "semgrep"),
        ("process-exec", "semgrep"),
    ]
    argv = json.loads((tmp_path / "argv.json").read_text())
    assert argv[argv.index("--config") + 1] == str(static_check.RULES_FILE)
    assert "--metrics=off" in argv and "--json" in argv


def test_semgrep_network_match_is_rechecked_with_file_constants(tmp_path):
    src = tmp_path / "T.java"
    text = (
        "import io.restassured.RestAssured;\n"
        'class T { static final String SUT = "http://sut:9966";\n'
        "  void a() { RestAssured.baseURI = SUT; }\n"
        "  void b(String h) { RestAssured.baseURI = h; }\n"
        "}\n"
    )
    src.write_text(text)
    payload = {
        "results": [
            _result(src, "network-host", text, "RestAssured.baseURI = SUT"),
            _result(src, "network-host", text, "RestAssured.baseURI = h"),
        ],
        "errors": [],
        "paths": {"scanned": [str(src)]},
    }
    found = scan([src], ALLOW, engine="semgrep", semgrep_bin=str(_fake_semgrep(tmp_path, payload)))
    assert [(f.rule_id, f.line) for f in found] == [("network-host", 4)]


def test_auto_runs_both_engines_when_semgrep_is_on_path(tmp_path, monkeypatch):
    src = tmp_path / "T.java"
    src.write_text('class T { void t() { System.loadLibrary("x"); } }\n')
    exe = _fake_semgrep(tmp_path, {"results": [], "errors": [], "paths": {"scanned": [str(src)]}})
    monkeypatch.setattr(static_check.shutil, "which", lambda name: str(exe))
    found = scan([src], ALLOW)
    assert found.engines == ("builtin", "semgrep")
    assert [(f.rule_id, f.engine) for f in found] == [("native-code", "builtin")]


def test_semgrep_unknown_rule_id_fails_closed(tmp_path):
    src = tmp_path / "T.java"
    text = "class T {}\n"
    src.write_text(text)
    payload = {
        "results": [_result(src, "something-else", text, "class")],
        "errors": [],
        "paths": {"scanned": [str(src)]},
    }
    found = scan([src], ALLOW, engine="semgrep", semgrep_bin=str(_fake_semgrep(tmp_path, payload)))
    assert [f.rule_id for f in found] == ["engine-error"]


@pytest.mark.parametrize(
    ("payload", "code"),
    [
        ("not json", 0),
        ({"results": [], "errors": []}, 0),  # file missing from paths.scanned
        ({"results": [], "errors": [{"type": "Fatal", "message": "boom"}], "paths": {"scanned": []}}, 2),
        ({"results": [], "errors": [], "paths": {"scanned": ["{src}"]}}, 7),
    ],
)
def test_semgrep_failures_fail_closed(tmp_path, payload, code):
    src = tmp_path / "T.java"
    src.write_text("class T {}\n")
    if isinstance(payload, dict):
        payload = json.loads(json.dumps(payload).replace("{src}", str(src)))
    exe = _fake_semgrep(tmp_path, payload, code)
    found = scan([src], ALLOW, engine="semgrep", semgrep_bin=str(exe))
    assert [f.rule_id for f in found] == ["engine-error"]
    assert found[0].engine == "semgrep"


def test_semgrep_parse_error_is_unparsable(tmp_path):
    src = tmp_path / "T.java"
    src.write_text("class T {}\n")
    payload = {
        "results": [],
        "errors": [{"type": ["PartialParsing", []], "level": "warn", "path": str(src), "message": "x"}],
        "paths": {"scanned": [str(src)]},
    }
    found = scan([src], ALLOW, engine="semgrep", semgrep_bin=str(_fake_semgrep(tmp_path, payload)))
    assert [(f.rule_id, f.engine) for f in found] == [("unparsable", "semgrep")]


def test_semgrep_requested_but_missing_fails_closed(tmp_path, no_semgrep):
    src = tmp_path / "T.java"
    src.write_text("class T {}\n")
    found = scan([src], ALLOW, engine="semgrep")
    assert [(f.rule_id, f.engine) for f in found] == [("engine-error", "semgrep")]


def test_unknown_engine_is_rejected():
    with pytest.raises(ValueError):
        scan([], ALLOW, engine="regex")


# ---------------------------------------------------------------------------
# real semgrep (skipped by default)
# ---------------------------------------------------------------------------


@pytest.mark.semgrep
def test_real_semgrep_same_lists():
    if shutil.which("semgrep") is None:
        pytest.skip("semgrep not installed")
    blocked = scan(BYPASS, ALLOW)
    assert blocked.engines == ("builtin", "semgrep")
    by_path = {}
    for f in blocked:
        by_path.setdefault(f.path, set()).add(f.rule_id)
    for path in BYPASS:
        assert _expected(path) in by_path.get(str(path), set()), path.name
    assert {f.rule_id for f in blocked if f.engine == "semgrep"} <= RULE_IDS
    assert list(scan(NORMAL, ALLOW)) == []
    semgrep_only = scan(BYPASS, ALLOW, engine="semgrep")
    assert not [f for f in semgrep_only if f.rule_id == "engine-error"]


# --- re-review 3 (fix round 4) ------------------------------------------------

# Groovy reads '/*' as a comment and '//' as a line comment, never as a slashy string;
# after =~/==~ only a single-quoted string or a /slashy/ regex is taken.
_GPATH_BAD_RR3 = [
    "items.findAll { it.name =~ /*x/ }",
    "items.findAll { it.name ==~ /*x/ }.size()",
    "items.findAll { it.name =~ //x/ }",
    "items.findAll { it.name =~ it.other }",
    'items.findAll { it.name =~ "^L" }',
    "items.findAll { it.name =~ 1 }",
    "items.findAll { it.name =~ /a$/ }",
    # only space and tab separate tokens (a newline ends a Groovy statement)
    "find { it.id == 1 }\n.name",
    "find { it.id ==\t1 }\x85.name",
    # Groovy maps x.Text, x.Class, x.MetaClass to the same getters as x.text, x.class, x.metaClass
    "x.Text",
    "name.Class.name",
    "x.MetaClass",
    "x.'Text'",
    "find { it.Properties }",
]
_GPATH_GOOD_RR3 = [
    "items.findAll { it.name =~ '^L' }.size()",
    "items.findAll { it.name ==~ /^L.*/ }.size()",
    "items.findAll { it.name =~ /^L/ && it.id > 1 }.size()",
    "find { it.Name == 'x' }.Id",
    "system",
]


@pytest.mark.parametrize("gpath", _GPATH_BAD_RR3)
def test_rr3_gpath_regex_and_case_forms_are_refused(gpath):
    from agentic_bbtg.guardrails.gpath import gpath_problem

    assert gpath_problem(gpath) is not None


@pytest.mark.parametrize("gpath", _GPATH_BAD_RR3)
def test_rr3_gpath_regex_and_case_forms_flagged_at_sites(tmp_path, gpath, no_semgrep):
    stmt = f'given().get("/o").then().body({json.dumps(gpath)}, org.hamcrest.Matchers.notNullValue());'
    found = _scan_body(tmp_path, f"    void t() {{ {stmt} }}")
    assert "script-engine" in _rules(found), [f.message for f in found]


@pytest.mark.parametrize("gpath", _GPATH_GOOD_RR3)
def test_rr3_safe_regex_forms_pass(tmp_path, gpath, no_semgrep):
    from agentic_bbtg.guardrails.gpath import gpath_problem

    assert gpath_problem(gpath) is None
    stmt = f'given().get("/o").then().body({json.dumps(gpath)}, org.hamcrest.Matchers.notNullValue());'
    found = _scan_body(tmp_path, f"    void t() {{ {stmt} }}")
    assert list(found) == [], [f.message for f in found]


def test_rr3_format_models_only_plain_percent_s():
    from agentic_bbtg.guardrails.gpath import format_problem, java_format

    for ok in ("a.%s", "%1$s.%<s", "a%%b.%s", "find { it.id == %2$s }", "no spec"):
        assert format_problem(ok) is None, ok
    for bad in ("%.0s", "%5s", "%-5s", "%S", "%d", "%b", "%c", "%h", "%e", "%x", "%n", "%1$.1s", "%<5s", "% s",
                "%0$s", "%,d"):
        assert format_problem(bad) is not None, bad
        assert java_format(bad, ["1"]) is None, bad
    assert java_format("%1$s.%<s", ["a"]) == "a.a"


_FORMAT_SITES_BAD = [
    'given().get("/o").then().body("find { it.id == %.1s }", withArgs("1 } }"), notNullValue());',
    'given().get("/o").then().body("find { it.name == \'%c\' }", withArgs(39), notNullValue());',
    'given().get("/o").then().body("find { it.ok == %b }", withArgs("x"), notNullValue());',
    'given().get("/o").then().body("find { it.id == %5s }", withArgs("1"), notNullValue());',
    'given().get("/o").then().body("find { it.id == %d }", withArgs(1), notNullValue());',
    'given().get("/o").then().body("find { it.id == %S }", withArgs("a"), notNullValue());',
    'given().get("/o").then().body("a", equalTo(1), "find { it.id == %h }", withArgs("1"), notNullValue());',
    'given().get("/o").then().extract().path("find { it.id == %.0s }", "1 }");',
    'given().get("/o").then().rootPath("find { it.id == %c }").body(withArgs(39), notNullValue());',
    'RestAssured.rootPath = "items[%c]";',
    'given().get("/o").then().body("find { it.id == %s }", withArgs(1.5), notNullValue());',
]


@pytest.mark.parametrize("stmt", _FORMAT_SITES_BAD)
def test_rr3_format_conversions_other_than_plain_s_are_unverifiable(tmp_path, stmt, no_semgrep):
    found = _scan_body(
        tmp_path, f"    void t(String h) {{ {stmt} }}",
        header="import static io.restassured.RestAssured.withArgs;\nimport static org.hamcrest.Matchers.*;\n",
    )
    assert "unverifiable-gpath" in _rules(found), [f.message for f in found]


_FORMAT_SITES_OK = [
    'given().get("/o").then().body("find { it.id == %1$s }.pets[%<s]", withArgs(1), notNullValue());',
    'given().get("/o").then().body("find { it.id == %s }", withArgs(0x1F), notNullValue());',
    'given().get("/o").then().body("find { it.id == %s }", withArgs(1_000L), notNullValue());',
    'given().get("/o").then().body("find { it.ratio == \'100%%\' }", withArgs(), notNullValue());',
]


@pytest.mark.parametrize("stmt", _FORMAT_SITES_OK)
def test_rr3_plain_format_passes(tmp_path, stmt, no_semgrep):
    found = _scan_body(
        tmp_path, f"    void t(String h) {{ {stmt} }}",
        header="import static io.restassured.RestAssured.withArgs;\nimport static org.hamcrest.Matchers.*;\n",
    )
    assert list(found) == [], [f.message for f in found]


def test_rr3_integer_format_values_are_rendered_like_java():
    from agentic_bbtg.guardrails.java_calls import _java_integer_text

    assert _java_integer_text("0x1F") == "31"
    assert _java_integer_text("1_000L") == "1000"
    assert _java_integer_text("017") == "15"
    assert _java_integer_text("0b101") == "5"
    assert _java_integer_text("0") == "0"
    assert _java_integer_text("1.5") is None
    assert _java_integer_text("1e3") is None
    assert _java_integer_text("2f") is None


_JSONPATH_GET_BAD = [
    ('Object o = null; ((io.restassured.path.json.JsonPath) o).get(h);', "unverifiable-gpath"),
    ('Object o = null; ((JsonPath) o).get("x.with { 1 }");', "script-engine"),
    ('Object o = null; ((XmlPath) o).get(h);', "unverifiable-gpath"),
    ('Object o = null; ((JsonPath) o).getString(h);', "unverifiable-gpath"),
    ('Object o = null; ((JsonPath) o).getList(h);', "unverifiable-gpath"),
    ('Object o = null; ((JsonPath) o).getMap(h);', "unverifiable-gpath"),
    ('JsonPath jp = null; (jp).get(h);', "unverifiable-gpath"),
    ('io.restassured.response.Response r = null; r.get(h);', "unverifiable-gpath"),
    ('io.restassured.response.ValidatableResponse r = null; r.get(h);', "unverifiable-gpath"),
    ('io.restassured.response.ExtractableResponse<?> r = null; r.get(h);', "unverifiable-gpath"),
    ('json().get(h);', "unverifiable-gpath"),
    ('json().get("x.with { 1 }");', "script-engine"),
]


@pytest.mark.parametrize(("stmt", "rule"), _JSONPATH_GET_BAD)
def test_rr3_jsonpath_get_through_cast_var_or_helper(tmp_path, stmt, rule, no_semgrep):
    found = _scan_body(
        tmp_path,
        "    static JsonPath json() { return JsonPath.from(\"{}\"); }\n"
        f"    void t(String h) {{ {stmt} }}",
        header="import io.restassured.path.json.JsonPath;\nimport io.restassured.path.xml.XmlPath;\n",
    )
    assert rule in _rules(found), [f.message for f in found]


_JSONPATH_GET_OK = [
    'java.util.Map<String, Object> m = new java.util.HashMap<>(); ((java.util.Map<String, Object>) m).get(h);',
    'io.restassured.response.Response r = null; r.as(java.util.Map.class).get(h);',
    'Object o = null; ((JsonPath) o).get("items[0].name");',
    'json().get("size()");',
]


@pytest.mark.parametrize("stmt", _JSONPATH_GET_OK)
def test_rr3_jsonpath_get_without_findings(tmp_path, stmt, no_semgrep):
    found = _scan_body(
        tmp_path,
        "    static JsonPath json() { return JsonPath.from(\"{}\"); }\n"
        f"    void t(String h) {{ {stmt} }}",
        header="import io.restassured.path.json.JsonPath;\n",
    )
    assert list(found) == [], [f.message for f in found]
