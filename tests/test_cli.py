"""CLI skeleton tests (Task 1)."""

import subprocess
import sys

import pytest

import agentic_bbtg
from agentic_bbtg.cli import main

SUBCOMMANDS = ["validate-config", "records", "ledger", "context"]


def test_version_prints_package_version(capsys):
    code = main(["--version"])
    out = capsys.readouterr().out
    assert code == 0
    assert agentic_bbtg.__version__ in out
    assert out.strip() == f"agentic-bbtg {agentic_bbtg.__version__}"


def test_unknown_subcommand_exits_2(capsys):
    code = main(["no-such-command"])
    err = capsys.readouterr().err
    assert code == 2
    assert "no-such-command" in err


def test_missing_subcommand_exits_2(capsys):
    code = main([])
    assert code == 2
    assert "usage" in capsys.readouterr().err.lower()


@pytest.mark.parametrize("name", SUBCOMMANDS)
def test_subcommand_not_implemented_exits_3(name, capsys):
    code = main([name])
    captured = capsys.readouterr()
    assert code == 3
    assert "not implemented yet" in captured.err
    assert name in captured.err
    assert captured.out == ""


def test_python_m_entry_point():
    proc = subprocess.run(
        [sys.executable, "-m", "agentic_bbtg", "--version"],
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0
    assert agentic_bbtg.__version__ in proc.stdout


def test_run_without_arguments_is_a_usage_error(capsys):
    assert main(["run"]) == 2
    assert "missing" in capsys.readouterr().err
