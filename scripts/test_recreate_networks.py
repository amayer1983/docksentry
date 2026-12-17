#!/usr/bin/env python3
"""A recreate keeps every network, on Podman too.

On Podman every named network reads as `HostConfig.NetworkMode=bridge`
(measured on 4.9.4 and 5.8.9, also for containers made with the docker
CLI), and `IPAMConfig` is null even for a fixed IP. `_build_run_args`
took NetworkMode as the primary network and gave aliases and addresses
only for a mode that is not bridge/default, and `_attach_extra_networks`
returned at one network: a container on ONE named network came back on
`podman` only, without its names, and the update said OK.

Driven here with the real `_build_run_args`, `_network_plan` and
`_attach_extra_networks` on Podman-shaped and Docker-shaped inspects,
the argv looked at:

- Docker, byte for byte as before: default bridge, one named network,
  several named networks, host, none, `container:<id>`, a pod.
- Podman: one named network keeps its name and alias (no `--ip`: the
  address of IPAMConfig only, and that is null there); two named networks
  keep both, nothing is connected to `podman`; named networks plus
  `podman` do not connect to `podman`.
- A container that was taken off the default bridge by hand on Docker
  keeps its named network.
- HEALTHCHECK NONE on Podman: `--no-healthcheck` and none of the
  `--health-*` flags.

Exits non-zero on any failure.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                "..", "app"))

from update_checker import UpdateChecker  # noqa: E402

CID = "ab" * 32
SHORT = CID[:12]
checks = {}


def ins(mode, networks, hostname=None, extra_host=None, healthcheck=None,
        pod=None):
    host = {"NetworkMode": mode, "RestartPolicy": {"Name": "no"}}
    host.update(extra_host or {})
    cfg = {"Image": "app:1", "Hostname": hostname or SHORT, "Env": [],
           "Labels": {}}
    if healthcheck is not None:
        cfg["Healthcheck"] = healthcheck
    d = {"Id": CID, "Name": "/app", "Config": cfg, "HostConfig": host,
         "NetworkSettings": {"Networks": networks}, "Mounts": []}
    if pod:
        d["Pod"] = pod
    return d


def net(aliases=(), ip=None, ip6=None, links=(), ipam=True):
    n = {"Aliases": list(aliases) or None, "Links": list(links) or None}
    if ip or ip6:
        n["IPAMConfig"] = {"IPv4Address": ip, "IPv6Address": ip6} if ipam \
            else None
        n["IPAddress"] = ip or ""
    else:
        n["IPAMConfig"] = None
    return n


def run_args(config, **kw):
    try:
        return UpdateChecker._build_run_args(config, "app:2", "app", **kw)
    except TypeError:       # a tree without the `cli` argument: red, not a crash
        kw.pop("cli", None)
        return UpdateChecker._build_run_args(config, "app:2", "app", **kw)


class CP:
    returncode, stdout, stderr = 0, "", ""


class Rec:
    def __init__(self):
        self.calls = []

    def run(self, args, timeout=None, **kw):
        self.calls.append(list(args))
        return CP()


def connects(config):
    c = UpdateChecker.__new__(UpdateChecker)
    rec = Rec()
    c._backend = rec
    c._debug = lambda *a, **k: None
    c._attach_extra_networks("app", config)
    return rec.calls


def only(args, flag):
    """Every value that follows `flag` in `args`."""
    return [args[i + 1] for i, a in enumerate(args)
            if a == flag and i + 1 < len(args)]


def main():
    # ── Docker shapes: argv exactly as before ────────────────────────
    docker = {
        "default bridge": ins("default", {"bridge": net()}),
        "bridge by name": ins("bridge", {"bridge": net()}),
        "one named net": ins("front", {"front": net(
            aliases=["web", SHORT, "app"], ip="172.20.0.5")}),
        "two named nets": ins("front", {
            "front": net(aliases=["web"]),
            "back": net(aliases=["db"], ip="172.21.0.9",
                        links=["x:y"])}),
        "host": ins("host", {"host": net()}),
        "none": ins("none", {"none": net()}),
        "container": ins("container:" + "cd" * 32, {}),
        "pod": ins("container:" + "cd" * 32, {}, pod="p" * 20),
    }
    for key, cfg in docker.items():
        a = run_args(cfg)
        net_args = only(a, "--network") + only(a, "--network-alias") + \
            only(a, "--ip") + only(a, "--ip6") + only(a, "--link") + \
            only(a, "--pod")
        EXPECT_DOCKER_RUN = {
            "default bridge": [],
            "bridge by name": ["bridge"],
            "one named net": ["front", "web", "172.20.0.5"],
            "two named nets": ["front", "web"],
            "host": ["host"],
            "none": ["none"],
            "container": ["container:" + "cd" * 32],
            "pod": ["p" * 20],
        }
        checks[f"Docker {key}: run argv as before"] = (
            net_args == EXPECT_DOCKER_RUN[key])
        EXPECT_DOCKER_CONNECT = {
            "two named nets": [["network", "connect", "--alias", "db",
                                "--ip", "172.21.0.9", "--link", "x:y",
                                "back", "app"]],
        }
        checks[f"Docker {key}: network connect as before"] = (
            connects(cfg) == EXPECT_DOCKER_CONNECT.get(key, []))

    # ── Podman: ONE named network keeps its name and alias ───────────
    p1 = ins("bridge", {"front": net(aliases=["web", SHORT, "app"],
                                     ip="10.89.0.5", ipam=False)})
    a = run_args(p1)
    checks["Podman one net: --network front"] = only(a, "--network") == [
        "front"]
    checks["Podman one net: alias web kept"] = only(
        a, "--network-alias") == ["web"]
    checks["Podman one net: no --ip from IPAddress"] = (
        only(a, "--ip") == [] and only(a, "--ip6") == [])
    checks["Podman one net: nothing to connect"] = connects(p1) == []

    # ── Podman: two named networks, nothing to `podman` ──────────────
    p2 = ins("bridge", {"front": net(aliases=["web"]),
                        "back": net(aliases=["db"])})
    a = run_args(p2)
    checks["Podman two nets: primary is the first by name"] = (
        only(a, "--network") == ["back"]
        and only(a, "--network-alias") == ["db"])
    c = connects(p2)
    checks["Podman two nets: the other one is connected with its alias"] = (
        c == [["network", "connect", "--alias", "web", "front", "app"]])
    checks["Podman two nets: nothing connected to podman"] = not any(
        "podman" in x for x in c)

    p2b = ins("bridge", {"front": net(aliases=["web"], ip="10.89.0.7",
                                      ipam=False),
                         "back": net(aliases=["db"])})
    checks["Podman: the assigned IPAddress is never pinned"] = (
        connects(p2b) == [["network", "connect", "--alias", "web", "front",
                           "app"]])

    # ── Podman: named networks plus `podman` ─────────────────────────
    p3 = ins("bridge", {"podman": net(), "front": net(aliases=["web"])})
    c = connects(p3)
    a = run_args(p3)
    checks["Podman named + podman: no connect to podman"] = not any(
        "podman" in x for x in c)
    checks["Podman named + podman: mode as it is"] = only(
        a, "--network") == ["bridge"]
    p3b = ins("default", {"podman": net()})
    checks["Podman default + podman only: no connect, no change"] = (
        connects(p3b) == [] and only(run_args(p3b), "--network") == [])
    p3c = ins("bridge", {"podman": net()})
    checks["Podman bridge + podman only: --network bridge as before"] = (
        connects(p3c) == [] and only(run_args(p3c), "--network") == [
            "bridge"])
    p3d = ins("default", {"bridge": net(), "front": net()})
    checks["Docker default + bridge + named: bridge is no extra"] = (
        connects(p3d) == [["network", "connect", "front", "app"]])
    # Docker, where `podman` is an ordinary network: `bridge` listed too
    # shows it, and the network is connected again.
    p3e = ins("default", {"bridge": net(), "podman": net(aliases=["web"])})
    checks["Docker default + bridge + a network called podman: kept"] = (
        connects(p3e) == [["network", "connect", "--alias", "web",
                           "podman", "app"]])
    p3f = ins("bridge", {"bridge": net(), "podman": net()})
    checks["Docker bridge + bridge + a network called podman: kept"] = (
        connects(p3f) == [["network", "connect", "podman", "app"]])

    # ── Docker: taken off the default bridge by hand ─────────────────
    d1 = ins("default", {"mynet": net(aliases=["svc"])})
    a = run_args(d1)
    checks["Docker off the default bridge: keeps its network"] = (
        only(a, "--network") == ["mynet"]
        and only(a, "--network-alias") == ["svc"])

    # ── The plan itself ──────────────────────────────────────────────
    plan = getattr(UpdateChecker, "_network_plan", None)
    if plan:
        name, settings, others = plan(p2)
        checks["_network_plan: (name, settings, others)"] = (
            name == "back" and settings == p2["NetworkSettings"][
                "Networks"]["back"]
            and [n for n, _ in others] == ["front"])
    else:
        checks["_network_plan: (name, settings, others)"] = False

    # ── HEALTHCHECK NONE ─────────────────────────────────────────────
    h = ins("bridge", {"podman": net()}, healthcheck={
        "Test": ["NONE"], "Interval": 30_000_000_000,
        "Timeout": 30_000_000_000})
    a = run_args(h)
    checks["HEALTHCHECK NONE: --no-healthcheck"] = "--no-healthcheck" in a
    checks["HEALTHCHECK NONE: no --health-* flags"] = not any(
        x.startswith("--health-") for x in a)
    h2 = ins("bridge", {"podman": net()}, healthcheck={
        "Test": ["CMD-SHELL", "true"], "Interval": 30_000_000_000})
    a2 = run_args(h2)
    checks["a real healthcheck keeps its flags"] = (
        only(a2, "--health-cmd") == ["true"]
        and only(a2, "--health-interval") == ["30s"])

    # ── Podman lists the hostname in Aliases itself ──────────────────
    pa = ins("front", {"front": net(aliases=[SHORT, "myhost", "web"]),
                       "back": net(aliases=["myhost", "db", "db"])},
             hostname="myhost")
    a = run_args(pa, cli="podman")
    checks["Podman: the hostname is not passed on as an alias"] = (
        only(a, "--network-alias") == ["web"])
    rec = Rec()
    rec.cli_binary = "podman"
    c = UpdateChecker.__new__(UpdateChecker)
    c._backend = rec
    c._debug = lambda *a, **k: None
    c._attach_extra_networks("app", pa)
    checks["Podman: no hostname and no doubles on the connect either"] = (
        [only(x, "--alias") for x in rec.calls] == [["db"]])
    a = run_args(pa)
    checks["Docker: an alias equal to the hostname stays"] = (
        only(a, "--network-alias") == ["myhost", "web"])
    pb = ins("front", {"front": net(aliases=["web", "web", "x"])})
    checks["a doubled alias is passed once"] = (
        only(run_args(pb), "--network-alias") == ["web", "x"])

    for k, v in checks.items():
        print(("  ✅" if v else "  ❌"), k)
    bad = [k for k, v in checks.items() if not v]
    for k in bad:
        print("FAIL:", k)
    print("PASS" if not bad else "FAIL")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
