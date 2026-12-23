"""Carries out the tools an agent calls, and enforces what the policy marks as forced.

Nothing here chooses an action or an order of actions.
"""
from __future__ import annotations

import os
import shlex
import stat
import uuid
from pathlib import Path

from harness import safe_fs
from harness.context import AgentRef, RunContext, build_sub_prompt
from harness.limits import check_limits, read_stop, write_stop, remaining_wall_seconds
from harness.modules import get_module, list_modules
from harness.notify.base import get_notifier
from harness.policy import Policy, load_policy, refuse_unsafe_mounts
from harness.records import RecordStore
from harness.runtime.base import SessionSpec
from harness.sandbox import Sandbox, run_on_host
from harness.tools.specs import SPEC_BY_NAME, role_of, tool_specs, validate_args

GIT_BASE = (
    "git", "-C", "/work",
    "-c", "safe.directory=/work",
    "-c", "core.hooksPath=/dev/null",
    "-c", "core.fsmonitor=false",
    "-c", "user.name=bbtg",
    "-c", "user.email=bbtg@localhost",
)
READ_LIMIT = 200_000
COMMIT_FILES_SHOWN = 200
LIST_LIMIT = 2000


class ToolExecutor:
    def __init__(self, ctx: RunContext, agent: AgentRef, runtime, notifier, records: RecordStore,
                 policy: Policy):
        self.ctx = ctx
        self.agent = agent
        self.runtime = runtime
        self.notifier = notifier
        self.records = records
        self.policy = policy
        self.sandbox = Sandbox(ctx.run_id, ctx.workdir, policy.image, policy.mounts)
        # where a judging or reading agent's commands run: it can look, it cannot change
        self.reading_sandbox = Sandbox(ctx.run_id, ctx.workdir, policy.image, read_only=True)
        self.role = role_of(policy, agent)

    def call(self, name: str, args: dict) -> dict:
        """Runs one tool. Always returns a dict with "ok"; never raises."""
        try:
            result = self._dispatch(name, args)
        except Exception as error:  # a tool failure is a result for the agent, not a crash
            result = {"ok": False, "error": f"{type(error).__name__}: {error}"}
        logged_args = args if isinstance(args, dict) else {"_raw": repr(args)}
        # Mask first, cut second: a cut that falls inside a secret would leave its head in the record.
        redact = self.records.redact
        self.records.append_tool_call(self.agent, str(name), _brief(redact(logged_args)), _brief(redact(result)))
        return result

    def _dispatch(self, name: str, args: dict) -> dict:
        problem = validate_args(name, args)
        if problem:
            return {"ok": False, "error": problem}
        reason = read_stop(self.ctx.state_dir) or check_limits(self.policy, self.records)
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
        return {"ok": False, "stopped": True, "error": f"run stopped: {reason}"}

    # --- delegation --------------------------------------------------------------

    def _tool_delegate(self, args: dict) -> dict:
        module = None
        if args.get("module"):
            module = get_module(self.ctx.project_root, args["module"])
            if module is None:
                names = ", ".join(m.name for m in list_modules(self.ctx.project_root))
                return {"ok": False, "error": f"no such module: {args['module']}. available: {names}"}
        if args["mode"] == "inline":
            if module is not None and module.own_session:
                return {"ok": False, "error": f"module {module.name} runs only in its own session: "
                                              "it cannot be taken into this one"}
            if self.role == "judge":
                return {"ok": False, "error": "the main agent does not carry out a module itself: "
                                              "hand it over with mode session"}
            if module is None:
                return {"ok": False, "error": "inline delegation needs a module"}
            return {"ok": True, "mode": "inline", "module": module.name, "body": module.body}
        if not args.get("task"):
            return {"ok": False, "error": "session delegation needs a task"}
        if module is not None and module.own_session and self.role == "work":
            # what such a module returns goes to the main agent, not through the session it judges
            return {"ok": False, "error": f"module {module.name} is handed out by the main agent only: "
                                          "return that it is needed"}
        child = AgentRef(uuid.uuid4().hex[:8], self.agent.agent_id, self.agent.depth + 1,
                         read_only=bool(module and module.read_only))
        reason = check_limits(self.policy, self.records, new_session_depth=child.depth)
        if reason:
            return self._stopped(reason)
        self.records.append_session(child, module.name if module else None, None)
        prompt = build_sub_prompt(self.ctx, self.policy, module.body if module else None,
                                  modules=[] if child.read_only else list_modules(self.ctx.project_root),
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
        if self.policy.module_exposure != "skill_tool":
            return {"ok": False, "error": "tool load_skill is not available"}
        module = get_module(self.ctx.project_root, args["name"])
        if module is None:
            names = ", ".join(m.name for m in list_modules(self.ctx.project_root))
            return {"ok": False, "error": f"no such skill: {args['name']}. available: {names}"}
        if module.own_session:
            return {"ok": False, "error": f"skill {module.name} runs only in its own session: "
                                          "hand it over with delegate, mode session"}
        return {"ok": True, "name": module.name, "body": module.body}

    # --- commit -------------------------------------------------------------------

    def _git(self, *args: str) -> tuple[int | None, str]:
        """Runs git inside the container, never on the host.

        The agent can write hooks and git configuration into the repository; on the host
        those would run outside the sandbox. Hooks are switched off as well.
        """
        command = " ".join(shlex.quote(part) for part in (*GIT_BASE, *args))
        done = self.sandbox.exec(command, 120)
        return done.exit_code, done.output

    def _working_folder_state(self) -> str | None:
        """A name for what a commit made now would hold: the working folder less what is ignored.

        Built in an index of its own, so the index the agent left is not touched.
        """
        git = " ".join(shlex.quote(part) for part in GIT_BASE)
        index = f"/run/.bbtg-state-{uuid.uuid4().hex[:8]}"
        done = self.sandbox.exec(
            f"export GIT_INDEX_FILE={index}; ({git} rev-parse -q --verify HEAD >/dev/null && {git} read-tree HEAD"
            f" || {git} read-tree --empty) && {git} add -A && {git} write-tree; code=$?; rm -f {index}; exit $code",
            300)
        return done.output.strip().splitlines()[-1] if done.exit_code == 0 and done.output.strip() else None

    def _changed_since(self, before: str | None) -> list[str]:
        """Paths the working folder gained, lost or changed since that state; empty when it cannot be told."""
        after = self._working_folder_state()
        if not before or not after or before == after:
            return []
        code, output = self._git("diff", "--name-only", before, after)
        return [line for line in output.splitlines() if line.strip()] if code == 0 else ["(unknown paths)"]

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
        noted = self.sandbox.exec(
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
            again = self.sandbox.exec(
                # check-ignore ends with 1 when nothing is ignored; only its own failure (128) counts
                f"{git} check-ignore --no-index -z --stdin < {taken_out} > {taken_out}.ignored; code=$?; "
                f"if [ $code -le 1 ]; then xargs -0 -r {git} rm --cached -q --ignore-unmatch -- "
                f"< {taken_out}.ignored; code=$?; fi; rm -f {taken_out} {taken_out}.ignored; exit $code",
                120)
            code, output = again.exit_code, again.output
        return code, output

    def _has_traces_folder(self) -> bool:
        try:
            return stat.S_ISDIR(os.lstat(Path(self.ctx.workdir) / ".bbtg").st_mode)
        except OSError:
            return False

    def _tool_request_commit(self, args: dict) -> dict:
        code, output = self._git("rev-parse", "--is-inside-work-tree")
        if code != 0:
            return {"ok": False, "error": f"the working folder is not a git repository: {output.strip()[:300]}"}
        verified = False
        if self.policy.final_check_enabled:
            before = self._working_folder_state() if self.role == "judge" else None
            done = self.sandbox.exec(args["verify_command"], self._within_wall_limit(1800))
            if done.exit_code != 0:
                return {"ok": True, "committed": False, "exit_code": done.exit_code,
                        "timed_out": done.timed_out, "output": done.output}
            if before is not None:
                changed = self._changed_since(before)
                if changed:
                    return {"ok": True, "committed": False, "verified": True,
                            "error": "the verify command changed what would be committed: "
                                     + ", ".join(changed[:20]) + ". The main agent does not change the "
                                     "working folder: have a session make the change, or name what the "
                                     "command leaves behind in an ignore rule, then ask again."}
            verified = True
        if not self.records.publish(self.ctx.workdir):
            return {"ok": False, "error": "could not place the run records under .bbtg/ "
                                          "(is .bbtg a symbolic link?)"}
        code, output = self._stage_working_folder()
        if code != 0:
            return {"ok": True, "committed": False, "verified": verified,
                    "error": f"git add failed: {output.strip()[-500:]}"}
        code, output = self._git("commit", "-m", args["message"])
        if code != 0:
            return {"ok": True, "committed": False, "verified": verified,
                    "error": f"git commit failed: {output.strip()[-500:]} "
                             "(the commit is built from the working folder and the ignore rules; "
                             "what was staged with git add is not used)"}
        _, sha = self._git("rev-parse", "HEAD")
        # Told back so that the agent sees what went in: a commit can hold the run's traces only,
        # when an ignore rule names everything else it meant to commit.
        _, listed = self._git("show", "--name-only", "--format=", "HEAD")
        files = [line for line in listed.splitlines() if line.strip()]
        return {"ok": True, "committed": True, "commit": sha.strip(), "verified": verified,
                "files": files[:COMMIT_FILES_SHOWN], "file_count": len(files),
                "files_outside_traces": sum(1 for path in files if not path.startswith(".bbtg/"))}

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


    # --- files -------------------------------------------------------------------

    def _tool_read_file(self, args: dict) -> dict:
        try:
            text = safe_fs.read_text(self.ctx.workdir, args["path"], READ_LIMIT + 1)
        except (FileNotFoundError, IsADirectoryError, NotADirectoryError):
            return {"ok": False, "error": f"no such file: {args['path']}"}
        return {"ok": True, "content": text[:READ_LIMIT], "truncated": len(text) > READ_LIMIT}

    def _tool_write_file(self, args: dict) -> dict:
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
            if not self.policy.host_commands:
                return {"ok": False, "error": "running commands on the host is not allowed by "
                                              "policy (execution.host_commands is false)"}
            done = run_on_host(command, self.ctx.workdir, self._within_wall_limit(timeout_s))
        else:
            done = self.sandbox.exec(command, self._within_wall_limit(timeout_s))
        return {"ok": True, "exit_code": done.exit_code, "output": done.output,
                "timed_out": done.timed_out, "truncated": done.truncated}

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
    policy = load_policy(ctx.policy_path)
    refuse_unsafe_mounts(policy, ctx)   # again here: this is the process that makes the container
    records = RecordStore(ctx.state_dir, ctx.run_id, policy.secret_values())
    return ToolExecutor(ctx, agent, runtime, notifier, records, policy)
