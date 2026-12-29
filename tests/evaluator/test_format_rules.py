"""The pattern rules (Semgrep) and the format verdict."""
from __future__ import annotations

import json
import stat
import time
import textwrap

import pytest

from tests.evaluator.conftest import commit_all, init_repo, java, patterns_only, run_eval, structure_only

TEST_FILE = "src/test/java/com/example/OrderIT.java"


def java_test_source(*, class_annotations: str = "", body: str = "", method_annotations: str = "@Test") -> str:
    return f"""
package com.example;

import org.junit.jupiter.api.Test;
import java.util.concurrent.TimeUnit;

{class_annotations}
class OrderIT {{
    {method_annotations}
    void places() throws Exception {{
        {body}
    }}
}}
"""


def format_run(tmp_path, source: str, *, rules=None, path: str = TEST_FILE):
    java(tmp_path, path, source)
    return run_eval(tmp_path, "format", "--files", path, "--rules", str(rules or patterns_only(tmp_path)))


def rule_findings(result, rule: str) -> list[dict]:
    return [finding for finding in result.data["findings"] if finding["rule"] == rule]


@pytest.mark.parametrize(
    "class_annotations, body, expected_line",
    [
        ("@SpringBootTest", "", 6),
        ("@SpringBootTest(webEnvironment = RANDOM_PORT)", "", 6),
        ("@SpringBatchTest", "", 6),
        ("", "MockMvc mvc = null;", 10),
        ("", "SpringApplication.run(OrderIT.class);", 10),
    ],
    ids=["spring-boot-test", "spring-boot-test-with-arguments", "spring-batch-test", "mock-mvc",
         "spring-application-run"],
)
def test_req049_no_in_process_boot(tmp_path, class_annotations, body, expected_line):
    result = format_run(tmp_path, java_test_source(class_annotations=class_annotations, body=body))
    assert result.code == 1, result.stdout
    [finding] = rule_findings(result, "no-in-process-boot")
    assert finding["level"] == "block"
    assert finding["file"] == TEST_FILE
    assert finding["line"] == expected_line
    assert finding["message"].strip()


def test_req049_clean_file_has_no_finding(tmp_path):
    result = format_run(tmp_path, java_test_source(body='System.out.println("MockMvc and @SpringBootTest in text");'))
    assert result.code == 0, result.stdout
    assert result.data["findings"] == []
    assert result.data["verdict"] == "met"


@pytest.mark.parametrize(
    "body",
    ["Thread.sleep(500);", "TimeUnit.SECONDS.sleep(2);", "java.util.concurrent.TimeUnit.MILLISECONDS.sleep(5);"],
    ids=["thread-sleep", "time-unit-sleep", "qualified-time-unit-sleep"],
)
def test_req050_no_fixed_wait(tmp_path, body):
    result = format_run(tmp_path, java_test_source(body=f"int before = 1;\n        {body}"))
    assert result.code == 1, result.stdout
    [finding] = rule_findings(result, "no-fixed-wait")
    assert (finding["level"], finding["file"], finding["line"]) == ("block", TEST_FILE, 11)


def test_req050_bounded_wait_has_no_finding(tmp_path):
    body = "long deadline = System.nanoTime() + 5_000_000_000L;\n        while (System.nanoTime() < deadline) { Thread.onSpinWait(); }"
    result = format_run(tmp_path, java_test_source(body=body))
    assert result.code == 0, result.stdout
    assert result.data["findings"] == []


@pytest.mark.parametrize(
    "annotations, line",
    [
        ("@Test\n    @Disabled", 9),
        ("@Disabled\n    @Test", 8),
        ('@Test\n    @Disabled("")', 9),
        ('@Test\n    @Disabled(value = "")', 9),
    ],
    ids=["after-test", "before-test", "empty-reason", "empty-named-reason"],
)
def test_req054_no_unexplained_skip(tmp_path, annotations, line):
    source = java_test_source(method_annotations=annotations).replace(
        "import org.junit.jupiter.api.Test;", "import org.junit.jupiter.api.Test;\nimport org.junit.jupiter.api.Disabled;")
    result = format_run(tmp_path, source)
    assert result.code == 0, result.stdout
    assert result.data["verdict"] == "met"
    [finding] = rule_findings(result, "no-unexplained-skip")
    assert (finding["level"], finding["file"], finding["line"]) == ("warn", TEST_FILE, line + 1)
    assert "no-unexplained-skip" in result.stdout


def test_req054_explained_skip_and_other_annotations_have_no_finding(tmp_path):
    source = java_test_source(method_annotations='@Test\n    @Disabled("flaky upstream, tracked in the backlog")\n    @DisabledOnOs(OS.WINDOWS)')
    result = format_run(tmp_path, source)
    assert result.code == 0, result.stdout
    assert result.data["findings"] == []


def test_req054_disabled_class_without_reason_is_reported(tmp_path):
    result = format_run(tmp_path, java_test_source(class_annotations="@Disabled"))
    [finding] = rule_findings(result, "no-unexplained-skip")
    assert finding["line"] == 6


def test_req059_format_verdict_is_deterministic(tmp_path):
    java(tmp_path, "src/test/java/com/example/BIT.java", java_test_source(body="Thread.sleep(1);").replace("OrderIT", "BIT"))
    java(tmp_path, "src/test/java/com/example/AIT.java",
         java_test_source(class_annotations="@SpringBootTest", body="Thread.sleep(2);\n        MockMvc mvc = null;",
                     method_annotations="@Test\n    @Disabled").replace("OrderIT", "AIT"))
    arguments = ["format", "--files", "src/test/java/com/example/BIT.java", "src/test/java/com/example/AIT.java",
                 "--rules", str(patterns_only(tmp_path))]
    first = run_eval(tmp_path, *arguments)
    second = run_eval(tmp_path, *arguments)
    assert first.code == second.code == 1
    assert first.data == second.data
    assert first.stdout == second.stdout
    keys = [(finding["file"], finding["line"], finding["rule"]) for finding in first.data["findings"]]
    assert len(keys) >= 4
    assert keys == sorted(keys)
    assert len(set(keys)) == len(keys)


# Threat model: nothing in the evaluated repository may hide a finding.

SLEEPING_TEST = java_test_source(body="Thread.sleep(1);")


def test_semgrepignore_in_the_repository_does_not_hide_a_finding(tmp_path):
    java(tmp_path, ".semgrepignore", f"{TEST_FILE}\nsrc/test/\n*.java\n")
    result = format_run(tmp_path, SLEEPING_TEST)
    assert result.code == 1, result.stdout
    assert [finding["line"] for finding in rule_findings(result, "no-fixed-wait")] == [10]


def test_gitignore_and_nosemgrep_do_not_hide_a_finding(tmp_path):
    repo = init_repo(tmp_path / "repo")
    java(repo, ".gitignore", "src/test/\n")
    source = java_test_source(body="Thread.sleep(1); // nosemgrep: no-fixed-wait")
    java(repo, TEST_FILE, source)
    commit_all(repo, "base")
    result = run_eval(repo, "format", "--files", TEST_FILE, "--rules", str(patterns_only(tmp_path)))
    assert result.code == 1, result.stdout
    assert [finding["line"] for finding in rule_findings(result, "no-fixed-wait")] == [10]


def test_file_reached_through_a_link_inside_the_folder_is_scanned(tmp_path):
    java(tmp_path, "real/OrderIT.java", SLEEPING_TEST)
    (tmp_path / "src/test/java").mkdir(parents=True)
    (tmp_path / TEST_FILE).parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / TEST_FILE).symlink_to(tmp_path / "real/OrderIT.java")
    result = run_eval(tmp_path, "format", "--files", TEST_FILE, "--rules", str(patterns_only(tmp_path)))
    assert result.code == 1, result.stdout
    assert [finding["file"] for finding in rule_findings(result, "no-fixed-wait")] == ["real/OrderIT.java"]


def fake_semgrep(tmp_path, stdout: str, exit_status: int = 0):
    script = tmp_path / "fake-semgrep"
    script.write_text(f"#!/bin/sh\ncat <<'JSON'\n{stdout}\nJSON\nexit {exit_status}\n", encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return script


def semgrep_report(tmp_path, **overrides) -> str:
    """Semgrep JSON with one `no-fixed-wait` result on the test file and nothing wrong, then overridden."""
    path = str((tmp_path / TEST_FILE).resolve())
    report = {
        "results": [{"check_id": "x.y.patterns.no-fixed-wait", "path": path, "start": {"line": 10},
                     "extra": {"message": "m"}}],
        "errors": [],
        "paths": {"scanned": [path]},
    }
    return json.dumps({**report, **overrides})


@pytest.mark.parametrize(
    "overrides, expected_text, expect_finding",
    [
        ({"paths": {"scanned": []}}, "OrderIT.java", True),
        ({"errors": [{"message": "rule could not be parsed", "level": "warn"}]}, "rule could not be parsed", True),
        ({"errors": ["a plain string error"]}, "a plain string error", True),
    ],
    ids=["file-not-scanned", "semgrep-error", "error-is-a-string"],
)
def test_untrustworthy_semgrep_run_is_not_evaluated_but_keeps_findings(
        tmp_path, monkeypatch, overrides, expected_text, expect_finding):
    java(tmp_path, TEST_FILE, SLEEPING_TEST)
    fake = fake_semgrep(tmp_path, semgrep_report(tmp_path, **overrides))
    monkeypatch.setenv("BBTG_EVAL_SEMGREP", str(fake))
    result = run_eval(tmp_path, "format", "--files", TEST_FILE, "--rules", str(patterns_only(tmp_path)))
    assert result.code == 2, result.stdout
    assert result.data["verdict"] == "not_evaluated"
    assert expected_text in result.stdout
    assert any(expected_text in problem for problem in result.data["problems"])
    assert [finding["line"] for finding in rule_findings(result, "no-fixed-wait")] == [10]
    assert "Traceback" not in result.stdout + result.stderr


def test_semgrep_does_not_inherit_python_variables(tmp_path, monkeypatch):
    java(tmp_path, TEST_FILE, SLEEPING_TEST)
    recorded = tmp_path / "semgrep-env.txt"
    fake = fake_semgrep(tmp_path, semgrep_report(tmp_path))
    fake.write_text(f"#!/bin/sh\nenv > {recorded}\n" + fake.read_text().split("\n", 1)[1], encoding="utf-8")
    monkeypatch.setenv("BBTG_EVAL_SEMGREP", str(fake))
    for name in ("PYTHONPATH", "PYTHONSTARTUP", "PYTHONPYCACHEPREFIX"):
        monkeypatch.setenv(name, str(tmp_path / "empty-python-setting"))
    result = run_eval(tmp_path, "format", "--files", TEST_FILE, "--rules", str(patterns_only(tmp_path)))
    assert result.code == 1, result.stdout
    names = {line.split("=", 1)[0] for line in recorded.read_text().splitlines()}
    assert not [name for name in names if name.startswith("PYTHON")]
    assert {"SEMGREP_SEND_METRICS", "SEMGREP_ENABLE_VERSION_CHECK", "PATH"} <= names


@pytest.mark.parametrize(
    "stdout, exit_status, expected_text",
    [
        ("this is not json", 2, "Semgrep"),
        ("[]", 0, "Semgrep"),
        ('{"results": null, "errors": [], "paths": {"scanned": []}}', 0, "이해하지 못했다"),
        ('{"results": [{"check_id": "a.no-fixed-wait", "path": "/x", "extra": {"message": "m"}}], '
         '"errors": [], "paths": {"scanned": []}}', 0, "이해하지 못했다"),
        ('{"results": [], "errors": [], "paths": []}', 0, "이해하지 못했다"),
        ('{"results": [], "errors": "boom", "paths": {"scanned": []}}', 0, "이해하지 못했다"),
        ('{"results": [], "errors": []}', 0, "이해하지 못했다"),
    ],
    ids=["not-json", "not-an-object", "results-null", "result-without-start", "paths-is-a-list",
         "errors-is-a-string", "no-paths"],
)
def test_unreadable_semgrep_output_is_not_evaluated(tmp_path, monkeypatch, stdout, exit_status, expected_text):
    monkeypatch.setenv("BBTG_EVAL_SEMGREP", str(fake_semgrep(tmp_path, stdout, exit_status)))
    result = format_run(tmp_path, SLEEPING_TEST)
    assert result.code == 2, result.stdout
    assert result.data["verdict"] == "not_evaluated"
    assert expected_text in result.stdout
    assert "Traceback" not in result.stdout + result.stderr


def test_req_syntax_error_in_one_file_keeps_the_findings_of_the_other(tmp_path):
    java(tmp_path, "src/test/java/com/example/BrokenIT.java", "class BrokenIT { void a() { int x = ; Thread.sleep(1) } } }}}\n")
    java(tmp_path, TEST_FILE, SLEEPING_TEST)
    result = run_eval(tmp_path, "format", "--files", "src/test/java/com/example/BrokenIT.java", TEST_FILE,
                      "--rules", str(patterns_only(tmp_path)))
    assert result.code == 2, result.stdout
    assert result.data["verdict"] == "not_evaluated"
    assert any("BrokenIT.java" in problem for problem in result.data["problems"])
    assert [(finding["file"], finding["line"]) for finding in rule_findings(result, "no-fixed-wait")] == [(TEST_FILE, 10)]


def test_unexpected_exception_is_exit_2_without_traceback(tmp_path, monkeypatch):
    from evaluator import cli

    def explode(*arguments):
        raise KeyError("boom")

    monkeypatch.setattr(cli, "check_format", explode)
    java(tmp_path, TEST_FILE, SLEEPING_TEST)
    monkeypatch.chdir(tmp_path)
    code = cli.main(["format", "--files", TEST_FILE, "--rules", str(patterns_only(tmp_path))])
    assert code == 2


def test_missing_semgrep_is_not_evaluated(tmp_path, monkeypatch):
    monkeypatch.setenv("BBTG_EVAL_SEMGREP", str(tmp_path / "no-such-semgrep"))
    result = format_run(tmp_path, SLEEPING_TEST)
    assert result.code == 2, result.stdout
    assert result.data["verdict"] == "not_evaluated"
    assert "Semgrep" in result.stdout
    assert "Traceback" not in result.stderr


def test_semgrep_command_lookup_order(tmp_path, monkeypatch):
    from evaluator import pattern_rules
    from evaluator.errors import ToolError

    monkeypatch.setenv("BBTG_EVAL_SEMGREP", "/chosen/semgrep")
    assert pattern_rules.semgrep_command() == ["/chosen/semgrep"]
    monkeypatch.delenv("BBTG_EVAL_SEMGREP")
    monkeypatch.setattr(pattern_rules, "SANDBOX_SEMGREP", tmp_path / "no-sandbox-semgrep")
    monkeypatch.setattr(pattern_rules.shutil, "which", lambda name: "/bin/uv" if name == "uv" else None)
    assert pattern_rules.semgrep_command() == ["uv", "tool", "run", "--quiet", "--from",
                                               f"semgrep=={pattern_rules.SEMGREP_VERSION}", "semgrep"]
    monkeypatch.setattr(pattern_rules.shutil, "which", lambda name: "/bin/semgrep" if name == "semgrep" else None)
    assert pattern_rules.semgrep_command() == ["/bin/semgrep"]
    monkeypatch.setattr(pattern_rules.shutil, "which", lambda name: None)
    with pytest.raises(ToolError):
        pattern_rules.semgrep_command()


# Structure rules. Each test turns on only the structure rule it is about.

def run_files(root, rules, *files, command=None):
    arguments = ["format", "--files", *files, "--rules", str(rules)]
    if command is not None:
        arguments += ["--command", command]
    return run_eval(root, *arguments)


PRODUCT_FILES = (
    "orders/src/main/java/com/example/orders/OrderService.java",
    "orders/src/main/java/com/example/orders/Order.java",
    "billing/src/main/java/com/example/billing/Invoice.java",
    "billing/src/main/kotlin/com/example/billing/Ledger.kt",
)


def two_module_repository(root):
    """Product files are left unreadable: the rule must get product classes from paths only."""
    java(root, "pom.xml", "<project/>")
    for relative in PRODUCT_FILES:
        product = java(root, relative, "this is not read")
        product.chmod(0)
    return root


IT_FILE = "blackbox/src/test/java/com/example/it/OrderIT.java"
SAME_PACKAGE_FILE = "blackbox/src/test/java/com/example/orders/OrderIT.java"


def blackbox_test(package: str = "com.example.it", imports: str = "", body: str = "") -> str:
    return f"""
package {package};

import org.junit.jupiter.api.Test;
{imports}

class OrderIT {{
    @Test
    void places() {{
        {body}
    }}
}}
"""


CLEAN_BODY = ('String name = "com.example.billing.Invoice"; // com.example.billing.Invoice\n'
              '        /* OrderService and Invoice */ java.net.http.HttpClient client = null;')
ORDER_CLIENT_FILE = SAME_PACKAGE_FILE.replace("OrderIT", "OrderClient")
ORDER_CLIENT = """
package com.example.orders;

import org.junit.jupiter.api.Order;

class OrderClient {
    @Order(1) String url() { return "http://localhost"; }
}
"""
ONE_LINE_TEST = """
package com.example.it;
import java.util.List; class OrderIT { @org.junit.jupiter.api.Test void a() { Object o = new com.example.billing.Invoice(); } }
"""
OUT_OF_PROCESS_CASES = {
    "import-from-other-module": (
        {IT_FILE: blackbox_test(imports="import com.example.billing.Invoice;", body="Invoice invoice = null;")},
        (IT_FILE, 4)),
    "same-package-without-import": (
        {SAME_PACKAGE_FILE: blackbox_test(package="com.example.orders", body="OrderService service = null;")},
        (SAME_PACKAGE_FILE, 9)),
    "fully-qualified-name": (
        {IT_FILE: blackbox_test(body="int before = 0;\n        com.example.billing.Invoice invoice = null;")},
        (IT_FILE, 10)),
    "no-product-code": ({IT_FILE: blackbox_test(imports="import com.example.billing.*;", body=CLEAN_BODY),
                         ORDER_CLIENT_FILE: ORDER_CLIENT}, None),
    "static-import": (
        {IT_FILE: blackbox_test(imports="import static com.example.billing.Invoice.total;", body="total();")},
        (IT_FILE, 4)),
    "wildcard-import-of-a-used-kotlin-class": (
        {IT_FILE: blackbox_test(imports="import com.example.billing.*;", body="Ledger ledger = null;")}, (IT_FILE, 4)),
    "qualified-name-split-around-a-dot": (
        {IT_FILE: blackbox_test(body="Object o = new com.example\n            .billing.Invoice();")}, (IT_FILE, 9)),
    "class-on-the-line-of-an-import": ({IT_FILE: ONE_LINE_TEST}, (IT_FILE, 2)),
    "import-split-around-a-dot": (
        {IT_FILE: blackbox_test(imports="import com.example.orders\n    .OrderService;", body="new OrderService();")},
        (IT_FILE, 4)),
    "type-annotation-inside-a-qualified-name": (
        {IT_FILE: blackbox_test(body="Object o = new com.example.billing.@Deprecated Invoice();")}, (IT_FILE, 9)),
    "static-import-does-not-hide-a-same-package-class": (
        {SAME_PACKAGE_FILE: blackbox_test(package="com.example.orders", imports="import static com.acme.Util.Order;",
                                          body="Order order = null;")},
        (SAME_PACKAGE_FILE, 9)),
}


@pytest.mark.parametrize("files, expected", OUT_OF_PROCESS_CASES.values(), ids=OUT_OF_PROCESS_CASES.keys())
def test_req048_out_of_process(tmp_path, files, expected):
    two_module_repository(tmp_path)
    for relative, source in files.items():
        java(tmp_path, relative, source)
    result = run_files(tmp_path, structure_only(tmp_path, "out_of_process"), *files)
    findings = rule_findings(result, "out-of-process")
    if expected is None:
        assert result.code == 0, result.stdout
        assert findings == []
        return
    assert result.code == 1, result.stdout
    [finding] = findings
    assert (finding["level"], finding["file"], finding["line"]) == ("block", *expected)
    assert finding["message"].strip()


def test_out_of_process_refuses_a_linked_product_folder(tmp_path):
    outside = tmp_path / "outside"
    java(outside, "com/example/orders/OrderService.java", "")
    repository = tmp_path / "repository"
    (repository / "orders/src/main").mkdir(parents=True)
    (repository / "orders/src/main/java").symlink_to(outside, target_is_directory=True)
    java(repository, IT_FILE, blackbox_test(imports="import com.example.orders.OrderService;"))
    result = run_files(repository, structure_only(tmp_path, "out_of_process"), IT_FILE)
    assert result.code == 2, result.stdout
    assert any("orders/src/main/java" in problem for problem in result.data["problems"])
    assert "Traceback" not in result.stdout + result.stderr


@pytest.mark.parametrize(
    "link, target",
    [("orders/src", "../prod/src"), ("orders/src/main", "../../prod/src/main"), ("docs", "../outside")],
    ids=["src-link", "src-main-link", "link-out-of-the-folder"],
)
def test_out_of_process_refuses_links_that_may_hide_product_code(tmp_path, link, target):
    repository = tmp_path / "repository"
    java(repository, "prod/src/main/java/com/example/orders/OrderService.java", "")
    (tmp_path / "outside").mkdir()
    (repository / link).parent.mkdir(parents=True, exist_ok=True)
    (repository / link).symlink_to(target, target_is_directory=True)
    java(repository, IT_FILE, blackbox_test())
    result = run_files(repository, structure_only(tmp_path, "out_of_process"), IT_FILE)
    assert result.code == 2, result.stdout
    assert any(link in problem for problem in result.data["problems"])


def test_out_of_process_skips_build_output_folders(tmp_path):
    two_module_repository(tmp_path)
    java(tmp_path, IT_FILE, blackbox_test())
    locked = tmp_path / "orders/target"
    locked.mkdir()
    locked.chmod(0)
    try:
        result = run_files(tmp_path, structure_only(tmp_path, "out_of_process"), IT_FILE)
    finally:
        locked.chmod(0o755)
    assert result.code == 0, result.stdout
    assert result.data["problems"] == []


def test_out_of_process_reports_an_unreadable_product_folder(tmp_path):
    two_module_repository(tmp_path)
    java(tmp_path, IT_FILE, blackbox_test())
    locked = tmp_path / "orders/src/main/java/com/example/orders"
    locked.chmod(0)
    try:
        result = run_files(tmp_path, structure_only(tmp_path, "out_of_process"), IT_FILE)
    finally:
        locked.chmod(0o755)
    assert result.code == 2, result.stdout
    assert any("orders/src/main/java/com/example/orders" in problem for problem in result.data["problems"])


DB_TEST_FILE = "src/test/java/com/example/OrderIT.java"
ORDER_TABLE_FILE = "src/test/java/com/example/OrderTable.java"
API_FILE = "src/test/java/com/example/Api.java"
BASE_FILE = "src/test/java/com/example/BaseIT.java"


def db_test(body: str, extends: str = "") -> str:
    return f"""
package com.example;

import static org.junit.jupiter.api.Assertions.assertEquals;
import org.junit.jupiter.api.Test;

class OrderIT {extends}{{
    java.sql.Connection connection;

    @Test
    void places() throws Exception {{
        {body}
    }}
}}
"""


def helper_class(name: str, members: str) -> str:
    return f"""
package com.example;

import static org.junit.jupiter.api.Assertions.assertEquals;

class {name} {{
    static java.sql.Connection connection;

    {members}
}}
"""


QUERYING_TABLE = helper_class("OrderTable", """static String statusOf(long id) throws Exception {
        try (var rows = connection.createStatement().executeQuery("select status from orders where id = " + id)) {
            rows.next();
            return rows.getString(1);
        }
    }

    static void assertStatus(long id, String expected) throws Exception {
        assertEquals(expected, statusOf(id));
    }""")
PLAIN_API = helper_class("Api", """static int post(String path) { return 200; }""")
BASE_CLASS = helper_class("BaseIT", """String paidStatus() throws Exception { return OrderTable.statusOf(1); }""")


@pytest.mark.parametrize(
    "files, flagged",
    [
        ({DB_TEST_FILE: db_test('assertEquals(200, 200);')}, True),
        ({DB_TEST_FILE: db_test('var rows = connection.createStatement().executeQuery("SELECT status FROM orders");\n'
                                '        rows.next();\n        assertEquals("PAID", rows.getString(1));')}, False),
        ({DB_TEST_FILE: db_test('assertEquals("PAID", OrderTable.statusOf(1));'), ORDER_TABLE_FILE: QUERYING_TABLE},
         False),
        ({DB_TEST_FILE: db_test('assertEquals(200, Api.post("/orders"));'), API_FILE: PLAIN_API}, True),
        ({DB_TEST_FILE: db_test('connection.createStatement().executeUpdate("insert into orders values (1)");\n'
                                '        int removed = connection.createStatement().executeUpdate("delete from orders");\n'
                                '        assertEquals(1, removed);')}, True),
        ({DB_TEST_FILE: db_test('String status = OrderTable.statusOf(1);'),
          ORDER_TABLE_FILE: QUERYING_TABLE.replace("assertEquals(expected, statusOf(id));", "statusOf(id);")}, True),
        ({DB_TEST_FILE: db_test('OrderTable.assertStatus(1, "PAID");'), ORDER_TABLE_FILE: QUERYING_TABLE}, False),
        ({DB_TEST_FILE: db_test('assertEquals("PAID", paidStatus());', extends="extends BaseIT "),
          BASE_FILE: BASE_CLASS, ORDER_TABLE_FILE: QUERYING_TABLE}, False),
    ],
    ids=["no-query", "jdbc-query-and-assertion", "querying-helper", "helper-without-query", "insert-and-delete-only",
         "query-without-assertion", "helper-queries-and-asserts", "superclass-calls-querying-helper"],
)
def test_req051_db_compare(tmp_path, files, flagged):
    for relative, source in files.items():
        java(tmp_path, relative, source)
    result = run_files(tmp_path, structure_only(tmp_path, "db_compare"), *files)
    findings = rule_findings(result, "db-compare")
    if flagged:
        assert result.code == 1, result.stdout
        [finding] = findings
        assert (finding["level"], finding["file"], finding["line"]) == ("block", DB_TEST_FILE, 6)
        assert finding["message"].strip()
    else:
        assert result.code == 0, result.stdout
        assert findings == []


def test_db_compare_does_not_count_commented_out_queries(tmp_path):
    body = ('// var rows = connection.createStatement().executeQuery("select status from orders");\n'
            '        /* String query = "select status from orders"; */\n'
            '        assertEquals(200, 200);')
    java(tmp_path, DB_TEST_FILE, db_test(body))
    result = run_files(tmp_path, structure_only(tmp_path, "db_compare"), DB_TEST_FILE)
    assert result.code == 1, result.stdout
    assert [finding["file"] for finding in rule_findings(result, "db-compare")] == [DB_TEST_FILE]


def test_db_compare_does_not_reach_into_other_test_files(tmp_path):
    other_test = DB_TEST_FILE.replace("OrderIT", "TableIT")
    java(tmp_path, other_test, db_test('assertEquals(1, 1);').replace("class OrderIT", "class TableIT") + """
class Rows {
    static String statusOf(long id) throws Exception {
        return OrderIT.connection.createStatement().executeQuery("select status from orders").getString(1);
    }
}
""")
    java(tmp_path, DB_TEST_FILE, db_test('assertEquals("PAID", Rows.statusOf(1));'))
    result = run_files(tmp_path, structure_only(tmp_path, "db_compare"), DB_TEST_FILE, other_test)
    assert [finding["file"] for finding in rule_findings(result, "db-compare")] == [DB_TEST_FILE]


def test_db_compare_defaults_match_the_bundled_configuration():
    import yaml

    from evaluator.structure import db_compare
    from tests.evaluator.conftest import DEFAULT_RULES_DIR

    bundled = yaml.safe_load((DEFAULT_RULES_DIR / "config.yaml").read_text(encoding="utf-8"))["rules"]["db-compare"]
    assert list(db_compare.DEFAULT_QUERY_PATTERNS) == bundled["query_patterns"]
    assert list(db_compare.DEFAULT_ASSERT_PATTERNS) == bundled["assert_patterns"]


def test_db_compare_follows_overloaded_helpers_by_name(tmp_path):
    """A known limit: methods are joined by name, so the querying overload stands in for the other one."""
    table = helper_class("OrderTable", """static String statusOf(long id) throws Exception {
        return connection.createStatement().executeQuery("select status from orders").getString(1);
    }

    static String statusOf(String reference) { return "PAID"; }""")
    java(tmp_path, ORDER_TABLE_FILE, table)
    java(tmp_path, DB_TEST_FILE, db_test('assertEquals("PAID", OrderTable.statusOf("A-1"));'))
    result = run_files(tmp_path, structure_only(tmp_path, "db_compare"), DB_TEST_FILE, ORDER_TABLE_FILE)
    assert result.code == 0, result.stdout
    assert rule_findings(result, "db-compare") == []
    listing = run_eval(tmp_path, "rules")
    assert "오버로드" in listing.stdout


PARALLEL_TEST_FILE = "src/test/java/com/example/OrderIT.java"
PROPERTIES = "src/test/resources/junit-platform.properties"
ENABLED = "junit.jupiter.execution.parallel.enabled"
MODE = "junit.jupiter.execution.parallel.mode.default"
CLASSES_MODE = "junit.jupiter.execution.parallel.mode.classes.default"
TURNED_ON = f"{ENABLED} = true\n{MODE} = concurrent\n"
GRADLE_ON = f"""
test {{
    useJUnitPlatform()
    systemProperty "{ENABLED}", "true"
    systemProperty('{CLASSES_MODE}', 'concurrent')
}}
"""


def pom(plugin_xml: str, *, where: str = "plugins", artifact: str = "maven-surefire-plugin") -> str:
    """A POM whose plugin (in `build/plugins`, `build/pluginManagement` or a profile) has the given configuration."""
    plugin = f"<plugin><artifactId>{artifact}</artifactId><configuration>{plugin_xml}</configuration></plugin>"
    placed = {
        "plugins": f"<build><plugins>{plugin}</plugins></build>",
        "pluginManagement": f"<build><pluginManagement><plugins>{plugin}</plugins></pluginManagement></build>",
        "profile": f"<profiles><profile><id>p</id><build><plugins>{plugin}</plugins></build></profile></profiles>",
    }[where]
    return f'<project xmlns="http://maven.apache.org/POM/4.0.0">{placed}</project>'


def parameters(lines: str) -> str:
    return f"<properties><configurationParameters>{lines}</configurationParameters></properties>"


PARAMETERS_ON = parameters(TURNED_ON)
MAVEN_COMMAND_ON = f"touch ran && mvn -D{ENABLED}=true -D{MODE}=concurrent verify"


@pytest.mark.parametrize(
    "files, command, flagged",
    [
        ({"pom.xml": "<project/>"}, None, True),
        ({"pom.xml": "<project/>", PROPERTIES: TURNED_ON}, None, False),
        ({"build.gradle": GRADLE_ON}, None, False),
        ({"pom.xml": "<project/>"}, f"touch ran && mvn -D{ENABLED}=true -D{MODE}=concurrent verify", False),
        ({"pom.xml": "<project/>", PROPERTIES: f"{ENABLED}=false\n{MODE}=concurrent\n"}, None, True),
        ({"pom.xml": "<project/>", PROPERTIES: f"{ENABLED}=true\n"}, None, True),
        ({"pom.xml": "<project/>", PROPERTIES: TURNED_ON}, f"touch ran && mvn -D{ENABLED}=false verify", True),
        ({"pom.xml": pom(parameters(f"{ENABLED} = false\n{MODE} = concurrent"))}, MAVEN_COMMAND_ON, True),
        ({"build.gradle": "test { useJUnitPlatform() }"}, f"touch ran && gradle test -D{ENABLED}=true -D{MODE}=concurrent",
         True),
        ({"pom.xml": pom(PARAMETERS_ON, where="profile")}, None, True),
        ({"pom.xml": pom(PARAMETERS_ON, artifact="maven-compiler-plugin")}, None, True),
        ({"pom.xml": pom(PARAMETERS_ON, where="pluginManagement")}, None, False),
        ({"pom.xml": pom(parameters(f"{ENABLED} = ${{parallel}}\n{MODE} = concurrent"))}, None, True),
        ({"pom.xml": pom(f"<systemPropertyVariables><{ENABLED}>true</{ENABLED}><{MODE}>concurrent</{MODE}>"
                         "</systemPropertyVariables>")}, None, False),
        ({"pom.xml": "<project/>", PROPERTIES: f"foo = bar\\\n{ENABLED} = true\n{MODE} = concurrent\n"}, None, True),
        ({"pom.xml": "<project/>", PROPERTIES: f"{ENABLED} : true\n{MODE}   concurrent\n"}, None, False),
        ({"build.gradle": f'def note = """\nsystemProperty "{ENABLED}", "true"\nsystemProperty "{MODE}", "concurrent"\n"""'},
         None, True),
    ],
    ids=["maven-without-settings", "maven-properties-on", "gradle-on", "command-turns-on", "properties-off",
         "enabled-without-mode", "command-turns-off", "pom-parameters-beat-the-command", "gradle-command-d-ignored",
         "only-in-a-profile", "only-in-another-plugin", "plugin-management-on", "placeholder-is-unknown",
         "system-property-variables-on", "continued-line-is-not-a-key", "colon-and-space-separators",
         "gradle-triple-quoted-string"],
)
def test_req052_parallel_on(tmp_path, files, command, flagged):
    for relative, content in files.items():
        java(tmp_path, relative, content)
    java(tmp_path, PARALLEL_TEST_FILE, java_test_source())
    result = run_files(tmp_path, structure_only(tmp_path, "parallel_on"), PARALLEL_TEST_FILE, command=command)
    findings = rule_findings(result, "parallel-on")
    if flagged:
        assert result.code == 1, result.stdout
        [finding] = findings
        assert (finding["level"], finding["file"], finding["line"]) == ("block", PARALLEL_TEST_FILE, 7)
        assert finding["message"].strip()
    else:
        assert result.code == 0, result.stdout
        assert findings == []
    assert not (tmp_path / "ran").exists()


POM_WITH_SUREFIRE = """<?xml version="1.0" encoding="UTF-8"?>
<project xmlns="http://maven.apache.org/POM/4.0.0">
  <!-- <systemPropertyVariables><junit.jupiter.execution.parallel.enabled>false</junit.jupiter.execution.parallel.enabled></systemPropertyVariables> -->
  <build><plugins><plugin>
    <artifactId>maven-surefire-plugin</artifactId>
    <configuration>
      <properties>
        <configurationParameters>
          junit.jupiter.execution.parallel.enabled = true
        </configurationParameters>
      </properties>
      <systemPropertyVariables>
        <junit.jupiter.execution.parallel.mode.classes.default>concurrent</junit.jupiter.execution.parallel.mode.classes.default>
      </systemPropertyVariables>
    </configuration>
  </plugin></plugins></build>
</project>
"""


PARENT_ID = "<artifactId>parent</artifactId>"
CHILD_OF_PARENT = f"<parent>{PARENT_ID}</parent>"


def test_parallel_on_reads_the_pom_of_the_module_and_its_parents(tmp_path):
    java(tmp_path, "pom.xml", POM_WITH_SUREFIRE.replace("<build>", f"{PARENT_ID}<build>"))
    java(tmp_path, "blackbox/pom.xml", f"<project>{CHILD_OF_PARENT}</project>")
    java(tmp_path, f"blackbox/{PARALLEL_TEST_FILE}", java_test_source())
    java(tmp_path, f"blackbox/{PARALLEL_TEST_FILE}".replace("OrderIT", "PaymentIT"),
         java_test_source().replace("OrderIT", "PaymentIT"))
    rules = structure_only(tmp_path, "parallel_on")
    files = [f"blackbox/{PARALLEL_TEST_FILE}", f"blackbox/{PARALLEL_TEST_FILE}".replace("OrderIT", "PaymentIT")]
    assert run_files(tmp_path, rules, *files).code == 0

    java(tmp_path, "blackbox/pom.xml",
         POM_WITH_SUREFIRE.replace("= true", "= false").replace("<build>", f"{CHILD_OF_PARENT}<build>"))
    result = run_files(tmp_path, rules, *files)
    assert result.code == 1, result.stdout
    assert [finding["file"] for finding in rule_findings(result, "parallel-on")] == [files[0]]


@pytest.mark.parametrize(
    "build_file, content, expected_text",
    [
        ("pom.xml", '<?xml version="1.0"?>\n<!DOCTYPE project [<!ENTITY a "aaaa">]>\n<project>&a;</project>', "DOCTYPE"),
        ("pom.xml", "<project><unclosed></project>", "pom.xml"),
        ("pom.xml", "<project>" + " " * (5 * 1024 * 1024 + 1) + "</project>", "pom.xml"),
    ],
    ids=["doctype", "malformed-xml", "oversized"],
)
def test_parallel_on_refuses_build_files_it_cannot_trust(tmp_path, build_file, content, expected_text):
    java(tmp_path, build_file, content)
    java(tmp_path, PARALLEL_TEST_FILE, java_test_source())
    result = run_files(tmp_path, structure_only(tmp_path, "parallel_on"), PARALLEL_TEST_FILE)
    assert result.code == 2, result.stdout
    assert any(expected_text in problem for problem in result.data["problems"])
    assert "Traceback" not in result.stdout + result.stderr


def module_pom(plugins: str = "", management: str = "") -> str:
    build = ""
    if plugins:
        build += f"<plugins>{plugins}</plugins>"
    if management:
        build += f"<pluginManagement><plugins>{management}</plugins></pluginManagement>"
    return f'<project xmlns="http://maven.apache.org/POM/4.0.0"><build>{build}</build></project>'


def plugin(artifact: str, configuration: str = "") -> str:
    return f"<plugin><artifactId>{artifact}</artifactId><configuration>{configuration}</configuration></plugin>"


SUREFIRE = "maven-surefire-plugin"
FAILSAFE = "maven-failsafe-plugin"
MODE_ONLY = parameters(f"{MODE} = concurrent")
ENABLED_ONLY = parameters(f"{ENABLED} = true")
POM_CHAIN_CASES = {
    "child-parameters-replace-the-parent-text": (
        module_pom(plugin(SUREFIRE, MODE_ONLY)), module_pom(plugin(SUREFIRE, ENABLED_ONLY)), True),
    "plugin-parameters-replace-the-management-text": (
        None, module_pom(plugin(SUREFIRE, ENABLED_ONLY), plugin(SUREFIRE, MODE_ONLY)), True),
    "parent-only-complete-parameters": (module_pom(plugin(SUREFIRE, PARAMETERS_ON)), module_pom(), False),
    "system-property-variables-merge-across-poms": (
        module_pom(plugin(SUREFIRE, f"<systemPropertyVariables><{MODE}>concurrent</{MODE}></systemPropertyVariables>")),
        module_pom(plugin(SUREFIRE, f"<systemPropertyVariables><{ENABLED}>true</{ENABLED}></systemPropertyVariables>")),
        False),
    "surefire-on-failsafe-without-setting": (
        None, module_pom(plugin(SUREFIRE, PARAMETERS_ON) + plugin(FAILSAFE)), True),
    "surefire-and-failsafe-both-on": (
        None, module_pom(plugin(SUREFIRE, PARAMETERS_ON) + plugin(FAILSAFE, PARAMETERS_ON)), False),
    "parent-plugins-text-beats-child-management": (
        module_pom(plugin(SUREFIRE, ENABLED_ONLY)), module_pom(management=plugin(SUREFIRE, PARAMETERS_ON)), True),
    "failsafe-only-in-parent-management-never-runs": (
        module_pom(management=plugin(FAILSAFE)), module_pom(plugin(SUREFIRE, PARAMETERS_ON)), False),
    "combine-self-override-drops-the-parent-text": (
        module_pom(plugin(SUREFIRE, PARAMETERS_ON)),
        module_pom(f'<plugin><artifactId>{SUREFIRE}</artifactId><configuration combine.self="override"/></plugin>'),
        True),
    "combine-children-is-not-understood": (
        None, module_pom(plugin(SUREFIRE, PARAMETERS_ON.replace("<properties>", '<properties combine.children="append">'))),
        True),
    "parent-entry-not-inherited": (
        module_pom(f"<plugin><artifactId>{SUREFIRE}</artifactId><inherited>false</inherited>"
                   f"<configuration>{PARAMETERS_ON}</configuration></plugin>"),
        module_pom(), True),
    "duplicate-configuration-parameters": (
        None, module_pom(plugin(SUREFIRE, PARAMETERS_ON.replace(
            "</properties>", f"<configurationParameters>{ENABLED} = false</configurationParameters></properties>"))),
        True),
}


@pytest.mark.parametrize("parent, child, flagged", POM_CHAIN_CASES.values(), ids=POM_CHAIN_CASES.keys())
def test_parallel_on_follows_maven_inheritance(tmp_path, parent, child, flagged):
    if parent is not None:
        java(tmp_path, "pom.xml", parent.replace("<build>", f"{PARENT_ID}<build>"))
    java(tmp_path, "blackbox/pom.xml", child.replace("<build>", f"{CHILD_OF_PARENT}<build>"))
    java(tmp_path, f"blackbox/{PARALLEL_TEST_FILE}", java_test_source())
    result = run_files(tmp_path, structure_only(tmp_path, "parallel_on"), f"blackbox/{PARALLEL_TEST_FILE}")
    assert result.code == (1 if flagged else 0), result.stdout
    assert len(rule_findings(result, "parallel-on")) == (1 if flagged else 0)


STANDALONE_TEST_FILE = PARALLEL_TEST_FILE.replace("src/test/java", "src/bbtg/java")
PROPERTIES_ON = f"{ENABLED}=true\n{MODE}=concurrent\n"
TARGET_POM_OFF = '<project><artifactId>target</artifactId><build><plugins>' + plugin(
    SUREFIRE, parameters(f"{ENABLED} = false")) + plugin(FAILSAFE) + "</plugins></build></project>"


def standalone_run(root, files: dict[str, str], test_file: str = STANDALONE_TEST_FILE):
    for relative, content in files.items():
        java(root, relative, content)
    java(root, test_file, java_test_source())
    return run_files(root, structure_only(root, "parallel_on"), test_file)


@pytest.mark.parametrize("build_file, content", [("pom.xml", "<project/>"), ("build.gradle", "")])
@pytest.mark.parametrize("enabled, code", [("true", 0), ("false", 1)])
def test_req306_reads_resources_beside_the_build_file(tmp_path, build_file, content, enabled, code):
    result = standalone_run(tmp_path, {
        f"src/bbtg/{build_file}": content,
        "src/bbtg/resources/junit-platform.properties": f"{ENABLED}={enabled}\n{MODE}=concurrent\n"})
    assert result.code == code, result.stdout
    assert len(rule_findings(result, "parallel-on")) == code


def test_req306_the_usual_place_wins_over_resources(tmp_path):
    result = standalone_run(tmp_path, {
        "src/bbtg/pom.xml": "<project/>",
        f"src/bbtg/{PROPERTIES}": f"{ENABLED}=false\n{MODE}=concurrent\n",
        "src/bbtg/resources/junit-platform.properties": PROPERTIES_ON})
    assert result.code == 1, result.stdout
    assert len(rule_findings(result, "parallel-on")) == 1


def test_req306_a_pom_without_parent_takes_nothing_from_the_target(tmp_path):
    result = standalone_run(tmp_path, {
        "pom.xml": TARGET_POM_OFF,
        "src/bbtg/pom.xml": "<project/>",
        "src/bbtg/resources/junit-platform.properties": PROPERTIES_ON})
    assert result.code == 0, result.stdout
    assert rule_findings(result, "parallel-on") == []


@pytest.mark.parametrize("parent", [
    "<parent><artifactId>spring-boot-starter-parent</artifactId></parent>",
    "<parent><artifactId>target</artifactId><relativePath/></parent>",
    "<parent><artifactId>target</artifactId><relativePath> </relativePath></parent>",
], ids=["other-artifact", "empty-relative-path", "blank-relative-path"])
def test_req306_a_parent_that_is_not_the_pom_above_stops_the_climb(tmp_path, parent):
    result = standalone_run(tmp_path, {
        "pom.xml": TARGET_POM_OFF,
        "src/bbtg/pom.xml": f"<project>{parent}</project>",
        "src/bbtg/resources/junit-platform.properties": PROPERTIES_ON})
    assert result.code == 0, result.stdout
    assert rule_findings(result, "parallel-on") == []


POM_ON = f"<project><artifactId>root</artifactId><build><plugins>{plugin(SUREFIRE, PARAMETERS_ON)}</plugins></build>" \
         "</project>"


def child_of(artifact: str, relative_path: str) -> str:
    return (f"<project><parent><artifactId>{artifact}</artifactId><relativePath>{relative_path}</relativePath>"
            "</parent></project>")


@pytest.mark.parametrize("relative_path, root_pom", [
    ("../../pom.xml", "pom.xml"), ("../..", "pom.xml"), (" ../../ ", "pom.xml"), ("..\\..\\pom.xml", "pom.xml"),
    ("../../build/parent.xml", "build/parent.xml"), ("../../build", "build/pom.xml")])
def test_req306_a_relative_path_names_the_parent(tmp_path, relative_path, root_pom):
    result = standalone_run(tmp_path, {
        root_pom: POM_ON,
        "mid/pom.xml": "<project><artifactId>unrelated</artifactId></project>",
        "mid/t/pom.xml": child_of("root", relative_path)}, test_file="mid/t/java/com/example/OrderIT.java")
    assert result.code == 0, result.stdout
    assert rule_findings(result, "parallel-on") == []


@pytest.mark.parametrize("relative_path, artifact", [
    ("../../../pom.xml", "root"), ("../../missing.xml", "root"), ("../../pom.xml", "other"), ("../..", "other"),
    ("../../" + "x" * 5000, "root"), ("../link/pom.xml", "root")],
    ids=["outside", "missing", "other-artifact", "folder-of-another-artifact", "name-too-long", "link-to-outside"])
def test_req306_a_relative_path_that_names_no_parent_stops_the_climb(tmp_path, relative_path, artifact):
    root = tmp_path / "repo"
    java(tmp_path, "pom.xml", POM_ON)   # outside the working folder
    java(root, "pom.xml", POM_ON)
    (root / "mid").mkdir()
    (root / "mid/link").symlink_to(tmp_path)
    result = standalone_run(root, {"mid/t/pom.xml": child_of(artifact, relative_path)},
                            test_file="mid/t/java/com/example/OrderIT.java")
    assert result.code == 1, result.stdout
    assert len(rule_findings(result, "parallel-on")) == 1


def test_req306_poms_that_name_each_other_end(tmp_path):
    pom = "<project><artifactId>{}</artifactId>" + child_of("{}", "../{}").removeprefix("<project>")
    result = standalone_run(tmp_path, {"a/pom.xml": pom.format("a", "b", "b"), "b/pom.xml": pom.format("b", "a", "a")},
                            test_file="a/java/com/example/OrderIT.java")
    assert result.code == 1, result.stdout


def test_req306_the_climb_stops_at_a_middle_pom_without_parent(tmp_path):
    result = standalone_run(tmp_path, {
        "pom.xml": TARGET_POM_OFF,
        "mid/pom.xml": "<project><artifactId>mid</artifactId></project>",
        "mid/child/pom.xml": "<project><parent><artifactId>mid</artifactId></parent></project>",
        "mid/child/resources/junit-platform.properties": PROPERTIES_ON},
        test_file="mid/child/java/com/example/OrderIT.java")
    assert result.code == 0, result.stdout
    assert rule_findings(result, "parallel-on") == []


def test_parallel_on_refuses_a_doctype_in_any_encoding(tmp_path):
    document = '<?xml version="1.0" encoding="UTF-16"?>\n<!DOCTYPE project [<!ENTITY on "true">]>\n<project/>'
    (tmp_path / "pom.xml").write_bytes(document.encode("utf-16"))
    java(tmp_path, PARALLEL_TEST_FILE, java_test_source())
    result = run_files(tmp_path, structure_only(tmp_path, "parallel_on"), PARALLEL_TEST_FILE)
    assert result.code == 2, result.stdout
    assert any("DOCTYPE" in problem for problem in result.data["problems"])


@pytest.mark.parametrize(
    "text",
    ["/* " * 100_000, '"\\' * 150_000, "'" + "\\'" * 150_000, '"""' + "x" * 300_000, "// x\n" * 60_000,
     "systemProperty" + " " * 300_000 + "x", "systemProperty(" + " " * 300_000 + "x",
     'systemProperty "a"' + " " * 300_000 + "x", 'systemProperty "a",' + " " * 300_000 + ")"],
    ids=["unterminated-block-comments", "escaped-quotes", "escaped-single-quotes", "unterminated-triple-quote",
         "line-comments", "spaces-after-call-name", "spaces-after-parenthesis", "spaces-after-key",
         "spaces-after-comma"],
)
def test_gradle_and_properties_reading_is_linear(text):
    from evaluator.structure.parallel_on import gradle_settings, java_properties

    started = time.monotonic()
    assert gradle_settings(text) == {}
    java_properties(text)
    java_properties("a\\\n" * 100_000)
    assert time.monotonic() - started < 2


def test_parallel_on_refuses_a_settings_file_linked_outside_the_folder(tmp_path):
    outside = java(tmp_path, "outside/junit-platform.properties", TURNED_ON)
    repository = tmp_path / "repository"
    java(repository, "pom.xml", "<project/>")
    java(repository, PARALLEL_TEST_FILE, java_test_source())
    (repository / "src/test/resources").mkdir(parents=True)
    (repository / PROPERTIES).symlink_to(outside)
    result = run_files(repository, structure_only(tmp_path, "parallel_on"), PARALLEL_TEST_FILE)
    assert result.code == 2, result.stdout
    assert any("junit-platform.properties" in problem for problem in result.data["problems"])


def event_test(class_tags: str = "", method_tags: str = "") -> str:
    return f"""
package com.example;

import org.junit.jupiter.api.Tag;
import org.junit.jupiter.api.Test;

{class_tags}
class OrderIT {{
    @Test
    {method_tags}
    void places() {{}}

    void helper() {{}}
}}
"""


@pytest.mark.parametrize(
    "source, flagged",
    [
        (event_test(method_tags='@Tag("slow")'), True),
        (event_test(method_tags='@Tag("event-api")'), False),
        (event_test(class_tags='@Tag("event-message")'), False),
    ],
    ids=["no-event-tag", "method-tag", "class-tag"],
)
def test_req053_event_declared(tmp_path, source, flagged):
    java(tmp_path, TEST_FILE, source)
    result = run_files(tmp_path, structure_only(tmp_path, "event_declared"), TEST_FILE)
    findings = rule_findings(result, "event-declared")
    if flagged:
        assert result.code == 1, result.stdout
        [finding] = findings
        assert (finding["level"], finding["file"], finding["line"]) == ("block", TEST_FILE, 10)
        assert "places" in finding["message"]
    else:
        assert result.code == 0, result.stdout
        assert findings == []


FOREIGN_TAG_CASES = {
    "imported-foreign-tag": ("import com.evil.Tag;", '@Tag("event-api")', 13, True),
    "qualified-foreign-tag": ("", '@com.evil.Tag("event-api")', 13, True),
    "concatenated-value": ("import org.junit.jupiter.api.Tag;", '@Tag("event-api" + "")', 13, True),
    "junit-tag-on-a-qualified-parameterized-test": (
        "import org.junit.jupiter.api.Tag;", '@Tag("event-api")', 13, False),
}


@pytest.mark.parametrize("tag_import, tag, line, flagged", FOREIGN_TAG_CASES.values(), ids=FOREIGN_TAG_CASES.keys())
def test_event_tags_count_only_junit_tags(tmp_path, tag_import, tag, line, flagged):
    source = f"""
package com.example;

{tag_import}
import org.junit.jupiter.api.Test;

class OrderIT {{
    @Test
    @org.junit.jupiter.api.Tag("event-time")
    void placed() {{}}

    {tag}
    @org.junit.jupiter.params.ParameterizedTest
    void refunds(int amount) {{}}
}}
"""
    java(tmp_path, TEST_FILE, source)
    result = run_files(tmp_path, structure_only(tmp_path, "event_declared"), TEST_FILE)
    lines = [finding["line"] for finding in rule_findings(result, "event-declared")]
    assert lines == ([line] if flagged else []), result.stdout
    assert result.data["events"]["event-time"]["declared"] == 1
    assert result.data["events"]["event-api"]["declared"] == (0 if flagged else 1)


def test_tag_class_in_the_same_folder_is_not_junits_tag(tmp_path):
    java(tmp_path, "src/test/java/com/example/Tag.java", "package com.example;\n\npublic @interface Tag { String value(); }\n")
    java(tmp_path, TEST_FILE, event_test(method_tags='@Tag("event-api")').replace(
        "import org.junit.jupiter.api.Tag;\nimport org.junit.jupiter.api.Test;", "import org.junit.jupiter.api.*;"))
    result = run_files(tmp_path, structure_only(tmp_path, "event_declared"), TEST_FILE)
    assert result.code == 1, result.stdout
    assert [finding["file"] for finding in rule_findings(result, "event-declared")] == [TEST_FILE]


def test_foreign_test_marker_does_not_make_a_test_file(tmp_path):
    java(tmp_path, TEST_FILE, """
        package com.example;

        import com.evil.Test;

        class OrderIT {
            @Test
            void looksLikeATest() {}
        }
    """)
    result = run_files(tmp_path, structure_only(tmp_path, "event_declared"), TEST_FILE)
    assert result.code == 2, result.stdout
    assert result.data["files"] == {"tests": [], "helpers": [TEST_FILE]}


def test_static_nested_class_without_nested_does_not_inherit_tags(tmp_path):
    java(tmp_path, TEST_FILE, """
        package com.example;

        import org.junit.jupiter.api.*;

        @Tag("event-api")
        class OrderIT {
            @Nested
            class WhenPaid {
                @Test
                void ships() {}
            }

            static class Refunds {
                @Test
                void refunds() {}
            }
        }
    """)
    result = run_files(tmp_path, structure_only(tmp_path, "event_declared"), TEST_FILE)
    assert result.code == 1, result.stdout
    assert [finding["line"] for finding in rule_findings(result, "event-declared")] == [15]


def test_event_tags_reach_nested_classes_and_must_be_literals(tmp_path):
    source = """
package com.example;

import org.junit.jupiter.api.*;

@Tags({@Tag("event-time")})
class OrderIT {
    static final String API = "event-api";

    @Nested
    class WhenPaid {
        @Test
        void ships() {}
    }

    @Test
    void places() {}
}

class RefundIT {
    @Test
    @Tag(OrderIT.API)
    void refunds() {}
}
"""
    java(tmp_path, TEST_FILE, source)
    result = run_files(tmp_path, structure_only(tmp_path, "event_declared"), TEST_FILE)
    assert result.code == 1, result.stdout
    assert [finding["line"] for finding in rule_findings(result, "event-declared")] == [22]


COMPLIANT_TEST = """
package com.example;

import static org.junit.jupiter.api.Assertions.assertEquals;
import org.junit.jupiter.api.Tag;
import org.junit.jupiter.api.Test;

class OrderIT {
    java.sql.Connection connection;

    @Test
    @Tag("event-api")
    void places() throws Exception {
        var rows = connection.createStatement().executeQuery("select status from orders");
        rows.next();
        assertEquals("PAID", rows.getString(1));
    }
}
"""
HELPER_FILE = "src/test/java/com/example/Api.java"


@pytest.mark.parametrize("helper_imports_product", [False, True], ids=["plain-helper", "helper-imports-product"])
def test_req055_helpers_exempt_from_test_only_rules(tmp_path, coverage_off, helper_imports_product):
    java(tmp_path, "pom.xml", "<project/>")
    java(tmp_path, PROPERTIES, TURNED_ON)
    java(tmp_path, "src/main/java/com/example/orders/OrderService.java", "")
    java(tmp_path, TEST_FILE, COMPLIANT_TEST)
    imports = "import com.example.orders.OrderService;\n" if helper_imports_product else ""
    java(tmp_path, HELPER_FILE, f"package com.example;\n\n{imports}\nclass Api {{\n    String url() {{ return \"\"; }}\n}}\n")
    result = run_files(tmp_path, coverage_off, TEST_FILE, HELPER_FILE)
    on_helper = [finding["rule"] for finding in result.data["findings"] if finding["file"] == HELPER_FILE]
    assert "db-compare" not in on_helper
    assert "event-declared" not in on_helper
    if helper_imports_product:
        assert result.code == 1, result.stdout
        assert on_helper == ["out-of-process"]
        [finding] = rule_findings(result, "out-of-process")
        assert finding["line"] == 3
    else:
        assert result.code == 0, result.stdout
        assert result.data["findings"] == []


# REST Assured API tests: the kind tag `rest-api`, and the fixture rules for the files that hold such tests.

def test_req220_rest_api_is_a_kind_tag(tmp_path):
    java(tmp_path, TEST_FILE, event_test(class_tags='@Tag("rest-api")'))
    tagged = run_files(tmp_path, structure_only(tmp_path, "event_declared"), TEST_FILE)
    assert tagged.code == 0, tagged.stdout
    assert rule_findings(tagged, "event-declared") == []

    java(tmp_path, TEST_FILE, event_test())
    untagged = run_files(tmp_path, structure_only(tmp_path, "event_declared"), TEST_FILE)
    [finding] = rule_findings(untagged, "event-declared")
    assert '@Tag("rest-api")' in finding["message"] and '@Tag("event-api")' in finding["message"]


def test_req220_rest_api_is_not_counted_as_an_event(tmp_path):
    from evaluator.java_source import parse_java
    from evaluator.structure import event_declared

    path = java(tmp_path, TEST_FILE, event_test(class_tags='@Tag("rest-api")', method_tags='@Tag("event-api")'))
    parsed = parse_java(path, tmp_path)
    assert [events for _declaration, _method, events in event_declared.test_methods(parsed)] == [{"event-api"}]
    assert event_declared.has_rest(parsed) and not event_declared.rest_only(parsed)


def rest_test(body: str, *, tag: str = '@Tag("rest-api")', members: str = "", extends: str = "") -> str:
    return f"""
package com.example;

import static org.junit.jupiter.api.Assertions.assertEquals;
import org.junit.jupiter.api.AfterEach;
import org.junit.jupiter.api.Tag;
import org.junit.jupiter.api.Test;

{tag}
class OrderIT {extends}{{
    java.sql.Connection connection;

    @Test
    void places() throws Exception {{
        {body}
    }}

    {members}
}}
"""


@pytest.mark.parametrize(
    "tag, flagged",
    [('@Tag("rest-api")', False), ('@Tag("event-api")', True), ("", True)],
    ids=["rest-only-file", "event-file", "untagged-file"],
)
def test_req221_db_compare_is_not_applied_to_files_of_rest_tests_only(tmp_path, tag, flagged):
    java(tmp_path, DB_TEST_FILE, rest_test("assertEquals(200, 200);", tag=tag))
    result = run_files(tmp_path, structure_only(tmp_path, "db_compare"), DB_TEST_FILE)
    assert [finding["file"] for finding in rule_findings(result, "db-compare")] == ([DB_TEST_FILE] if flagged else [])


def test_req221_db_compare_is_applied_to_a_file_that_mixes_rest_and_event_tests(tmp_path):
    source = rest_test("assertEquals(200, 200);", tag="", members="""@Test
    @Tag("event-message")
    void consumes() {}""").replace("    @Test\n    void places()", '    @Test\n    @Tag("rest-api")\n    void places()')
    java(tmp_path, DB_TEST_FILE, source)
    result = run_files(tmp_path, structure_only(tmp_path, "db_compare"), DB_TEST_FILE)
    assert [finding["file"] for finding in rule_findings(result, "db-compare")] == [DB_TEST_FILE]


def test_req221_db_compare_is_applied_to_a_file_that_mixes_rest_and_untagged_tests(tmp_path):
    source = rest_test("assertEquals(200, 200);", tag="", members="@Test\n    void untagged() {}").replace(
        "    @Test\n    void places()", '    @Test\n    @Tag("rest-api")\n    void places()')
    java(tmp_path, DB_TEST_FILE, source)
    result = run_files(tmp_path, structure_only(tmp_path, "db_compare"), DB_TEST_FILE)
    assert [finding["file"] for finding in rule_findings(result, "db-compare")] == [DB_TEST_FILE]


def test_req220_rest_api_is_not_a_key_of_the_declared_events(tmp_path):
    java(tmp_path, TEST_FILE, event_test(class_tags='@Tag("rest-api")'))
    result = run_files(tmp_path, structure_only(tmp_path, "event_declared"), TEST_FILE)
    assert "rest-api" not in json.dumps(result.data.get("events", {}))
    assert set(result.data.get("events", {})) <= {"event-time", "event-api", "event-process", "event-message"}


INSERT = 'connection.createStatement().executeUpdate("insert into orders values (1)");'
DELETE_AFTER = """@AfterEach
    void clean() throws Exception {
        connection.createStatement().executeUpdate("DELETE FROM orders");
    }"""
STUB = 'wireMock.stubFor(get("/rates"));'
RESET_AFTER = """@AfterEach
    void clean() {
        wireMock.resetAll();
    }"""


@pytest.mark.parametrize(
    "rule, source, flagged",
    [
        ("rest_db_fixture", rest_test(INSERT), True),
        ("rest_db_fixture", rest_test(INSERT, members=DELETE_AFTER), False),
        ("rest_db_fixture", rest_test(INSERT + '\n        connection.createStatement().executeUpdate("delete from orders");'),
         True),
        ("rest_db_fixture", rest_test(INSERT, members=DELETE_AFTER.replace('"DELETE FROM orders"', '"select 1"')), True),
        ("rest_db_fixture", rest_test("assertEquals(200, 200);"), False),
        ("rest_db_fixture", rest_test(INSERT, members=DELETE_AFTER.replace("@AfterEach", "@org.junit.jupiter.api.BeforeEach")
                                      + "\n    @AfterEach\n    void close() throws Exception { connection.close(); }"), True),
        ("rest_db_fixture", rest_test('connection.createStatement().executeUpdate("UPDATE public.orders SET status = 1");'), True),
        ("rest_db_fixture", rest_test('connection.createStatement().executeUpdate("""\n            INSERT INTO orders VALUES (1)""");'),
         True),
        ("rest_db_fixture", rest_test(INSERT, members=DELETE_AFTER.replace(
            'connection.createStatement().executeUpdate("DELETE FROM orders");', "wipe();")
            + '\n    void wipe() throws Exception { connection.createStatement().executeUpdate("truncate table orders"); }'), False),
        ("rest_db_fixture", rest_test("try { " + INSERT + " } finally { wipe(); }", members=
            'void wipe() throws Exception { connection.createStatement().executeUpdate("delete from orders"); }'), False),
        ("rest_db_fixture", rest_test(INSERT + '\n        cleanups.add(() -> sql("delete from orders"));', members=
            "@AfterEach\n    void clean() { cleanups.forEach(Runnable::run); }"), False),
        ("rest_db_fixture", rest_test(INSERT + '\n        cleanups.add(() -> sql("delete from orders"));'), True),
        ("rest_db_fixture", rest_test("db(INSERT);", members='static final String INSERT = "insert into orders values (1)";\n'
            '    static final String WIPE = "delete from orders";\n    @AfterEach\n    void clean() { db(WIPE); }'), False),
        ("rest_db_fixture", rest_test('sql("update orders o set status = 2");', members=
            '@AfterEach\n    void restore() { sql("update orders o set status = 1"); }'), False),
        ("rest_db_fixture", rest_test('sql("update orders o set status = 2");'), True),
        ("rest_db_fixture", rest_test("try { " + INSERT + ' } finally { log("}"); sql("delete from orders"); }'), False),
        ("rest_db_fixture", rest_test(INSERT, tag='@Tag("event-api")'), False),
        ("rest_db_fixture", rest_test("// " + INSERT), False),
        ("rest_stub_fixture", rest_test(STUB), True),
        ("rest_stub_fixture", rest_test(STUB, members=RESET_AFTER), False),
        ("rest_stub_fixture", rest_test("try { " + STUB + " } finally { wireMock.removeStub(stub); }"), False),
        ("rest_stub_fixture", rest_test(STUB, tag='@Tag("event-api")'), False),
        ("rest_stub_fixture", rest_test("registry.register(listener);"), False),
        ("rest_stub_fixture", rest_test(STUB, members="@AfterEach\n    void clean() { app.stop(); timer.stop(); }"), True),
        ("rest_stub_fixture", rest_test(STUB, members="@AfterEach\n    void clean() { wireMockServer.stop(); }"), False),
        ("rest_stub_fixture", rest_test(STUB, members="@org.junit.jupiter.api.extension.RegisterExtension\n"
            "    static com.github.tomakehurst.wiremock.junit5.WireMockExtension wireMock;"), False),
        ("rest_stub_fixture", rest_test('given().body(mapping).post("/__admin/mappings");'), True),
        ("rest_stub_fixture", rest_test('given().body(mapping).post("/__admin/mappings");', members=
            '@AfterEach\n    void clean() { given().delete("/__admin/mappings/" + id); }'), False),
        ("rest_stub_fixture", rest_test('given().body(mapping).post("/__admin/mappings");', members=
            '@AfterEach\n    void clean() { given().post("/__admin/mappings/reset"); }'), False),
        ("rest_stub_fixture", rest_test("new com.github.tomakehurst.wiremock.client.WireMock(8089).register(mapping);"), True),
    ],
    ids=["db-write-no-cleanup", "db-write-delete-after-each", "db-delete-inside-the-test-only",
         "db-teardown-without-delete", "db-no-write", "db-delete-before-each-only", "db-qualified-update",
         "db-text-block-insert", "db-after-each-calls-a-cleaning-method", "db-finally-calls-a-cleaning-method",
         "db-cleanup-registered-as-a-lambda", "db-lambda-without-a-lifecycle-method", "db-sql-in-constants",
         "db-update-restored-by-update", "db-aliased-update-no-cleanup", "db-brace-in-a-literal-inside-finally",
         "db-event-file", "db-commented-out-write",
         "stub-no-cleanup", "stub-reset-after-each", "stub-removed-in-finally", "stub-event-file",
         "register-of-something-else", "stub-only-the-target-is-stopped", "stub-wiremock-server-stopped",
         "stub-wiremock-extension", "admin-api-no-cleanup", "admin-api-delete", "admin-api-reset",
         "wiremock-register-no-cleanup"],
)
def test_req222_req223_rest_fixture_rules(tmp_path, rule, source, flagged):
    java(tmp_path, TEST_FILE, source)
    result = run_files(tmp_path, structure_only(tmp_path, rule), TEST_FILE)
    findings = rule_findings(result, rule.replace("_", "-"))
    if flagged:
        assert result.code == 1, result.stdout
        [finding] = findings
        assert (finding["level"], finding["file"]) == ("block", TEST_FILE)
        assert "후처리" in finding["message"]
    else:
        assert result.code == 0, result.stdout
        assert findings == []


def test_req224_rest_fixture_rules_read_the_lifecycle_methods_of_a_superclass(tmp_path):
    base = helper_class("BaseIT", """@org.junit.jupiter.api.AfterEach
    void clean() throws Exception {
        connection.createStatement().executeUpdate("delete from orders");
        wireMock.resetAll();
    }""")
    java(tmp_path, TEST_FILE, rest_test(INSERT + "\n        " + STUB, extends="extends BaseIT "))
    alone = run_files(tmp_path, structure_only(tmp_path, "rest_db_fixture", "rest_stub_fixture"), TEST_FILE)
    assert {finding["rule"] for finding in alone.data["findings"]} == {"rest-db-fixture", "rest-stub-fixture"}

    java(tmp_path, BASE_FILE, base)
    for files in ([TEST_FILE, BASE_FILE], [TEST_FILE]):  # a superclass that was not chosen is read from the folder
        with_base = run_files(tmp_path, structure_only(tmp_path, "rest_db_fixture", "rest_stub_fixture"), *files)
        assert with_base.code == 0, with_base.stdout
        assert with_base.data["findings"] == []


def test_req224_rest_fixture_rules_read_an_imported_superclass_that_was_not_chosen(tmp_path):
    base_file = "src/test/java/com/example/support/BaseIT.java"
    java(tmp_path, base_file, helper_class("BaseIT", """@org.junit.jupiter.api.AfterEach
    void clean() throws Exception {
        connection.createStatement().executeUpdate("delete from orders");
    }""").replace("package com.example;", "package com.example.support;").replace("class BaseIT", "public class BaseIT"))
    source = rest_test(INSERT, extends="extends BaseIT ").replace(
        "import org.junit.jupiter.api.Tag;", "import org.junit.jupiter.api.Tag;\nimport com.example.support.BaseIT;")
    java(tmp_path, TEST_FILE, source)
    result = run_files(tmp_path, structure_only(tmp_path, "rest_db_fixture"), TEST_FILE)
    assert result.code == 0, result.stdout
