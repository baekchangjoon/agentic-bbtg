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
    assert not [s for s in plan.steps if s.kind == "file"]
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
    state.mkdir()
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
    (state / docker_key("run-3")).symlink_to(outside)
    with pytest.raises(ContainerError):
        teardown("run-3", runner=fake, state_root=state)
    assert outside.is_dir()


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
    if case["call"] != "for_build":
        args.setdefault("state_root", subst["{state}"])
    call = getattr(ContainerPlan, case["call"])
    if case["expect"] == "refused":
        with pytest.raises(ContainerError):
            call(**args)
    else:
        assert case["expect"] == "no-credentials"
        plan = call(**args)
        for argv in plan.all_argv():
            for e in flag_values(argv, "--env"):
                assert not is_credential_name(e.split("=", 1)[0])
                assert not any(v in e for v in (case.get("environ") or {}).values())


def test_bypass_list_covers_the_plan_items():
    ids = {c["id"] for c in _bypass_cases()}
    assert len(ids) == len(_bypass_cases()) >= 15
    for c in _bypass_cases():
        assert c["call"] in ("for_agent", "for_build", "sidecar_daemon")
        assert c["expect"] in ("refused", "no-credentials")
        assert c.get("description")


# --- real docker (pytest -m docker) ----------------------------------------------------
#
# These need a docker daemon, network access to pull images, and for the sidecar
# test a host that allows the chosen sidecar mode (AGENTIC_BBTG_TEST_SIDECAR_MODE,
# default privileged; rootless dind and sysbox depend on the host). They pin
# every image to the digest the daemon pulled, as production does.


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
    teardown(rid, state_root=Path(os.environ.get("TMPDIR", "/tmp")) / "agentic-bbtg-t19")


def _state():
    return Path(os.environ.get("TMPDIR", "/tmp")) / "agentic-bbtg-t19"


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
              "id -u")
    plan = ContainerPlan.for_agent(real_run_id, snap, image, (), command=["sh", "-c", script],
                                   state_root=_state())
    run(plan)
    res = subprocess.run(plan.argv, capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL)
    assert res.returncode == 0, res.stderr
    out = res.stdout.split()
    assert out[0] == "hello" and "snap-write-failed" in out and "root-write-failed" in out
    assert out[-1] != "0"


@pytest.mark.docker
def test_real_egress_allow_list(real_docker, real_run_id, tmp_path, proxy_image):
    snap = _world_readable_snapshot(tmp_path)
    image = _pinned("curlimages/curl:8.10.1")
    script = ("curl -sS -o /dev/null -m 20 -w 'allowed=%{http_code}\\n' https://example.com; "
              "curl -sS -o /dev/null -m 20 https://example.org && echo DENIED-HOST-OK "
              "|| echo denied-host-failed; "
              "curl -sS -o /dev/null -m 10 --noproxy '*' https://example.org && echo DIRECT-OK "
              "|| echo direct-failed")
    plan = ContainerPlan.for_agent(real_run_id, snap, image, ["example.com"],
                                   command=["sh", "-c", script], proxy_image=proxy_image,
                                   state_root=_state())
    run(plan)
    res = subprocess.run(plan.argv, capture_output=True, text=True, timeout=180, stdin=subprocess.DEVNULL)
    assert "allowed=200" in res.stdout, res.stdout + res.stderr
    assert "denied-host-failed" in res.stdout and "DENIED-HOST-OK" not in res.stdout
    assert "direct-failed" in res.stdout and "DIRECT-OK" not in res.stdout


@pytest.mark.docker
def test_real_build_runs_hello_world_on_sidecar(real_docker, real_run_id, tmp_path, proxy_image):
    """0단계 12번 재현: the build container runs a container on its own daemon."""
    mode = os.environ.get("AGENTIC_BBTG_TEST_SIDECAR_MODE", "privileged")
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
    # The build container itself has no host socket and no route out.
    res = subprocess.run(b.exec_argv(["sh", "-c", "test -S /var/run/docker.sock && echo SOCK; "
                                      "wget -q -T 5 -O /dev/null https://example.com "
                                      "&& echo OUT || echo no-out"]),
                         capture_output=True, text=True, timeout=60)
    assert "SOCK" not in res.stdout and "no-out" in res.stdout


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
