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


@pytest.mark.parametrize("layout", ["workdir_is_project", "policy_inside_workdir", "workdir_above_project"])
def test_cli_refuses_a_workdir_the_agent_could_use_to_reach_the_harness(layout, project_root, tmp_path):
    """The agent can write anywhere in the working folder: policy, code and run state must lie outside."""
    if layout == "workdir_is_project":
        argv = ["--workdir", str(project_root), "--project-root", str(project_root)]
    elif layout == "policy_inside_workdir":
        target = tmp_path / "target"
        target.mkdir()
        (target / "policy.yaml").write_text((project_root / "policy/policy.yaml").read_text())
        argv = ["--workdir", str(target), "--project-root", str(project_root),
                "--policy", str(target / "policy.yaml")]
    else:
        argv = ["--workdir", str(project_root.parent), "--project-root", str(project_root)]
    with pytest.raises(ValueError, match="outside the working folder"):
        build_context(parse_args(["run", *argv, "--request", "x"]))


def test_cli_allows_a_workdir_below_the_project(project_root):
    inside = project_root / "copies" / "target"
    inside.mkdir(parents=True)
    ctx = build_context(parse_args(["run", "--workdir", str(inside), "--project-root", str(project_root),
                                    "--request", "x"]))
    assert ctx.workdir == inside.resolve()


def test_cli_refuses_a_workdir_that_holds_the_harness_code(project_root):
    """--project-root may point elsewhere; the code the harness runs from must still lie outside."""
    import harness

    code_root = __import__("pathlib").Path(harness.__file__).resolve().parents[1]
    with pytest.raises(ValueError, match="harness code"):
        build_context(parse_args(["run", "--workdir", str(code_root), "--project-root", str(project_root),
                                  "--request", "x"]))


def test_req049_cli_reports_a_refused_mount_in_one_line(workdir, project_root, tmp_path, capsys, monkeypatch):
    """Same shape as a refused working folder: one line on stderr, exit code 2, no traceback."""
    from harness import cli
    from tests.harness.conftest import write_policy

    write_policy(project_root, mounts=[{"host": str(project_root / "policy"), "container": "/cache"}])
    monkeypatch.setattr(cli, "make_runtime", lambda name, model: object())
    code = cli.main(["run", "--workdir", str(workdir), "--request", "r", "--project-root", str(project_root)])
    assert code == 2
    assert capsys.readouterr().err.startswith("bbtg: ")
