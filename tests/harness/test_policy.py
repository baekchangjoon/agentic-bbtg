from harness.policy import load_policy
from tests.harness.conftest import write_policy


def test_default_policy_is_minimal(project_root):
    policy = load_policy(project_root / "policy/policy.yaml")
    assert policy.action_mode("delete") == "execute"
    assert policy.action_mode("anything-unlisted") == "execute"
    assert policy.final_check_enabled is True and policy.host_commands is False
    assert policy.limits.max_cost is None and policy.limits.max_sessions is None
    assert policy.limits.max_delegate_depth is None and policy.limits.max_wall_minutes is None
    assert policy.format_rules == []


def test_unlisted_action_follows_default(project_root):
    write_policy(project_root, actions={"default": "notify_only", "delete": "execute"})
    policy = load_policy(project_root / "policy/policy.yaml")
    assert policy.action_mode("quarantine") == "notify_only"
    assert policy.action_mode("delete") == "execute"


def test_summary_names_what_is_enforced(project_root):
    summary = load_policy(project_root / "policy/policy.yaml").summary()
    assert "final_check" in summary and "host_commands" in summary and "delete" in summary
