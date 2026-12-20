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


def test_outgoing_notifications_have_secrets_masked(executor_with_policy, monkeypatch):
    monkeypatch.setenv("FAKE_TOKEN", "s3cr3t-value")
    spy = SpyNotifier()
    executor = executor_with_policy(
        notifier=spy, secrets={"env_names": ["FAKE_TOKEN"]},
        actions={"default": "execute", "delete": "notify_only"},
    )
    executor.call("notify", {"title": "s3cr3t-value in title", "body": "body s3cr3t-value"})
    executor.call("request_action", {"kind": "delete", "target": "s3cr3t-value", "reason": "s3cr3t-value"})
    assert len(spy.sent) == 2
    for sent in spy.sent:
        assert "s3cr3t-value" not in sent.title and "s3cr3t-value" not in sent.body
    assert spy.sent[0].body == "body ***"
