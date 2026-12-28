"""Carries out the tools an agent calls, and enforces what the policy marks as forced.

Nothing here chooses an action or an order of actions.
"""
from __future__ import annotations

import base64
import os
import shlex
import stat
import tempfile
import uuid
from pathlib import Path

from harness import safe_fs
from harness.context import AgentRef, RunContext, build_sub_prompt
from harness.limits import check_limits, read_stop, write_stop, remaining_wall_seconds
from harness.skills import get_skill, list_skills
from harness.notify.base import get_notifier
from harness.placement import NoStartRecord, misplaced, read_start
from harness.policy import Policy, load_policy, refuse_unsafe_mounts, refuse_unsafe_stores
from harness.records import RecordStore
from harness.runtime.base import SessionSpec
from harness.sandbox import (GIT_BASE, ArchiveError, CommandResult, ListingError, Sandbox, host_copy_registry,
                             run_on_a_copy, run_on_a_host_copy, run_on_host)
from harness.context_store.commit_check import (OBJECT_ID, TOTAL_READ_LIMIT, TracesProblem, can_be_left_out,
                                                check_staged_traces, parse_cat_file_batch, shown_text,
                                                why_not_left_out)
from harness.context_store.limits import READ_LIMIT
from harness.context_store.paths import names_traces_folder
from harness.context_store.service import ContextService, record_view
from harness.tools.specs import SPEC_BY_NAME, role_of, tool_specs, validate_args
from harness.verify_command import COVERAGE_VARIABLE, changes_coverage_folder

COMMIT_FILES_SHOWN = 200
LIST_LIMIT = 2000
MISPLACED_SHOWN = 20

_GIT = " ".join(shlex.quote(part) for part in GIT_BASE)
# What a commit made now would add to the last one, in an index of its own: the index the agent left is neither read
# nor changed.
_LIST_NEW = f"""set -e; cd /work
export GIT_INDEX_FILE=/run/.bbtg-new-$$-$RANDOM
trap 'rm -f "$GIT_INDEX_FILE"' EXIT
if {_GIT} rev-parse -q --verify HEAD >/dev/null; then {_GIT} read-tree HEAD; else {_GIT} read-tree --empty; fi
{_GIT} ls-files -z --others --exclude-standard"""
# What the index adds to the last commit, a repository recorded as a submodule included.
_LIST_NEW_STAGED = f"""set -e; cd /work
if {_GIT} rev-parse -q --verify HEAD >/dev/null; then
  {_GIT} diff-index --cached --ignore-submodules=none --no-renames --diff-filter=A --name-only -z HEAD --
else
  {_GIT} ls-files -z --cached
fi"""
# The files of what is being merged. Nothing when no merge is in progress.
_LIST_MERGED = f"""set -e; cd /work
file=$({_GIT} rev-parse --git-path MERGE_HEAD)
if [ -f "$file" ] && [ ! -L "$file" ]; then
  if LC_ALL=C grep -qvxE '[0-9a-f]{{40}}|[0-9a-f]{{64}}' "$file"; then
    echo "MERGE_HEAD holds something other than commit ids" >&2; exit 1
  fi
  while read -r merged || [ -n "$merged" ]; do {_GIT} ls-tree -r -z --name-only "$merged"; done < "$file"
fi"""


class ToolExecutor:
    def __init__(self, ctx: RunContext, agent: AgentRef, runtime, notifier, records: RecordStore,
                 policy: Policy):
        self.ctx = ctx
        self.agent = agent
        self.runtime = runtime
        self.notifier = notifier
        self.records = records
        self.policy = policy
        self.cost_unit = getattr(runtime, "cost_unit", "usd")
        self.role = role_of(policy, agent)
        split = policy.main_role == "judge_only"
        # Where working sessions' commands run. With the roles split, nothing run there can commit.
        self.sandbox = Sandbox(ctx.run_id, ctx.workdir, policy.image, policy.mounts, git_read_only=split)
        # Where a judging or reading agent's commands run: it can look, it cannot change. Its own.
        self.reading_sandbox = Sandbox(ctx.run_id, ctx.workdir, policy.image, kind="read", owner=agent.agent_id)
        # Where the harness runs git. With the roles split it is apart from every agent's commands.
        self.git_sandbox = Sandbox(ctx.run_id, ctx.workdir, policy.image, kind="git") if split else self.sandbox
        # The context tools run here, on the host side, so a session without network still reaches the stores.
        self.context = ContextService(ctx, agent, policy, records, self._notify)

    def call(self, name: str, args: dict) -> dict:
        """Runs one tool. Always returns a dict with "ok"; never raises."""
        try:
            result = self._dispatch(name, args)
        except Exception as error:  # a tool failure is a result for the agent, not a crash
            result = {"ok": False, "error": f"{type(error).__name__}: {error}"}
        logged_args = args if isinstance(args, dict) else {"_raw": repr(args)}
        # Mask first, cut second: a cut that falls inside a secret would leave its head in the record.
        redact = self.records.redact
        if str(name).startswith("context_"):
            # bodies read or written are not kept: only where they are, their revision, length and hash
            args_view, result_view = record_view(str(name), redact(logged_args), redact(result), redact=redact)
            self.records.append_tool_call(self.agent, str(name), _brief(args_view), _brief(result_view))
        else:
            self.records.append_tool_call(self.agent, str(name), _brief(redact(logged_args)), _brief(redact(result)))
        return result

    def _dispatch(self, name: str, args: dict) -> dict:
        problem = validate_args(name, args)
        if problem:
            return {"ok": False, "error": problem}
        reason = read_stop(self.ctx.state_dir) or check_limits(
            self.policy, self.records, cost_unit=self.cost_unit)
        if reason:
            return self._stopped(reason)
        handler = getattr(self, f"_tool_{name}", None)
        if handler is None:
            return {"ok": False, "error": f"tool {name} is not available"}
        if name not in {spec.name for spec in tool_specs(self.policy, self.agent)}:
            return {"ok": False, "error": f"tool {name} is not available to this agent: {_WHY_NOT[self.role]}"}
        return handler(args)

    def _stopped(self, reason: str) -> dict:
        write_stop(self.ctx.state_dir, reason)
        recorded = read_stop(self.ctx.state_dir) or reason   # another session may have written first
        return {"ok": False, "stopped": True, "error": f"run stopped: {recorded}"}

    # --- delegation --------------------------------------------------------------

    def _tool_delegate(self, args: dict) -> dict:
        if "module" in args:
            # the name this argument had before; ignored, it would start a session without the skill
            return {"ok": False, "error": "the argument module is named skill now: pass skill"}
        skill = None
        if args.get("skill"):
            skill = get_skill(self.ctx.project_root, args["skill"])
            if skill is None:
                names = ", ".join(m.name for m in list_skills(self.ctx.project_root))
                return {"ok": False, "error": f"no such skill: {args['skill']}. available: {names}"}
        if args["mode"] == "inline":
            if skill is not None and skill.own_session:
                return {"ok": False, "error": f"skill {skill.name} runs only in its own session: "
                                              "it cannot be taken into this one"}
            if self.role == "judge":
                return {"ok": False, "error": "the main agent does not carry out a skill itself: "
                                              "hand it over with mode session"}
            if skill is None:
                return {"ok": False, "error": "inline delegation needs a skill"}
            return {"ok": True, "mode": "inline", "skill": skill.name, "body": skill.body}
        if not args.get("task"):
            return {"ok": False, "error": "session delegation needs a task"}
        if skill is not None and skill.own_session and self.role == "work":
            # what such a skill returns goes to the main agent, not through the session it judges
            return {"ok": False, "error": f"skill {skill.name} is handed out by the main agent only: "
                                          "return that it is needed"}
        child = AgentRef(uuid.uuid4().hex[:8], self.agent.agent_id, self.agent.depth + 1,
                         read_only=bool(skill and skill.read_only))
        reason = check_limits(self.policy, self.records, new_session_depth=child.depth, cost_unit=self.cost_unit)
        if reason:
            return self._stopped(reason)
        self.records.append_session(child, skill.name if skill else None, None)
        prompt = build_sub_prompt(self.ctx, self.policy, skill.body if skill else None,
                                  skills=[] if child.read_only else list_skills(self.ctx.project_root),
                                  read_only=child.read_only)
        spec = SessionSpec(prompt, self.ctx.workdir, child, self.ctx)
        try:
            result = self.runtime.start_session(spec).send(args["task"])
        except Exception as failure:
            self.records.append_session_end(child, None, "error")
            return {"ok": False, "agent_id": child.agent_id,
                    "error": f"delegated session failed: {type(failure).__name__}: {failure}"}
        self.records.append_session_end(child, result.usage.to_dict(), result.stop_reason)
        return {"ok": True, "mode": "session", "agent_id": child.agent_id,
                "final_text": result.final_text, "stop_reason": result.stop_reason}

    def _tool_load_skill(self, args: dict) -> dict:
        if self.policy.skill_exposure != "skill_tool":
            return {"ok": False, "error": "tool load_skill is not available"}
        skill = get_skill(self.ctx.project_root, args["name"])
        if skill is None:
            names = ", ".join(m.name for m in list_skills(self.ctx.project_root))
            return {"ok": False, "error": f"no such skill: {args['name']}. available: {names}"}
        if skill.own_session:
            return {"ok": False, "error": f"skill {skill.name} runs only in its own session: "
                                          "hand it over with delegate, mode session"}
        return {"ok": True, "name": skill.name, "body": skill.body}

    # --- commit -------------------------------------------------------------------

    def _git(self, *args: str) -> tuple[int | None, str]:
        """Runs git inside the container, never on the host.

        The agent can write hooks and git configuration into the repository; on the host
        those would run outside the sandbox. Hooks are switched off as well.
        """
        command = " ".join(shlex.quote(part) for part in (*GIT_BASE, *args))
        done = self.git_sandbox.exec(command, 120)
        return done.exit_code, done.output

    # Every .git below the top one, whatever its case: the host's file system may fold case, and
    # git inside the container would then open ".GIT" as ".git".
    _FIND_NESTED = "cd /work && find . -ipath ./.git -prune -o -iname .git -prune"

    def _nested_repositories(self) -> list[str] | None:
        """Folders inside the working folder that hold a .git of their own, submodules included.

        git reads such a repository's own settings when it looks at the working folder, and those
        can name programs to run. A submodule that HEAD records is no exception: where working
        sessions run, its .git can be replaced. None when it cannot be told.
        """
        # NUL-separated and wrapped in base64, so that no file name can pass for a separator
        done = self.git_sandbox.exec(f"set -o pipefail; {self._FIND_NESTED} -print0 2>/dev/null | base64 -w0", 120)
        if done.exit_code != 0 or done.truncated or done.timed_out:
            return None
        try:
            listed = base64.b64decode(done.output.strip(), validate=True).decode("utf-8", errors="strict")
        except (ValueError, UnicodeDecodeError):
            return None
        nested = []
        for entry in listed.split("\0"):
            if not entry:
                continue
            if not entry.startswith("./") or "/" not in entry[2:]:
                return None   # not a shape find gives for these: do not guess
            nested.append(entry[2:].rsplit("/", 1)[0])
        return sorted(nested)

    def _working_folder_state(self) -> str | None:
        """A name for what a commit made now would hold: the working folder less what is ignored.

        Built in an index of its own, so the index the agent left is not touched. None when it
        cannot be told; a caller that needs it refuses to go on. It is not told while the working
        folder holds a repository of its own.
        """
        if self._nested_repositories() != []:
            return None
        git = " ".join(shlex.quote(part) for part in GIT_BASE)
        index = f"/run/.bbtg-state-{uuid.uuid4().hex[:8]}"
        done = self.git_sandbox.exec(
            f"export GIT_INDEX_FILE={index}; ({git} rev-parse -q --verify HEAD >/dev/null && {git} read-tree HEAD"
            f" || {git} read-tree --empty) && {git} add -A && {git} write-tree; code=$?; rm -f {index}; exit $code",
            300)
        last = done.output.strip().splitlines()[-1].strip() if done.output.strip() else ""
        return last if done.exit_code == 0 and len(last) >= 40 and all(c in "0123456789abcdef" for c in last) else None

    def _paths_between(self, before: str, after: str) -> list[str]:
        """Every path that differs between two states. Renames are not folded into one name."""
        code, output = self._git("diff-tree", "--ignore-submodules=none", "-r", "--no-renames", "--name-only", "-z",
                                 before, after)
        return [path for path in output.split("\0") if path.strip()] if code == 0 else ["(unknown paths)"]

    def _put_back(self, state: str) -> bool:
        """Makes what would be committed equal to that state again. Ignored files are left alone.

        True only when the working folder was looked at again afterwards and is that state.
        """
        git = " ".join(shlex.quote(part) for part in GIT_BASE)
        for _ in range(3):   # something still running may write once more
            index = f"/run/.bbtg-back-{uuid.uuid4().hex[:8]}"
            # Repositories made inside the working folder first: git would not remove them, and
            # would not look past them. The state being put back was taken with none there (it is
            # not told otherwise), so every one found now appeared since.
            self.git_sandbox.exec(
                f"{self._FIND_NESTED} -exec rm -rf {{}} + ;"
                f" export GIT_INDEX_FILE={index}; {git} read-tree {shlex.quote(state)} && {git} checkout-index -a -f"
                f" && {git} clean -ffdq; rm -f {index}", 300)
            if self._working_folder_state() == state:
                return True
        return False

    def _commit_block(self) -> Path:
        return Path(self.ctx.state_dir) / "commit-blocked"

    def _verify_without_changing(self, command: str, where: str) -> tuple[dict | None, str | None]:
        """Runs the main agent's verify command where the work was done, and lets it change nothing.

        The command runs in the working container, or on the host when where is host (the policy
        allows host commands: checked before), where it can write. Whatever it changes of what would
        be committed is put back, on every outcome, and the commit is refused: otherwise the main
        agent could write files through this command, in this call or a later one.
        Returns (what to hand back when there is no commit, the verified state).
        """
        before = self._working_folder_state()
        if before is None:
            nested = self._nested_repositories()
            why = ("the working folder holds a repository of its own (" + ", ".join(nested[:10])
                   + "). With the roles split such a working folder cannot be committed. If a session made "
                     "it during this run, have a session remove its .git. If it is a submodule of the "
                     "target, leave it alone: this target needs agent.main_role judge_and_work") if nested else \
                  "could not tell the state of the working folder before the check"
            return ({"ok": True, "committed": False, "error": why + ". Nothing was committed."}, None)
        try:
            if where == "host":
                done = run_on_host(command, self.ctx.workdir, self._within_wall_limit(1800),
                                   env=self._host_environment())
            else:
                done = self.sandbox.exec(command, self._within_wall_limit(1800))
        except BaseException as failure:   # what the command changed before it broke is put back all the same
            changed = self._changed_since(before, CommandResult(None, "", False, False))
            if not isinstance(failure, Exception):
                raise
            return ({"ok": True, "committed": False,
                     "error": f"the verify command could not be run to its end: {type(failure).__name__}: "
                              f"{failure}. Nothing was committed."
                              + (" " + changed["error"] if changed else "")}, None)
        changed = self._changed_since(before, done)
        if changed is not None:
            return changed, None
        if done.exit_code != 0:
            return ({"ok": True, "committed": False, "exit_code": done.exit_code,
                     "timed_out": done.timed_out, "output": done.output}, None)
        return None, before

    def _changed_since(self, before: str, done) -> dict | None:
        """None when what would be committed is still that state; else it is put back and the refusal returned."""
        after = self._working_folder_state()
        if after == before:
            return None
        changed = self._paths_between(before, after) if after else ["(unknown paths)"]
        restored = self._put_back(before)
        if not restored:   # what the command left could ride on a later commit: no more commits
            self._commit_block().parent.mkdir(parents=True, exist_ok=True)
            self._commit_block().write_text("a verify command changed the working folder and it could "
                                            "not be put back\n", encoding="utf-8")
        return {"ok": True, "committed": False, "exit_code": done.exit_code, "timed_out": done.timed_out,
                "output": done.output,
                "error": "the verify command changed what would be committed: " + ", ".join(changed[:20])
                         + (". The change was undone." if restored else
                            ". The change could NOT be undone: this run commits nothing more.")
                         + " The main agent does not change the working folder: have a session make the "
                           "change, or name what the command leaves behind in an ignore rule, then ask again."}

    def _stage_working_folder(self) -> tuple[int | None, str]:
        """Builds the commit from the working folder as it is now, not from the index the agent left.

        A file staged before its ignore rule existed (git add -N, to show new files to a checker)
        would otherwise be committed. The index is read back from the last commit and the working
        folder is added again, so untracked files go in only when no ignore rule names them.
        read-tree is used, not reset: reset would also end a merge or cherry-pick in progress.
        One thing the agent did to the index is kept: a file it took out of the index (git rm
        --cached) that an ignore rule names stays out, which is how a committed build output is
        dropped from the repository while the file stays in the working folder.
        """
        git = " ".join(shlex.quote(part) for part in GIT_BASE)
        taken_out = f"/run/.bbtg-taken-out-{uuid.uuid4().hex[:8]}"
        noted = self.git_sandbox.exec(
            f"{git} diff --cached --name-only --diff-filter=D -z -- . ':(exclude).bbtg' > {taken_out}", 120)
        if noted.exit_code != 0:
            return noted.exit_code, noted.output
        code, output = self._git("rev-parse", "-q", "--verify", "HEAD")
        code, output = self._git("read-tree", "HEAD") if code == 0 else self._git("read-tree", "--empty")
        if code == 0:
            code, output = self._git("add", "-A")
        if code == 0 and self._has_traces_folder():   # the traces go in even when .bbtg is ignored
            code, output = self._git("add", "-f", "--", ".bbtg")
        if code == 0:
            again = self.git_sandbox.exec(
                # check-ignore ends with 1 when nothing is ignored; only its own failure (128) counts
                f"{git} check-ignore --no-index -z --stdin < {taken_out} > {taken_out}.ignored; code=$?; "
                f"if [ $code -le 1 ]; then xargs -0 -r {git} rm --cached -q --ignore-unmatch -- "
                f"< {taken_out}.ignored; code=$?; fi; rm -f {taken_out} {taken_out}.ignored; exit $code",
                120)
            code, output = again.exit_code, again.output
        return code, output

    def _unstage(self) -> None:
        """Leaves nothing staged after a refusal. There may be no commit yet."""
        code, _ = self._git("rev-parse", "-q", "--verify", "HEAD")
        self._git("read-tree", "HEAD") if code == 0 else self._git("read-tree", "--empty")

    def _keep_index(self) -> str | None:
        """Copies the index as it is now, out of the working folder, and returns where to. None when it could not be
        copied. With no index file nothing is there but a mark of that. The copy goes away with the container."""
        kept = f"/run/.bbtg-index-{uuid.uuid4().hex[:8]}"
        done = self.git_sandbox.exec(
            f"set -e; cd /work; file=$({_GIT} rev-parse --git-path index)\n"
            f'if [ -e "$file" ]; then cp -- "$file" {kept}; else : > {kept}.none; fi', 120)
        return kept if done.exit_code == 0 else None

    def _put_index_back(self, kept: str) -> bool:
        """Gives the index the bytes _keep_index copied, or removes it when there was none."""
        done = self.git_sandbox.exec(
            f"set -e; cd /work; file=$({_GIT} rev-parse --git-path index)\n"
            f'if [ -e {kept}.none ]; then rm -f -- "$file"; exit 0; fi\n'
            f"""trap 'rm -f -- "$file.bbtg"' EXIT\n"""
            f'cp -- {kept} "$file.bbtg"; mv -f -- "$file.bbtg" "$file"', 120)
        return done.exit_code == 0

    # --- the check of the traces before a commit (design 4.4) ---------------------------------------------------

    def _git_result(self, *args: str) -> CommandResult:
        """git in the container, with what exec tells of the run (cut output included). Its stderr is dropped, so
        that a warning cannot pass for a listed path."""
        command = " ".join(shlex.quote(part) for part in (*GIT_BASE, *args))
        return self.git_sandbox.exec(command + " 2>/dev/null", 120)

    def _git_output(self, args: tuple[str, ...], stdin: bytes | None = None) -> bytes:
        """The whole standard output of one git command, streamed off the container: not through exec, which cuts
        output, and not staged in a file there, where a process of the sandbox could change it before it is read.

        `stdin`, when given, is the command's input. Raises RuntimeError when the command fails or its output passes
        the cap: there is no partial answer.
        """
        limit = 2 * TOTAL_READ_LIMIT
        with tempfile.TemporaryFile() as out:
            code, over = self.git_sandbox.exec_stream([*GIT_BASE, *args], stdin=stdin, out=out, limit=limit,
                                                      timeout=300, env={"GIT_NO_REPLACE_OBJECTS": "1"})
            if code != 0 or over:
                raise RuntimeError("the output could not be taken out whole")
            out.seek(0)
            return out.read()

    def _read_output(self, *args: str) -> bytes | None:
        try:
            return self._git_output(args)
        except Exception:   # told as "could not be listed whole" by the check
            return None

    def _read_blobs(self, oids) -> dict[str, bytes]:
        """The raw bytes of those blobs (git cat-file --batch): no checkout, so no .gitattributes conversion."""
        wanted = [oid for oid in oids if OBJECT_ID.fullmatch(oid)]
        return parse_cat_file_batch(self._git_output(("cat-file", "--batch"), "".join(f"{oid}\n" for oid in wanted)
                                                     .encode("ascii")))

    def _check_traces(self) -> tuple[str | None, list[TracesProblem]]:
        return check_staged_traces(self._git_result, self._read_output, self._read_blobs, self.policy,
                                   self.ctx.run_id, self.records.published)

    def _shown(self, problems: list[TracesProblem]) -> list[dict]:
        """Problems as told back and recorded: masked first, then cut, so that no cut leaves part of a secret."""
        return [{"path": self.records.redact(shown_text(found.path))[:300],
                 "problem": self.records.redact(shown_text(found.problem))[:200]} for found in problems]

    def _leave_out(self, path: str) -> bool:
        """Takes one path out of the index only: back to HEAD's state, or out when HEAD does not hold it. The
        working folder is not touched."""
        if not can_be_left_out(path, self.ctx.run_id):   # the listing, the folder, or this run's own records
            return False
        spec = f":(literal){path}"
        has_head = self._git("rev-parse", "-q", "--verify", "HEAD")[0] == 0
        if has_head and self._git("cat-file", "-e", f"HEAD:{path}")[0] == 0:
            code, _ = self._git("reset", "-q", "HEAD", "--", spec)
        else:
            code, _ = self._git("rm", "--cached", "-r", "-q", "--ignore-unmatch", "--", spec)
        return code == 0

    # --- where new files may be (tests.dir) ---------------------------------------------------------------------

    def _location_refusal(self, staged: bool) -> dict | None:
        """The refusal when the commit would add files outside tests.dir, or when that cannot be told; else None.

        With staged, looks at the index as it was built for the commit. Without, at the working folder, and changes
        nothing; while that holds a repository of its own it is not looked at, and the look at the index decides.
        """
        nothing = {"ok": True, "committed": False}
        tests_dir = self.policy.tests_dir
        try:
            start = read_start(self.ctx.state_dir)
            if not staged and self._nested_repositories() != []:
                return None
            new_files = set(self.git_sandbox.paths(_LIST_NEW_STAGED if staged else _LIST_NEW))
            # A merge brings its files in, wherever they are. They do not make a folder a module.
            new_files.difference_update(self.git_sandbox.paths(_LIST_MERGED))
        except (NoStartRecord, ListingError) as failure:
            more = ("This run can commit nothing more: asking again gives the same answer."
                    if isinstance(failure, NoStartRecord) else "It may be asked again.")
            return {**nothing, "error": shown_text(f"could not tell whether the commit would add files outside "
                                                  f"{tests_dir} (tests.dir): {failure}. Nothing was committed. {more}")}
        found = misplaced(new_files, start, tests_dir)
        if not found:
            return None
        shown = [shown_text(path) for path in found[:MISPLACED_SHOWN]]
        more = f" and {len(found) - len(shown)} more" if len(found) > len(shown) else ""
        return {**nothing, "misplaced": shown, "misplaced_count": len(found), "tests_dir": tests_dir,
                "error": f"the commit would add files outside {tests_dir} (tests.dir): {', '.join(shown)}{more}. A new "
                         f"file goes under {tests_dir}/ of the repository or of a module that was there when the run "
                         "started; only .bbtg/ and .gitignore files are exempt. Nothing was committed."}

    def _clean_run(self, command: str, where: str) -> dict | None:
        """The verify command once more, on what is staged and nothing else. None when it passed.

        Where the check ran: a check in the container runs again in a new container, a check on the
        host in a new folder on the host.
        """
        nothing = {"ok": True, "committed": False, "verified": False}
        left = remaining_wall_seconds(self.policy, self.records)
        if left is not None and left < 60:
            return {**nothing, "error": "the time limit of the run left too little time for the second, clean "
                                        "run of the verify command. Nothing was committed."}
        code, staged = self._git("write-tree")
        tree = staged.strip().splitlines()[-1].strip() if code == 0 and staged.strip() else ""
        with tempfile.TemporaryFile() as archive:
            try:
                files = self.git_sandbox.archive(tree, archive, history=where == "host")
            except ArchiveError as error:
                return {**nothing, "error": f"what would be committed could not be laid out for the clean run: "
                                            f"{error}. Nothing was committed."}
            if where == "host":
                return self._clean_run_on_host(command, tree, archive, files)
            clean = run_on_a_copy(self.ctx.run_id, self.policy.image, archive, files, command,
                                  self._within_wall_limit(1800))
        if clean.exit_code == 0 and not clean.setup_failed:
            return None
        if clean.setup_failed:
            return {**nothing, "output": clean.output,
                    "error": "the clean copy of what would be committed could not be set up (this is not a "
                             "failure of the verify command). Nothing was committed."}
        return {**nothing, "exit_code": clean.exit_code, "timed_out": clean.timed_out, "output": clean.output,
                "error": "the verify command passed where the work was done but failed in a clean container "
                         "that holds only what would be committed: no attached cache or other folder of the "
                         "policy, no running service, no ignored build output, and a history of one commit. "
                         "Nothing was committed."}

    def _clean_run_on_host(self, command: str, tree: str, archive, files: int) -> dict | None:
        """The second run of a check that ran on the host: in a new folder on the host, then nothing moved.

        A host command can write to the working folder and its .git. With the roles split, a change
        to what would be committed is put back and refused, as for the first run. Whatever the role,
        the commit is made only if the index and HEAD are still what was laid out in the copy.
        """
        nothing = {"ok": True, "committed": False, "verified": False}
        _, head_before = self._git("rev-parse", "-q", "--verify", "HEAD")
        before = self._working_folder_state() if self.role == "judge" else None
        if self.role == "judge" and before is None:
            return {**nothing, "error": "could not tell the state of the working folder before the clean run. "
                                        "Nothing was committed."}
        try:
            clean = run_on_a_host_copy(archive, files, command, self._within_wall_limit(1800),
                                       keep_out=(self.ctx.workdir, self.ctx.project_root, self.ctx.state_dir),
                                       run_id=self.ctx.run_id, registry=host_copy_registry(self.ctx.state_dir),
                                       extra_env=self._host_settings(),
                                       without=self.policy.context.secret_env_names)
        except BaseException as failure:   # the copy run broke: a change it made is put back all the same
            changed = self._changed_since(before, CommandResult(None, "", False, False)) if before else None
            self._unstage()
            if not isinstance(failure, Exception):
                raise
            return {**nothing, "error": f"the clean run on the host could not be run to its end: "
                                        f"{type(failure).__name__}: {failure}. Nothing was committed."
                                        + (f" The clean copy on the host could not be removed "
                                           f"({failure.bbtg_left_behind})." if hasattr(failure, "bbtg_left_behind")
                                           else "")
                                        + (" " + changed["error"] if changed else "")}
        if before is not None:
            changed = self._changed_since(before, clean)
            if changed is not None:
                return {**changed, "verified": False}
        _, staged = self._git("write-tree")
        _, head_after = self._git("rev-parse", "-q", "--verify", "HEAD")
        if staged.strip() != tree or head_after.strip() != head_before.strip():
            moved = self._paths_between(tree, staged.strip()) if staged.strip() != tree else []
            return {**nothing, "error": "what would be committed changed while the verify command ran on the clean "
                                        "copy: " + (", ".join(moved[:20]) if moved else "HEAD moved")
                                        + ". Nothing was committed."}
        if clean.left_behind:
            return {**nothing, "error": f"the clean copy on the host could not be removed ({clean.left_behind}). "
                                        "Nothing was committed."}
        if clean.exit_code == 0 and not clean.setup_failed:
            return None
        if clean.setup_failed:
            return {**nothing, "output": clean.output,
                    "error": "the clean copy of what would be committed could not be set up on the host (this is "
                             "not a failure of the verify command). Nothing was committed."}
        return {**nothing, "exit_code": clean.exit_code, "timed_out": clean.timed_out, "output": clean.output,
                "error": "the verify command passed on the host where the work was done but failed on a clean copy "
                         "on the host that holds only what would be committed: no ignored or unstaged file of the "
                         "working folder, and a history of one commit. Unlike a clean container, the host's own "
                         "state (caches, running services) is still there. Nothing was committed."}

    def _has_traces_folder(self) -> bool:
        try:
            return stat.S_ISDIR(os.lstat(Path(self.ctx.workdir) / ".bbtg").st_mode)
        except OSError:
            return False

    def _tool_request_commit(self, args: dict) -> dict:
        where = args.get("where") or "container"
        if where == "host":
            refusal = self._host_refusal()
            if refusal:
                return refusal
        if changes_coverage_folder(args["verify_command"]):
            return {"ok": True, "committed": False,
                    "error": f"the verify command sets or removes {COVERAGE_VARIABLE}. The evaluation tool gives the "
                             "folder in that variable when it runs the committed command again, and finds no coverage "
                             "when the command changes it. Leave the assignment out of the command, also where it is only "
                             "printed or searched for; a script may use a folder of "
                             f"its own when the variable is not given (${{{COVERAGE_VARIABLE}:-...}}). "
                             "Nothing was committed."}
        code, output = self._git("rev-parse", "--is-inside-work-tree")
        if code != 0:
            return {"ok": False, "error": f"the working folder is not a git repository: {output.strip()[:300]}"}
        if self._commit_block().exists():
            return {"ok": True, "committed": False,
                    "error": "this run commits nothing more: " + self._commit_block().read_text(encoding="utf-8").strip()}
        refusal = self._location_refusal(staged=False)   # before a verify command that may take long
        if refusal is not None:
            return refusal
        verified, expected = False, None
        if self.role == "judge":
            if self.policy.final_check_enabled:
                refusal, expected = self._verify_without_changing(args["verify_command"], where)
                if refusal is not None:
                    return refusal
                verified = True
        elif self.policy.final_check_enabled:
            check = self._run(args["verify_command"], 1800, where)
            if check["exit_code"] != 0:
                return {"ok": True, "committed": False, "exit_code": check["exit_code"],
                        "timed_out": check["timed_out"], "output": check["output"]}
            verified = True
        if not self.records.publish(self.ctx.workdir):
            return {"ok": False, "error": "could not place the run records under .bbtg/ "
                                          "(is .bbtg a symbolic link?)"}
        kept = self._keep_index()
        if kept is None:
            return {"ok": True, "committed": False, "verified": verified,
                    "error": "the index could not be copied before the commit was built. Nothing was committed."}
        code, output = self._stage_working_folder()
        if code != 0:
            return {"ok": True, "committed": False, "verified": verified,
                    "error": f"git add failed: {output.strip()[-500:]}"}
        try:   # again: the verify command may have made files, and the first look may have been passed over
            refusal = self._location_refusal(staged=True)
        except BaseException:
            if not self._put_index_back(kept):
                self._unstage()
            raise
        if refusal is not None:
            # Not to HEAD: that would lose which files were taken out with git rm --cached, and asked again, a
            # dropped build output would be committed.
            if not self._put_index_back(kept):
                self._unstage()
                refusal["error"] += (" The index could not be put back as it was: take out again (git rm --cached) "
                                     "what is to be dropped from the repository.")
            return refusal
        # What a shell left under .bbtg/ is checked in the tree about to be committed; that tree is committed.
        try:
            checked, problems = self._check_traces()
            left_out: list[dict] = []
            not_left_out: list[dict] = []
            if problems and checked is not None and self.policy.context.on_invalid_traces == "leave_out":
                for found in problems:
                    reason = why_not_left_out(found.path, self.ctx.run_id)
                    if reason is None and not self._leave_out(found.path):
                        reason = "git could not take it out of the index"
                    if reason is not None:
                        not_left_out.append({"path": self.records.redact(shown_text(found.path))[:300],
                                             "reason": reason})
                if not not_left_out:
                    left_out = self._shown(problems)
                    left_paths = [found.path for found in problems]
                    checked, problems = self._check_traces()   # what is left must pass now
        except BaseException:
            self._unstage()
            raise
        if not_left_out:
            self._unstage()
            named = "; ".join(f"{entry['path']} ({entry['reason']})" for entry in not_left_out[:20])
            return {"ok": True, "committed": False, "verified": verified, "traces_problems": self._shown(problems),
                    "not_left_out": not_left_out,
                    "error": "what was left under .bbtg/ does not keep the agreed format, and on_invalid_traces is "
                             f"leave_out, but these could not be left out of the commit: {named}. "
                             "Nothing was committed."}
        if checked is None or problems:
            self._unstage()
            return {"ok": True, "committed": False, "verified": verified, "traces_problems": self._shown(problems),
                    "error": "what was left under .bbtg/ does not keep the agreed format; nothing was committed"
                    if problems else "what was left under .bbtg/ could not be checked; nothing was committed"}
        if expected is not None:
            # What is about to be committed must be what was verified, plus the run's own traces.
            # A process the check left running could have written in between.
            code, staged = self._git("write-tree")
            # the only paths the harness itself put there: this run's two record files
            own = {f".bbtg/{path.parent.name}/{path.name}" for path in (self.records.decisions_path,
                                                                        self.records.run_path)}
            if left_out:   # taken out of the commit on purpose: they differ from the working folder
                own |= set(left_paths)
            moved = [path for path in self._paths_between(expected, staged.strip())
                     if path not in own and not any(path.startswith(f"{gone}/") for gone in own)] \
                if code == 0 else ["(unknown paths)"]
            if moved:
                self._unstage()
                return {"ok": True, "committed": False, "verified": True,
                        "error": "the working folder changed after the check: " + ", ".join(moved[:20])
                                 + ". Nothing was committed."}
        if not verified:
            clean_run = {"ran": False, "where": None, "result": None, "reason": "no final check"}
        elif not self.policy.final_check_clean_run:
            clean_run = {"ran": False, "where": None, "result": None, "reason": "switched off"}
        else:
            # Once more where nothing is left over from the work: only what is about to be committed. In a
            # container also no attached cache and no running service. A check that passes only with those
            # is refused.
            refusal = self._clean_run(args["verify_command"], where)
            if refusal is not None:
                self._unstage()
                return refusal
            clean_run = {"ran": True, "where": where, "result": "passed"}
        code, now = self._git("write-tree")
        if code != 0 or now.strip().splitlines()[-1:] != [checked]:
            self._unstage()
            return {"ok": True, "committed": False, "verified": verified,
                    "error": "what would be committed changed after it was checked (something in the working "
                             "folder was still changing); nothing was committed."}
        code, output = self._git("commit", "-m", args["message"])
        if code != 0:
            return {"ok": True, "committed": False, "verified": verified,
                    "error": f"git commit failed: {output.strip()[-500:]} "
                             "(the commit is built from the working folder and the ignore rules; "
                             "what was staged with git add is not used)"}
        code, sha = self._git("rev-parse", "HEAD")
        if code != 0:
            return {"ok": True, "committed": True, "verified": verified, "commit": None,
                    "warning": "the commit was made but its id could not be read: "
                               f"{sha.strip()[-300:]}"}
        warning = None
        try:
            self.records.append_commit(self.agent, args["verify_command"], where, sha.strip(), verified, clean_run,
                                       traces_left_out=left_out or None)
        except Exception as failure:  # the commit exists; a failed note must not look like a failed commit
            warning = f"the commit was made but its record could not be written: {type(failure).__name__}: {failure}"
        # Told back so that the agent sees what went in: a commit can hold the run's traces only,
        # when an ignore rule names everything else it meant to commit.
        result = {"ok": True, "committed": True, "commit": sha.strip(), "verified": verified,
                  **self._committed_files(sha.strip())}
        if left_out:
            result["traces_left_out"] = left_out
        if warning:
            result["warning"] = warning
        return result

    def _committed_files(self, sha: str) -> dict:
        """The files of that commit as told back: files (the first COMMIT_FILES_SHOWN), file_count,
        files_outside_traces, and file_list_incomplete when only a cut list could be read.

        Streamed whole: through exec the list is cut at OUTPUT_LIMIT characters (about 870 paths), and the count with
        it. If it cannot be streamed, the cut list is told as such. Either way each name is shown with shown_text.
        """
        whole = self._read_output("show", "--name-only", "--format=", "-z", sha)
        if whole is not None:
            names = [path for path in whole.decode("utf-8", errors="surrogateescape").split("\0") if path.strip()]
        else:
            _, listed = self._git("show", "--name-only", "--format=", sha)
            names = [line for line in listed.splitlines() if line.strip()]
        files = [shown_text(path) for path in names]
        listed_files = {"files": files[:COMMIT_FILES_SHOWN], "file_count": len(files),
                        "files_outside_traces": sum(1 for path in files if not path.startswith(".bbtg/"))}
        if whole is None:
            listed_files["file_list_incomplete"] = True
        return listed_files

    # --- irreversible actions and notifications ----------------------------------

    def _notify(self, title: str, body: str) -> tuple[bool, str]:
        try:
            notifier = self.notifier or get_notifier(self.policy)
            context = {**(self.ctx.trigger or {}), "run_id": self.ctx.run_id}
            result = notifier.send(self.records.redact(title), self.records.redact(body), context)
            return result.ok, self.records.redact(result.detail)
        except Exception as failure:  # a failed notification must not change what is permitted
            return False, self.records.redact(f"{type(failure).__name__}: {failure}")

    def _tool_request_action(self, args: dict) -> dict:
        if self.policy.action_mode(args["kind"]) == "execute":
            return {"ok": True, "permitted": True}
        title = f"[알림만] {args['kind']} 행위를 실행하지 않고 알립니다"
        body = f"- 행위: {args['kind']}\n- 대상: {args['target']}\n- 이유: {args['reason']}"
        notified, detail = self._notify(title, body)
        return {"ok": True, "permitted": False, "notified": notified, "detail": detail}

    def _tool_notify(self, args: dict) -> dict:
        ok, detail = self._notify(args["title"], args["body"])
        return {"ok": ok, "detail": detail}

    # --- records -----------------------------------------------------------------

    def _tool_record_decision(self, args: dict) -> dict:
        allowed = SPEC_BY_NAME["record_decision"].input_schema["properties"]
        fields = {key: value for key, value in args.items() if key in allowed}
        decision_id = self.records.append_decision(self.agent, fields)
        return {"ok": True, "decision_id": decision_id}

    # --- context stores ----------------------------------------------------------

    def _tool_context_stores(self, args: dict) -> dict:
        return self.context.stores()

    def _tool_context_list(self, args: dict) -> dict:
        return self.context.list(args["store"], args.get("query"), args.get("cursor"))

    def _tool_context_read(self, args: dict) -> dict:
        return self.context.read(args["store"], args["id"])

    def _tool_context_write(self, args: dict) -> dict:
        return self.context.write(args["store"], args["kind"], args.get("id"), args["data"], args.get("based_on"))


    # --- files -------------------------------------------------------------------

    def _tool_read_file(self, args: dict) -> dict:
        try:
            text = safe_fs.read_text(self.ctx.workdir, args["path"], READ_LIMIT + 1)
        except (FileNotFoundError, IsADirectoryError, NotADirectoryError):
            return {"ok": False, "error": f"no such file: {args['path']}"}
        return {"ok": True, "content": text[:READ_LIMIT], "truncated": len(text) > READ_LIMIT}

    def _tool_write_file(self, args: dict) -> dict:
        if safe_fs.names_git_folder(args["path"]):
            # the repository's own data is changed by request_commit only, whatever the tool
            return {"ok": False, "error": "write_file does not write inside a .git folder"}
        safe_fs.split(args["path"])   # an absolute path or a ".." node is refused as outside, as the write would
        if names_traces_folder(args["path"]):
            # what is kept there has an agreed format, checked by context_write
            return {"ok": False, "error": "write_file does not write under .bbtg/: use context_write"}
        safe_fs.write_text(self.ctx.workdir, args["path"], args["content"])
        return {"ok": True, "path": args["path"], "bytes": len(args["content"].encode("utf-8"))}

    def _tool_list_files(self, args: dict) -> dict:
        pattern = args.get("pattern") or "*"
        if ".." in Path(pattern).parts or Path(pattern).is_absolute():
            raise PermissionError(f"pattern is outside the working folder: {pattern}")
        try:
            safe_fs.check_dir(self.ctx.workdir, args["path"])
        except (FileNotFoundError, NotADirectoryError):
            return {"ok": False, "error": f"no such folder: {args['path']}"}
        root = self.ctx.workdir.resolve()
        found = []
        for item in sorted((root / args["path"]).glob(pattern)):
            relative = item.relative_to(root)
            real = item.resolve()
            if ".git" in relative.parts or (real != root and root not in real.parents):
                continue
            found.append(str(relative) + ("/" if item.is_dir() else ""))
        return {"ok": True, "files": found[:LIST_LIMIT], "truncated": len(found) > LIST_LIMIT}

    # --- commands ----------------------------------------------------------------

    def _run(self, command: str, timeout_s: int, where: str) -> dict:
        if self.role in ("judge", "read"):
            if where == "host":
                return {"ok": False, "error": "this agent does not run commands on the host: it only reads"}
            done = self.reading_sandbox.exec(command, self._within_wall_limit(timeout_s))
            return {"ok": True, "exit_code": done.exit_code, "output": done.output,
                    "timed_out": done.timed_out, "truncated": done.truncated}
        if where == "host":
            refusal = self._host_refusal()
            if refusal:
                return refusal
            done = run_on_host(command, self.ctx.workdir, self._within_wall_limit(timeout_s),
                               env=self._host_environment())
        else:
            done = self.sandbox.exec(command, self._within_wall_limit(timeout_s))
        return {"ok": True, "exit_code": done.exit_code, "output": done.output,
                "timed_out": done.timed_out, "truncated": done.truncated}

    def _host_refusal(self) -> dict | None:
        """The answer to a request to run something on the host, or None when the policy allows it."""
        if self.policy.host_commands:
            return None
        return {"ok": False, "error": "running commands on the host is not allowed by "
                                      "policy (execution.host_commands is false)"}

    def _host_settings(self) -> dict[str, str]:
        """What a command the harness runs on the host for this run gets in its environment on top of the harness's
        own: the policy's sandbox image, which bbtg-eval on the host reads from BBTG_SANDBOX_IMAGE (it wins over a
        value in the harness's own environment)."""
        return {"BBTG_SANDBOX_IMAGE": self.policy.image}

    def _host_environment(self) -> dict[str, str]:
        """The harness's own environment without the tokens and accounts of the stores: what they open is for the
        store's adapter only. A name the policy lists in secrets.env_names alone stays, as a build may need it."""
        kept_out = self.policy.context.secret_env_names
        return {**{name: value for name, value in os.environ.items() if name not in kept_out}, **self._host_settings()}

    def _within_wall_limit(self, timeout_s: int) -> int:
        """A single command may not run past the wall-clock limit of the run."""
        left = remaining_wall_seconds(self.policy, self.records)
        return timeout_s if left is None else max(1, min(timeout_s, int(left)))

    def _tool_run_command(self, args: dict) -> dict:
        return self._run(args["command"], args.get("timeout_s") or 600, args.get("where") or "container")


def _brief(result: dict, limit: int = 2000) -> dict:
    """Keeps tool-call records small: long strings are cut, with their length noted."""
    brief = {}
    for key, value in result.items():
        if isinstance(value, str) and len(value) > limit:
            brief[key] = value[:limit] + f"... [{len(value)} chars]"
        else:
            brief[key] = value
    return brief


_WHY_NOT = {
    "judge": "the main agent decides what to do and hands the work to a session (delegate, mode session)",
    "work": "only the main agent asks for a commit or for an irreversible action: return what you found",
    "read": "this session only reads: return what you found",
    "all": "",
}


def build_executor(ctx: RunContext, agent: AgentRef, runtime, notifier=None) -> ToolExecutor:
    policy = load_policy(ctx.policy_path, ctx)
    refuse_unsafe_mounts(policy, ctx)   # again here: this is the process that makes the container
    refuse_unsafe_stores(policy, ctx)
    records = RecordStore(ctx.state_dir, ctx.run_id, policy.secret_values())
    return ToolExecutor(ctx, agent, runtime, notifier, records, policy)
