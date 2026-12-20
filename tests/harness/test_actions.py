from tests.harness.conftest import SpyNotifier


def test_req010_execute_permits_without_notification(executor_with_policy):
    spy = SpyNotifier()
    executor = executor_with_policy(notifier=spy, actions={"default": "execute", "delete": "execute"})
    out = executor.call("request_action", {"kind": "delete", "target": "t", "reason": "r"})
    assert out == {"ok": True, "permitted": True}
    assert spy.sent == []


def test_req010_unlisted_action_follows_default(executor_with_policy):
    spy = SpyNotifier()
    executor = executor_with_policy(notifier=spy, actions={"default": "notify_only"})
    out = executor.call("request_action", {"kind": "unlisted-kind", "target": "t", "reason": "r"})
    assert out["permitted"] is False and len(spy.sent) == 1


def test_req011_notify_only_sends_and_denies(executor_with_policy):
    spy = SpyNotifier()
    executor = executor_with_policy(
        notifier=spy, actions={"default": "execute", "delete": "notify_only"}
    )
    out = executor.call(
        "request_action", {"kind": "delete", "target": "FooIT.java", "reason": "엔드포인트가 없어짐"}
    )
    assert out["ok"] is True and out["permitted"] is False and out["notified"] is True
    assert "delete" in spy.sent[0].title
    assert "FooIT.java" in spy.sent[0].body and "엔드포인트가 없어짐" in spy.sent[0].body
    assert spy.sent[0].context["run_id"] == executor.ctx.run_id


def test_notify_failure_still_denies(executor_with_policy):
    executor = executor_with_policy(notifier=SpyNotifier(ok=False), actions={"default": "notify_only"})
    out = executor.call("request_action", {"kind": "delete", "target": "t", "reason": "r"})
    assert out["permitted"] is False and out["notified"] is False and out["detail"]
