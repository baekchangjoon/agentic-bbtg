# bbtg: external dependency, not vendored

The orchestrator runs analysis scripts of **bbtg** (Black-Box Test Generator)
from a separate checkout named by the org policy key `bbtg.home`. bbtg is used
as an external dependency pinned by commit and is **not vendored**: no bbtg
source file, test, fixture or excerpt is part of this repository. This package
holds only the wrapper (`runner.py`), which knows each tool's entry script as a
path relative to the checkout and the option names it passes.

- Pinned: bbtg main **v1.1.6**, commit
  `83ea6fdb51934a6202084aeb660d92de8e0e9b56`. Set
  `bbtg.expected_commit` to that sha (checked with `git rev-parse HEAD`; a
  checkout with uncommitted changes is refused unless `bbtg.on_dirty: warn`)
  and `bbtg.expected_version: "1.1.6"` (secondary check of the checkout's
  `.claude-plugin/plugin.json` `version`). A mismatch is refused
  (`bbtg.on_version_mismatch: fail`, the default) or noted in the run manifest
  (`warn`).
- Install the checkout's Python requirements in the interpreter named by
  `bbtg.python` (default: the orchestrator's Python).
- bbtg carries its own license; see the checkout.

Tools run (entry scripts relative to `bbtg.home`):

| Tool | Script | Context item | Runs in |
|---|---|---|---|
| dependency-map | `skills/dependency-map/cli.py` | yes | read-only copy |
| find-external-calls | `skills/find-external-calls/cli.py` | yes | read-only copy |
| inspect-stack | `skills/inspect-stack/cli.py` | yes | read-only copy |
| inspect-auth | `skills/inspect-auth/cli.py` | yes | read-only copy |
| assess-coverage | `skills/assess-coverage/cli.py` | no (run result) | read-only copy |
| server-coverage | `skills/server-coverage/cli.py` | no (run result; builds and runs the module) | module |
| triage-ci-failures | `skills/triage-ci-failures/ci_failure_triage.py` | no (`analyze` only) | module |
| troubleshoot-failures | `skills/troubleshoot-failures/cli.py` | no (run result) | read-only copy |

`skills/common_lib` is the tools' shared library; it is not run directly.

To check a checkout: `AGENTIC_BBTG_BBTG_HOME=/path/to/bbtg pytest -m bbtg`
(the tests work on a temporary copy of the checkout).
