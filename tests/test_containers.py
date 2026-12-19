"""Task 19: per-run containers, egress allow list, sidecar daemon (spec '가드레일 다섯 겹' 1, 2).

Unit tests build plans and check the docker CLI arguments, and drive ``run`` and
``teardown`` against an in-memory fake docker. Tests marked ``docker`` need a
real docker daemon (deselected by default; see the end of this file).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest
import yaml

from agentic_bbtg.config.load import load_defaults
from agentic_bbtg.guardrails import containers as C
from agentic_bbtg.guardrails.containers import (ContainerError, ContainerPlan,
                                                ContainerSettings, docker_key,
                                                run, teardown)
from agentic_bbtg.guardrails.credentials import is_credential_name

DIGEST = "sha256:" + "a" * 64
AGENT_IMG = "registry.example.com/agent@" + DIGEST
BUILD_IMG = "registry.example.com/build@" + "sha256:" + "b" * 64
PROXY_IMG = "registry.example.com/egress@" + "sha256:" + "c" * 64
DIND_IMG = "registry.example.com/dind@" + "sha256:" + "d" * 64
RUN = "run-1"
FIXTURES = Path(__file__).parent / "fixtures" / "bypass" / "containers.yaml"


@pytest.fixture
def snap(tmp_path: Path) -> Path:
    d = tmp_path / "snapshot"
    d.mkdir()
    (d / "a.txt").write_text("a\n")
    return d


@pytest.fixture
def work(tmp_path: Path) -> Path:
    d = tmp_path / "work"
    d.mkdir()
    return d


@pytest.fixture
def m2(tmp_path: Path) -> Path:
    d = tmp_path / "m2"
    d.mkdir()
    return d


@pytest.fixture
def state(tmp_path: Path) -> Path:
    return tmp_path / "state"


def agent(snap, state, hosts=("api.example.com",), **kw):
    kw.setdefault("command", ["kiro-cli", "acp"])
    kw.setdefault("proxy_image", PROXY_IMG)
    return ContainerPlan.for_agent(kw.pop("run_id", RUN), snap, kw.pop("image", AGENT_IMG),
                                   hosts, state_root=state, **kw)


def build(work, m2, **kw):
    kw.setdefault("user", "1000:1000")
    return ContainerPlan.for_build(kw.pop("run_id", RUN), work, kw.pop("image", BUILD_IMG),
                                   m2, kw.pop("test_net", True), **kw)


def sidecar(state, mode="rootless", **kw):
    kw.setdefault("image", DIND_IMG)
    return ContainerPlan.sidecar_daemon(kw.pop("run_id", RUN), mode, state_root=state, **kw)


def all_plans(snap, work, m2, state):
    return [agent(snap, state), agent(snap, state, hosts=()),
            build(work, m2), build(work, m2, sidecar=True), build(work, None, test_net=False),
            sidecar(state, "rootless"), sidecar(state, "sysbox"),
            sidecar(state, "privileged"),
            sidecar(state, "sysbox", registry_hosts=["registry-1.docker.io"],
                    proxy_image=PROXY_IMG)]


def flag_values(argv, flag):
    """Values of ``flag`` (``--flag v`` and ``--flag=v``) in one argv."""
    out = []
    for i, a in enumerate(argv):
        if a == flag and i + 1 < len(argv):
            out.append(argv[i + 1])
        elif a.startswith(flag + "="):
            out.append(a[len(flag) + 1:])
    return out


def runs_of(plan):
    """Every ``docker run`` argv of a plan (steps and the main argv)."""
    return [a for a in plan.all_argv() if a[:2] == ("docker", "run")]


def main_env(plan):
    return dict(e.split("=", 1) for e in flag_values(plan.argv, "--env"))


# --- the plan's own unit tests ------------------------------------------------


def test_no_plan_mounts_the_docker_socket(snap, work, m2, state):
    for plan in all_plans(snap, work, m2, state):
        for argv in plan.all_argv():
            assert not any("docker.sock" in a.lower() for a in argv), argv
            for v in flag_values(argv, "--volume") + flag_values(argv, "--mount"):
                assert not v.startswith(("/var/run", "/run")), v


def test_privileged_only_for_privileged_sidecar(snap, work, m2, state):
    for plan in all_plans(snap, work, m2, state):
        for argv in plan.all_argv():
            privileged = "--privileged" in argv or any(a.startswith("--privileged=") for a in argv)
            is_priv_sidecar = (argv[:2] == ("docker", "run") and plan.role == "sidecar"
                               and plan.mode == "privileged" and plan.name in argv)
            assert privileged == is_priv_sidecar, (plan.role, plan.mode, argv)


def test_agent_container_hardening(snap, state):
    plan = agent(snap, state)
    argv = plan.argv
    assert argv[:2] == ("docker", "run")
    assert "--read-only" in argv
    assert f"{os.path.realpath(snap)}:/snapshot:ro" in flag_values(argv, "--volume")
    assert flag_values(argv, "--volume") == [f"{os.path.realpath(snap)}:/snapshot:ro"]
    user = flag_values(argv, "--user")
    assert user and not user[0].startswith("0") and user[0].split(":")[0] != "root"
    assert flag_values(argv, "--cap-drop") == ["ALL"]
    assert "no-new-privileges" in flag_values(argv, "--security-opt")
    assert flag_values(argv, "--network") == [f"agentic-bbtg-{RUN}-agent"]
    assert "--interactive" in argv
    assert not flag_values(argv, "--cap-add")
    assert argv[-3:] == (AGENT_IMG, "kiro-cli", "acp")


def test_agent_tmpfs_is_noexec(snap, state):
    for t in flag_values(agent(snap, state).argv, "--tmpfs"):
        assert "noexec" in t and "nosuid" in t


def test_agent_network_is_internal_and_proxy_is_the_only_way_out(snap, state):
    plan = agent(snap, state)
    nets = {s.network: s.internal for s in plan.steps if s.kind == "ensure-network"}
    assert nets[f"agentic-bbtg-{RUN}-agent"] is True
    assert nets[f"agentic-bbtg-{RUN}-out"] is False
    proxy = f"agentic-bbtg-{RUN}-egress-agent"
    connects = [a for a in plan.all_argv() if a[:3] == ("docker", "network", "connect")]
    assert connects == [("docker", "network", "connect", f"agentic-bbtg-{RUN}-out", proxy)]
    # Nothing else ever joins the outbound network.
    for argv in runs_of(plan):
        if proxy not in argv:
            assert f"agentic-bbtg-{RUN}-out" not in flag_values(argv, "--network")
    env = main_env(plan)
    assert env["HTTPS_PROXY"] == env["https_proxy"] == f"http://{proxy}:3128"
    assert env["HTTP_PROXY"] == env["http_proxy"] == f"http://{proxy}:3128"
    assert plan.allow_hosts == ("api.example.com",)


def test_proxy_container_is_hardened(snap, state):
    plan = agent(snap, state)
    (proxy_run,) = [a for a in runs_of(plan) if a is not plan.argv]
    assert "--read-only" in proxy_run
    assert flag_values(proxy_run, "--cap-drop") == ["ALL"]
    assert flag_values(proxy_run, "--network") == [f"agentic-bbtg-{RUN}-agent"]
    assert flag_values(proxy_run, "--user")[0].split(":")[0] not in ("0", "root")
    assert all(v.endswith(":ro") for v in flag_values(proxy_run, "--volume"))
    assert PROXY_IMG in proxy_run


def test_proxy_config_denies_by_default_and_anchors_hosts(snap, state):
    plan = agent(snap, state, hosts=["api.example.com", "Models.Example.com:8443"])
    files = {Path(s.path).name: s.content for s in plan.steps if s.kind == "file"}
    conf, filt = files["tinyproxy.conf"], files["filter"]
    assert re.search(r"^FilterDefaultDeny Yes$", conf, re.M)
    assert re.search(r"^FilterURLs Off$", conf, re.M)
    assert re.search(r"^ConnectPort 443$", conf, re.M)
    assert re.search(r"^ConnectPort 8443$", conf, re.M)
    assert filt.splitlines() == [r"^api\.example\.com$", r"^models\.example\.com$"]
    for s in plan.steps:
        if s.kind == "file":
            assert Path(s.path).parent.parent == state / docker_key(RUN)


def test_empty_allow_list_means_no_egress_at_all(snap, state):
    plan = agent(snap, state, hosts=())
    assert not [s for s in plan.steps if s.kind == "file" and "kiro-agents" in s.path]
    assert not [a for a in plan.all_argv() if a[:3] == ("docker", "network", "connect")]
    assert len(runs_of(plan)) == 1
    env = main_env(plan)
    assert not {k for k in env if "proxy" in k.lower()}
    nets = {s.network: s.internal for s in plan.steps if s.kind == "ensure-network"}
    assert nets == {f"agentic-bbtg-{RUN}-agent": True}


def test_allow_list_must_be_given(snap, state):
    with pytest.raises(ContainerError):
        agent(snap, state, hosts=None)
    with pytest.raises(ContainerError):
        agent(snap, state, hosts="api.example.com")   # a string is not a list


def test_allow_list_needs_a_proxy_image(snap, state):
    with pytest.raises(ContainerError):
        agent(snap, state, proxy_image=None)


@pytest.mark.parametrize("host", [
    "*", "*.example.com", "http://api.example.com", "https://api.example.com/",
    "user@api.example.com", "user:pw@api.example.com", "api example.com", "",
    "api.example.com:0", "api.example.com:99999", "api.example.com:", "-api.example.com",
    "api.example.com\n", "api.example.com\nFilterDefaultDeny No", "[::1]", "::1",
    "api..example.com", "api.example.com.", "a" * 64 + ".example.com", "api_x.example.com",
    "api.example.com/path", "agentic-bbtg-run-1-egress-agent", 42,
])
def test_bad_allow_hosts_refused(snap, state, host):
    with pytest.raises(ContainerError):
        agent(snap, state, hosts=[host])


def test_allow_hosts_normalised_and_deduplicated(snap, state):
    plan = agent(snap, state, hosts=["API.Example.com", "api.example.com", "10.0.0.5:8000"])
    assert plan.allow_hosts == ("api.example.com", "10.0.0.5:8000")


def test_agent_command_checked(snap, state):
    for bad in ([], ["-v"], ["kiro-cli", "a\x00b"], "kiro-cli acp", [""]):
        with pytest.raises(ContainerError):
            agent(snap, state, command=bad)


# --- build container ------------------------------------------------------------


def test_build_container_hardening(work, m2):
    plan = build(work, m2)
    argv = plan.argv
    assert "--read-only" in argv
    vols = flag_values(argv, "--volume")
    assert f"{os.path.realpath(work)}:/work" in vols
    assert f"{os.path.realpath(m2)}:/m2/ro:ro" in vols
    # The work directory is the only writable mount.
    assert [v for v in vols if not v.endswith(":ro")] == [f"{os.path.realpath(work)}:/work"]
    assert not [o for o in flag_values(argv, "--security-opt") if o.startswith("seccomp")]
    assert flag_values(argv, "--cap-drop") == ["ALL"]
    assert "no-new-privileges" in flag_values(argv, "--security-opt")
    assert flag_values(argv, "--network") == [f"agentic-bbtg-{RUN}-test"]
    assert flag_values(argv, "--user") == ["1000:1000"]
    env = main_env(plan)
    assert "DOCKER_HOST" not in env
    assert "-Dmaven.repo.local.tail=/m2/ro" in env["MAVEN_OPTS"]
    nets = {s.network: s.internal for s in plan.steps if s.kind == "ensure-network"}
    assert nets == {f"agentic-bbtg-{RUN}-test": True}
    assert plan.argv in plan.all_argv()


def test_build_with_sidecar_reaches_only_its_daemon_over_tls(work, m2):
    plan = build(work, m2, sidecar=True)
    env = main_env(plan)
    assert env["DOCKER_HOST"] == f"tcp://sidecar-{RUN}:2376"
    assert env["DOCKER_TLS_VERIFY"] == "1"
    assert env["DOCKER_CERT_PATH"] == "/certs/client"
    assert f"agentic-bbtg-{RUN}-certs:/certs:ro" in flag_values(plan.argv, "--volume")


def test_build_without_test_net_has_no_network(work):
    plan = build(work, None, test_net=False)
    assert flag_values(plan.argv, "--network") == ["none"]
    assert not [s for s in plan.steps if s.kind == "ensure-network"]


def test_build_sidecar_needs_test_net(work):
    with pytest.raises(ContainerError):
        build(work, None, test_net=False, sidecar=True)


def test_build_test_net_must_be_this_runs_network(work):
    plan = build(work, None, test_net=f"agentic-bbtg-{RUN}-test")
    assert flag_values(plan.argv, "--network") == [f"agentic-bbtg-{RUN}-test"]
    for other in ("bridge", "host", "agentic-bbtg-run-2-test", "none"):
        with pytest.raises(ContainerError):
            build(work, None, test_net=other)


def test_build_refuses_root(work, monkeypatch):
    for user in ("0:0", "0", "root", "0:1000", "root:root", "1000", "a:b", "-1:1"):
        with pytest.raises(ContainerError):
            build(work, None, user=user)
    monkeypatch.setattr(C.os, "getuid", lambda: 0)
    monkeypatch.setattr(C.os, "getgid", lambda: 0)
    with pytest.raises(ContainerError):
        ContainerPlan.for_build(RUN, work, BUILD_IMG, None, True)


def test_build_default_user_is_the_orchestrators(work, monkeypatch):
    monkeypatch.setattr(C.os, "getuid", lambda: 1234)
    monkeypatch.setattr(C.os, "getgid", lambda: 5678)
    plan = ContainerPlan.for_build(RUN, work, BUILD_IMG, None, True)
    assert flag_values(plan.argv, "--user") == ["1234:5678"]


def test_build_maven_repo_url_refused(work):
    with pytest.raises(ContainerError):
        build(work, "https://maven.example.com/repo")


def test_build_exec_argv(work):
    plan = build(work, None)
    assert plan.exec_argv(["mvn", "-o", "test"]) == [
        "docker", "exec", "--workdir", "/work", f"agentic-bbtg-{RUN}-build", "mvn", "-o", "test"]
    for bad in ([], ["-it"], "mvn test", ["mvn", "a\x00"]):
        with pytest.raises(ContainerError):
            plan.exec_argv(bad)
    with pytest.raises(ContainerError):
        agent(work, None).exec_argv(["ls"])


# --- sidecar daemon ---------------------------------------------------------------


def _sidecar_run(plan):
    (argv,) = [a for a in runs_of(plan) if plan.name in a]
    return argv


@pytest.mark.parametrize("mode", ["rootless", "sysbox", "privileged"])
def test_sidecar_dns_goes_nowhere(state, mode):
    """Containers the sidecar daemon starts inherit its resolver: no DNS out."""
    assert flag_values(_sidecar_run(sidecar(state, mode)), "--dns") == [C.BLACKHOLE_DNS]


def test_sidecar_modes(state):
    rootless = _sidecar_run(sidecar(state, "rootless"))
    sysbox = _sidecar_run(sidecar(state, "sysbox"))
    privileged = _sidecar_run(sidecar(state, "privileged"))
    assert "--privileged" not in rootless and "--privileged" not in sysbox
    assert "--privileged" in privileged
    assert flag_values(sysbox, "--runtime") == ["sysbox-runc"]
    assert not flag_values(rootless, "--runtime") and not flag_values(privileged, "--runtime")


@pytest.mark.parametrize("mode", ["host", "", "PRIVILEGED", None, "rootful", "privileged "])
def test_unknown_sidecar_mode_refused(state, mode):
    with pytest.raises(ContainerError):
        sidecar(state, mode)


def test_sidecar_tls_name_and_network(state):
    plan = sidecar(state, "sysbox")
    argv = _sidecar_run(plan)
    assert flag_values(argv, "--hostname") == [f"sidecar-{RUN}"]
    assert flag_values(argv, "--network-alias") == [f"sidecar-{RUN}"]
    assert flag_values(argv, "--network") == [f"agentic-bbtg-{RUN}-test"]
    assert "DOCKER_TLS_CERTDIR=/certs" in flag_values(argv, "--env")
    assert f"agentic-bbtg-{RUN}-certs:/certs" in flag_values(argv, "--volume")
    assert "--detach" in argv
    waits = [s for s in plan.steps if s.kind == "wait"]
    assert waits and f"tcp://sidecar-{RUN}:2376" in waits[0].argv
    assert "--tlsverify" in waits[0].argv
    # No egress without registry hosts: the daemon cannot pull.
    assert not [a for a in plan.all_argv() if a[:3] == ("docker", "network", "connect")]
    assert not [k for k in dict(e.split("=", 1) for e in flag_values(argv, "--env"))
                if "proxy" in k.lower()]


def test_sidecar_registry_through_its_own_proxy(state):
    plan = sidecar(state, "sysbox", registry_hosts=["registry-1.docker.io", "auth.docker.io"],
                   proxy_image=PROXY_IMG)
    argv = _sidecar_run(plan)
    env = dict(e.split("=", 1) for e in flag_values(argv, "--env"))
    proxy = f"agentic-bbtg-{RUN}-egress-sidecar"
    assert env["HTTPS_PROXY"] == f"http://{proxy}:3128"
    connects = [a for a in plan.all_argv() if a[:3] == ("docker", "network", "connect")]
    assert ("docker", "network", "connect", f"agentic-bbtg-{RUN}-out", proxy) in connects
    assert ("docker", "network", "connect", f"agentic-bbtg-{RUN}-sidecar-egress",
            plan.name) in connects
    nets = {s.network: s.internal for s in plan.steps if s.kind == "ensure-network"}
    assert nets[f"agentic-bbtg-{RUN}-sidecar-egress"] is True
    assert nets[f"agentic-bbtg-{RUN}-test"] is True
    with pytest.raises(ContainerError):
        sidecar(state, "sysbox", registry_hosts=["registry-1.docker.io"], proxy_image=None)


def test_sidecar_never_gets_build_or_agent_networks(state):
    for argv in sidecar(state, "privileged").all_argv():
        assert f"agentic-bbtg-{RUN}-agent" not in argv
        assert f"agentic-bbtg-{RUN}-out" not in flag_values(argv, "--network")


# --- names, images, paths -----------------------------------------------------------


@pytest.mark.parametrize("run_id", [
    "", "../x", "a/b", "a b", "-rm", "a\nb", "x" * 201, "a=b", ".hidden", "a..b", None, 7,
    "a;b", "a$b", "é",
])
def test_unsafe_run_id_refused(snap, work, state, run_id):
    with pytest.raises(ContainerError):
        agent(snap, state, run_id=run_id)
    with pytest.raises(ContainerError):
        build(work, None, run_id=run_id)
    with pytest.raises(ContainerError):
        sidecar(state, run_id=run_id)
    with pytest.raises(ContainerError):
        teardown(run_id, runner=FakeDocker(), state_root=state)


def test_docker_key_is_dns_safe_and_distinct():
    assert docker_key("run-1") == "run-1"
    keys = {docker_key(r) for r in ("Run-1", "run-1", "run_1", "run.1", "RUN.1", "x" * 200)}
    assert len(keys) == 6
    for r in ("Run-1", "run_1", "run.1", "x" * 200, "20261218T101500Z_pr.42"):
        k = docker_key(r)
        assert re.fullmatch(r"[a-z0-9]([a-z0-9-]{0,53}[a-z0-9])?", k), k
        assert hashlib.sha256(r.encode()).hexdigest()[:10] in k


def test_labels_carry_the_exact_run_id(snap, state):
    plan = agent(snap, state, run_id="Run_1.x")
    for argv in runs_of(plan):
        assert "agentic-bbtg.run=Run_1.x" in flag_values(argv, "--label")


@pytest.mark.parametrize("image", [
    "", "-v", "--privileged", "alpine", "alpine:3.20", "registry.example.com/agent:latest",
    "alpine@sha256:" + "a" * 63, "alpine@sha256:" + "A" * 64, "alpine@sha512:" + "a" * 64,
    "alpine @sha256:" + "a" * 64, "alp\nine@" + DIGEST, None, ["alpine"],
])
def test_unpinned_or_bad_image_refused(snap, state, image):
    with pytest.raises(ContainerError):
        agent(snap, state, image=image)


def test_pinned_images_accepted_and_recorded(snap, work, state):
    plan = agent(snap, state, image="alpine@" + DIGEST)
    assert plan.images == {"agent": "alpine@" + DIGEST, "proxy": PROXY_IMG}
    plan = build(work, None, image=DIGEST)            # a local image id is pinned too
    assert plan.images == {"build": DIGEST}
    assert sidecar(state).images == {"sidecar": DIND_IMG}
    record = plan.record()
    assert record["images"] == {"build": DIGEST} and record["role"] == "build"
    json.dumps(record)


def test_unpinned_image_allowed_only_when_asked(snap, state):
    plan = agent(snap, state, image="alpine:3.20", require_digest=False,
                 proxy_image="registry.example.com/egress:1")
    assert plan.images["agent"] == "alpine:3.20"
    assert plan.record()["pinned"] is False
    assert agent(snap, state).record()["pinned"] is True
    with pytest.raises(ContainerError):
        agent(snap, state, image="-v", require_digest=False)


def test_snapshot_path_checks(tmp_path, state):
    for bad in ("/", "/var/run", "/var", "/run", "/etc", "/proc", "relative/dir",
                str(tmp_path / "missing")):
        with pytest.raises(ContainerError):
            agent(bad, state)
    f = tmp_path / "file"
    f.write_text("x")
    with pytest.raises(ContainerError):
        agent(f, state)
    for name in ("a:b", "a,b", "a\nb"):
        d = tmp_path / name
        d.mkdir()
        with pytest.raises(ContainerError):
            agent(d, state)
    link = tmp_path / "link"
    link.symlink_to("/etc")
    with pytest.raises(ContainerError):
        agent(link, state)


def test_workdir_and_maven_path_checks(tmp_path, work):
    for bad in ("/", "/var/run", "/var/lib/docker", "/usr", "rel", str(tmp_path / "nope")):
        with pytest.raises(ContainerError):
            build(bad, None)
        with pytest.raises(ContainerError):
            build(work, bad)
    with pytest.raises(ContainerError):
        build(work, work)              # the work dir cannot also be the read-only repo


def test_every_created_resource_is_labelled(snap, work, m2, state):
    for plan in all_plans(snap, work, m2, state):
        for argv in plan.all_argv():
            if argv[:2] == ("docker", "run") or argv[:3] in (("docker", "volume", "create"),):
                assert f"agentic-bbtg.run={RUN}" in flag_values(argv, "--label"), argv
                assert flag_values(argv, "--label")[1].startswith("agentic-bbtg.role=")


def test_container_env_has_no_credentials(snap, work, m2, state, monkeypatch):
    secrets = {"GITHUB_TOKEN": "ghp_example0000000000001", "JIRA_TOKEN": "jira-example-0002",
               "AWS_SECRET_ACCESS_KEY": "aws-example-0003", "KIRO_API_KEY": "kiro-example-0004",
               "AWS_ACCESS_KEY_ID": "AKIAEXAMPLE00000005", "GH_TOKEN": "gho_example000006"}
    for k, v in secrets.items():
        monkeypatch.setenv(k, v)
    for plan in all_plans(snap, work, m2, state):
        for argv in plan.all_argv():
            for e in flag_values(argv, "--env"):
                name, _, value = e.partition("=")
                assert not is_credential_name(name), e
                assert not any(s in value for s in secrets.values()), e
            joined = "\n".join(argv)
            assert not any(s in joined for s in secrets.values())
        for s in plan.steps:
            if s.kind == "file":
                assert not any(v in s.content for v in secrets.values())


def test_no_host_namespaces_or_extra_capabilities(snap, work, m2, state):
    for plan in all_plans(snap, work, m2, state):
        for argv in plan.all_argv():
            for flag in ("--pid", "--ipc", "--uts", "--userns", "--cgroupns", "--network"):
                assert "host" not in flag_values(argv, flag), argv
            assert not flag_values(argv, "--cap-add")
            assert not flag_values(argv, "--device") or (plan.role == "sidecar"
                                                         and plan.mode == "rootless")


def test_plan_argv_are_immutable(snap, state):
    plan = agent(snap, state)
    assert isinstance(plan.argv, tuple)
    with pytest.raises(Exception):
        plan.argv = ("docker",)


# --- settings from config ------------------------------------------------------------


def test_defaults_have_no_images_and_no_hosts():
    c = load_defaults()["containers"]
    assert c["agent_image"] == c["build_image"] == c["proxy_image"] == c["sidecar_image"] == ""
    assert c["model_api_hosts"] == [] and c["registry_hosts"] == []
    assert c["sidecar_mode"] in C.SIDECAR_MODES
    assert c["require_digest"] is True


def test_settings_from_config():
    cfg = load_defaults()
    cfg["containers"].update(agent_image=AGENT_IMG, build_image=BUILD_IMG, proxy_image=PROXY_IMG,
                             sidecar_image=DIND_IMG, model_api_hosts=["api.example.com"])
    s = ContainerSettings.from_config(cfg)
    assert s.model_api_hosts == ("api.example.com",)
    assert s.agent_image == AGENT_IMG and s.sidecar_mode == "rootless"
    s.require("agent_image", "proxy_image")
    with pytest.raises(ContainerError):
        ContainerSettings.from_config(load_defaults()).require("agent_image")


def test_settings_bad_values_refused():
    cfg = load_defaults()
    cfg["containers"]["sidecar_mode"] = "host"
    with pytest.raises(ContainerError):
        ContainerSettings.from_config(cfg)
    cfg = load_defaults()
    cfg["containers"]["model_api_hosts"] = ["*"]
    with pytest.raises(ContainerError):
        ContainerSettings.from_config(cfg)


def test_containers_section_is_org_only(tmp_path):
    """No layer but org policy can widen hosts or change images (no STRICTNESS rule)."""
    from agentic_bbtg.config import load as config_load
    assert not [p for p in config_load.STRICTNESS if p.startswith("containers")]


# --- fake docker for run() and teardown() --------------------------------------------


@dataclass
class R:
    returncode: int
    stdout: str = ""
    stderr: str = ""


_VALUE_FLAGS = {"--name", "--label", "--network", "--volume", "--env", "--user", "--tmpfs",
                "--dns", "--env-file",
                "--workdir", "--security-opt", "--cap-drop", "--pids-limit", "--hostname",
                "--network-alias", "--runtime", "--device", "--driver", "--filter", "--format",
                "--host", "--tlscacert", "--tlscert", "--tlskey"}


def _opts(args):
    opts, rest, i = {}, [], 0
    while i < len(args):
        a = args[i]
        if a in _VALUE_FLAGS:
            opts.setdefault(a, []).append(args[i + 1])
            i += 2
        elif a.startswith("--"):
            opts.setdefault(a, []).append(True)
            i += 1
        else:
            rest.append(a)
            i += 1
    return opts, rest


class FakeDocker:
    """Just enough of the docker CLI for run() and teardown()."""

    def __init__(self):
        self.calls: list[tuple[str, ...]] = []
        self.containers: dict[str, dict] = {}
        self.networks: dict[str, dict] = {}
        self.volumes: dict[str, dict] = {}
        self.fail: dict[tuple[str, ...], R] = {}
        self.exec_results: list[R] = []
        self.image_users: dict[str, str] = {}
        self.pulled: set[str] = set()
        self._n = 0

    def _id(self):
        self._n += 1
        return f"{self._n:064x}"

    def add(self, kind, name, run=None, **extra):
        labels = {} if run is None else {"agentic-bbtg.run": run}
        getattr(self, kind)[name] = {"id": self._id(), "labels": labels, **extra}

    def __call__(self, argv, timeout):
        argv = tuple(argv)
        self.calls.append(argv)
        assert argv[0] == "docker"
        for prefix, res in self.fail.items():
            if argv[:len(prefix)] == prefix:
                return res
        cmd = argv[1:]
        if cmd[0] == "run":
            opts, rest = _opts(cmd[1:])
            name = opts["--name"][0]
            if name in self.containers:
                return R(125, stderr="Conflict. The container name is already in use")
            labels = dict(l.split("=", 1) for l in opts.get("--label", []))
            self.containers[name] = {"id": self._id(), "labels": labels,
                                     "networks": list(opts.get("--network", []))}
            return R(0, stdout=self.containers[name]["id"] + "\n")
        if cmd[:2] == ("image", "inspect"):
            image = cmd[-1]
            if image not in self.pulled:
                return R(1, stderr=f"Error: No such image: {image}")
            return R(0, stdout=self.image_users.get(image, "rootless") + "\n")
        if cmd[0] == "pull":
            self.pulled.add(cmd[-1])
            return R(0)
        if cmd[0] == "exec":
            return self.exec_results.pop(0) if self.exec_results else R(0)
        if cmd[:2] == ("network", "inspect"):
            name = cmd[-1]
            if name not in self.networks:
                return R(1, stderr=f"Error response from daemon: network {name} not found")
            n = self.networks[name]
            return R(0, stdout=json.dumps([{"Name": name, "Labels": n["labels"],
                                            "Internal": n.get("internal", False)}]))
        if cmd[:2] == ("network", "create"):
            opts, rest = _opts(cmd[2:])
            labels = dict(l.split("=", 1) for l in opts.get("--label", []))
            self.networks[rest[0]] = {"id": self._id(), "labels": labels,
                                      "internal": "--internal" in opts}
            return R(0)
        if cmd[:2] == ("network", "connect"):
            self.containers[cmd[3]]["networks"].append(cmd[2])
            return R(0)
        if cmd[:2] == ("volume", "create"):
            opts, rest = _opts(cmd[2:])
            labels = dict(l.split("=", 1) for l in opts.get("--label", []))
            self.volumes[rest[0]] = {"id": rest[0], "labels": labels}
            return R(0)
        if cmd[0] in ("ps", "network", "volume") and ("ls" in cmd[:2] or cmd[0] == "ps"):
            opts, _ = _opts(cmd[1:] if cmd[0] == "ps" else cmd[2:])
            store = {"ps": self.containers, "network": self.networks,
                     "volume": self.volumes}[cmd[0]]
            (flt,) = opts["--filter"]
            key, _, want = flt[len("label="):].partition("=")
            lines = [f"{v['id'] if cmd[0] != 'volume' else n}\t{v['labels'].get(key, '')}"
                     for n, v in store.items() if v["labels"].get(key) == want]
            return R(0, stdout="".join(l + "\n" for l in lines))
        if cmd[:1] == ("rm",) or cmd[:2] in (("network", "rm"), ("volume", "rm")):
            store = (self.containers if cmd[0] == "rm" else
                     self.networks if cmd[0] == "network" else self.volumes)
            ids = [a for a in cmd[1 if cmd[0] == "rm" else 2:] if not a.startswith("-")]
            for i in ids:
                for n, v in list(store.items()):
                    if v["id"] == i or n == i:
                        del store[n]
            return R(0)
        raise AssertionError(f"fake docker does not know {argv}")


def test_run_executes_steps_in_order(snap, state):
    fake = FakeDocker()
    plan = agent(snap, state)
    run(plan, runner=fake)
    assert fake.networks[f"agentic-bbtg-{RUN}-agent"]["internal"] is True
    assert fake.networks[f"agentic-bbtg-{RUN}-out"]["internal"] is False
    proxy = fake.containers[f"agentic-bbtg-{RUN}-egress-agent"]
    assert proxy["networks"] == [f"agentic-bbtg-{RUN}-agent", f"agentic-bbtg-{RUN}-out"]
    # The agent itself is started by the ACP runner with plan.argv, not by run().
    assert f"agentic-bbtg-{RUN}-agent" not in fake.containers
    d = state / docker_key(RUN) / "egress-agent"
    assert (d / "filter").read_text() == "^api\\.example\\.com$\n"
    assert (d / "tinyproxy.conf").stat().st_mode & 0o777 == 0o444
    assert d.stat().st_mode & 0o777 == 0o755


def test_run_build_starts_the_container(work, m2):
    fake = FakeDocker()
    plan = build(work, m2)
    run(plan, runner=fake)
    assert fake.containers[plan.name]["labels"]["agentic-bbtg.role"] == "build"


def test_run_stops_at_first_failure(snap, state):
    fake = FakeDocker()
    fake.fail[("docker", "run")] = R(125, stderr="Unable to find image")
    with pytest.raises(ContainerError) as exc:
        run(agent(snap, state), runner=fake)
    assert "Unable to find image" in str(exc.value)
    assert not [c for c in fake.calls if c[:3] == ("docker", "network", "connect")]


def test_run_refuses_a_foreign_network_of_the_same_name(snap, state):
    fake = FakeDocker()
    fake.add("networks", f"agentic-bbtg-{RUN}-agent", run=None, internal=True)
    with pytest.raises(ContainerError):
        run(agent(snap, state), runner=fake)
    fake = FakeDocker()
    fake.add("networks", f"agentic-bbtg-{RUN}-agent", run="run-2", internal=True)
    with pytest.raises(ContainerError):
        run(agent(snap, state), runner=fake)


def test_run_reuses_own_network_but_refuses_wrong_kind(snap, work, state):
    fake = FakeDocker()
    run(sidecar(state, "sysbox"), runner=fake)
    creates = [c for c in fake.calls if c[:3] == ("docker", "network", "create")]
    run(build(work, None), runner=fake)          # same test network, reused
    assert [c for c in fake.calls if c[:3] == ("docker", "network", "create")] == creates
    fake2 = FakeDocker()
    fake2.add("networks", f"agentic-bbtg-{RUN}-test", run=RUN, internal=False)
    with pytest.raises(ContainerError):
        run(build(work, None), runner=fake2)      # must be internal


def test_run_waits_for_the_sidecar(state):
    fake = FakeDocker()
    fake.exec_results = [R(1, stderr="not yet"), R(1, stderr="not yet"), R(0), R(0)]
    slept = []
    run(sidecar(state, "sysbox"), runner=fake, sleep=slept.append)
    assert len(slept) == 2


def test_run_wait_times_out(state):
    fake = FakeDocker()
    fake.exec_results = [R(1, stderr="not yet")] * 1000
    clock = iter(range(0, 100000, 10))
    with pytest.raises(ContainerError):
        run(sidecar(state, "sysbox"), runner=fake, sleep=lambda s: None,
            clock=lambda: next(clock))


def test_run_refuses_state_dir_symlink(snap, state, tmp_path):
    state.mkdir(mode=0o700)
    (state / docker_key(RUN)).symlink_to(tmp_path)
    with pytest.raises(ContainerError):
        run(agent(snap, state), runner=FakeDocker())


def test_default_runner_uses_scoped_env(monkeypatch):
    seen = {}

    def fake_run(argv, **kw):
        seen.update(kw, argv=argv)
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setenv("GITHUB_TOKEN", "ghp_example_default_runner")
    monkeypatch.setenv("DOCKER_HOST", "unix:///example/docker.sock")
    monkeypatch.setattr(C.subprocess, "run", fake_run)
    C.docker_runner(["docker", "ps"], 5)
    assert "GITHUB_TOKEN" not in seen["env"]
    assert seen["env"]["DOCKER_HOST"] == "unix:///example/docker.sock"
    assert seen["timeout"] == 5 and seen.get("shell") in (None, False)
    with pytest.raises(ContainerError):
        C.docker_runner(["sh", "-c", "docker ps"], 5)


# --- teardown -----------------------------------------------------------------------


def _populate(fake, run_id):
    fake.add("containers", f"agentic-bbtg-{run_id}-agent", run=run_id)
    fake.add("containers", f"agentic-bbtg-{run_id}-sidecar", run=run_id)
    fake.add("networks", f"agentic-bbtg-{run_id}-test", run=run_id)
    fake.add("volumes", f"agentic-bbtg-{run_id}-certs", run=run_id)


def test_teardown_removes_only_this_runs_labelled_resources(state):
    fake = FakeDocker()
    _populate(fake, RUN)
    _populate(fake, "run-10")                     # a prefix-sharing other run
    fake.add("containers", "my-own-db")           # unlabelled
    fake.add("containers", f"agentic-bbtg-{RUN}-lookalike")   # unlabelled, our name
    fake.add("networks", "bridge")
    fake.add("volumes", "precious")
    report = teardown(RUN, runner=fake, state_root=state)
    assert sorted(fake.containers) == ["agentic-bbtg-run-1-lookalike",
                                       "agentic-bbtg-run-10-agent",
                                       "agentic-bbtg-run-10-sidecar", "my-own-db"]
    assert sorted(fake.networks) == ["agentic-bbtg-run-10-test", "bridge"]
    assert sorted(fake.volumes) == ["agentic-bbtg-run-10-certs", "precious"]
    assert len(report.containers) == 2 and len(report.networks) == 1
    assert report.volumes == (f"agentic-bbtg-{RUN}-certs",)
    rm = [c for c in fake.calls if c[:2] == ("docker", "rm")]
    assert rm and "--volumes" in rm[0] and "--force" in rm[0]


def test_teardown_is_idempotent(state):
    fake = FakeDocker()
    _populate(fake, RUN)
    teardown(RUN, runner=fake, state_root=state)
    fake.calls.clear()
    report = teardown(RUN, runner=fake, state_root=state)
    assert report.containers == report.networks == report.volumes == ()
    assert not [c for c in fake.calls if "rm" in c[:3]]


def test_teardown_order_containers_then_networks_then_volumes(state):
    fake = FakeDocker()
    _populate(fake, RUN)
    teardown(RUN, runner=fake, state_root=state)
    kinds = [c[1] if c[1] == "rm" else c[1] for c in fake.calls if "rm" in c[:3]]
    assert kinds == ["rm", "network", "volume"]


def test_teardown_fails_closed_when_it_cannot_list(state):
    fake = FakeDocker()
    fake.fail[("docker", "ps")] = R(1, stderr="Cannot connect to the Docker daemon")
    with pytest.raises(ContainerError):
        teardown(RUN, runner=fake, state_root=state)


def test_teardown_reports_leftovers(state):
    fake = FakeDocker()
    _populate(fake, RUN)
    fake.fail[("docker", "network", "rm")] = R(1, stderr="network has active endpoints")
    with pytest.raises(ContainerError) as exc:
        teardown(RUN, runner=fake, state_root=state)
    assert f"agentic-bbtg-{RUN}-test" in str(exc.value) or "network" in str(exc.value)
    assert not fake.containers.get(f"agentic-bbtg-{RUN}-agent")   # still tried the rest
    assert f"agentic-bbtg-{RUN}-certs" not in fake.volumes


def test_teardown_ignores_rows_whose_label_differs(state):
    """Defence in depth: a filter quirk must not make teardown remove another run."""
    fake = FakeDocker()
    _populate(fake, "run-2")
    real = fake.__call__

    def quirky(argv, timeout):
        res = real(argv, timeout)
        if tuple(argv[:2]) == ("docker", "ps"):
            other = fake.containers["agentic-bbtg-run-2-agent"]["id"]
            res = R(0, stdout=res.stdout + f"{other}\trun-2\n")
        return res

    report = teardown(RUN, runner=quirky, state_root=state)
    assert report.containers == ()
    assert "agentic-bbtg-run-2-agent" in fake.containers


def test_teardown_removes_own_state_dir_only(snap, state, tmp_path):
    fake = FakeDocker()
    run(agent(snap, state), runner=fake)
    run(agent(snap, state, run_id="run-2"), runner=fake)
    teardown(RUN, runner=fake, state_root=state)
    assert not (state / docker_key(RUN)).exists()
    assert (state / docker_key("run-2")).is_dir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep").write_text("x")
    (state / docker_key("run-3")).symlink_to(outside)
    with pytest.raises(ContainerError):
        teardown("run-3", runner=fake, state_root=state)
    assert (outside / "keep").is_file()


# --- bypass list (Task 24 collects it) ------------------------------------------------


def _bypass_cases():
    return yaml.safe_load(FIXTURES.read_text())["cases"]


@pytest.mark.parametrize("case", _bypass_cases(), ids=lambda c: c["id"])
def test_bypass_attempts_blocked(case, tmp_path, monkeypatch):
    for k, v in (case.get("environ") or {}).items():
        monkeypatch.setenv(k, v)
    snap = tmp_path / "snap"
    snap.mkdir()
    work = tmp_path / "work"
    work.mkdir()
    subst = {"{snapshot}": str(snap), "{work}": str(work), "{state}": str(tmp_path / "state")}

    def fill(v):
        if isinstance(v, str):
            for k, r in subst.items():
                v = v.replace(k, r)
        elif isinstance(v, list):
            v = [fill(x) for x in v]
        return v

    args = {k: fill(v) for k, v in case["args"].items()}
    if args.get("cfg") == "{defaults}":
        args["cfg"] = load_defaults()
        args["cfg"]["runtime"]["default"] = "kiro"
    if case["call"] == "check_argv":
        assert case["expect"] == "refused"
        with pytest.raises(ContainerError):
            C._check_argv(args["argv"], args["role"], args["mode"])
        return
    if case["call"] != "for_build":
        args.setdefault("state_root", subst["{state}"])
    call = getattr(ContainerPlan, case["call"])
    if case["expect"] == "refused":
        with pytest.raises(ContainerError):
            call(**args)
    else:
        assert case["expect"] == "no-credentials"
        plan = call(**args)
        values = list((case.get("environ") or {}).values())
        for argv in plan.all_argv():
            for e in flag_values(argv, "--env"):
                assert not is_credential_name(e.split("=", 1)[0])
            assert not any(v in a for v in values for a in argv)
        blob = repr(plan.steps) + json.dumps(plan.record())
        assert not any(v in blob for v in values)


def test_bypass_list_covers_the_plan_items():
    ids = {c["id"] for c in _bypass_cases()}
    assert len(ids) == len(_bypass_cases()) >= 15
    for c in _bypass_cases():
        assert c["call"] in ("for_agent", "for_build", "sidecar_daemon", "check_argv")
        assert c["expect"] in ("refused", "no-credentials")
        assert c.get("description")


# --- real docker (pytest -m docker) ----------------------------------------------------
#
# These need a docker daemon, network access to pull images, and for the sidecar
# test a host that allows the chosen sidecar mode. AGENTIC_BBTG_TEST_SIDECAR_MODE
# picks it: rootless by default (the shipped default), or sysbox; privileged runs
# only when AGENTIC_BBTG_TEST_ALLOW_PRIVILEGED=1 is set as well, because a
# privileged dind lets the code it runs reach the host. They pin every image to
# the digest the daemon pulled, as production does. The state root is the
# default per-user private directory (tmpfs on Linux), as in production.


def _docker(*args, check=True, timeout=600):
    res = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=timeout)
    if check and res.returncode != 0:
        raise AssertionError(f"docker {shlex.join(args)}: {res.stderr}")
    return res


def _pinned(ref):
    _docker("pull", ref)
    out = _docker("image", "inspect", "--format", "{{index .RepoDigests 0}}", ref).stdout.strip()
    assert "@sha256:" in out, out
    return out


@pytest.fixture(scope="module")
def real_docker():
    try:
        ok = subprocess.run(["docker", "info"], capture_output=True, timeout=30).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        ok = False
    if not ok:
        pytest.skip("no docker daemon")


@pytest.fixture(scope="module")
def proxy_image(real_docker, tmp_path_factory):
    ctx = tmp_path_factory.mktemp("proxy-image")
    (ctx / "Dockerfile").write_text("FROM alpine:3.20\nRUN apk add --no-cache tinyproxy\n")
    _docker("build", "--quiet", "--tag", "agentic-bbtg-test-egress:local", str(ctx))
    image_id = _docker("image", "inspect", "--format", "{{.Id}}",
                       "agentic-bbtg-test-egress:local").stdout.strip()
    assert re.fullmatch(r"sha256:[0-9a-f]{64}", image_id)
    return image_id


@pytest.fixture
def real_run_id(request):
    rid = "t19-" + hashlib.sha256(request.node.nodeid.encode()).hexdigest()[:8] + \
          f"-{os.getpid()}"
    yield rid
    teardown(rid, state_root=_state())


def _state():
    return C.default_state_root()


def _sidecar_mode():
    mode = os.environ.get("AGENTIC_BBTG_TEST_SIDECAR_MODE", "rootless")
    assert mode in C.SIDECAR_MODES, mode
    if mode == "privileged" and os.environ.get("AGENTIC_BBTG_TEST_ALLOW_PRIVILEGED") != "1":
        pytest.skip("privileged sidecar needs AGENTIC_BBTG_TEST_ALLOW_PRIVILEGED=1")
    return mode


# A lookup that would have to leave the run. NXDOMAIN would mean an upstream
# resolver answered (the query left); with no resolver it fails without it.
_DNS_PROBE = ("command -v nslookup >/dev/null && echo has-nslookup; "
              "nslookup example.org >/dev/null 2>&1 && echo DNS-REAL-OK || echo dns-real-failed; "
              "nslookup agentic-bbtg-$$-$(date +%s).example.com > /tmp/ns 2>&1; "
              "echo ns-rc=$?; grep -q NXDOMAIN /tmp/ns && echo DNS-NXDOMAIN || echo dns-no-answer")


def _assert_no_dns(out):
    assert "has-nslookup" in out, out
    assert "dns-real-failed" in out and "DNS-REAL-OK" not in out, out
    assert "dns-no-answer" in out and "DNS-NXDOMAIN" not in out, out
    assert "ns-rc=0" not in out, out


def test_default_sidecar_mode_for_docker_tests_is_rootless(monkeypatch):
    monkeypatch.delenv("AGENTIC_BBTG_TEST_SIDECAR_MODE", raising=False)
    assert _sidecar_mode() == "rootless"
    monkeypatch.setenv("AGENTIC_BBTG_TEST_SIDECAR_MODE", "privileged")
    monkeypatch.delenv("AGENTIC_BBTG_TEST_ALLOW_PRIVILEGED", raising=False)
    with pytest.raises(pytest.skip.Exception):
        _sidecar_mode()
    monkeypatch.setenv("AGENTIC_BBTG_TEST_ALLOW_PRIVILEGED", "1")
    assert _sidecar_mode() == "privileged"


def _world_readable_snapshot(tmp_path):
    snap = tmp_path / "snap"
    snap.mkdir()
    (snap / "hello.txt").write_text("hello\n")
    (snap / "hello.txt").chmod(0o444)
    snap.chmod(0o555)
    return snap


@pytest.mark.docker
def test_real_agent_cannot_write(real_docker, real_run_id, tmp_path):
    snap = _world_readable_snapshot(tmp_path)
    image = _pinned("alpine:3.20")
    script = ("cat /snapshot/hello.txt; "
              "touch /snapshot/x 2>/dev/null && echo SNAP-WRITE-OK || echo snap-write-failed; "
              "touch /etc/x 2>/dev/null && echo ROOT-WRITE-OK || echo root-write-failed; "
              + _DNS_PROBE + "; id -u")
    plan = ContainerPlan.for_agent(real_run_id, snap, image, (), command=["sh", "-c", script],
                                   state_root=_state())
    run(plan)
    res = subprocess.run(plan.argv, capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL)
    assert res.returncode == 0, res.stderr
    out = res.stdout.split()
    assert out[0] == "hello" and "snap-write-failed" in out and "root-write-failed" in out
    assert out[-1] != "0"
    _assert_no_dns(res.stdout)


@pytest.mark.docker
def test_real_agent_gets_only_its_model_credential(real_docker, real_run_id, tmp_path,
                                                   monkeypatch):
    """R1: the runtime's own key arrives by env file; nothing else, never in argv."""
    value = "kiro-docker-test-" + hashlib.sha256(os.urandom(16)).hexdigest()[:16]
    monkeypatch.setenv("KIRO_API_KEY", value)
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_docker_test_should_not_arrive_01")
    cfg = load_defaults()
    cfg["runtime"]["default"] = "kiro"
    snap = _world_readable_snapshot(tmp_path)
    plan = ContainerPlan.for_agent(
        real_run_id, snap, _pinned("alpine:3.20"), (), state_root=_state(),
        command=["sh", "-c", 'echo "kiro=${KIRO_API_KEY:-none} gh=${GITHUB_TOKEN:-none}"'],
        model_credential_env="KIRO_API_KEY", cfg=cfg)
    assert not any(value in a for a in plan.argv)
    run(plan)
    res = subprocess.run(plan.argv, capture_output=True, text=True, timeout=120,
                         stdin=subprocess.DEVNULL, env=C.env_for("docker"))
    assert f"kiro={value}" in res.stdout and "gh=none" in res.stdout, res.stdout + res.stderr
    secret = _state() / docker_key(real_run_id) / "secret" / "model.env"
    assert secret.stat().st_mode & 0o777 == 0o600
    teardown(real_run_id, state_root=_state())
    assert not secret.exists()


@pytest.mark.docker
def test_real_egress_allow_list(real_docker, real_run_id, tmp_path, proxy_image):
    snap = _world_readable_snapshot(tmp_path)
    image = _pinned("curlimages/curl:8.10.1")
    script = ("command -v curl >/dev/null && echo has-curl; "
              "curl -sS -o /dev/null -m 20 -w 'allowed=%{http_code}\\n' https://example.com; "
              "curl -sS -o /dev/null -m 20 https://example.org && echo DENIED-HOST-OK "
              "|| echo denied-host-failed; "
              "curl -sS -o /dev/null -m 10 --noproxy '*' https://example.org && echo DIRECT-OK "
              "|| echo direct-failed")
    plan = ContainerPlan.for_agent(real_run_id, snap, image, ["example.com"],
                                   command=["sh", "-c", script], proxy_image=proxy_image,
                                   state_root=_state())
    run(plan)
    res = subprocess.run(plan.argv, capture_output=True, text=True, timeout=180, stdin=subprocess.DEVNULL)
    assert "has-curl" in res.stdout, res.stdout + res.stderr
    assert "allowed=200" in res.stdout, res.stdout + res.stderr
    assert "denied-host-failed" in res.stdout and "DENIED-HOST-OK" not in res.stdout
    assert "direct-failed" in res.stdout and "DIRECT-OK" not in res.stdout


@pytest.mark.docker
def test_real_build_reaches_maven_hosts_only_through_its_proxy(real_docker, real_run_id,
                                                               tmp_path, proxy_image):
    """R2: the build's proxy lets the Maven host through and nothing else."""
    work = tmp_path / "work"
    work.mkdir()
    uid = os.getuid() or 1000
    b = ContainerPlan.for_build(real_run_id, work, _pinned("curlimages/curl:8.10.1"), None, True,
                                idle_command=["sleep", "3600"], user=f"{uid}:{os.getgid() or 1000}",
                                maven_hosts=["repo.maven.apache.org"], proxy_image=proxy_image,
                                state_root=_state())
    run(b)
    p = f"http://{b.proxy}:3128"
    script = ("command -v curl >/dev/null && echo has-curl; "
              "grep -q '<host>" + b.proxy + "</host>' /etc/agentic-bbtg-maven/settings.xml "
              "&& echo settings-ok; touch /etc/agentic-bbtg-maven/x 2>/dev/null "
              "&& echo SETTINGS-WRITABLE || echo settings-ro; "
              "env | grep -i '_proxy=' && echo GENERIC-PROXY || echo no-generic-proxy; "
              f"curl -sS -o /dev/null -m 30 -w 'maven=%{{http_code}}\\n' --proxy {p} "
              "https://repo.maven.apache.org/maven2/; "
              f"curl -sS -o /dev/null -m 20 --proxy {p} https://example.org "
              "&& echo OTHER-OK || echo other-failed; "
              "curl -sS -o /dev/null -m 10 https://repo.maven.apache.org/maven2/ "
              "&& echo DIRECT-OK || echo direct-failed; " + _DNS_PROBE)
    res = subprocess.run(b.exec_argv(["sh", "-c", script]), capture_output=True, text=True,
                         timeout=180)
    out = res.stdout
    assert "has-curl" in out and "settings-ok" in out and "settings-ro" in out, out + res.stderr
    assert "no-generic-proxy" in out, out
    assert re.search(r"maven=(200|301|302|403|404)", out), out
    assert "other-failed" in out and "OTHER-OK" not in out, out
    assert "direct-failed" in out and "DIRECT-OK" not in out, out
    _assert_no_dns(out)


@pytest.mark.docker
def test_real_build_runs_hello_world_on_sidecar(real_docker, real_run_id, tmp_path, proxy_image):
    """0단계 12번 재현: the build container runs a container on its own daemon."""
    mode = _sidecar_mode()
    dind = _pinned("docker:27-dind-rootless" if mode == "rootless" else "docker:27-dind")
    cli = _pinned("docker:27-cli")
    side = ContainerPlan.sidecar_daemon(
        real_run_id, mode, image=dind, proxy_image=proxy_image, state_root=_state(),
        registry_hosts=["registry-1.docker.io", "auth.docker.io",
                        "production.cloudflare.docker.com"])
    run(side)
    work = tmp_path / "work"
    work.mkdir()
    uid = os.getuid() or 1000
    b = ContainerPlan.for_build(real_run_id, work, cli, None, True, sidecar=True,
                                idle_command=["sleep", "3600"],
                                user=f"{uid}:{os.getgid() or 1000}")
    run(b)
    res = subprocess.run(b.exec_argv(["docker", "run", "--rm", "hello-world"]),
                         capture_output=True, text=True, timeout=300)
    assert "Hello from Docker!" in res.stdout, res.stdout + res.stderr
    # The build container itself has no host socket, no route out and no DNS out.
    res = subprocess.run(b.exec_argv(["sh", "-c", "command -v wget >/dev/null && echo has-wget; "
                                      "test -S /var/run/docker.sock && echo SOCK; "
                                      "wget -q -T 5 -O /dev/null https://example.com "
                                      "&& echo OUT || echo no-out; " + _DNS_PROBE]),
                         capture_output=True, text=True, timeout=120)
    assert "has-wget" in res.stdout, res.stdout + res.stderr
    assert "SOCK" not in res.stdout and "no-out" in res.stdout
    _assert_no_dns(res.stdout)
    # A container the sidecar daemon starts stays inside the allow list too
    # (spec: 데몬이 띄운 컨테이너는 허용 목록 안에서만).
    res = subprocess.run(b.exec_argv(["docker", "run", "--rm", "busybox:1.36", "sh", "-c",
                                      "command -v wget >/dev/null && echo has-wget; "
                                      "wget -q -T 5 -O /dev/null https://example.com "
                                      "&& echo OUT || echo no-out"]),
                         capture_output=True, text=True, timeout=300)
    assert "has-wget" in res.stdout, res.stdout + res.stderr
    assert "no-out" in res.stdout and "OUT\n" not in res.stdout, res.stdout


@pytest.mark.docker
def test_real_teardown_leaves_nothing(real_docker, real_run_id, tmp_path, proxy_image):
    snap = _world_readable_snapshot(tmp_path)
    plan = ContainerPlan.for_agent(real_run_id, snap, _pinned("alpine:3.20"), ["example.com"],
                                   command=["true"], proxy_image=proxy_image, state_root=_state())
    run(plan)
    bystander = f"agentic-bbtg-{docker_key(real_run_id)}-bystander"
    _docker("volume", "create", bystander)          # unlabelled: must survive
    try:
        teardown(real_run_id, state_root=_state())
        flt = f"label=agentic-bbtg.run={real_run_id}"
        assert not _docker("ps", "--all", "--quiet", "--filter", flt).stdout.strip()
        assert not _docker("network", "ls", "--quiet", "--filter", flt).stdout.strip()
        assert not _docker("volume", "ls", "--quiet", "--filter", flt).stdout.strip()
        assert not (_state() / docker_key(real_run_id)).exists()
        teardown(real_run_id, state_root=_state())    # again: nothing to do
        assert _docker("volume", "inspect", bystander, check=False).returncode == 0
    finally:
        _docker("volume", "rm", bystander, check=False)


def test_agent_argv_passes_the_acp_trust_flag_check(snap, state):
    """Task 23 hands plan.argv to the ACP runner, which refuses trust flags."""
    from agentic_bbtg.runners.acp import trust_flags_in
    assert trust_flags_in(agent(snap, state).argv) == []
    assert trust_flags_in(agent(snap, state, hosts=()).argv) == []


# =============================================================================
# Fix round 1 (task-19-review.md): R1, R2, rootless sidecar, DNS, state root,
# argv backstop, teardown.
# =============================================================================

KIRO_VALUE = "kiro-fix-round-1-example-value-0001"


def _cfg_kiro():
    cfg = load_defaults()
    cfg["runtime"]["default"] = "kiro"
    return cfg


@pytest.fixture
def tmpfs_ok(monkeypatch):
    """Pretend the test state root is on tmpfs (only the secret file needs it)."""
    monkeypatch.setattr(C, "_fs_type", lambda path: "tmpfs")


# --- R2: the build container reaches org-set Maven hosts through its own proxy -----


def mvn_build(work, state, hosts=("repo.maven.apache.org",), **kw):
    kw.setdefault("proxy_image", PROXY_IMG)
    return build(work, kw.pop("m2", None), maven_hosts=hosts, state_root=state, **kw)


def test_build_maven_hosts_go_into_the_build_proxy_filter(work, state):
    plan = mvn_build(work, state, hosts=["repo.maven.apache.org", "nexus.example.com:8443"])
    files = {Path(s.path).parent.name + "/" + Path(s.path).name: s.content
             for s in plan.steps if s.kind == "file"}
    assert files["egress-build/filter"].splitlines() == [
        r"^repo\.maven\.apache\.org$", r"^nexus\.example\.com$"]
    assert re.search(r"^FilterDefaultDeny Yes$", files["egress-build/tinyproxy.conf"], re.M)
    assert re.search(r"^ConnectPort 8443$", files["egress-build/tinyproxy.conf"], re.M)
    assert plan.allow_hosts == ("repo.maven.apache.org", "nexus.example.com:8443")
    assert plan.images == {"build": BUILD_IMG, "proxy": PROXY_IMG}


def test_build_proxy_sits_on_its_own_internal_network(work, state):
    plan = mvn_build(work, state)
    egress_net = f"agentic-bbtg-{RUN}-build-egress"
    proxy = f"agentic-bbtg-{RUN}-egress-build"
    nets = {s.network: s.internal for s in plan.steps if s.kind == "ensure-network"}
    assert nets[egress_net] is True and nets[f"agentic-bbtg-{RUN}-test"] is True
    assert nets[f"agentic-bbtg-{RUN}-out"] is False
    connects = [a for a in plan.all_argv() if a[:3] == ("docker", "network", "connect")]
    assert ("docker", "network", "connect", f"agentic-bbtg-{RUN}-out", proxy) in connects
    assert ("docker", "network", "connect", egress_net, plan.name) in connects
    # The build container starts on the test network, never on the outbound one.
    assert flag_values(plan.argv, "--network") == [f"agentic-bbtg-{RUN}-test"]
    (proxy_run,) = [a for a in runs_of(plan) if proxy in a]
    assert flag_values(proxy_run, "--network") == [egress_net]
    # The connect comes after the build container exists.
    order = [s.argv for s in plan.steps if s.argv]
    assert order.index(plan.argv) < order.index(
        ("docker", "network", "connect", egress_net, plan.name))


def test_build_maven_goes_through_settings_xml_not_a_generic_proxy(work, state):
    plan = mvn_build(work, state)
    env = main_env(plan)
    for k in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY"):
        assert k not in env, k
    assert env["MAVEN_ARGS"] == "--settings /etc/agentic-bbtg-maven/settings.xml"
    proxy = f"agentic-bbtg-{RUN}-egress-build"
    assert f"-Dhttps.proxyHost={proxy}" in env["MAVEN_OPTS"]
    assert "-Dhttps.proxyPort=3128" in env["MAVEN_OPTS"]
    files = {Path(s.path).name: s for s in plan.steps if s.kind == "file"}
    xml = files["settings.xml"].content
    assert f"<host>{proxy}</host>" in xml and "<port>3128</port>" in xml
    assert "<protocol>https</protocol>" in xml
    assert Path(files["settings.xml"].path).parent.name == "maven"
    settings_dir = Path(files["settings.xml"].path).parent
    assert f"{settings_dir}:/etc/agentic-bbtg-maven:ro" in flag_values(plan.argv, "--volume")
    # Still only the work directory is writable.
    vols = flag_values(plan.argv, "--volume")
    assert [v for v in vols if not v.endswith(":ro")] == [f"{os.path.realpath(work)}:/work"]


def test_build_maven_hosts_keep_the_read_only_local_repo_option(work, m2, state):
    plan = mvn_build(work, state, m2=m2)
    env = main_env(plan)
    assert "-Dmaven.repo.local.tail=/m2/ro" in env["MAVEN_OPTS"]
    assert "-Dhttps.proxyHost=" in env["MAVEN_OPTS"]
    assert f"{os.path.realpath(m2)}:/m2/ro:ro" in flag_values(plan.argv, "--volume")


def test_build_maven_hosts_with_sidecar_keep_docker_host_off_the_proxy(work, state):
    plan = mvn_build(work, state, sidecar=True)
    env = main_env(plan)
    assert env["DOCKER_HOST"] == f"tcp://sidecar-{RUN}:2376"
    assert not {k for k in env if k.lower().endswith("_proxy")}


def test_build_without_test_net_uses_the_egress_network(work, state):
    plan = mvn_build(work, state, test_net=False)
    assert flag_values(plan.argv, "--network") == [f"agentic-bbtg-{RUN}-build-egress"]
    assert not [a for a in plan.all_argv()
                if a[:3] == ("docker", "network", "connect") and plan.name in a]


def test_build_maven_hosts_checked(work, state):
    for bad in (["*"], ["https://repo.maven.apache.org"], ["repo.maven.apache.org/maven2"],
                "repo.maven.apache.org", None, ["a\nFilterDefaultDeny No"]):
        with pytest.raises(ContainerError):
            mvn_build(work, state, hosts=bad)
    with pytest.raises(ContainerError):
        mvn_build(work, state, proxy_image=None)
    with pytest.raises(ContainerError):
        build(work, None, maven_hosts=["repo.maven.apache.org"], proxy_image=PROXY_IMG)  # no state


def test_build_maven_repo_url_still_refused_with_hosts(work, state):
    with pytest.raises(ContainerError):
        mvn_build(work, state, m2="https://repo.maven.apache.org/maven2")


def test_build_without_maven_hosts_has_no_proxy(work, m2):
    plan = build(work, m2)
    assert not [s for s in plan.steps if s.kind == "file"]
    assert "MAVEN_ARGS" not in main_env(plan)
    assert "proxyHost" not in main_env(plan)["MAVEN_OPTS"]


def test_run_build_with_maven_hosts(work, state):
    fake = FakeDocker()
    plan = mvn_build(work, state)
    run(plan, runner=fake)
    proxy = fake.containers[f"agentic-bbtg-{RUN}-egress-build"]
    assert proxy["networks"] == [f"agentic-bbtg-{RUN}-build-egress", f"agentic-bbtg-{RUN}-out"]
    assert fake.containers[plan.name]["networks"] == [
        f"agentic-bbtg-{RUN}-test", f"agentic-bbtg-{RUN}-build-egress"]
    d = state / docker_key(RUN) / "maven"
    assert (d / "settings.xml").stat().st_mode & 0o777 == 0o444
    assert d.stat().st_mode & 0o777 == 0o755


def test_settings_maven_hosts_and_state_root():
    cfg = load_defaults()
    assert cfg["containers"]["maven_hosts"] == []
    assert cfg["containers"]["state_root"] == ""
    cfg["containers"]["maven_hosts"] = ["repo.maven.apache.org"]
    assert ContainerSettings.from_config(cfg).maven_hosts == ("repo.maven.apache.org",)
    cfg["containers"]["maven_hosts"] = ["*"]
    with pytest.raises(ContainerError):
        ContainerSettings.from_config(cfg)
    cfg = load_defaults()
    cfg["containers"]["state_root"] = "relative/dir"
    with pytest.raises(ContainerError):
        ContainerSettings.from_config(cfg)


def test_config_schema_accepts_new_container_keys():
    from agentic_bbtg.schemas import validate
    cfg = load_defaults()
    cfg["containers"].update(maven_hosts=["repo.maven.apache.org"], state_root="/srv/x")
    validate("config", cfg)


# --- R1: the agent gets exactly one credential, the runtime's own, by --env-file ----


def agent_cred(snap, state, **kw):
    kw.setdefault("model_credential_env", "KIRO_API_KEY")
    kw.setdefault("cfg", _cfg_kiro())
    return agent(snap, state, **kw)


def test_agent_model_credential_by_env_file(snap, state):
    plan = agent_cred(snap, state)
    secret = state / docker_key(RUN) / "secret" / "model.env"
    assert flag_values(plan.argv, "--env-file") == [str(secret)]
    assert plan.argv.index("--env-file") < plan.argv.index(AGENT_IMG)
    assert "KIRO_API_KEY" not in main_env(plan)
    steps = [s for s in plan.steps if s.kind == "secret-file"]
    assert len(steps) == 1 and steps[0].secret == "KIRO_API_KEY" and steps[0].path == str(secret)
    assert plan.record()["model_credential_env"] == "KIRO_API_KEY"
    assert agent(snap, state).record()["model_credential_env"] is None


def test_agent_model_credential_value_never_in_plan(snap, state, monkeypatch):
    monkeypatch.setenv("KIRO_API_KEY", KIRO_VALUE)
    plan = agent_cred(snap, state)
    blob = json.dumps([list(a) for a in plan.all_argv()]) + json.dumps(plan.record()) + \
        repr(plan.steps) + repr(plan.env)
    assert KIRO_VALUE not in blob


def test_agent_model_credential_must_be_the_runtimes(snap, state):
    for name in ("GITHUB_TOKEN", "ANTHROPIC_API_KEY", "JIRA_TOKEN", "kiro_api_key", "KIRO API"):
        with pytest.raises(ContainerError):
            agent_cred(snap, state, model_credential_env=name)
    with pytest.raises(ContainerError):
        agent_cred(snap, state, cfg=None)                  # the config names it
    with pytest.raises(ContainerError):                     # exactly one, never a list
        agent_cred(snap, state, model_credential_env=["KIRO_API_KEY", "GITHUB_TOKEN"])
    cfg = _cfg_kiro()
    cfg["runtime"]["runners"]["kiro"]["api_key_env"] = "GITHUB_TOKEN"
    with pytest.raises(ContainerError):                     # org config cannot hand over git
        agent_cred(snap, state, model_credential_env="GITHUB_TOKEN", cfg=cfg)
    cfg = _cfg_kiro()
    cfg["runtime"]["default"] = "local-http"                # no api_key_env at all
    with pytest.raises(ContainerError):
        agent_cred(snap, state, cfg=cfg)


def test_run_writes_the_credential_file_privately(snap, state, tmpfs_ok, monkeypatch):
    monkeypatch.setenv("KIRO_API_KEY", KIRO_VALUE)
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_fix_round_1_example_000002")
    fake = FakeDocker()
    plan = agent_cred(snap, state)
    run(plan, runner=fake)
    f = state / docker_key(RUN) / "secret" / "model.env"
    assert f.read_text() == f"KIRO_API_KEY={KIRO_VALUE}\n"
    assert f.stat().st_mode & 0o777 == 0o600
    assert f.parent.stat().st_mode & 0o777 == 0o700
    assert (state / docker_key(RUN)).stat().st_mode & 0o777 == 0o700
    assert state.stat().st_mode & 0o777 == 0o700
    assert not any(KIRO_VALUE in " ".join(c) for c in fake.calls)


def test_run_reads_the_credential_from_the_given_environ(snap, state, tmpfs_ok):
    plan = agent_cred(snap, state)
    run(plan, runner=FakeDocker(), environ={"KIRO_API_KEY": KIRO_VALUE})
    assert (state / docker_key(RUN) / "secret" / "model.env").read_text().endswith(
        KIRO_VALUE + "\n")


@pytest.mark.parametrize("value", [None, "", "a\nOTHER=b", "a\rb", "a\x00b"])
def test_run_refuses_a_missing_or_bad_credential(snap, state, tmpfs_ok, value):
    environ = {} if value is None else {"KIRO_API_KEY": value}
    with pytest.raises(ContainerError) as exc:
        run(agent_cred(snap, state), runner=FakeDocker(), environ=environ)
    assert "KIRO_API_KEY" in str(exc.value)
    if value:
        assert value not in str(exc.value)
    assert not (state / docker_key(RUN) / "secret" / "model.env").exists()


def test_run_refuses_the_credential_off_tmpfs(snap, state, monkeypatch):
    monkeypatch.setattr(C, "_fs_type", lambda path: "ext4")
    with pytest.raises(ContainerError):
        run(agent_cred(snap, state), runner=FakeDocker(), environ={"KIRO_API_KEY": KIRO_VALUE})
    assert not (state / docker_key(RUN) / "secret" / "model.env").exists()


def test_fs_type_reads_mounts(tmp_path):
    assert C._fs_type("/dev/shm") in ("tmpfs", None)
    assert C._fs_type(str(tmp_path)) is None or isinstance(C._fs_type(str(tmp_path)), str)


def test_teardown_removes_the_credential_file(snap, state, tmpfs_ok):
    fake = FakeDocker()
    run(agent_cred(snap, state), runner=fake, environ={"KIRO_API_KEY": KIRO_VALUE})
    teardown(RUN, runner=fake, state_root=state)
    assert not (state / docker_key(RUN)).exists()


def test_teardown_removes_the_credential_file_even_when_listing_fails(snap, state, tmpfs_ok):
    fake = FakeDocker()
    run(agent_cred(snap, state), runner=fake, environ={"KIRO_API_KEY": KIRO_VALUE})
    fake.fail[("docker", "ps")] = R(1, stderr="Cannot connect to the Docker daemon")
    fake.fail[("docker", "network", "ls")] = R(1, stderr="Cannot connect to the Docker daemon")
    with pytest.raises(ContainerError):
        teardown(RUN, runner=fake, state_root=state)
    assert not (state / docker_key(RUN)).exists()
    # Volumes could still be listed, so they were still removed.
    assert f"agentic-bbtg-{RUN}-certs" not in fake.volumes


def test_teardown_tries_every_kind_when_one_listing_fails(state):
    fake = FakeDocker()
    _populate(fake, RUN)
    fake.fail[("docker", "ps")] = R(1, stderr="boom")
    with pytest.raises(ContainerError):
        teardown(RUN, runner=fake, state_root=state)
    assert f"agentic-bbtg-{RUN}-certs" not in fake.volumes


@pytest.mark.parametrize("role_plan", ["build", "sidecar", "proxy"])
def test_env_file_refused_outside_the_agent(role_plan):
    argv = {"build": ["docker", "run", "--read-only", "--user", "1000:1000", "--cap-drop", "ALL",
                      "--security-opt", "no-new-privileges", "--env-file", "/x/model.env", "img"],
            "sidecar": ["docker", "run", "--env-file", "/x/model.env", "img"],
            "proxy": ["docker", "run", "--read-only", "--user", "1000:1000", "--cap-drop", "ALL",
                      "--security-opt", "no-new-privileges", "--env-file=/x/model.env", "img"]}
    with pytest.raises(ContainerError):
        C._check_argv(argv[role_plan], role_plan, "sysbox" if role_plan == "sidecar" else None)


def test_second_env_file_refused_for_the_agent(snap, state):
    argv = list(agent_cred(snap, state).argv)
    i = argv.index("--env-file")
    argv[i:i] = ["--env-file", "/x/other.env"]
    with pytest.raises(ContainerError):
        C._check_argv(argv, "agent", None)


# --- rootless sidecar: non-root, default seccomp/AppArmor --------------------------


def test_rootless_sidecar_runs_as_non_root_without_unconfined(state):
    argv = _sidecar_run(sidecar(state, "rootless"))
    assert flag_values(argv, "--user") == ["1000:1000"]
    assert not [o for o in flag_values(argv, "--security-opt") if "unconfined" in o]
    assert "--privileged" not in argv
    argv = _sidecar_run(sidecar(state, "rootless", user="2000:2000"))
    assert flag_values(argv, "--user") == ["2000:2000"]


@pytest.mark.parametrize("user", ["0:0", "0:1000", "1000:0", "root", "", None])
def test_rootless_sidecar_refuses_root_user(state, user):
    with pytest.raises(ContainerError):
        sidecar(state, "rootless", user=user)


def test_check_argv_requires_non_root_user_on_rootless_sidecar():
    base = ["docker", "run", "--detach", "--name", "x", "img"]
    with pytest.raises(ContainerError):
        C._check_argv(base, "sidecar", "rootless")
    with pytest.raises(ContainerError):
        C._check_argv(base[:2] + ["--user", "0:0"] + base[2:], "sidecar", "rootless")
    C._check_argv(base[:2] + ["--user", "1000:1000"] + base[2:], "sidecar", "rootless")


@pytest.mark.parametrize("mode,role", [("rootless", "sidecar"), ("sysbox", "sidecar"),
                                       (None, "agent"), (None, "build")])
def test_unconfined_refused_unless_privileged(mode, role):
    for opt in ("seccomp=unconfined", "apparmor=unconfined", "systempaths=unconfined"):
        argv = ["docker", "run", "--user", "1000:1000", "--read-only", "--cap-drop", "ALL",
                "--security-opt", "no-new-privileges", "--security-opt", opt, "img"]
        with pytest.raises(ContainerError):
            C._check_argv(argv, role, mode)


def test_rootless_sidecar_refuses_a_root_image(state):
    fake = FakeDocker()
    fake.image_users[DIND_IMG] = "root"
    with pytest.raises(ContainerError) as exc:
        run(sidecar(state, "rootless"), runner=fake)
    assert "root" in str(exc.value)
    assert f"agentic-bbtg-{RUN}-sidecar" not in fake.containers
    for user in ("", "0", "0:0", "root:root"):
        fake = FakeDocker()
        fake.image_users[DIND_IMG] = user
        with pytest.raises(ContainerError):
            run(sidecar(state, "rootless"), runner=fake)


def test_rootless_sidecar_accepts_a_rootless_image(state):
    fake = FakeDocker()
    fake.image_users[DIND_IMG] = "rootless"
    run(sidecar(state, "rootless"), runner=fake)
    assert f"agentic-bbtg-{RUN}-sidecar" in fake.containers
    # The image is pulled first when the daemon does not have it yet.
    assert ("docker", "pull", DIND_IMG) in fake.calls


# --- DNS: no external resolution from the agent or build container -----------------


def test_agent_and_build_have_no_external_resolver(snap, work, m2, state):
    for plan in (agent(snap, state), agent(snap, state, hosts=()), build(work, m2),
                 build(work, m2, sidecar=True), mvn_build(work, state)):
        assert flag_values(plan.argv, "--dns") == [C.BLACKHOLE_DNS], plan.role
    assert C.BLACKHOLE_DNS == "192.0.2.1"       # TEST-NET-1, never routed (RFC 5737)
    for plan in (agent(snap, state),):
        (proxy_run,) = [a for a in runs_of(plan) if a is not plan.argv]
        assert not flag_values(proxy_run, "--dns")   # the proxy resolves allowed hosts


# --- state root: per-user private directory ----------------------------------------


def test_default_state_root_prefers_xdg_runtime_dir(tmp_path, monkeypatch):
    xdg = tmp_path / "xdg"
    xdg.mkdir(mode=0o700)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(xdg))
    assert C.default_state_root() == xdg / "agentic-bbtg"


def test_default_state_root_ignores_a_bad_xdg(tmp_path, monkeypatch):
    xdg = tmp_path / "xdg"
    xdg.mkdir()
    xdg.chmod(0o755)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(xdg))
    root = C.default_state_root()
    assert root != xdg / "agentic-bbtg"
    assert root.name == f"agentic-bbtg-{os.getuid()}"
    monkeypatch.setenv("XDG_RUNTIME_DIR", "relative")
    assert C.default_state_root().name == f"agentic-bbtg-{os.getuid()}"
    monkeypatch.delenv("XDG_RUNTIME_DIR")
    assert C.default_state_root().name == f"agentic-bbtg-{os.getuid()}"


def test_state_root_is_created_private(snap, state):
    run(agent(snap, state), runner=FakeDocker())
    st = os.lstat(state)
    assert st.st_uid == os.getuid() and st.st_mode & 0o777 == 0o700
    assert (state / docker_key(RUN)).stat().st_mode & 0o777 == 0o700


def test_state_root_open_to_others_refused(snap, state):
    state.mkdir()
    state.chmod(0o755)
    with pytest.raises(ContainerError):
        run(agent(snap, state), runner=FakeDocker())
    state.chmod(0o770)
    with pytest.raises(ContainerError):
        run(agent(snap, state), runner=FakeDocker())


def test_state_root_of_another_user_refused(snap, state, monkeypatch):
    state.mkdir(mode=0o700)
    real = os.getuid()
    monkeypatch.setattr(C.os, "getuid", lambda: real + 1)
    with pytest.raises(ContainerError):
        run(agent(snap, state), runner=FakeDocker())


def test_state_root_symlink_refused(snap, state, tmp_path):
    target = tmp_path / "elsewhere"
    target.mkdir(mode=0o700)
    state.symlink_to(target)
    with pytest.raises(ContainerError):
        run(agent(snap, state), runner=FakeDocker())
    assert not list(target.iterdir())


def test_teardown_leaves_a_foreign_state_root_alone(state, monkeypatch):
    state.mkdir(mode=0o755)
    (state / docker_key(RUN)).mkdir()
    with pytest.raises(ContainerError):
        teardown(RUN, runner=FakeDocker(), state_root=state)
    assert (state / docker_key(RUN)).is_dir()


# --- argv backstop: every spelling ------------------------------------------------


def _agent_argv_with(snap, state, *extra):
    argv = list(agent(snap, state).argv)
    i = argv.index(AGENT_IMG)
    return argv[:i] + list(extra) + argv[i:]


@pytest.mark.parametrize("extra", [
    ["--security-opt=seccomp=unconfined"], ["--volume=/:/host"], ["-v", "/var/run:/h"],
    ["--volume", "/var:/h"], ["-v", "/etc/passwd:/p:ro"], ["--volume=/run/docker.sock:/s"],
    ["--network", "container:x"], ["--network=container:x"], ["--pid=container:x"],
    ["--ipc", "container:x"], ["--net=host"], ["--userns=host"], ["--uts", "host"],
    ["--volumes-from", "x"], ["--volumes-from=x"],
    ["--mount", "type=bind,src=/,dst=/h"], ["--mount=type=bind,source=/var/run,target=/h"],
    ["--mount", "type=volume,src=other,dst=/h"], ["--mount", "src=/etc,dst=/h,type=bind"],
    ["-v", "relative:/h"], ["-v", "someone-elses-volume:/h"],
    ["--privileged=true"], ["--cap-add=SYS_ADMIN"], ["--device=/dev/kmsg"],
])
def test_argv_backstop_catches_every_spelling(snap, state, extra):
    with pytest.raises(ContainerError):
        C._check_argv(_agent_argv_with(snap, state, *extra), "agent", None)


def test_argv_backstop_allows_own_named_volumes_and_tmpfs_mounts(snap, state):
    C._check_argv(_agent_argv_with(snap, state, "--volume", f"agentic-bbtg-{RUN}-certs:/c:ro"),
                  "agent", None)
    C._check_argv(_agent_argv_with(snap, state, "--mount", "type=tmpfs,dst=/x"), "agent", None)


def test_argv_backstop_required_flags_in_equals_form():
    argv = ["docker", "run", "--read-only", "--user=1000:1000", "--cap-drop=ALL",
            "--security-opt=no-new-privileges", "img"]
    C._check_argv(argv, "agent", None)


_UID = os.getuid()
_OTHER = _UID + 1


@pytest.mark.parametrize("root", [f"/run/user/{_UID}/agentic-bbtg", f"/dev/shm/agentic-bbtg-{_UID}"])
def test_default_state_roots_pass_the_bind_check(snap, work, root):
    """The proxy config and settings.xml mounts come from the default roots."""
    agent(snap, Path(root))
    mvn_build(work, Path(root))
    sidecar(Path(root), "sysbox", registry_hosts=["registry-1.docker.io"], proxy_image=PROXY_IMG)


@pytest.mark.parametrize("src", [f"/run/user/{_UID}", f"/run/user/{_UID}/agentic-bbtg", "/dev/shm",
                                 f"/dev/shm/agentic-bbtg-{_UID}", f"/run/user/{_UID}/docker.sock",
                                 f"/run/user/{_UID}/other/x", "/dev/shm/other/x",
                                 f"/run/user/{_OTHER}/agentic-bbtg/run-x",
                                 f"/dev/shm/agentic-bbtg-{_OTHER}/run-x"])
def test_own_state_exemption_is_narrow(snap, state, src):
    with pytest.raises(ContainerError):
        C._check_argv(_agent_argv_with(snap, state, "-v", f"{src}:/h"), "agent", None)


# --- test services: SUT, database, WireMock (Task 23 review 9) ------------------------

SUT_IMG = "registry.example.com/sut@" + "sha256:" + "e" * 64
DB_IMG = "registry.example.com/db@" + "sha256:" + "f" * 64
WM_IMG = "registry.example.com/wiremock@" + "sha256:" + "1" * 64


def _service_run(plan):
    [argv] = [s.argv for s in plan.steps if s.kind == "docker"]
    return argv


@pytest.mark.parametrize("alias", ["sut", "db", "wiremock"])
def test_service_on_the_internal_test_network_with_dns_going_nowhere(alias, work):
    plan = ContainerPlan.for_service(RUN, alias, SUT_IMG, environ={})
    argv = _service_run(plan)
    assert argv[:3] == ("docker", "run", "--detach") or list(argv[:3]) == [
        "docker", "run", "--detach"]
    assert flag_values(argv, "--network") == [f"agentic-bbtg-{RUN}-test"]
    assert flag_values(argv, "--network-alias") == [alias]
    assert flag_values(argv, "--dns") == [C.BLACKHOLE_DNS]
    assert "no-new-privileges" in flag_values(argv, "--security-opt")
    assert f"agentic-bbtg.role=service" in flag_values(argv, "--label")
    assert f"agentic-bbtg.run={RUN}" in flag_values(argv, "--label")
    assert not any(a in ("-p", "--publish", "-P", "--publish-all") or
                   a.startswith("--publish") for a in argv)
    [net] = [s for s in plan.steps if s.kind == "ensure-network"]
    assert net.internal is True and net.network == f"agentic-bbtg-{RUN}-test"
    assert argv[-1] == SUT_IMG


def test_service_exec_mount_user_env_and_health(work):
    plan = ContainerPlan.for_service(
        RUN, "sut", SUT_IMG, env={"SPRING_PROFILES_ACTIVE": "test", "DB_PASSWORD": "test-only"},
        exec_mount=(work, "/coverage"), user="1000:1000",
        health_url="http://sut:8080/actuator/health", probe_from="agentic-bbtg-run-1-build",
        environ={"GITHUB_TOKEN": "ghp_not_this_one_000"})
    argv = _service_run(plan)
    assert flag_values(argv, "--volume") == [f"{work}:/coverage"]
    assert flag_values(argv, "--user") == ["1000:1000"]
    assert flag_values(argv, "--cap-drop") == ["ALL"]
    assert set(flag_values(argv, "--env")) == {"SPRING_PROFILES_ACTIVE=test",
                                               "DB_PASSWORD=test-only"}
    [wait] = [s for s in plan.steps if s.kind == "wait"]
    assert list(wait.argv) == ["docker", "exec", "agentic-bbtg-run-1-build", "curl", "-fsS",
                               "--max-time", "5", "-o", "/dev/null",
                               "http://sut:8080/actuator/health"]


def test_service_refuses_host_credentials_bad_names_and_publishing(work):
    with pytest.raises(ContainerError, match="carries the value of GITHUB_TOKEN"):
        ContainerPlan.for_service(RUN, "db", DB_IMG, env={"X": "pre-ghp_secret_value_1"},
                                  environ={"GITHUB_TOKEN": "ghp_secret_value_1"})
    with pytest.raises(ContainerError, match="unknown service"):
        ContainerPlan.for_service(RUN, "cache", DB_IMG, environ={})
    with pytest.raises(ContainerError):
        ContainerPlan.for_service(RUN, "db", "mysql:8", environ={})  # not pinned
    with pytest.raises(ContainerError):
        ContainerPlan.for_service(RUN, "sut", SUT_IMG, health_url="http://sut/x", environ={})
    with pytest.raises(ContainerError):
        C._check_argv(["docker", "run", "--name", "x", "--label", f"agentic-bbtg.run={RUN}",
                       "--label", "agentic-bbtg.role=service", "--network",
                       f"agentic-bbtg-{RUN}-test", "--dns", C.BLACKHOLE_DNS,
                       "--security-opt", "no-new-privileges", "-p", "8080:8080", SUT_IMG],
                      "service", None)


def _sut_cfg(**sut):
    cfg = load_defaults()
    cfg["containers"]["build_image"] = BUILD_IMG
    cfg["containers"]["sut"] = {"image": SUT_IMG, "port": 8080, "health_path": "/health",
                                "jacoco_exec_dir": "/coverage", "user": "1000:1000",
                                "env": {"SPRING_PROFILES_ACTIVE": "test"},
                                "db": {"image": DB_IMG, "port": 3306,
                                       "jdbc_url": "jdbc:mysql://db:3306/app"},
                                "wiremock": {"image": WM_IMG, "port": 8080}, **sut}
    return cfg


def test_settings_read_the_services_and_say_what_generation_lacks():
    s = ContainerSettings.from_config(_sut_cfg())
    assert s.generation_problem() is None
    assert (s.sut.image, s.sut.jacoco_exec_dir, s.db.jdbc_url) == (SUT_IMG, "/coverage",
                                                                    "jdbc:mysql://db:3306/app")
    assert s.allow_host_agent is False
    bare = ContainerSettings.from_config(load_defaults())
    problem = bare.generation_problem()
    assert "containers.sut.image" in problem and "containers.sut.db.image" in problem
    assert "containers.sut.wiremock.image" in problem
    with pytest.raises(ContainerError, match="jdbc_url"):
        ContainerSettings.from_config(_sut_cfg(db={"image": DB_IMG,
                                                   "jdbc_url": "jdbc:mysql://evil.example/x"}))
    with pytest.raises(ContainerError, match="jacoco_exec_dir"):
        ContainerSettings.from_config(_sut_cfg(jacoco_exec_dir="coverage"))


@pytest.fixture
def nonroot(monkeypatch):
    """The build container runs as the orchestrator's user, never root."""
    if os.getuid() == 0 or os.getgid() == 0:
        monkeypatch.setattr(os, "getuid", lambda: 1000)
        monkeypatch.setattr(os, "getgid", lambda: 1000)


def _rc(tmp_path, cfg):
    from agentic_bbtg import pipeline
    root = tmp_path / "build"
    root.mkdir()
    return pipeline.RunContext(run_id=RUN, values=cfg, trigger="pr", requester="member",
                               snapshot_dir=tmp_path, state_dir=tmp_path, build_root=root,
                               mirror=tmp_path, head="a" * 40, on_block=lambda m: None,
                               env={})


def test_container_build_starts_db_wiremock_and_sut_and_reads_the_sut_exec_dir(tmp_path, nonroot):
    from agentic_bbtg import pipeline
    fake = FakeDocker()
    cfg = _sut_cfg()
    rc = _rc(tmp_path, cfg)
    build = pipeline.ContainerBuild(rc, ContainerSettings.from_config(cfg), docker=fake)
    assert build.generation_problem is None
    started = [c for c in fake.calls if c[:2] == ("docker", "run")]
    names = [_opts(c[2:])[0]["--name"][0] for c in started]
    assert names == [f"agentic-bbtg-{RUN}-build", f"agentic-bbtg-{RUN}-db",
                     f"agentic-bbtg-{RUN}-wiremock", f"agentic-bbtg-{RUN}-sut"]
    for c in started[1:]:
        assert flag_values(c, "--dns") == [C.BLACKHOLE_DNS]
        assert flag_values(c, "--network") == [f"agentic-bbtg-{RUN}-test"]
    sut = started[-1]
    assert flag_values(sut, "--volume") == [f"{rc.build_root / 'sut-exec'}:/coverage"]
    # the SUT is polled from the build container before tests run
    assert ("docker", "exec", f"agentic-bbtg-{RUN}-build", "curl", "-fsS", "--max-time", "5",
            "-o", "/dev/null", "http://sut:8080/health") in fake.calls
    assert build.coverage_reader.exec_root == "sut-exec"
    assert build.coverage_reader.cli_jar == "/opt/jacoco/jacococli.jar"
    # a gates attempt (its test-compile) starts with no exec file of an earlier one
    stale = rc.build_root / "sut-exec" / "old.exec"
    stale.write_bytes(b"x")
    build.runner.run(["mvn", "-B", "-f", "t/pom.xml", "test-compile"], 60)
    assert not stale.exists()
    build.close()
    assert not fake.containers and not fake.networks


def test_container_build_measures_base_coverage_on_the_gates_path(tmp_path, nonroot, monkeypatch):
    from agentic_bbtg import gates, pipeline
    seen = []

    def fake_measure(runner, root, repo, commit, **kw):
        seen.append((runner, root, repo, commit, kw))
        return gates.EMPTY_COVERAGE

    monkeypatch.setattr(gates, "measure_suite_coverage", fake_measure)
    fake = FakeDocker()
    cfg = _sut_cfg()
    rc = _rc(tmp_path, cfg)
    build = pipeline.ContainerBuild(rc, ContainerSettings.from_config(cfg), docker=fake)
    assert not hasattr(build, "base_coverage")  # measured per run by the pipeline
    assert build.measure_base_coverage("b" * 40) is gates.EMPTY_COVERAGE
    [(runner, root, repo, commit, kw)] = seen
    assert runner is build.runner and root == rc.build_root and repo == rc.mirror
    assert commit == "b" * 40
    assert kw["exec_root"] == "sut-exec" and kw["cli_jar"] == "/opt/jacoco/jacococli.jar"
    assert kw["commands"] is build.commands
    build.close()


def test_container_build_without_services_starts_only_the_build_container(tmp_path, nonroot):
    from agentic_bbtg import pipeline
    fake = FakeDocker()
    cfg = load_defaults()
    cfg["containers"]["build_image"] = BUILD_IMG
    rc = _rc(tmp_path, cfg)
    build = pipeline.ContainerBuild(rc, ContainerSettings.from_config(cfg), docker=fake)
    assert "containers.sut.image" in build.generation_problem
    started = [c for c in fake.calls if c[:2] == ("docker", "run")]
    assert len(started) == 1 and build.coverage_reader.exec_root is None
    build.close()


def test_container_build_tears_down_when_a_service_fails(tmp_path, nonroot):
    from agentic_bbtg import pipeline
    fake = FakeDocker()
    fake.fail[("docker", "run", "--detach", "--name", f"agentic-bbtg-{RUN}-sut")] = R(
        125, stderr="no such image")
    cfg = _sut_cfg()
    with pytest.raises(ContainerError, match="no such image"):
        pipeline.ContainerBuild(_rc(tmp_path, cfg), ContainerSettings.from_config(cfg),
                                docker=fake)
    assert any(c[:2] == ("docker", "run") and f"agentic-bbtg-{RUN}-db" in c
               for c in fake.calls)
    assert not fake.containers and not fake.networks


@pytest.mark.docker
def test_real_services_have_no_dns_and_no_published_port(real_docker, real_run_id, tmp_path):
    """Needs images that stay up (AGENTIC_BBTG_TEST_SERVICE_IMAGE, e.g. a pinned
    WireMock image with nslookup); skipped without it."""
    ref = os.environ.get("AGENTIC_BBTG_TEST_SERVICE_IMAGE")
    if not ref:
        pytest.skip("AGENTIC_BBTG_TEST_SERVICE_IMAGE is not set")
    image = _pinned(ref)
    plan = ContainerPlan.for_service(real_run_id, "wiremock", image)
    try:
        run(plan)
        name = plan.name
        ports = subprocess.run(["docker", "port", name], capture_output=True, text=True,
                               timeout=60)
        assert ports.stdout.strip() == ""
        res = subprocess.run(["docker", "exec", name, "sh", "-c", _DNS_PROBE],
                             capture_output=True, text=True, timeout=120)
        _assert_no_dns(res.stdout)
        inspect = subprocess.run(["docker", "network", "inspect", "--format",
                                  "{{.Internal}}", f"agentic-bbtg-{docker_key(real_run_id)}-test"],
                                 capture_output=True, text=True, timeout=60)
        assert inspect.stdout.strip() == "true"
    finally:
        teardown(real_run_id, state_root=_state())


# =============================================================================
# I-20: the runner-generated kiro tool profile in the agent container
# =============================================================================

PROFILE_NAME = "agentic-bbtg-read-search"
PROFILE_JSON = '{"name": "agentic-bbtg-read-search", "tools": ["read"]}'


def test_agent_without_profile_is_unchanged(snap, state):
    plan = agent(snap, state)
    assert flag_values(plan.argv, "--workdir") == ["/snapshot"]
    assert not [s for s in plan.steps if os.path.basename(os.path.dirname(s.path)) == "kiro-agents"]


def test_agent_profile_is_mounted_read_only_as_the_process_directory(snap, state):
    from agentic_bbtg.runners.acp import trust_flags_in
    cmd = ["kiro-cli", "acp", "--agent", PROFILE_NAME]
    plan = agent(snap, state, command=cmd, agent_profile=(PROFILE_NAME, PROFILE_JSON))
    (step,) = [s for s in plan.steps
               if s.kind == "file" and os.path.basename(os.path.dirname(s.path)) == "kiro-agents"]
    assert step.content == PROFILE_JSON
    assert step.path == os.path.join(plan.state_dir, "kiro-agents", f"{PROFILE_NAME}.json")
    vols = flag_values(plan.argv, "--volume")
    assert vols[0] == f"{os.path.realpath(snap)}:/snapshot:ro"
    assert vols[1:] == [f"{os.path.dirname(step.path)}:/agent/.kiro/agents:ro"]
    assert flag_values(plan.argv, "--workdir") == ["/agent"]
    assert plan.argv[-4:] == ("kiro-cli", "acp", "--agent", PROFILE_NAME)
    assert trust_flags_in(plan.argv, allowed_profile=PROFILE_NAME) == []


def test_agent_profile_and_command_must_agree(snap, state):
    with pytest.raises(ContainerError):
        agent(snap, state, command=["kiro-cli", "acp", "--agent", PROFILE_NAME])
    with pytest.raises(ContainerError):
        agent(snap, state, agent_profile=(PROFILE_NAME, PROFILE_JSON))
    with pytest.raises(ContainerError):
        agent(snap, state, command=["kiro-cli", "acp", "--agent", "other"],
              agent_profile=("other", PROFILE_JSON))
