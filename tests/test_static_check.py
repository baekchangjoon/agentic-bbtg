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
        ('given().get("/x").jsonPath().get(h);', True),  # a Response, not a request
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
