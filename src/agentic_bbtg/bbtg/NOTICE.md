# bbtg: external dependency, not vendored

The orchestrator runs analysis scripts of **bbtg** (Black-Box Test Generator)
from a separate checkout named by the org policy key `bbtg.home`. bbtg is used
as an external dependency at a pinned version and is **not vendored**: no bbtg
source file, test, fixture or excerpt is part of this repository. This package
holds only the wrapper (`runner.py`), which knows each tool's entry script as a
path relative to the checkout.

- Pinned version: bbtg main **v1.1.6**, commit `83ea6fd` (2026-09-04). Set
  `bbtg.expected_version: "1.1.6"`; the wrapper reads the `version` field of
  the checkout's `.claude-plugin/plugin.json` and refuses another version
  (`bbtg.on_version_mismatch: fail`, the default) or runs with a warning in the
  run manifest (`warn`).
- bbtg's Python tools need `tree-sitter` and `tree-sitter-java` (see bbtg's
  `requirements.txt`) in the interpreter named by `bbtg.python` (default: the
  orchestrator's Python).
- bbtg carries its own license; see the checkout.

Tools run (entry scripts relative to `bbtg.home`):

| Tool | Script | Context item |
|---|---|---|
| dependency-map | `skills/dependency-map/cli.py` | yes |
| find-external-calls | `skills/find-external-calls/cli.py` | yes |
| inspect-stack | `skills/inspect-stack/cli.py` | yes (no `--generate-test-infra`) |
| inspect-auth | `skills/inspect-auth/cli.py` | yes |
| assess-coverage | `skills/assess-coverage/cli.py` | no (run result) |
| server-coverage | `skills/server-coverage/cli.py` | no (run result; builds and runs the module) |
| triage-ci-failures | `skills/triage-ci-failures/ci_failure_triage.py` | no (`analyze` only) |
| troubleshoot-failures | `skills/troubleshoot-failures/cli.py` | no (run result) |

`skills/common_lib` is the tools' shared library; it is not run directly.

To check a checkout: `AGENTIC_BBTG_BBTG_HOME=/path/to/bbtg pytest -m bbtg`.
