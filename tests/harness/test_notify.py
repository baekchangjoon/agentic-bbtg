import json

from harness.notify.base import get_notifier, register_channel
from harness.notify.github_comment import GithubCommentNotifier
from harness.policy import load_policy
from tests.harness.conftest import SpyNotifier, write_policy


def test_req012_github_comment_request(project_root):
    captured = []

    def transport(argv, stdin):
        captured.append((argv, stdin))
        return 0, ""

    notifier = GithubCommentNotifier({}, transport=transport)
    result = notifier.send("제목", "본문", {"pr": 7, "repo": "owner/repo", "run_id": "r1"})
    assert result.ok
    argv, stdin = captured[0]
    assert "repos/owner/repo/issues/7/comments" in " ".join(argv)
    body = json.loads(stdin)["body"]
    assert "제목" in body and "본문" in body


def test_req012_github_comment_without_pull_request_is_reported():
    called = []
    notifier = GithubCommentNotifier({}, transport=lambda argv, stdin: called.append(argv) or (0, ""))
    result = notifier.send("제목", "본문", {"pr": None, "repo": None})
    assert result.ok is False and "pull request" in result.detail and called == []


def test_req012_transport_failure_is_reported():
    notifier = GithubCommentNotifier({}, transport=lambda argv, stdin: (1, "HTTP 401"))
    result = notifier.send("t", "b", {"pr": 1, "repo": "o/r"})
    assert result.ok is False and "401" in result.detail


def test_req012_pluggable_channel(project_root):
    register_channel("test-channel", lambda options: SpyNotifier())
    write_policy(project_root, notify_channel="test-channel")
    assert isinstance(get_notifier(load_policy(project_root / "policy/policy.yaml")), SpyNotifier)
    assert isinstance(
        get_notifier(load_policy(project_root.parent / "project/policy/policy.yaml")), SpyNotifier
    )


def test_req012_default_policy_uses_github_comment(project_root):
    notifier = get_notifier(load_policy(project_root / "policy/policy.yaml"))
    assert isinstance(notifier, GithubCommentNotifier)


def test_notify_tool_uses_configured_channel(executor_with_policy):
    spy = SpyNotifier()
    executor = executor_with_policy(notifier=spy)
    out = executor.call("notify", {"title": "결함 보고", "body": "500 응답"})
    assert out["ok"] is True and spy.sent[0].title == "결함 보고" and spy.sent[0].body == "500 응답"


def test_file_channel_appends_notifications(project_root, tmp_path):
    target = tmp_path / "out" / "notifications.jsonl"
    path = project_root / "policy/policy.yaml"
    import yaml

    data = yaml.safe_load(path.read_text())
    data["notify"] = {"channel": "jsonl_file", "options": {"path": str(target)}}
    path.write_text(yaml.safe_dump(data, allow_unicode=True))
    notifier = get_notifier(load_policy(path))
    assert notifier.send("제목1", "본문1", {"run_id": "r1"}).ok
    assert notifier.send("제목2", "본문2", {"run_id": "r1"}).ok
    rows = [json.loads(line) for line in target.read_text().splitlines()]
    assert [row["title"] for row in rows] == ["제목1", "제목2"] and rows[0]["context"]["run_id"] == "r1"


def test_file_channel_without_path_is_reported():
    from harness.notify.jsonl_file import JsonlFileNotifier

    result = JsonlFileNotifier({}).send("t", "b", {})
    assert result.ok is False and "path" in result.detail


def test_req012_notify_tool_uses_the_channel_named_in_the_policy(make_ctx, fake_runtime, project_root, tmp_path):
    """Through the tool, not the notifier: the policy picks the channel and the trigger reaches it."""
    from harness.tools.executor import build_executor
    from harness.context import MAIN_AGENT

    target = tmp_path / "n.jsonl"
    write_policy(project_root, notify={"channel": "jsonl_file", "options": {"path": str(target)}})
    ctx = make_ctx()
    tools = build_executor(ctx, MAIN_AGENT, fake_runtime([]))
    out = tools.call("notify", {"title": "제목", "body": "본문"})
    assert out["ok"] is True
    row = json.loads(target.read_text().splitlines()[0])
    assert row["title"] == "제목" and row["context"]["run_id"] == ctx.run_id
    assert row["context"]["kind"] == ctx.trigger["kind"]
