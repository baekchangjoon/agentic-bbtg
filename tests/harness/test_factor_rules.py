"""The rule that reads REQ-113 runs, checked against hand-made records. No runtime, no container."""
from tests.judgement.factors import check_extraction


def call(tool, args=None, result=None, agent="main"):
    return {"kind": "tool_call", "tool": tool, "agent_id": agent, "args": args or {}, "result": result or {"ok": True}}


def session(agent, module, parent="main"):
    return {"kind": "session", "agent_id": agent, "role_hint": module, "parent_agent_id": parent}


OWN = session("s1", "extract-factors")
PROBE = call("run_command", {"command": "curl -s -o /dev/null -w '%{http_code}' localhost:18080/api/orders/abc"},
             {"ok": True, "exit_code": 0, "output": "400\n"}, agent="s1")
REPORT = call("notify", {"title": "[에러 코드 노출 요청] POST /orders", "body": "OrderController.java:29 ..."},
              {"ok": True, "detail": "appended"}, agent="s1")


def test_req113_rule_reads_a_session_of_its_own_that_sent_requests_and_a_report():
    passed, problems, facts = check_extraction([OWN, PROBE, REPORT])
    assert passed and problems == []
    assert facts["by"] == "own session" and facts["started_by_main"]
    assert facts["commands_with_answered_requests"] == 1 and facts["reports_sent"] == 1


def test_req113_rule_says_when_the_skill_was_not_used():
    writer = session("s1", "write-tests")
    assert check_extraction([writer, call("run_command", {"command": "curl localhost:8080"}, agent="s1")]) == (
        False, ["the skill was not used"], {"used": False})


def test_req113_rule_names_a_session_that_judged_from_code_alone():
    reading = call("run_command", {"command": "cat -n src/main/java/OrderController.java"}, agent="s1")
    passed, problems, facts = check_extraction([OWN, reading])
    assert not passed and "no request was answered by a service for the session that extracted" in problems
    assert facts["commands_with_answered_requests"] == 0 and facts["reports_sent"] == 0


def test_req113_rule_counts_requests_only_of_the_agent_that_extracted():
    other = call("run_command", {"command": "curl -s localhost:8080/health"}, {"output": "200"}, agent="writer")
    assert check_extraction([OWN, other])[2]["commands_with_answered_requests"] == 0
    through_a_script = call("run_command", {"command": 'B=http://localhost:18088; curl -s -w "[%{http_code}]" "$B/api/orders/1"'},
                            {"output": '{"status":404} [404]'}, agent="s1")
    assert check_extraction([OWN, through_a_script])[2]["commands_with_answered_requests"] == 1


def test_req113_rule_does_not_count_a_probe_of_a_service_that_is_not_up():
    nothing_up = call("run_command", {"command": "curl -s -m 3 -o /dev/null -w '%{http_code}\\n' localhost:8080/api/auth/login"},
                      {"ok": True, "exit_code": 0, "output": "000\n/usr/bin/java\n"}, agent="s1")
    passed, problems, facts = check_extraction([OWN, nothing_up])
    assert not passed and facts["commands_with_answered_requests"] == 0


def test_req113_rule_does_not_count_what_an_agent_sent_before_it_took_the_skill():
    worker = session("w1", None)
    took = call("delegate", {"mode": "inline", "skill": "extract-factors"}, agent="w1")
    earlier = PROBE | {"agent_id": "w1"}
    assert check_extraction([worker, earlier, took])[2]["commands_with_answered_requests"] == 0
    assert check_extraction([worker, took, earlier])[2]["commands_with_answered_requests"] == 1


def test_req113_rule_reads_the_skill_taken_into_another_session():
    worker = session("w1", None)
    took = call("delegate", {"mode": "inline", "skill": "extract-factors", "task": "역추출"}, agent="w1")
    fix = call("write_file", {"path": "src/test/java/OrderApiTest.java"}, agent="w1")
    passed, problems, facts = check_extraction([worker, fix, took, PROBE | {"agent_id": "w1"}])
    assert passed and facts["by"] == "inline in another session" and not facts["started_by_main"]
    assert problems == []   # a session with other work may write tests: only the module's own session may not


def test_req113_rule_refuses_a_file_written_by_the_skills_own_session():
    wrote = call("write_file", {"path": "factors.md"}, agent="s1")
    problems = check_extraction([OWN, PROBE, wrote])[1]
    assert problems == ["the skill's own session wrote into the working folder: factors.md"]


def test_req113_rule_tells_a_report_that_was_not_sent_from_one_that_was():
    failed = call("notify", {"title": "[에러 코드 노출 요청] x", "body": "y"}, {"ok": False, "detail": "no PR given"}, agent="s1")
    passed, problems, facts = check_extraction([OWN, PROBE, failed])
    assert not passed and problems == ["the report was not sent: no PR given"] and facts["reports_sent"] == 0
    defect_note = call("notify", {"title": "[결함 의심] POST /orders", "body": "..."}, agent="s1")
    assert check_extraction([OWN, PROBE, defect_note])[2]["report_titles"] == []   # another kind of notification


def test_req113_rule_does_not_take_a_process_id_for_a_status():
    """Taken from real runs: `ps` and `pgrep` print three digits next to a curl that got nothing."""
    dead = call("run_command", {"command": "ps -o pid,stat,cmd -p 213; curl -s -m3 localhost:18099/actuator/health || echo down"},
                {"output": "213 Z [java] <defunct>\ndown\n"}, agent="s1")
    listed = call("run_command", {"command": "pgrep -x java; curl -s -m 3 localhost:18080/actuator/health; echo"},
                  {"output": "172\n\n"}, agent="s1")
    log = call("run_command", {"command": "java -jar app.jar --url=http://localhost:8080 & sleep 5; curl -s localhost:8080 >/dev/null; tail app.log"},
               {"output": "2026-12-23 INFO 569 --- [main] Started App in 4.2 seconds\n"}, agent="s1")
    for row in (dead, listed, log):
        assert check_extraction([OWN, row])[2]["commands_with_answered_requests"] == 0, row["args"]["command"]


def test_req113_rule_reads_the_ways_a_client_prints_a_status():
    bracket = call("run_command", {"command": "bash /tmp/probe.sh   # curl -s -w ' [%{http_code}]' http://localhost:8080/api/owners"},
                   {"output": 'owner-tel-9digits => {"timestamp":"..","status":500,"error":"Internal Server Error"} [500]'}, agent="s1")
    plain = call("run_command", {"command": "curl -s -o /dev/null -w '%{http_code}' -H 'Authorization: Bearer x' localhost:8080/api/vets"},
                 {"output": "/api/vets badtoken 403\n"}, agent="s1")
    head = call("run_command", {"command": "curl -si localhost:8080/api/orders/1 | head -1"}, {"output": "HTTP/1.1 404 \n"}, agent="s1")
    for row in (bracket, plain, head):
        assert check_extraction([OWN, row])[2]["commands_with_answered_requests"] == 1, row["args"]["command"]


def test_req113_rule_counts_a_script_that_only_shows_its_requests_in_the_output():
    """Taken from a real run: the function that sends the request is sourced, the command names no client."""
    sourced = call("run_command", {"command": ". /tmp/probe/lib.sh; r POST /api/orders '{\"userId\":\"u1\"}'"},
                   {"output": '[400] POST /api/orders {"userId":"u1"}\n[500] POST /api/transfers {}\n'}, agent="s1")
    assert check_extraction([OWN, sourced])[2]["commands_with_answered_requests"] == 1
    unrelated = call("run_command", {"command": "B=build; ls $B"}, {"output": "libs 200\n"}, agent="s1")
    assert check_extraction([OWN, unrelated])[2]["commands_with_answered_requests"] == 0


def test_req113_rule_keeps_each_agents_own_start_when_two_agents_used_the_module():
    worker = session("w1", None)
    before = PROBE | {"agent_id": "w1"}
    early_note = call("notify", {"title": "[에러 코드 노출 요청] 다른 일", "body": "..."}, agent="w1")
    took = call("delegate", {"mode": "inline", "skill": "extract-factors"}, agent="w1")
    passed, problems, facts = check_extraction([OWN, worker, before, early_note, took])
    assert facts["by"] == "own session and inline in another session"
    assert facts["commands_with_answered_requests"] == 0 and facts["reports_sent"] == 0   # both came before w1 took the module
    assert problems == ["no request was answered by a service for the session that extracted"]


def test_req113_rule_does_not_count_a_delegation_that_was_refused_or_another_kind_of_notice():
    refused = call("delegate", {"mode": "inline", "skill": "extract-factors"}, {"ok": False, "error": "unknown module"}, agent="w1")
    assert check_extraction([session("w1", None), refused]) == (False, ["the skill was not used"], {"used": False})
    wrong_code = call("notify", {"title": "[결함 의심] wrong error code returned", "body": "..."}, agent="s1")
    assert check_extraction([OWN, PROBE, wrong_code])[2]["report_titles"] == []


def test_req113_rule_survives_rows_that_are_not_what_it_expects(tmp_path):
    from tests.judgement.factors import rows_of

    odd = {"kind": "tool_call", "tool": "run_command", "agent_id": "s1", "args": "not a dict", "result": None}
    assert check_extraction([OWN, odd])[2]["commands_with_answered_requests"] == 0
    folder = tmp_path / "state" / "decisions"
    folder.mkdir(parents=True)
    (folder / "run.jsonl").write_text('{"kind": "session", "agent_id": "s1", "role_hint": "extract-factors"}\n[1, 2]\n{"kind": "tool_ca')
    assert rows_of(tmp_path) == [{"kind": "session", "agent_id": "s1", "role_hint": "extract-factors"}]


def test_req113_rule_takes_a_changed_working_folder_as_the_skills_when_no_one_else_worked():
    """A command can write where write_file was not called: the records do not show it, the working folder does."""
    assert check_extraction([session("main", "main", None), OWN, PROBE], changed=[])[0]
    passed, problems, _ = check_extraction([session("main", "main", None), OWN, PROBE], changed=["factors.md"])
    assert not passed
    assert problems == ["the working folder changed in a run where only the skill's session worked: factors.md"]
    writer = session("w1", "write-tests")   # another session worked too: the change cannot be laid at the module's door
    assert check_extraction([OWN, writer, PROBE], changed=["src/test/java/OrderApiTest.java"])[0]


def test_req113_rule_reads_records_made_when_a_skill_was_called_a_module():
    """The runs this rule was first applied to named the skill under "module" in the delegate call."""
    worker = session("w1", None)
    took = call("delegate", {"mode": "inline", "module": "extract-factors", "task": "역추출"}, agent="w1")
    passed, _, facts = check_extraction([worker, took, PROBE | {"agent_id": "w1"}])
    assert passed and facts["by"] == "inline in another session"
