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
- ``-out``: an ordinary bridge. Only egress proxies join it; it is their one
  way out.

Egress proxy. A tinyproxy (1.11 or later) container per role, with
``FilterDefaultDeny Yes`` and one anchored regular expression per allowed host
(``^api\\.example\\.com$``); ``ConnectPort`` lists the allowed ports (443 unless
a host names another). The orchestrator writes its two files under
``<state_root>/<key>/egress-<role>/`` (directory 0755, files 0444; nothing
secret) and mounts them read-only. The proxy image is explicit; it must run
``tinyproxy``. An empty allow list means no proxy and no way out at all, never
"everything". tinyproxy filters by host only, so a port allowed for one host
is allowed for all of them.

Agent container: ``--read-only``, non-root ``--user``, ``--cap-drop ALL``,
``no-new-privileges``, the snapshot ``:ro`` at ``/snapshot`` (its only mount),
a ``noexec`` tmpfs at ``/tmp`` (``HOME``), ``--network <key>-agent``. It is
started by the ACP runner with :attr:`ContainerPlan.argv` (``--interactive``,
stdin/stdout carry ACP); :func:`run` only prepares its network and proxy.

Build container: ``--read-only`` root, the work directory as its only writable
mount (``/work``), an optional Maven repository read-only at ``/m2/ro``
(chained local repository: ``-Dmaven.repo.local=/tmp/m2
-Dmaven.repo.local.tail=/m2/ro``, Maven 3.9+; online URLs are refused, the
build has no route out), docker's default seccomp profile (nothing is
loosened), the run's test network, and with ``sidecar=True``
``DOCKER_HOST=tcp://sidecar-<key>:2376`` with TLS (client certificates read-only
from the run's certificate volume). It idles (``sleep infinity`` by default)
and gates run commands in it with :meth:`ContainerPlan.exec_argv`.

Sidecar daemon: a throwaway docker daemon (image explicit, e.g. docker:dind),
one per run, on the test network with TLS (``DOCKER_TLS_CERTDIR=/certs`` on a
labelled volume). Modes: ``rootless`` (rootless dind image; seccomp, AppArmor
and system paths unconfined, ``/dev/fuse`` and ``/dev/net/tun``; no
``--privileged``), ``sysbox`` (``--runtime sysbox-runc``) and ``privileged``
(``--privileged``, the only plan that has it). Containers it starts sit behind
it on the test network. The build container holds the daemon's client
certificate and so full control of that daemon; the certificate volume (CA key
included) gives nothing beyond that daemon, which is thrown away.

Images must be pinned (``name@sha256:<64 hex>`` or a local image id
``sha256:<64 hex>``) unless ``require_digest=False``; the plan records them
(:meth:`ContainerPlan.record`). There is no default image.
"""

from __future__ import annotations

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
                                                 env_for)

PREFIX = "agentic-bbtg"
LABEL_RUN = "agentic-bbtg.run"
LABEL_ROLE = "agentic-bbtg.role"
SIDECAR_MODES = ("rootless", "sysbox", "privileged")
ROLES = ("agent", "build", "proxy", "sidecar")

AGENT_USER = "10001:10001"
PROXY_USER = "65534:65534"
PROXY_PORT = 3128
SIDECAR_PORT = 2376
SNAPSHOT_MOUNT = "/snapshot"
WORK_MOUNT = "/work"
MAVEN_MOUNT = "/m2/ro"
CERTS_MOUNT = "/certs"
PROXY_CONF_MOUNT = "/etc/agentic-bbtg"
DEFAULT_STATE_ROOT = Path(tempfile.gettempdir()) / "agentic-bbtg-containers"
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
    for place in _FORBIDDEN_PLACES:
        for p in {place, os.path.realpath(place)}:
            if real == p or p.startswith(real.rstrip("/") + "/") or \
                    (p != "/" and real.startswith(p + "/")):
                raise ContainerError(f"{what}: {raw} is or holds a system place ({p})")
    return real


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


_HOST_NS_FLAGS = ("--pid", "--ipc", "--uts", "--userns", "--cgroupns", "--network", "--net")


def _check_argv(argv: Sequence[str], role: str, mode: str | None) -> tuple[str, ...]:
    """Invariants every docker argv of a plan keeps (backstop for the builders)."""
    argv = tuple(argv)
    if not argv or argv[0] != "docker":
        raise ContainerError("only the docker CLI is run")
    for i, a in enumerate(argv):
        if "docker.sock" in a.lower():
            raise ContainerError("the host docker socket is never mounted or named")
        nxt = argv[i + 1] if i + 1 < len(argv) else ""
        if a in _HOST_NS_FLAGS and nxt == "host" or \
                any(a == f"{f}=host" for f in _HOST_NS_FLAGS):
            raise ContainerError(f"host namespace refused: {a}")
        if a == "--cap-add" or a.startswith("--cap-add="):
            raise ContainerError("no capability is ever added")
        if a == "--privileged" or a.startswith("--privileged="):
            if not (role == "sidecar" and mode == "privileged"):
                raise ContainerError("--privileged only for a privileged sidecar")
        if (a == "--device" or a.startswith("--device=")) and not (
                role == "sidecar" and mode == "rootless"):
            raise ContainerError("devices only for a rootless sidecar")
        if a == "--security-opt" and "unconfined" in nxt and not (
                role == "sidecar" and mode == "rootless"):
            raise ContainerError("unconfined security options only for a rootless sidecar")
        if a in ("--volume", "-v", "--mount") and nxt.split(":", 1)[0] in ("/", ""):
            raise ContainerError("mounting the host root is refused")
    if argv[:2] == ("docker", "run") and role in ("agent", "build", "proxy"):
        for need in ("--read-only", "--user"):
            if need not in argv:
                raise ContainerError(f"{role} container needs {need}")
        if ("--cap-drop", "ALL") not in zip(argv, argv[1:]):
            raise ContainerError(f"{role} container needs --cap-drop ALL")
        if ("--security-opt", "no-new-privileges") not in zip(argv, argv[1:]):
            raise ContainerError(f"{role} container needs no-new-privileges")
    return argv


# ------------------------------------------------------------------ plans


@dataclass(frozen=True)
class Step:
    """One thing :func:`run` does.

    ``kind``: ``docker`` (run ``argv``), ``ensure-network`` (create ``network``
    unless this run already has it; ``internal`` must match), ``file`` (write
    ``content`` to ``path``, 0444, in a 0755 directory) or ``wait`` (repeat
    ``argv`` until it succeeds or ``timeout`` passes).
    """

    kind: str
    argv: tuple[str, ...] = ()
    network: str = ""
    internal: bool = True
    role: str = ""
    path: str = ""
    content: str = ""
    timeout: float = DEFAULT_TIMEOUT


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
                "env_names": sorted(self.env)}

    # --------------------------------------------------------------- agent

    @classmethod
    def for_agent(cls, run_id: str, snapshot: str | os.PathLike, image: str,
                  allow_hosts: Sequence[str], *, command: Sequence[str] = ("kiro-cli", "acp"),
                  proxy_image: str | None = None, require_digest: bool = True,
                  state_root: str | os.PathLike | None = None) -> "ContainerPlan":
        n = _names(run_id)
        image = _check_image(image, require_digest, "agent image")
        snap = _check_dir(snapshot, "snapshot")
        hosts = _check_hosts(allow_hosts, "agent allow list")
        cmd = _check_command(command, "agent command")
        state = _state_dir(state_root, n)
        images = {"agent": image}
        steps: list[Step] = []
        env = env_for("agent")
        if hosts:
            if proxy_image is None:
                raise ContainerError("an allow list needs proxy_image (the egress proxy)")
            images["proxy"] = _check_image(proxy_image, require_digest, "proxy image")
            proxy, proxy_steps = _egress(n, "agent", n.agent_net, hosts, images["proxy"], state)
            steps += proxy_steps
            env.update(_proxy_env(proxy))
        else:
            steps.append(Step("ensure-network", network=n.agent_net, internal=True, role="agent"))
        name = n.part("agent")
        argv = ["docker", "run", "--interactive", "--rm", "--name", name, *n.labels("agent"),
                "--init", "--user", AGENT_USER, "--read-only", "--cap-drop", "ALL",
                "--security-opt", "no-new-privileges", "--pids-limit", "512",
                "--tmpfs", "/tmp:rw,noexec,nosuid,nodev,size=256m",
                "--volume", f"{snap}:{SNAPSHOT_MOUNT}:ro", "--workdir", SNAPSHOT_MOUNT,
                "--network", n.agent_net, *_env_args(env, "agent"), image, *cmd]
        return cls(run_id, n.key, "agent", name, _check_argv(argv, "agent", None),
                   tuple(steps), env, images, hosts, None, str(state), SNAPSHOT_MOUNT)

    # --------------------------------------------------------------- build

    @classmethod
    def for_build(cls, run_id: str, workdir: str | os.PathLike, image: str,
                  maven_repo: str | os.PathLike | None, test_net: bool | str = True, *,
                  sidecar: bool = False, user: str | None = None,
                  idle_command: Sequence[str] = ("sleep", "infinity"),
                  require_digest: bool = True) -> "ContainerPlan":
        n = _names(run_id)
        image = _check_image(image, require_digest, "build image")
        work = _check_dir(workdir, "build work directory")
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
        if maven_repo is not None:
            if isinstance(maven_repo, str) and re.match(r"[a-z][a-z0-9+.-]*://", maven_repo, re.I):
                raise ContainerError("the build has no route out: give a local Maven "
                                     "repository directory, not a URL")
            repo = _check_dir(maven_repo, "Maven repository")
            if repo == work or repo.startswith(work + "/") or work.startswith(repo + "/"):
                raise ContainerError("the Maven repository and the work directory must not overlap")
            volumes += ["--volume", f"{repo}:{MAVEN_MOUNT}:ro"]
            env["MAVEN_OPTS"] = f"-Dmaven.repo.local=/tmp/m2 -Dmaven.repo.local.tail={MAVEN_MOUNT}"
        steps: list[Step] = []
        if network is not None:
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
                "--network", network or "none", *_env_args(env, "build"), image, *idle]
        argv_t = _check_argv(argv, "build", None)
        steps.append(Step("docker", argv_t))
        return cls(run_id, n.key, "build", name, argv_t, tuple(steps), env,
                   {"build": image}, (), None, "", WORK_MOUNT)

    # --------------------------------------------------------------- sidecar

    @classmethod
    def sidecar_daemon(cls, run_id: str, mode: str, *, image: str,
                       registry_hosts: Sequence[str] = (), proxy_image: str | None = None,
                       require_digest: bool = True,
                       state_root: str | os.PathLike | None = None) -> "ContainerPlan":
        n = _names(run_id)
        if not isinstance(mode, str) or mode not in SIDECAR_MODES:
            raise ContainerError(f"unknown sidecar mode {str(mode)[:40]!r}; "
                                 f"one of {', '.join(SIDECAR_MODES)}")
        image = _check_image(image, require_digest, "sidecar image")
        hosts = _check_hosts(registry_hosts, "sidecar registry hosts")
        state = _state_dir(state_root, n)
        images = {"sidecar": image}
        steps = [Step("ensure-network", network=n.test_net, internal=True, role="sidecar")]
        env = env_for("sidecar")
        env["DOCKER_TLS_CERTDIR"] = CERTS_MOUNT
        egress_net = n.part("sidecar-egress")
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
            "rootless": ["--security-opt", "seccomp=unconfined",
                         "--security-opt", "apparmor=unconfined",
                         "--security-opt", "systempaths=unconfined",
                         "--device", "/dev/fuse", "--device", "/dev/net/tun"],
        }[mode]
        name = n.part("sidecar")
        argv = _check_argv(
            ["docker", "run", "--detach", "--name", name, *n.labels("sidecar"),
             "--hostname", n.sidecar_alias, "--network", n.test_net,
             "--network-alias", n.sidecar_alias, *mode_args,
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
                   hosts, mode, str(state), "")


def _state_dir(state_root: str | os.PathLike | None, n: _Names) -> Path:
    root = Path(DEFAULT_STATE_ROOT if state_root is None else state_root)
    if not root.is_absolute() or _PATH_BAD.search(str(root)):
        raise ContainerError("state root must be an absolute path without ':' or ','")
    return root / n.key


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


def _write_file(plan: ContainerPlan, step: Step) -> None:
    path = Path(step.path)
    state = Path(plan.state_dir)
    if not plan.state_dir or path.parent.parent != state:
        raise ContainerError("file outside the run's state directory")
    root = state.parent
    root.mkdir(parents=True, exist_ok=True, mode=0o755)
    for d in (state, path.parent):
        try:
            os.mkdir(d, 0o755)
        except FileExistsError:
            pass
        st = os.lstat(d)
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
            raise ContainerError(f"state directory {d} is not a directory of this user")
        os.chmod(d, 0o755)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "w") as f:
            f.write(step.content)
        os.chmod(tmp, 0o444)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def run(plan: ContainerPlan, *, runner: Runner | None = None,
        sleep: Callable[[float], Any] = time.sleep,
        clock: Callable[[], float] = time.monotonic) -> None:
    """Carry out ``plan``'s steps in order; stop at the first failure.

    Resources made before a failure stay, labelled: call :func:`teardown`.
    The agent container itself is not started here (see the module doc).
    """
    runner = docker_runner if runner is None else runner
    for step in plan.steps:
        if step.kind == "ensure-network":
            _ensure_network(runner, plan, step)
        elif step.kind == "file":
            _write_file(plan, step)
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


def teardown(run_id: str, *, runner: Runner | None = None,
             state_root: str | os.PathLike | None = None) -> TeardownReport:
    """Remove the containers, networks and volumes labelled for ``run_id``.

    Idempotent; touches nothing without this run's label. Containers go first
    (with their anonymous volumes, e.g. the sidecar's /var/lib/docker), then
    networks, then volumes, then ``<state_root>/<key>``. Every kind is tried
    even if an earlier one fails; anything still listed afterwards raises.
    """
    n = _names(run_id)
    runner = docker_runner if runner is None else runner
    removed: dict[str, list[str]] = {}
    errors: list[str] = []
    for kind in ("containers", "networks", "volumes"):
        found = _list(runner, kind, run_id)
        removed[kind] = found
        if found:
            res = runner(["docker", *_REMOVE[kind], *found], DEFAULT_TIMEOUT)
            if res.returncode != 0 and "no such" not in _err(res).lower():
                errors.append(f"{kind}: {_err(res)}")
    state = _state_dir(state_root, n)
    state_removed = False
    if os.path.lexists(state):
        st = os.lstat(state)
        if not stat.S_ISDIR(st.st_mode):
            errors.append(f"state directory {state} is not a directory; left alone")
        else:
            for dirpath, dirnames, filenames in os.walk(state):
                os.chmod(dirpath, 0o755)
            shutil.rmtree(state)
            state_removed = True
    left = {kind: _list(runner, kind, run_id) for kind in ("containers", "networks", "volumes")}
    left = {k: v for k, v in left.items() if v}
    if left or errors:
        detail = "; ".join(errors + [f"{k} left: {', '.join(v)}" for k, v in left.items()])
        raise ContainerError(f"teardown of {run_id} incomplete: {detail}")
    return TeardownReport(tuple(removed["containers"]), tuple(removed["networks"]),
                          tuple(removed["volumes"]), state_removed)


# ------------------------------------------------------------------ settings


@dataclass(frozen=True)
class ContainerSettings:
    """The ``containers`` section of the configuration (org policy only)."""

    agent_image: str = ""
    build_image: str = ""
    proxy_image: str = ""
    sidecar_image: str = ""
    sidecar_mode: str = "rootless"
    require_digest: bool = True
    model_api_hosts: tuple[str, ...] = ()
    registry_hosts: tuple[str, ...] = ()
    maven_repo: str = ""

    @classmethod
    def from_config(cls, cfg: Mapping[str, Any]) -> "ContainerSettings":
        c = dict(cfg.get("containers") or {})
        mode = c.get("sidecar_mode", "rootless")
        if mode not in SIDECAR_MODES:
            raise ContainerError(f"containers.sidecar_mode: unknown mode {str(mode)[:40]!r}")
        require = c.get("require_digest", True)
        if not isinstance(require, bool):
            raise ContainerError("containers.require_digest must be true or false")
        s = cls(
            agent_image=c.get("agent_image") or "", build_image=c.get("build_image") or "",
            proxy_image=c.get("proxy_image") or "", sidecar_image=c.get("sidecar_image") or "",
            sidecar_mode=mode, require_digest=require,
            model_api_hosts=_check_hosts(list(c.get("model_api_hosts") or []),
                                         "containers.model_api_hosts"),
            registry_hosts=_check_hosts(list(c.get("registry_hosts") or []),
                                        "containers.registry_hosts"),
            maven_repo=c.get("maven_repo") or "")
        for key in ("agent_image", "build_image", "proxy_image", "sidecar_image"):
            value = getattr(s, key)
            if value:
                _check_image(value, require, f"containers.{key}")
        return s

    def require(self, *keys: str) -> None:
        """Refuse to go on when a needed image (or other setting) is empty."""
        missing = [k for k in keys if not getattr(self, k)]
        if missing:
            raise ContainerError("containers settings missing: " + ", ".join(
                f"containers.{k}" for k in missing))
