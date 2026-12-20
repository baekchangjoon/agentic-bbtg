import pytest

from harness.cli import build_context, parse_args


def test_cli_builds_context_with_request_file_verbatim(workdir, project_root, tmp_path):
    request_file = tmp_path / "request.txt"
    request_file.write_text("  첫 줄\n둘째 줄  \n")
    args = parse_args(
        ["run", "--workdir", str(workdir), "--request-file", str(request_file),
         "--trigger", "pr", "--base", "aaa", "--head", "bbb", "--pr", "12", "--repo", "o/r",
         "--project-root", str(project_root)]
    )
    ctx = build_context(args)
    assert ctx.request == "  첫 줄\n둘째 줄  \n"
    assert ctx.trigger == {"kind": "pr", "base": "aaa", "head": "bbb", "pr": 12, "repo": "o/r"}
    assert ctx.workdir == workdir.resolve() and ctx.policy_path == project_root / "policy/policy.yaml"
    assert ctx.run_id and ctx.runtime_name
    assert ctx.state_dir.name == ctx.run_id and workdir.resolve() not in ctx.state_dir.parents


def test_cli_requires_a_request(workdir):
    with pytest.raises(SystemExit):
        parse_args(["run", "--workdir", str(workdir)])
