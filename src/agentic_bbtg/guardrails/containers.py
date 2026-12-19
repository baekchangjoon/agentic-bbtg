"""Per-run containers, egress allow list and sidecar daemon (spec '가드레일 다섯 겹' 1, 2).

Plans are pure: :class:`ContainerPlan` builds docker CLI argument lists and
writes nothing; :func:`run` carries a plan out and :func:`teardown` removes a
run's resources, both through a small runner (``runner(argv, timeout)``) that
tests replace with a fake. Every argument list is checked again before it is
returned (:func:`_check_argv`), so a later edit cannot quietly add the host
socket, ``--privileged`` or a host namespace.

Names. Every resource is ``agentic-bbtg-<key>-<part>``, where ``<key>`` is
:func:`docker_key` of the run id (the run id itself when it is already DNS-safe,
otherwise a lower-cased form plus a hash of the exact id, so two run ids never
share names). Every container, network and volume carries the labels
``agentic-bbtg.run=<exact run id>`` and ``agentic-bbtg.role=<role>``;
:func:`teardown` removes only what carries this run's label, never anything
found by name.

Networks of a run:

- ``-agent``: ``--internal``. The agent container and, when the allow list is
  not empty, the agent's egress proxy.
- ``-test``: ``--internal``. The build container, the sidecar daemon (alias
  ``sidecar-<key>``) and the test infrastructure Task 22 starts.
- ``-sidecar-egress``: ``--internal``. The sidecar daemon and its own egress
  proxy, only when registry hosts are given (so the daemon can pull).
- ``-build-egress``: ``--internal``. The build container and its own egress
  proxy, only when Maven hosts are given. Containers the sidecar daemon starts
  never join it.
- ``-out``: an ordinary bridge. Only egress proxies join it; it is their one
  way out.

Egress proxy. A tinyproxy (1.11 or later) container per role, with
``FilterDefaultDeny Yes`` and one anchored regular expression per allowed host
(``^api\\.example\\.com$``); ``ConnectPort`` lists the allowed ports (443 unless
a host names another). The orchestrator writes its two files under
``<state_root>/<key>/egress-<role>/`` (directory 0755, files 0444; nothing
secret) and mounts them read-only (dockerd mounts the directory itself, so the
private directories above it do not stop the proxy from reading it). The proxy image is explicit; it must run
``tinyproxy``. An empty allow list means no proxy and no way out at all, never
"everything". tinyproxy filters by host only, so a port allowed for one host
is allowed for all of them.

DNS. The agent and build containers sit on ``--internal`` networks, where
docker's embedded resolver (127.0.0.11) still answers. Older engines forward
names it does not know to the host's resolver, which would let a lookup of
``<secret>.attacker.example`` leave the run. Both containers therefore get
``--dns 192.0.2.1`` (:data:`BLACKHOLE_DNS`, TEST-NET-1, never routed): the
run's own container names still resolve, nothing else does. They need no
external names, because the egress proxy resolves the allowed hosts itself.

Agent container: ``--read-only``, non-root ``--user``, ``--cap-drop ALL``,
``no-new-privileges``, the snapshot ``:ro`` at ``/snapshot`` (its only mount,
but for the kiro runner's own read-only agent profile at ``/agent/.kiro/agents``
when ``runtime.runners.kiro.tool_profile`` asks for one; the process then starts
in ``/agent``),
a ``noexec`` tmpfs at ``/tmp`` (``HOME``), ``--network <key>-agent``. It is
started by the ACP runner with :attr:`ContainerPlan.argv` (``--interactive``,
stdin/stdout carry ACP); :func:`run` only prepares its network, proxy and
credential file.

Model credential (ruling R1). The agent container may receive exactly one
credential: the runtime's own model key, named by the org config
(``runtime.runners[<default>].api_key_env``, e.g. ``KIRO_API_KEY``). Its name
is in the plan; its value never is. :func:`run` reads the value from the
environment and writes ``NAME=value`` to ``<state>/<key>/secret/model.env``
(directory 0700, file 0600, on tmpfs where the system says what the file
system is), and the agent argv passes it with ``--env-file``. Never argv,
never ``--env``, never the build, proxy or sidecar container
(:func:`_check_argv` refuses ``--env-file`` there, and a second one on the
agent). :func:`teardown` removes it first, even when docker cannot be reached.

State root. ``<state_root>`` is a per-user private directory: by default
``$XDG_RUNTIME_DIR/agentic-bbtg`` when that is a private directory of this user,
otherwise ``/dev/shm/agentic-bbtg-<uid>`` or ``<tmp>/agentic-bbtg-<uid>``
(:func:`default_state_root`). It is created 0700 and must be a real directory
of this user that no one else can enter (checked with ``lstat`` on every use);
everything under it is created and written through directory descriptors with
``O_NOFOLLOW``, so a rename or symlink cannot redirect a write.

Build container: ``--read-only`` root, the work directory as its only writable
mount (``/work``), an optional Maven repository read-only at ``/m2/ro``
(chained local repository: ``-Dmaven.repo.local=/tmp/m2
-Dmaven.repo.local.tail=/m2/ro``, Maven 3.9+; a URL there is refused),
docker's default seccomp profile (nothing is loosened), the run's test
network, and with ``sidecar=True``
``DOCKER_HOST=tcp://sidecar-<key>:2376`` with TLS (client certificates read-only
from the run's certificate volume). It idles (``sleep infinity`` by default)
and gates run commands in it with :meth:`ContainerPlan.exec_argv`.

Maven repository hosts (ruling R2). With ``maven_hosts`` (org-set,
``containers.maven_hosts``) the build gets its own egress proxy on the
``-build-egress`` network, whose allow list is exactly those hosts. Maven is
pointed at it by a generated ``settings.xml`` (``<proxies>``, mounted read-only
at ``/etc/agentic-bbtg-maven``, passed with ``MAVEN_ARGS=--settings ...``) and
``-Dhttps.proxyHost``/``-Dhttp.proxyHost`` in ``MAVEN_OPTS``. No generic
``HTTPS_PROXY`` is set, so the docker CLI's ``DOCKER_HOST`` traffic and
everything else in the build stay off the proxy.

Sidecar daemon: a throwaway docker daemon (image explicit, e.g. docker:dind),
one per run, on the test network with TLS (``DOCKER_TLS_CERTDIR=/certs`` on a
labelled volume). Modes: ``rootless`` (rootless dind image run as a non-root
``--user``, default ``1000:1000``; docker's default seccomp and AppArmor
profiles; ``/dev/fuse`` and ``/dev/net/tun``; no ``--privileged``; an image
whose own user is root is refused before it runs), ``sysbox`` (``--runtime
sysbox-runc``) and ``privileged`` (``--privileged``, the only plan that has
it, and the only one that may have an ``unconfined`` security option). Containers it starts sit behind
it on the test network. The build container holds the daemon's client
certificate and so full control of that daemon; the certificate volume (CA key
included) gives nothing beyond that daemon, which is thrown away.

Images must be pinned (``name@sha256:<64 hex>`` or a local image id
``sha256:<64 hex>``) unless ``require_digest=False``; the plan records them
(:meth:`ContainerPlan.record`). There is no default image.
"""

from __future__ import annotations

import fnmatch
import hashlib
import ipaddress
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Protocol, Sequence

from agentic_bbtg.guardrails.credentials import (CredentialLeak, assert_no_credentials,
                                                 env_for, is_credential_name)

PREFIX = "agentic-bbtg"
LABEL_RUN = "agentic-bbtg.run"
LABEL_ROLE = "agentic-bbtg.role"
SIDECAR_MODES = ("rootless", "sysbox", "privileged")
ROLES = ("agent", "build", "proxy", "sidecar", "service")
SERVICE_ALIASES = ("sut", "db", "wiremock")
SERVICE_STEP_TIMEOUT = 600.0

AGENT_USER = "10001:10001"
PROXY_USER = "65534:65534"
PROXY_PORT = 3128
SIDECAR_PORT = 2376
SNAPSHOT_MOUNT = "/snapshot"
# The kiro runner's own agent profile (I-20): the process directory, and the
# read-only mount of the profile directory where kiro-cli looks for a local agent.
AGENT_HOME_MOUNT = "/agent"
AGENT_PROFILE_MOUNT = "/agent/.kiro/agents"
AGENT_PROFILE_DIR = "kiro-agents"   # under the run's state directory
WORK_MOUNT = "/work"
MAVEN_MOUNT = "/m2/ro"
CERTS_MOUNT = "/certs"
PROXY_CONF_MOUNT = "/etc/agentic-bbtg"
MAVEN_SETTINGS_MOUNT = "/etc/agentic-bbtg-maven"
SIDECAR_USER = "1000:1000"
# TEST-NET-1 (RFC 5737): never routed, so no external name ever resolves.
BLACKHOLE_DNS = "192.0.2.1"
SECRET_FILE = "model.env"
DEFAULT_TIMEOUT = 300.0
SIDECAR_READY_TIMEOUT = 120.0

# Same character set as ledger/records run ids; '..' is refused separately.
_RUN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,199}")
_DNS_KEY = re.compile(r"[a-z0-9]([a-z0-9-]{0,46}[a-z0-9])?")
_LABEL = re.compile(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?")
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
_IMAGE = re.compile(r"[a-z0-9][A-Za-z0-9._/:@-]{0,254}")
_USER = re.compile(r"([0-9]{1,10}):([0-9]{1,10})")
_PATH_BAD = re.compile(r"[:,\x00-\x1f\x7f]")
# Places that hold or lead to the host's docker socket or system state.
_FORBIDDEN_PLACES = ("/", "/var/run", "/run", "/var/lib/docker", "/proc", "/sys",
                     "/dev", "/etc", "/boot", "/usr", "/bin", "/sbin", "/lib",
                     "/lib64")


class ContainerError(Exception):
    """A plan was refused, or docker did not do what the plan said."""


# ------------------------------------------------------------------ checks


def _check_run_id(run_id: Any) -> str:
    if not isinstance(run_id, str) or not _RUN_ID.fullmatch(run_id) or ".." in run_id:
        raise ContainerError(f"unsafe run id: {str(run_id)[:80]!r}")
    return run_id


def docker_key(run_id: str) -> str:
    """DNS-safe, collision-free name part for ``run_id`` (see the module doc)."""
    _check_run_id(run_id)
    if _DNS_KEY.fullmatch(run_id):
        return run_id
    base = re.sub(r"[^a-z0-9]+", "-", run_id.lower()).strip("-")[:36].strip("-")
    digest = hashlib.sha256(run_id.encode()).hexdigest()[:10]
    return f"{base}-{digest}" if base else digest


def _names(run_id: str) -> "_Names":
    return _Names(run_id, docker_key(run_id))


@dataclass(frozen=True)
class _Names:
    run_id: str
    key: str

    def part(self, part: str) -> str:
        return f"{PREFIX}-{self.key}-{part}"

    @property
    def agent_net(self) -> str:
        return self.part("agent")

    @property
    def test_net(self) -> str:
        return self.part("test")

    @property
    def out_net(self) -> str:
        return self.part("out")

    @property
    def sidecar_alias(self) -> str:
        return f"sidecar-{self.key}"

    @property
    def certs(self) -> str:
        return self.part("certs")

    def labels(self, role: str) -> list[str]:
        return ["--label", f"{LABEL_RUN}={self.run_id}", "--label", f"{LABEL_ROLE}={role}"]


def _check_image(image: Any, require_digest: bool, what: str) -> str:
    if not isinstance(image, str) or not _IMAGE.fullmatch(image):
        raise ContainerError(f"{what}: not an image reference: {str(image)[:100]!r}")
    pinned = bool(_DIGEST.fullmatch(image)) or (
        "@" in image and _DIGEST.fullmatch(image.rsplit("@", 1)[1]) is not None
        and image.count("@") == 1)
    if "@" in image and not pinned:
        raise ContainerError(f"{what}: bad digest in {image[:100]!r}")
    if require_digest and not pinned:
        raise ContainerError(f"{what}: image must be pinned by digest (name@sha256:...)")
    return image


def _is_pinned(image: str) -> bool:
    return bool(_DIGEST.fullmatch(image)) or (
        "@" in image and bool(_DIGEST.fullmatch(image.rsplit("@", 1)[1])))


def _check_dir(path: Any, what: str) -> str:
    if not isinstance(path, (str, os.PathLike)):
        raise ContainerError(f"{what}: not a path")
    raw = os.fspath(path)
    if not isinstance(raw, str) or not os.path.isabs(raw):
        raise ContainerError(f"{what}: must be an absolute path")
    if _PATH_BAD.search(raw):
        raise ContainerError(f"{what}: path has ':', ',' or control characters")
    real = os.path.realpath(raw)
    if _PATH_BAD.search(real):
        raise ContainerError(f"{what}: resolved path has ':', ',' or control characters")
    try:
        st = os.stat(real)
    except OSError as exc:
        raise ContainerError(f"{what}: {exc.strerror}: {raw}") from None
    if not stat.S_ISDIR(st.st_mode):
        raise ContainerError(f"{what}: not a directory: {raw}")
    _check_place(real, raw, what)
    return real


def _check_place(real: str, raw: str, what: str) -> None:
    """Refuse a (resolved) host path that is, holds or sits in a system place."""
    for place in _FORBIDDEN_PLACES:
        for p in {place, os.path.realpath(place)}:
            if real == p or p.startswith(real.rstrip("/") + "/") or \
                    (p != "/" and real.startswith(p + "/")):
                raise ContainerError(f"{what}: {raw} is or holds a system place ({p})")


# The default state roots (:func:`default_state_root`) live under /run/user and
# /dev/shm, which the system-place check refuses. A bind source strictly below
# such a root is this tool's own per-run directory and is allowed; the roots
# themselves, and anything else under /run or /dev, are not.
def _own_state_place() -> "re.Pattern[str]":
    """This user's own state roots only (another uid's root is not ours)."""
    uid = os.getuid()
    return re.compile(
        rf"/(run/user/{uid}/agentic-bbtg|dev/shm/agentic-bbtg-{uid})/[^/]+(/.*)?")


def _check_mount_source(src: str, what: str) -> None:
    """A bind source must pass the system-place check; a volume must be ours."""
    if src.startswith("/"):
        if _PATH_BAD.search(src):
            raise ContainerError(f"{what}: bind source has ',' or control characters")
        real = os.path.realpath(src)
        if _own_state_place().fullmatch(real) and ".." not in real.split("/"):
            return
        _check_place(real, src, what)
    elif not src.startswith(PREFIX + "-"):
        raise ContainerError(f"{what}: only this tool's own named volumes, not {src[:80]!r}")


def _check_hosts(hosts: Any, what: str) -> tuple[str, ...]:
    """Validate an allow list: exact DNS names or IPv4 addresses, optional port."""
    if hosts is None or isinstance(hosts, (str, bytes)) or not isinstance(hosts, Sequence):
        raise ContainerError(f"{what}: allow list must be a list (empty means no egress)")
    out: list[str] = []
    for h in hosts:
        if not isinstance(h, str):
            raise ContainerError(f"{what}: host must be text: {h!r}")
        host, sep, port = h.partition(":")
        host = host.lower()
        if sep:
            if not port.isdigit() or not 1 <= int(port) <= 65535 or port != str(int(port)):
                raise ContainerError(f"{what}: bad port in {h[:100]!r}")
        if len(host) > 253 or not host or not all(_LABEL.fullmatch(lbl) for lbl in host.split(".")):
            raise ContainerError(f"{what}: not an exact host name: {h[:100]!r}")
        if host.startswith(PREFIX + "-"):
            raise ContainerError(f"{what}: {h[:100]!r} names one of the run's own containers")
        if host.replace(".", "").isdigit():
            try:
                ipaddress.IPv4Address(host)
            except ValueError:
                raise ContainerError(f"{what}: bad IPv4 address {h[:100]!r}") from None
        entry = f"{host}:{int(port)}" if sep else host
        if entry not in out:
            out.append(entry)
    return tuple(out)


def _check_command(command: Any, what: str) -> tuple[str, ...]:
    if isinstance(command, (str, bytes)) or not isinstance(command, Sequence) or not command:
        raise ContainerError(f"{what}: command must be a non-empty list of strings")
    for c in command:
        if not isinstance(c, str) or not c or "\x00" in c:
            raise ContainerError(f"{what}: bad command element {str(c)[:80]!r}")
    if command[0].startswith("-"):
        raise ContainerError(f"{what}: command may not start with an option")
    return tuple(command)


def _check_agent_profile(profile: Any, cmd: Sequence[str]) -> tuple[str, str] | None:
    """``(name, text)`` of the runner's own agent profile, agreeing with the
    command: ``--agent <name>`` at its end and nowhere else; with no profile, no
    ``--agent`` at all."""
    from agentic_bbtg.runners.acp import RUNNER_PROFILES
    agent_flags = [i for i, c in enumerate(cmd) if c == "--agent" or c.startswith("--agent=")]
    if profile is None:
        if agent_flags:
            raise ContainerError("agent command names an agent profile the runner did not write")
        return None
    if not (isinstance(profile, tuple) and len(profile) == 2
            and all(isinstance(p, str) for p in profile)):
        raise ContainerError("agent profile must be (name, text)")
    name, text = profile
    if name not in RUNNER_PROFILES:
        raise ContainerError(f"agent profile {name[:60]!r} is not one of the runner's own")
    if agent_flags != [len(cmd) - 2] or cmd[-1] != name:
        raise ContainerError("agent command must end in '--agent <profile>' and name it once")
    return name, text


def _check_user(user: Any) -> str:
    m = _USER.fullmatch(user) if isinstance(user, str) else None
    if not m:
        raise ContainerError(f"user must be 'uid:gid' in numbers, not {str(user)[:40]!r}")
    if int(m.group(1)) == 0 or int(m.group(2)) == 0:
        raise ContainerError("containers never run as root (uid or gid 0)")
    return user


def _env_args(env: Mapping[str, str], where: str) -> list[str]:
    try:
        assert_no_credentials(env, where=where)
    except CredentialLeak as exc:
        raise ContainerError(str(exc)) from None
    args: list[str] = []
    for k, v in env.items():
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", k) or re.search(r"[\x00-\x1f]", v):
            raise ContainerError(f"{where}: bad environment entry {k!r}")
        args += ["--env", f"{k}={v}"]
    return args


_NS_FLAGS = ("--pid", "--ipc", "--uts", "--userns", "--cgroupns", "--network", "--net")


def _split_equals(argv: Sequence[str]) -> list[str]:
    """``--flag=value`` as ``--flag value``, so every check sees one spelling."""
    out: list[str] = []
    for a in argv:
        if a.startswith("--") and "=" in a:
            flag, _, value = a.partition("=")
            out += [flag, value]
        else:
            out.append(a)
    return out


def _check_mount_spec(spec: str, what: str) -> None:
    fields = {}
    for part in spec.split(","):
        k, _, v = part.partition("=")
        fields[k.strip().lower()] = v
    kind = fields.get("type", "volume")
    src = fields.get("source", fields.get("src", ""))
    if kind == "tmpfs":
        return
    if kind == "bind":
        _check_mount_source(src or "/", what)
    elif kind == "volume":
        if src:                     # an anonymous volume has no source
            _check_mount_source(src, what)
    else:
        raise ContainerError(f"{what}: mount type {kind[:20]!r} refused")


def _check_argv(argv: Sequence[str], role: str, mode: str | None) -> tuple[str, ...]:
    """Invariants every docker argv of a plan keeps (backstop for the builders).

    Every spelling counts: ``--flag value`` and ``--flag=value``; host and
    ``container:`` namespace modes; ``--volumes-from``; bind sources of
    ``-v``/``--volume``/``--mount`` (system places refused, named volumes must
    be this tool's). ``--env-file`` only on the agent, at most once.
    """
    argv = tuple(argv)
    if not argv or argv[0] != "docker":
        raise ContainerError("only the docker CLI is run")
    t = _split_equals(argv)
    env_files = 0
    privileged_sidecar = role == "sidecar" and mode == "privileged"
    for i, a in enumerate(t):
        if "docker.sock" in a.lower():
            raise ContainerError("the host docker socket is never mounted or named")
        nxt = t[i + 1] if i + 1 < len(t) else ""
        if a in _NS_FLAGS and (nxt == "host" or nxt.startswith("container:")):
            raise ContainerError(f"host or shared namespace refused: {a} {nxt[:40]}")
        if a == "--volumes-from":
            raise ContainerError("--volumes-from is refused")
        if a == "--cap-add":
            raise ContainerError("no capability is ever added")
        if a == "--privileged" and not privileged_sidecar:
            raise ContainerError("--privileged only for a privileged sidecar")
        if a == "--device" and not (role == "sidecar" and mode == "rootless"):
            raise ContainerError("devices only for a rootless sidecar")
        if a == "--security-opt" and "unconfined" in nxt and not privileged_sidecar:
            raise ContainerError("unconfined security options only for a privileged sidecar")
        if a in ("--volume", "-v"):
            _check_mount_source(nxt.split(":", 1)[0], "mount")
        if a == "--mount":
            _check_mount_spec(nxt, "mount")
        if t[:2] == ["docker", "run"] and a in ("-p", "--publish", "-P", "--publish-all"):
            raise ContainerError("no container of a run publishes a port to the host")
        if a == "--env-file":
            env_files += 1
            if role != "agent":
                raise ContainerError("--env-file only for the agent container")
            if env_files > 1:
                raise ContainerError("the agent container takes exactly one credential file")
    if t[:2] == ["docker", "run"]:
        pairs = list(zip(t, t[1:]))
        if role in ("agent", "build", "proxy"):
            for need in ("--read-only", "--user"):
                if need not in t:
                    raise ContainerError(f"{role} container needs {need}")
            if ("--cap-drop", "ALL") not in pairs:
                raise ContainerError(f"{role} container needs --cap-drop ALL")
            if ("--security-opt", "no-new-privileges") not in pairs:
                raise ContainerError(f"{role} container needs no-new-privileges")
        if role == "service":
            if ("--dns", BLACKHOLE_DNS) not in pairs:
                raise ContainerError(f"service container needs --dns {BLACKHOLE_DNS}")
            if ("--security-opt", "no-new-privileges") not in pairs:
                raise ContainerError("service container needs no-new-privileges")
            nets = [v for f, v in pairs if f == "--network"]
            if len(nets) != 1 or not nets[0].endswith("-test"):
                raise ContainerError("a service container joins its run's test network only")
        if role == "sidecar" and mode == "rootless":
            users = [v for f, v in pairs if f == "--user"]
            if len(users) != 1:
                raise ContainerError("a rootless sidecar needs one non-root --user")
            _check_user(users[0])
    return argv


# Names the agent's one credential may never be, whatever the org config says.
_NEVER_MODEL_CREDENTIAL = ("GITHUB_*", "GH_*", "JIRA_*", "AWS_*", "SSH_*", "DOCKER_*",
                           "GIT_*", "NPM_*")


def model_credential_name(cfg: Mapping[str, Any]) -> str | None:
    """``runtime.runners[<default>].api_key_env`` of the configuration, if any."""
    runtime = cfg.get("runtime") or {}
    runner = (runtime.get("runners") or {}).get(runtime.get("default")) or {}
    name = runner.get("api_key_env")
    return name if isinstance(name, str) and name else None


def _check_model_credential(name: Any, cfg: Mapping[str, Any] | None) -> str:
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
        raise ContainerError("model credential: exactly one environment variable name")
    if cfg is None:
        raise ContainerError("model credential: the configuration must name it "
                             "(runtime.runners.<default>.api_key_env)")
    expected = model_credential_name(cfg)
    if name != expected:
        raise ContainerError(f"model credential {name} is not the runtime's own "
                             f"({expected or 'none configured'})")
    jira = cfg.get("jira") or {}
    jira_names = {jira.get(k) for k in ("base_url_env", "user_env", "token_env")}
    if name in jira_names or any(fnmatch.fnmatchcase(name.upper(), p)
                                 for p in _NEVER_MODEL_CREDENTIAL):
        raise ContainerError(f"model credential {name} names another credential")
    return name


# ------------------------------------------------------------------ plans


@dataclass(frozen=True)
class Step:
    """One thing :func:`run` does.

    ``kind``: ``docker`` (run ``argv``), ``ensure-network`` (create ``network``
    unless this run already has it; ``internal`` must match), ``file`` (write
    ``content`` to ``path``, 0444, in a 0755 directory), ``secret-file`` (write
    ``<secret>=<value of secret>`` to ``path``, 0600, in a 0700 directory on
    tmpfs; the value is read when the step runs and is never in the plan),
    ``image-user`` (refuse ``image`` when its own user is root; pull it first if
    the daemon lacks it) or ``wait`` (repeat ``argv`` until it succeeds or
    ``timeout`` passes).
    """

    kind: str
    argv: tuple[str, ...] = ()
    network: str = ""
    internal: bool = True
    role: str = ""
    path: str = ""
    content: str = ""
    timeout: float = DEFAULT_TIMEOUT
    secret: str = ""
    image: str = ""


@dataclass(frozen=True)
class ContainerPlan:
    run_id: str
    key: str
    role: str
    name: str
    argv: tuple[str, ...]
    steps: tuple[Step, ...]
    env: Mapping[str, str]
    images: Mapping[str, str]
    allow_hosts: tuple[str, ...] = ()
    mode: str | None = None
    state_dir: str = ""
    workdir: str = WORK_MOUNT
    proxy: str = ""
    model_credential_env: str | None = None

    def all_argv(self) -> list[tuple[str, ...]]:
        """Every docker argv of the plan: the steps' and the main one."""
        out = [s.argv for s in self.steps if s.argv]
        if self.argv not in out:
            out.append(self.argv)
        return out

    def exec_argv(self, command: Sequence[str]) -> list[str]:
        """``docker exec`` of ``command`` in the build container."""
        if self.role != "build":
            raise ContainerError("only the build container takes commands")
        cmd = _check_command(command, "build command")
        return list(_check_argv(["docker", "exec", "--workdir", WORK_MOUNT, self.name, *cmd],
                                "build", None))

    def record(self) -> dict[str, Any]:
        """What the decision record keeps about this plan (JSON-safe, no secrets)."""
        return {"run_id": self.run_id, "role": self.role, "name": self.name,
                "images": dict(self.images), "pinned": all(map(_is_pinned, self.images.values())),
                "allow_hosts": list(self.allow_hosts), "mode": self.mode,
                "env_names": sorted(self.env),
                "model_credential_env": self.model_credential_env}

    # --------------------------------------------------------------- agent

    @classmethod
    def for_agent(cls, run_id: str, snapshot: str | os.PathLike, image: str,
                  allow_hosts: Sequence[str], *, command: Sequence[str] = ("kiro-cli", "acp"),
                  proxy_image: str | None = None, require_digest: bool = True,
                  state_root: str | os.PathLike | None = None,
                  model_credential_env: str | None = None,
                  cfg: Mapping[str, Any] | None = None,
                  agent_profile: tuple[str, str] | None = None) -> "ContainerPlan":
        """The agent container (see the module doc).

        ``model_credential_env`` names the runtime's own model credential; it
        must equal ``runtime.runners[<default>].api_key_env`` of ``cfg``. The
        container then gets it, and only it, through ``--env-file``.

        ``agent_profile`` is ``(name, json text)`` of the agent profile the kiro
        runner writes itself (I-20; ``name`` one of the ACP runner's own
        profiles). It is written to ``<state>/kiro-agents/<name>.json``, mounted
        read-only at ``/agent/.kiro/agents`` and the process starts in
        ``/agent``, where kiro-cli looks for a local agent. The command must
        then end in ``--agent <name>``, and may carry no ``--agent`` otherwise.
        """
        n = _names(run_id)
        image = _check_image(image, require_digest, "agent image")
        snap = _check_dir(snapshot, "snapshot")
        hosts = _check_hosts(allow_hosts, "agent allow list")
        cmd = _check_command(command, "agent command")
        profile = _check_agent_profile(agent_profile, cmd)
        cred = None if model_credential_env is None else \
            _check_model_credential(model_credential_env, cfg)
        state = _state_dir(state_root, n)
        images = {"agent": image}
        steps: list[Step] = []
        env = env_for("agent")
        proxy = ""
        if hosts:
            if proxy_image is None:
                raise ContainerError("an allow list needs proxy_image (the egress proxy)")
            images["proxy"] = _check_image(proxy_image, require_digest, "proxy image")
            proxy, proxy_steps = _egress(n, "agent", n.agent_net, hosts, images["proxy"], state)
            steps += proxy_steps
            env.update(_proxy_env(proxy))
        else:
            steps.append(Step("ensure-network", network=n.agent_net, internal=True, role="agent"))
        cred_args: list[str] = []
        if cred is not None:
            secret_path = state / "secret" / SECRET_FILE
            steps.append(Step("secret-file", path=str(secret_path), secret=cred))
            cred_args = ["--env-file", str(secret_path)]
        workdir = SNAPSHOT_MOUNT
        profile_args: list[str] = []
        if profile is not None:
            profile_dir = state / AGENT_PROFILE_DIR
            steps.append(Step("file", path=str(profile_dir / f"{profile[0]}.json"),
                              content=profile[1]))
            profile_args = ["--volume", f"{profile_dir}:{AGENT_PROFILE_MOUNT}:ro"]
            workdir = AGENT_HOME_MOUNT
        name = n.part("agent")
        argv = ["docker", "run", "--interactive", "--rm", "--name", name, *n.labels("agent"),
                "--init", "--user", AGENT_USER, "--read-only", "--cap-drop", "ALL",
                "--security-opt", "no-new-privileges", "--pids-limit", "512",
                "--tmpfs", "/tmp:rw,noexec,nosuid,nodev,size=256m",
                "--volume", f"{snap}:{SNAPSHOT_MOUNT}:ro", *profile_args, "--workdir", workdir,
                "--network", n.agent_net, "--dns", BLACKHOLE_DNS,
                *_env_args(env, "agent"), *cred_args, image, *cmd]
        return cls(run_id, n.key, "agent", name, _check_argv(argv, "agent", None),
                   tuple(steps), env, images, hosts, None, str(state), SNAPSHOT_MOUNT,
                   proxy, cred)

    # --------------------------------------------------------------- build

    @classmethod
    def for_build(cls, run_id: str, workdir: str | os.PathLike, image: str,
                  maven_repo: str | os.PathLike | None, test_net: bool | str = True, *,
                  sidecar: bool = False, user: str | None = None,
                  idle_command: Sequence[str] = ("sleep", "infinity"),
                  require_digest: bool = True, maven_hosts: Sequence[str] = (),
                  proxy_image: str | None = None,
                  state_root: str | os.PathLike | None = None) -> "ContainerPlan":
        """The build container (see the module doc).

        ``maven_hosts`` (org-set) are reached through a build-only egress proxy
        that Maven is pointed at; nothing else in the build uses it.
        """
        n = _names(run_id)
        image = _check_image(image, require_digest, "build image")
        work = _check_dir(workdir, "build work directory")
        mhosts = _check_hosts(maven_hosts, "Maven hosts")
        if user is None:
            user = f"{os.getuid()}:{os.getgid()}"
        user = _check_user(user)
        idle = _check_command(idle_command, "build idle command")
        if test_net is True or test_net == n.test_net:
            network = n.test_net
        elif test_net is False:
            network = None
        else:
            raise ContainerError(f"build joins only its run's test network ({n.test_net})")
        if sidecar and network is None:
            raise ContainerError("the sidecar daemon is reached over the test network")
        volumes = ["--volume", f"{work}:{WORK_MOUNT}"]
        env = env_for("build")
        images = {"build": image}
        steps: list[Step] = []
        proxy = ""
        egress_net = n.part("build-egress")
        maven_opts: list[str] = []
        state = ""
        if mhosts:
            if proxy_image is None:
                raise ContainerError("Maven hosts need proxy_image (the egress proxy)")
            if state_root is None:
                raise ContainerError("Maven hosts need state_root (for the proxy and settings)")
            images["proxy"] = _check_image(proxy_image, require_digest, "proxy image")
            state_p = _state_dir(state_root, n)
            state = str(state_p)
            proxy, proxy_steps = _egress(n, "build", egress_net, mhosts, images["proxy"], state_p)
            steps += proxy_steps
            settings_dir = state_p / "maven"
            steps.append(Step("file", path=str(settings_dir / "settings.xml"),
                              content=maven_settings_xml(proxy)))
            volumes += ["--volume", f"{settings_dir}:{MAVEN_SETTINGS_MOUNT}:ro"]
            env["MAVEN_ARGS"] = f"--settings {MAVEN_SETTINGS_MOUNT}/settings.xml"
            maven_opts += [f"-Dhttps.proxyHost={proxy}", f"-Dhttps.proxyPort={PROXY_PORT}",
                           f"-Dhttp.proxyHost={proxy}", f"-Dhttp.proxyPort={PROXY_PORT}"]
            if network is None:
                network = egress_net
        if maven_repo is not None:
            if isinstance(maven_repo, str) and re.match(r"[a-z][a-z0-9+.-]*://", maven_repo, re.I):
                raise ContainerError("maven_repo is a local, read-only directory, not a URL; "
                                     "online repositories go in containers.maven_hosts")
            repo = _check_dir(maven_repo, "Maven repository")
            if repo == work or repo.startswith(work + "/") or work.startswith(repo + "/"):
                raise ContainerError("the Maven repository and the work directory must not overlap")
            volumes += ["--volume", f"{repo}:{MAVEN_MOUNT}:ro"]
            maven_opts[:0] = ["-Dmaven.repo.local=/tmp/m2",
                              f"-Dmaven.repo.local.tail={MAVEN_MOUNT}"]
        if maven_opts:
            env["MAVEN_OPTS"] = " ".join(maven_opts)
        if network is not None and network != egress_net:
            steps.append(Step("ensure-network", network=network, internal=True, role="build"))
        if sidecar:
            env.update({"DOCKER_HOST": f"tcp://{n.sidecar_alias}:{SIDECAR_PORT}",
                        "DOCKER_TLS_VERIFY": "1", "DOCKER_CERT_PATH": f"{CERTS_MOUNT}/client"})
            volumes += ["--volume", f"{n.certs}:{CERTS_MOUNT}:ro"]
        name = n.part("build")
        argv = ["docker", "run", "--detach", "--name", name, *n.labels("build"), "--init",
                "--user", user, "--read-only", "--cap-drop", "ALL",
                "--security-opt", "no-new-privileges", "--pids-limit", "4096",
                "--tmpfs", "/tmp:rw,nosuid,nodev,size=2g", *volumes, "--workdir", WORK_MOUNT,
                "--network", network or "none",
                *(["--dns", BLACKHOLE_DNS] if network else []),
                *_env_args(env, "build"), image, *idle]
        argv_t = _check_argv(argv, "build", None)
        steps.append(Step("docker", argv_t))
        if mhosts and network != egress_net:
            steps.append(Step("docker", _check_argv(
                ["docker", "network", "connect", egress_net, name], "build", None)))
        return cls(run_id, n.key, "build", name, argv_t, tuple(steps), env,
                   images, mhosts, None, state, WORK_MOUNT, proxy)

    # --------------------------------------------------------------- sidecar

    @classmethod
    def sidecar_daemon(cls, run_id: str, mode: str, *, image: str,
                       registry_hosts: Sequence[str] = (), proxy_image: str | None = None,
                       require_digest: bool = True,
                       state_root: str | os.PathLike | None = None,
                       user: str = SIDECAR_USER) -> "ContainerPlan":
        """The run's own docker daemon (see the module doc).

        ``user`` is the non-root user of a rootless sidecar (the rootless dind
        image's own user, 1000:1000 by default); other modes ignore it.
        """
        n = _names(run_id)
        if not isinstance(mode, str) or mode not in SIDECAR_MODES:
            raise ContainerError(f"unknown sidecar mode {str(mode)[:40]!r}; "
                                 f"one of {', '.join(SIDECAR_MODES)}")
        image = _check_image(image, require_digest, "sidecar image")
        if mode == "rootless":
            user = _check_user(user)
        hosts = _check_hosts(registry_hosts, "sidecar registry hosts")
        state = _state_dir(state_root, n)
        images = {"sidecar": image}
        steps = [Step("ensure-network", network=n.test_net, internal=True, role="sidecar")]
        if mode == "rootless":
            steps.append(Step("image-user", image=image))
        env = env_for("sidecar")
        env["DOCKER_TLS_CERTDIR"] = CERTS_MOUNT
        egress_net = n.part("sidecar-egress")
        proxy = ""
        if hosts:
            if proxy_image is None:
                raise ContainerError("registry hosts need proxy_image (the egress proxy)")
            images["proxy"] = _check_image(proxy_image, require_digest, "proxy image")
            proxy, proxy_steps = _egress(n, "sidecar", egress_net, hosts, images["proxy"], state)
            steps += proxy_steps
            env.update(_proxy_env(proxy))
        steps.append(Step("docker", _check_argv(
            ["docker", "volume", "create", *n.labels("sidecar"), n.certs], "sidecar", mode)))
        mode_args = {
            "privileged": ["--privileged"],
            "sysbox": ["--runtime", "sysbox-runc"],
            "rootless": ["--user", user, "--device", "/dev/fuse", "--device", "/dev/net/tun"],
        }[mode]
        name = n.part("sidecar")
        argv = _check_argv(
            ["docker", "run", "--detach", "--name", name, *n.labels("sidecar"),
             "--hostname", n.sidecar_alias, "--network", n.test_net,
             "--network-alias", n.sidecar_alias, "--dns", BLACKHOLE_DNS, *mode_args,
             "--volume", f"{n.certs}:{CERTS_MOUNT}", *_env_args(env, "sidecar"), image],
            "sidecar", mode)
        steps.append(Step("docker", argv))
        if hosts:
            steps.append(Step("docker", _check_argv(
                ["docker", "network", "connect", egress_net, name], "sidecar", mode)))
        client = f"{CERTS_MOUNT}/client"
        steps.append(Step("wait", _check_argv(
            ["docker", "exec", name, "docker", "--host",
             f"tcp://{n.sidecar_alias}:{SIDECAR_PORT}", "--tlsverify",
             "--tlscacert", f"{client}/ca.pem", "--tlscert", f"{client}/cert.pem",
             "--tlskey", f"{client}/key.pem", "version"], "sidecar", mode),
            timeout=SIDECAR_READY_TIMEOUT))
        # The build container runs as the orchestrator's user and reads the key
        # through the read-only certificate volume.
        steps.append(Step("docker", _check_argv(
            ["docker", "exec", name, "chmod", "0444", f"{client}/key.pem"], "sidecar", mode)))
        return cls(run_id, n.key, "sidecar", name, argv, tuple(steps), env, images,
                   hosts, mode, str(state), "", proxy)


    # --------------------------------------------------------------- services

    @classmethod
    def for_service(cls, run_id: str, alias: str, image: str, *,
                    env: Mapping[str, str] | None = None,
                    exec_mount: tuple[str | os.PathLike, str] | None = None,
                    user: str | None = None, require_digest: bool = True,
                    health_url: str | None = None, probe_from: str | None = None,
                    environ: Mapping[str, str] | None = None) -> "ContainerPlan":
        """A test service of the run (``sut``, ``db`` or ``wiremock``; see the module doc).

        It joins the run's ``--internal`` test network under ``alias`` with
        ``--dns 192.0.2.1``, so it has no way out and resolves only the run's
        own names; it publishes no port. ``exec_mount`` ``(host dir, container
        dir)`` is the SUT's coverage output, mounted out so the build container
        can read the exec files. ``user`` (``uid:gid``, never root) adds
        ``--cap-drop ALL``; without it the image's own user and docker's default
        capabilities stay (database images switch users at start). ``env`` is
        org-set test configuration: names may look like credentials (a
        throwaway database's test password) but no value may carry a credential
        of this machine's environment. With ``health_url`` the plan waits until
        ``curl -fsS <url>`` succeeds inside ``probe_from`` (the build container).
        """
        n = _names(run_id)
        if alias not in SERVICE_ALIASES:
            raise ContainerError(f"unknown service {str(alias)[:40]!r}; one of "
                                 f"{', '.join(SERVICE_ALIASES)}")
        image = _check_image(image, require_digest, f"{alias} image")
        env = dict(env or {})
        _service_env_check(env, alias, environ)
        volumes: list[str] = []
        if exec_mount is not None:
            host, inside = exec_mount
            host = _check_dir(host, f"{alias} coverage directory")
            if not isinstance(inside, str) or not inside.startswith("/") or \
                    _PATH_BAD.search(inside) or ".." in inside.split("/") or inside == "/":
                raise ContainerError(f"{alias}: bad coverage directory in the container "
                                     f"{str(inside)[:80]!r}")
            volumes = ["--volume", f"{host}:{inside}"]
        user_args: list[str] = []
        if user:
            user_args = ["--user", _check_user(user), "--cap-drop", "ALL"]
        steps = [Step("ensure-network", network=n.test_net, internal=True, role="service")]
        name = n.part(alias)
        env_args: list[str] = []
        for k, v in env.items():
            env_args += ["--env", f"{k}={v}"]
        argv = _check_argv(
            ["docker", "run", "--detach", "--name", name, *n.labels("service"),
             "--network", n.test_net, "--network-alias", alias, "--dns", BLACKHOLE_DNS,
             "--security-opt", "no-new-privileges", "--pids-limit", "2048", *user_args,
             *volumes, *env_args, image], "service", None)
        steps.append(Step("docker", argv, timeout=SERVICE_STEP_TIMEOUT))
        if health_url is not None:
            if not probe_from or not isinstance(probe_from, str):
                raise ContainerError("a health check runs in the build container (probe_from)")
            if not re.fullmatch(r"http://[a-z][a-z0-9-]*(:[0-9]{1,5})?(/[A-Za-z0-9._~/-]*)?",
                                health_url):
                raise ContainerError(f"{alias}: bad health URL {health_url[:100]!r}")
            steps.append(Step("wait", _check_argv(
                ["docker", "exec", probe_from, "curl", "-fsS", "--max-time", "5", "-o",
                 "/dev/null", health_url], "build", None), timeout=SERVICE_STEP_TIMEOUT))
        return cls(run_id, n.key, "service", name, argv, tuple(steps), env, {alias: image},
                   (), None, "", "")


def _service_env_check(env: Mapping[str, str], alias: str,
                       environ: Mapping[str, str] | None) -> None:
    """Names may look like credentials (org-set test values); values may not carry
    any credential value of this machine's environment."""
    source = os.environ if environ is None else environ
    secrets = [(k, v) for k, v in source.items()
               if is_credential_name(k) and isinstance(v, str) and len(v) >= 8]
    for k, v in env.items():
        if not isinstance(k, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", k) \
                or not isinstance(v, str) or re.search(r"[\x00-\x1f]", v):
            raise ContainerError(f"{alias}: bad environment entry {str(k)[:40]!r}")
        for src, secret in secrets:
            if secret in v:
                raise ContainerError(f"{alias}: variable {k} carries the value of {src}")

def _private_dir_ok(path: str) -> bool:
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return (stat.S_ISDIR(st.st_mode) and st.st_uid == os.getuid()
            and stat.S_IMODE(st.st_mode) & 0o077 == 0)


def default_state_root() -> Path:
    """Per-user private state root (see the module doc).

    ``$XDG_RUNTIME_DIR/agentic-bbtg`` when ``XDG_RUNTIME_DIR`` is an absolute,
    private directory of this user; otherwise ``/dev/shm/agentic-bbtg-<uid>``
    (tmpfs) when ``/dev/shm`` exists, else ``<tmp>/agentic-bbtg-<uid>``. The
    directory itself is created 0700 and checked when it is used.
    """
    xdg = os.environ.get("XDG_RUNTIME_DIR", "")
    if xdg and os.path.isabs(xdg) and not _PATH_BAD.search(xdg) and _private_dir_ok(xdg):
        return Path(xdg) / "agentic-bbtg"
    leaf = f"agentic-bbtg-{os.getuid()}"
    if os.path.isdir("/dev/shm"):
        return Path("/dev/shm") / leaf
    return Path(tempfile.gettempdir()) / leaf


def _state_dir(state_root: str | os.PathLike | None, n: _Names) -> Path:
    root = default_state_root() if state_root is None else Path(state_root)
    if not root.is_absolute() or _PATH_BAD.search(str(root)):
        raise ContainerError("state root must be an absolute path without ':' or ','")
    return root / n.key


_DIR_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | os.O_NOFOLLOW


def _check_own_dir_fd(fd: int, where: str, private: bool) -> None:
    st = os.fstat(fd)
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
        raise ContainerError(f"state directory {where} is not a directory of this user")
    if private and stat.S_IMODE(st.st_mode) & 0o077:
        raise ContainerError(f"state directory {where} is open to other users "
                             f"(mode {stat.S_IMODE(st.st_mode):o}); it must be 0700")


def _open_root(root: Path, create: bool) -> int | None:
    """Open the state root after checking it: a real 0700 directory of this user.

    Returns ``None`` when it does not exist and ``create`` is false.
    """
    if create:
        root.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            os.mkdir(root, 0o700)
        except FileExistsError:
            pass
    try:
        fd = os.open(root, _DIR_FLAGS)
    except FileNotFoundError:
        if create:
            raise ContainerError(f"state root {root} vanished") from None
        return None
    except OSError as exc:
        raise ContainerError(f"state root {root} is not a plain directory "
                             f"({exc.strerror})") from None
    try:
        _check_own_dir_fd(fd, str(root), private=True)
    except BaseException:
        os.close(fd)
        raise
    return fd


def _open_sub(parent_fd: int, name: str, mode: int, where: str, create: bool) -> int | None:
    """Open (creating with ``mode``) directory ``name`` under ``parent_fd``."""
    if "/" in name or name in ("", ".", ".."):
        raise ContainerError(f"bad state directory name {name!r}")
    if create:
        try:
            os.mkdir(name, mode, dir_fd=parent_fd)
        except FileExistsError:
            pass
    try:
        fd = os.open(name, _DIR_FLAGS, dir_fd=parent_fd)
    except FileNotFoundError:
        if create:
            raise ContainerError(f"state directory {where} vanished") from None
        return None
    except OSError as exc:
        raise ContainerError(f"state directory {where} is not a plain directory "
                             f"({exc.strerror})") from None
    try:
        _check_own_dir_fd(fd, where, private=False)
        os.fchmod(fd, mode)
    except BaseException:
        os.close(fd)
        raise
    return fd


def _fs_type(path: str) -> str | None:
    """File system type of ``path`` from /proc/self/mounts; None where unknown."""
    try:
        with open("/proc/self/mounts", encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()
    except OSError:
        return None
    real = os.path.realpath(path)
    best, kind = "", None
    for line in lines:
        parts = line.split()
        if len(parts) < 3:
            continue
        mnt = re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), parts[1])
        if (real == mnt or real.startswith(mnt.rstrip("/") + "/")) and len(mnt) >= len(best):
            best, kind = mnt, parts[2]
    return kind


def maven_settings_xml(proxy: str) -> str:
    """Maven ``settings.xml`` that sends repository traffic through ``proxy``."""
    if not re.fullmatch(re.escape(PREFIX) + r"-[a-z0-9][a-z0-9-]*", proxy):
        raise ContainerError("proxy name is not one of the run's containers")
    entries = "".join(
        f"    <proxy>\n"
        f"      <id>agentic-bbtg-egress-{proto}</id>\n"
        f"      <active>true</active>\n"
        f"      <protocol>{proto}</protocol>\n"
        f"      <host>{proxy}</host>\n"
        f"      <port>{PROXY_PORT}</port>\n"
        f"      <nonProxyHosts>localhost|127.0.0.1</nonProxyHosts>\n"
        f"    </proxy>\n" for proto in ("https", "http"))
    return ('<?xml version="1.0" encoding="UTF-8"?>\n'
            '<!-- Generated by agentic-bbtg for one run; read-only in the build container. -->\n'
            '<settings xmlns="http://maven.apache.org/SETTINGS/1.2.0">\n'
            "  <proxies>\n" + entries + "  </proxies>\n</settings>\n")


def _proxy_env(proxy: str) -> dict[str, str]:
    url = f"http://{proxy}:{PROXY_PORT}"
    return {"HTTPS_PROXY": url, "https_proxy": url, "HTTP_PROXY": url, "http_proxy": url,
            "NO_PROXY": "", "no_proxy": ""}


def egress_proxy_files(hosts: Sequence[str]) -> dict[str, str]:
    """tinyproxy configuration and filter for an allow list (already checked)."""
    names, ports = [], []
    for h in hosts:
        host, _, port = h.partition(":")
        if host not in names:
            names.append(host)
        p = int(port) if port else 443
        if p not in ports:
            ports.append(p)
    conf = "\n".join([
        f"Port {PROXY_PORT}",
        "Listen 0.0.0.0",
        "Timeout 600",
        "MaxClients 64",
        "LogLevel Info",
        "DisableViaHeader Yes",
        f'Filter "{PROXY_CONF_MOUNT}/filter"',
        "FilterType ere",
        "FilterURLs Off",
        "FilterDefaultDeny Yes",
        *[f"ConnectPort {p}" for p in ports],
    ]) + "\n"
    filt = "".join("^" + h.replace(".", r"\.") + "$\n" for h in names)
    return {"tinyproxy.conf": conf, "filter": filt}


def _egress(n: _Names, role: str, net: str, hosts: tuple[str, ...], image: str,
            state: Path) -> tuple[str, list[Step]]:
    """Steps for ``role``'s egress proxy on internal network ``net``."""
    name = n.part(f"egress-{role}")
    conf_dir = state / f"egress-{role}"
    if _PATH_BAD.search(str(conf_dir)):
        raise ContainerError("state directory has ':' or ','")
    files = egress_proxy_files(hosts)
    steps = [Step("ensure-network", network=n.out_net, internal=False, role="proxy"),
             Step("ensure-network", network=net, internal=True, role=role)]
    steps += [Step("file", path=str(conf_dir / fname), content=text)
              for fname, text in files.items()]
    env = env_for("proxy")
    argv = ["docker", "run", "--detach", "--name", name, *n.labels("proxy"),
            "--user", PROXY_USER, "--read-only", "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges", "--pids-limit", "256",
            "--tmpfs", "/tmp:rw,noexec,nosuid,nodev,size=16m",
            "--volume", f"{conf_dir}:{PROXY_CONF_MOUNT}:ro", "--network", net,
            *_env_args(env, "proxy"), image,
            "tinyproxy", "-d", "-c", f"{PROXY_CONF_MOUNT}/tinyproxy.conf"]
    steps.append(Step("docker", _check_argv(argv, "proxy", None)))
    steps.append(Step("docker", _check_argv(
        ["docker", "network", "connect", n.out_net, name], "proxy", None)))
    return name, steps


# ------------------------------------------------------------------ running


class Result(Protocol):
    returncode: int
    stdout: str
    stderr: str


Runner = Callable[[Sequence[str], float], Result]


def docker_runner(argv: Sequence[str], timeout: float) -> Result:
    """Run one docker CLI call with the ``docker`` step's environment only."""
    if not argv or argv[0] != "docker":
        raise ContainerError("the runner runs only the docker CLI")
    try:
        return subprocess.run(list(argv), capture_output=True, text=True, timeout=timeout,
                              env=env_for("docker"), stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        raise ContainerError(f"docker {argv[1] if len(argv) > 1 else ''} timed out") from None
    except OSError as exc:
        raise ContainerError(f"cannot run docker: {exc.strerror}") from None


def _err(res: Result) -> str:
    return (res.stderr or res.stdout or "").strip()[:500]


def _call(runner: Runner, argv: Sequence[str], timeout: float, what: str) -> Result:
    res = runner(argv, timeout)
    if res.returncode != 0:
        raise ContainerError(f"{what} failed: {_err(res)}")
    return res


def _ensure_network(runner: Runner, plan: ContainerPlan, step: Step) -> None:
    res = runner(["docker", "network", "inspect", "--format", "{{json .}}", step.network],
                 DEFAULT_TIMEOUT)
    if res.returncode == 0:
        try:
            info = json.loads(res.stdout)
            if isinstance(info, list):
                (info,) = info
            labels = info.get("Labels") or {}
            internal = bool(info.get("Internal"))
        except (ValueError, TypeError, AttributeError):
            raise ContainerError(f"cannot read network {step.network}") from None
        if labels.get(LABEL_RUN) != plan.run_id:
            raise ContainerError(f"network {step.network} exists and is not this run's")
        if internal != step.internal:
            raise ContainerError(f"network {step.network} exists with the wrong internal setting")
        return
    names = _names(plan.run_id)
    argv = ["docker", "network", "create", "--driver", "bridge",
            *(["--internal"] if step.internal else []), *names.labels(step.role or "network"),
            step.network]
    _call(runner, argv, DEFAULT_TIMEOUT, f"network create {step.network}")


def _write_at(dir_fd: int, name: str, data: str, mode: int) -> None:
    tmp = f".{name}.{os.getpid()}.tmp"
    try:
        os.unlink(tmp, dir_fd=dir_fd)
    except FileNotFoundError:
        pass
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600,
                 dir_fd=dir_fd)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(data)
            f.flush()
            os.fchmod(f.fileno(), mode)
        os.replace(tmp, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
    except BaseException:
        try:
            os.unlink(tmp, dir_fd=dir_fd)
        except OSError:
            pass
        raise


def _secret_value(name: str, environ: Mapping[str, str] | None) -> str:
    source = os.environ if environ is None else environ
    value = source.get(name)
    if not isinstance(value, str) or not value:
        raise ContainerError(f"model credential {name} is not set")
    if re.search(r"[\x00\r\n]", value):
        raise ContainerError(f"model credential {name} has a line break or NUL; "
                             "an env file cannot carry it")
    return value


def _write_file(plan: ContainerPlan, step: Step,
                environ: Mapping[str, str] | None = None) -> None:
    """Write a ``file`` or ``secret-file`` step through directory descriptors."""
    path = Path(step.path)
    state = Path(plan.state_dir)
    if not plan.state_dir or path.parent.parent != state:
        raise ContainerError("file outside the run's state directory")
    secret = step.kind == "secret-file"
    if secret and (path.parent.name != "secret" or path.name != SECRET_FILE):
        raise ContainerError("the credential file has a fixed place")
    value = _secret_value(step.secret, environ) if secret else ""
    root_fd = _open_root(state.parent, create=True)
    fds = [root_fd]
    try:
        key_fd = _open_sub(root_fd, state.name, 0o700, str(state), create=True)
        fds.append(key_fd)
        sub_fd = _open_sub(key_fd, path.parent.name, 0o700 if secret else 0o755,
                           str(path.parent), create=True)
        fds.append(sub_fd)
        if secret:
            kind = _fs_type(str(path.parent))
            if kind is not None and kind not in ("tmpfs", "ramfs"):
                raise ContainerError(f"the credential file must be on tmpfs, and "
                                     f"{path.parent} is on {kind}; set the state root to "
                                     f"a tmpfs directory (e.g. $XDG_RUNTIME_DIR)")
            _write_at(sub_fd, path.name, f"{step.secret}={value}\n", 0o600)
        else:
            _write_at(sub_fd, path.name, step.content, 0o444)
    finally:
        for fd in reversed(fds):
            if fd is not None:
                os.close(fd)


_ROOT_USERS = ("", "0", "root")


def _check_image_user(runner: "Runner", image: str) -> None:
    """Refuse an image whose own user is root (rootless sidecar)."""
    argv = ["docker", "image", "inspect", "--format", "{{.Config.User}}", image]
    res = runner(argv, DEFAULT_TIMEOUT)
    if res.returncode != 0:
        _call(runner, ["docker", "pull", image], DEFAULT_TIMEOUT * 2, f"pull {image}")
        res = _call(runner, argv, DEFAULT_TIMEOUT, f"inspect {image}")
    user = res.stdout.strip()
    if user.split(":", 1)[0] in _ROOT_USERS:
        raise ContainerError(f"rootless sidecar image {image} runs as root "
                             f"(user {user or 'unset'}); use a rootless image")


def run(plan: ContainerPlan, *, runner: Runner | None = None,
        sleep: Callable[[float], Any] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        environ: Mapping[str, str] | None = None) -> None:
    """Carry out ``plan``'s steps in order; stop at the first failure.

    Resources made before a failure stay, labelled: call :func:`teardown`.
    The agent container itself is not started here (see the module doc).
    ``environ`` (default ``os.environ``) supplies the model credential's value.
    """
    runner = docker_runner if runner is None else runner
    for step in plan.steps:
        if step.kind == "ensure-network":
            _ensure_network(runner, plan, step)
        elif step.kind in ("file", "secret-file"):
            _write_file(plan, step, environ)
        elif step.kind == "image-user":
            _check_image_user(runner, step.image)
        elif step.kind == "docker":
            _call(runner, step.argv, step.timeout, " ".join(step.argv[1:3]))
        elif step.kind == "wait":
            deadline = clock() + step.timeout
            while True:
                res = runner(step.argv, min(step.timeout, 30.0))
                if res.returncode == 0:
                    break
                if clock() >= deadline:
                    raise ContainerError(f"{plan.role} not ready in {step.timeout:.0f}s: "
                                         f"{_err(res)}")
                sleep(1.0)
        else:  # pragma: no cover - plans are built here
            raise ContainerError(f"unknown step {step.kind}")


# ------------------------------------------------------------------ teardown


@dataclass(frozen=True)
class TeardownReport:
    containers: tuple[str, ...] = ()
    networks: tuple[str, ...] = ()
    volumes: tuple[str, ...] = ()
    state_dir_removed: bool = False


_LISTS = {
    "containers": ["ps", "--all", "--no-trunc"],
    "networks": ["network", "ls", "--no-trunc"],
    "volumes": ["volume", "ls"],
}
_REMOVE = {
    "containers": ["rm", "--force", "--volumes"],
    "networks": ["network", "rm"],
    "volumes": ["volume", "rm", "--force"],
}


def _list(runner: Runner, kind: str, run_id: str) -> list[str]:
    ident = "{{.Name}}" if kind == "volumes" else "{{.ID}}"
    argv = ["docker", *_LISTS[kind], "--filter", f"label={LABEL_RUN}={run_id}",
            "--format", ident + "\t{{.Label \"" + LABEL_RUN + "\"}}"]
    res = _call(runner, argv, DEFAULT_TIMEOUT, f"listing {kind}")
    out = []
    for line in res.stdout.splitlines():
        ident_v, sep, label = line.partition("\t")
        # Only rows whose label is exactly this run id, whatever the filter did.
        if sep and label == run_id and ident_v and ident_v not in out:
            out.append(ident_v)
    return out


def _remove_state(state: Path, secret_only: bool) -> bool:
    """Remove the run's credential file (``secret_only``) or its whole state dir.

    Goes through checked directory descriptors; a state root that is not this
    user's private directory, or a state dir that is a symlink, is left alone
    and raises. Returns whether anything was removed.
    """
    root_fd = _open_root(state.parent, create=False)
    if root_fd is None:
        return False
    try:
        try:
            st = os.lstat(state.name, dir_fd=root_fd)
        except FileNotFoundError:
            return False
        if not stat.S_ISDIR(st.st_mode):
            raise ContainerError(f"state directory {state} is not a directory; left alone")
        if st.st_uid != os.getuid():
            raise ContainerError(f"state directory {state} is not this user's; left alone")
        if secret_only:
            key_fd = _open_sub(root_fd, state.name, 0o700, str(state), create=False)
            try:
                secret_fd = _open_sub(key_fd, "secret", 0o700, str(state / "secret"),
                                      create=False)
                if secret_fd is None:
                    return False
                try:
                    os.unlink(SECRET_FILE, dir_fd=secret_fd)
                    return True
                except FileNotFoundError:
                    return False
                finally:
                    os.close(secret_fd)
            finally:
                os.close(key_fd)
        key_fd = os.open(state.name, _DIR_FLAGS, dir_fd=root_fd)
        try:
            for dirpath, _dirs, _files, dfd in os.fwalk(dir_fd=key_fd):
                os.fchmod(dfd, 0o700)
        finally:
            os.close(key_fd)
        shutil.rmtree(state.name, dir_fd=root_fd)
        return True
    finally:
        os.close(root_fd)


def teardown(run_id: str, *, runner: Runner | None = None,
             state_root: str | os.PathLike | None = None) -> TeardownReport:
    """Remove the containers, networks and volumes labelled for ``run_id``.

    Idempotent; touches nothing without this run's label. The model credential
    file goes first, before docker is asked anything. Then containers (with
    their anonymous volumes, e.g. the sidecar's /var/lib/docker), networks,
    volumes, and finally ``<state_root>/<key>``. Every kind is tried even if an
    earlier one, or its listing, fails, and the state dir is removed in any
    case; then anything still listed, or any error, raises.
    """
    n = _names(run_id)
    runner = docker_runner if runner is None else runner
    state = _state_dir(state_root, n)
    removed: dict[str, list[str]] = {k: [] for k in ("containers", "networks", "volumes")}
    errors: list[str] = []
    state_removed = False
    try:
        try:
            _remove_state(state, secret_only=True)
        except (ContainerError, OSError) as exc:
            errors.append(f"credential file: {exc}")
        for kind in ("containers", "networks", "volumes"):
            try:
                found = _list(runner, kind, run_id)
            except ContainerError as exc:
                errors.append(str(exc))
                continue
            removed[kind] = found
            if found:
                res = runner(["docker", *_REMOVE[kind], *found], DEFAULT_TIMEOUT)
                if res.returncode != 0 and "no such" not in _err(res).lower():
                    errors.append(f"{kind}: {_err(res)}")
    finally:
        try:
            state_removed = _remove_state(state, secret_only=False)
        except (ContainerError, OSError) as exc:
            errors.append(f"state directory: {exc}")
    left: dict[str, list[str]] = {}
    for kind in ("containers", "networks", "volumes"):
        try:
            found = _list(runner, kind, run_id)
        except ContainerError as exc:
            errors.append(str(exc))
            continue
        if found:
            left[kind] = found
    if left or errors:
        detail = "; ".join(dict.fromkeys(
            errors + [f"{k} left: {', '.join(v)}" for k, v in left.items()]))
        raise ContainerError(f"teardown of {run_id} incomplete: {detail}")
    return TeardownReport(tuple(removed["containers"]), tuple(removed["networks"]),
                          tuple(removed["volumes"]), state_removed)


# ------------------------------------------------------------------ settings


@dataclass(frozen=True)
class ServiceSettings:
    """One test service of ``containers.sut`` (the SUT itself, ``db`` or ``wiremock``)."""

    image: str = ""
    port: int = 8080
    user: str = ""
    env: tuple[tuple[str, str], ...] = ()
    health_path: str = ""  # sut only: polled from the build container before tests run
    jacoco_exec_dir: str = ""  # sut only: where its pjacoco agent writes <test id>.exec
    jdbc_url: str = ""  # db only: what the generated tests connect to

    @classmethod
    def from_config(cls, c: Mapping[str, Any], where: str, require: bool) -> "ServiceSettings":
        if not isinstance(c, Mapping):
            raise ContainerError(f"{where} must be a mapping")
        port = c.get("port", 8080)
        if type(port) is not int or not 1 <= port <= 65535:
            raise ContainerError(f"{where}.port must be a port number")
        env = c.get("env") or {}
        if not isinstance(env, Mapping) or not all(
                isinstance(k, str) and isinstance(v, (str, int, float, bool))
                for k, v in env.items()):
            raise ContainerError(f"{where}.env must map names to plain values")
        s = cls(image=c.get("image") or "", port=port, user=c.get("user") or "",
                env=tuple((k, str(v).lower() if isinstance(v, bool) else str(v))
                          for k, v in env.items()),
                health_path=c.get("health_path") or "",
                jacoco_exec_dir=c.get("jacoco_exec_dir") or "",
                jdbc_url=c.get("jdbc_url") or "")
        if s.image:
            _check_image(s.image, require, f"{where}.image")
        if s.user:
            _check_user(s.user)
        if s.health_path and not re.fullmatch(r"/[A-Za-z0-9._~/-]*", s.health_path):
            raise ContainerError(f"{where}.health_path must be a plain absolute path")
        return s


@dataclass(frozen=True)
class ContainerSettings:
    """The ``containers`` section of the configuration (org policy only).

    ``allow_host_agent`` lets kiro run on this host when ``agent_image`` is
    empty (development only; the run notes it). ``sut``, ``sut.db`` and
    ``sut.wiremock`` are the test services generation needs
    (:meth:`generation_problem`).
    """

    agent_image: str = ""
    build_image: str = ""
    proxy_image: str = ""
    sidecar_image: str = ""
    sidecar_mode: str = "rootless"
    require_digest: bool = True
    model_api_hosts: tuple[str, ...] = ()
    registry_hosts: tuple[str, ...] = ()
    maven_repo: str = ""
    maven_hosts: tuple[str, ...] = ()
    state_root: str = ""
    allow_host_agent: bool = False
    jacoco_cli: str = "/opt/jacoco/jacococli.jar"
    sut: ServiceSettings = ServiceSettings()
    db: ServiceSettings = ServiceSettings(port=3306)
    wiremock: ServiceSettings = ServiceSettings()

    @classmethod
    def from_config(cls, cfg: Mapping[str, Any]) -> "ContainerSettings":
        c = dict(cfg.get("containers") or {})
        mode = c.get("sidecar_mode", "rootless")
        if mode not in SIDECAR_MODES:
            raise ContainerError(f"containers.sidecar_mode: unknown mode {str(mode)[:40]!r}")
        require = c.get("require_digest", True)
        if not isinstance(require, bool):
            raise ContainerError("containers.require_digest must be true or false")
        host_agent = c.get("allow_host_agent", False)
        if not isinstance(host_agent, bool):
            raise ContainerError("containers.allow_host_agent must be true or false")
        sut = dict(c.get("sut") or {})
        db = dict(sut.pop("db", None) or {})
        wiremock = dict(sut.pop("wiremock", None) or {})
        db.setdefault("port", 3306)
        jacoco_cli = c.get("jacoco_cli") or "/opt/jacoco/jacococli.jar"
        if not isinstance(jacoco_cli, str) or not jacoco_cli.startswith("/") or \
                _PATH_BAD.search(jacoco_cli):
            raise ContainerError("containers.jacoco_cli must be an absolute path in the "
                                 "build image")
        s = cls(
            agent_image=c.get("agent_image") or "", build_image=c.get("build_image") or "",
            proxy_image=c.get("proxy_image") or "", sidecar_image=c.get("sidecar_image") or "",
            sidecar_mode=mode, require_digest=require,
            model_api_hosts=_check_hosts(list(c.get("model_api_hosts") or []),
                                         "containers.model_api_hosts"),
            registry_hosts=_check_hosts(list(c.get("registry_hosts") or []),
                                        "containers.registry_hosts"),
            maven_repo=c.get("maven_repo") or "",
            maven_hosts=_check_hosts(list(c.get("maven_hosts") or []),
                                     "containers.maven_hosts"),
            state_root=c.get("state_root") or "", allow_host_agent=host_agent,
            jacoco_cli=jacoco_cli,
            sut=ServiceSettings.from_config(sut, "containers.sut", require),
            db=ServiceSettings.from_config(db, "containers.sut.db", require),
            wiremock=ServiceSettings.from_config(wiremock, "containers.sut.wiremock", require))
        if s.state_root and (not os.path.isabs(s.state_root)
                             or _PATH_BAD.search(s.state_root)):
            raise ContainerError("containers.state_root must be an absolute path "
                                 "without ':' or ','")
        for key in ("agent_image", "build_image", "proxy_image", "sidecar_image"):
            value = getattr(s, key)
            if value:
                _check_image(value, require, f"containers.{key}")
        if s.sut.jacoco_exec_dir and (not s.sut.jacoco_exec_dir.startswith("/")
                                      or _PATH_BAD.search(s.sut.jacoco_exec_dir)
                                      or ".." in s.sut.jacoco_exec_dir.split("/")):
            raise ContainerError("containers.sut.jacoco_exec_dir must be an absolute path")
        if s.db.jdbc_url and not re.fullmatch(
                r"jdbc:[a-z0-9]+://db(:[0-9]{1,5})?/[A-Za-z0-9_]+", s.db.jdbc_url):
            raise ContainerError("containers.sut.db.jdbc_url must be "
                                 "jdbc:<driver>://db[:port]/<database>")
        return s

    def generation_problem(self) -> str | None:
        """Why generated tests could not run here, or None.

        A generated REST test calls the SUT at ``http://sut:<port>``, writes its
        fixtures to the database ``db`` and its stubs to ``wiremock``, and its
        coverage comes from the SUT's exec files; all must be configured."""
        missing = [k for k, v in (("containers.build_image", self.build_image),
                                  ("containers.sut.image", self.sut.image),
                                  ("containers.sut.jacoco_exec_dir", self.sut.jacoco_exec_dir),
                                  ("containers.sut.db.image", self.db.image),
                                  ("containers.sut.wiremock.image", self.wiremock.image))
                   if not v]
        if missing:
            return ("generation needs the SUT, its database and WireMock as test services; "
                    "not set: " + ", ".join(missing))
        return None

    def require(self, *keys: str) -> None:
        """Refuse to go on when a needed image (or other setting) is empty."""
        missing = [k for k in keys if not getattr(self, k)]
        if missing:
            raise ContainerError("containers settings missing: " + ", ".join(
                f"containers.{k}" for k in missing))
