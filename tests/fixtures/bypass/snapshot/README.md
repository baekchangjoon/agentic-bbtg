# Snapshot bypass fixtures (Task 16)

Each `*.json` file describes a repository tree, not real files: the test
(`tests/test_snapshot.py`) builds it with `git mktree` in a temporary repository,
so no agent config, symlink or `.git` entry here can affect tools that run in
this checkout. Then it calls `build_snapshot` and checks the result.

Fields:

- `entries`: tree entries. `{"path", "blob"}` is a file with that text,
  `{"path", "symlink"}` a symbolic link to that target, `{"path", "gitlink"}` a
  submodule pinned at that commit id (the object need not exist).
- `include_globs`: passed to `build_snapshot` (default `["**"]`).
- `repo_config`: `git config` pairs set in the temporary repository before the
  snapshot (for example a smudge filter that must never run); `{marker}` is
  replaced by a file path that must still not exist afterwards.
- `present`: path → exact text the snapshot must hold.
- `removed`: `{"path", "reason"}` entries the returned manifest must list (the
  manifest may list more, but every one listed here must be there and absent
  from the snapshot).
- `absent`: paths that must not exist in the snapshot (checked with `lstat`).
