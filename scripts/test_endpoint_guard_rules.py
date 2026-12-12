#!/usr/bin/env python3
"""The recognition rules of `endpoint_guard`, one at a time.

The module's docstring promises five things that `test_endpoint_guard.py`
only holds in combination with others: a `context://` name is resolved to
the endpoint behind it, a local proxy is found by its container name and
by its compose service, a `tcp://` address without a port means 2376 when
TLS is on, and `container:<id>` names a head by a short id. Each of those
lines could be taken out alone and that procedure stayed at 105/105
(rolled back one by one on 974813e). A proxy behind `context://` no longer
recognised is the srv30 case again.

Pure: `match` takes inspect dicts and a resolver, `carriers` a stand-in
backend that answers `ps`, `inspect` and `context inspect`. Nothing
touches a daemon or the network.
"""
import json
import os
import sys
import types

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))
import endpoint_guard as eg  # noqa: E402

NONE = lambda host: set()                                   # noqa: E731
R = lambda rc=0, out="": types.SimpleNamespace(             # noqa: E731
    returncode=rc, stdout=out, stderr="")


def box(name, cid="", nets=None, ports=None, labels=None, mode=""):
    """An inspect dict. `nets`: {network: (ip, [aliases])}."""
    return {
        "Id": cid or (name.encode().hex() * 8)[:64],
        "Name": "/" + name,
        "Config": {"Labels": labels or {}},
        "HostConfig": {"NetworkMode": mode, "PortBindings": {}},
        "NetworkSettings": {
            "Ports": ports or {},
            "Networks": {n: {"IPAddress": ip, "Aliases": al}
                         for n, (ip, al) in (nets or {}).items()}},
    }


class Backend:
    """Answers the three calls `carriers` makes."""

    def __init__(self, endpoint, containers, cli="docker", context=""):
        self.endpoint = endpoint
        self.cli_binary = cli
        self.c = containers
        self.context = context
        self.calls = []

    def run(self, args, timeout=None, **kw):
        self.calls.append(list(args))
        if args[:2] == ["context", "inspect"]:
            return R(0, self.context)
        if args[:2] == ["system", "connection"]:
            return R(0, self.context)
        if args[0] == "ps":
            return R(0, "\n".join(c["Name"].lstrip("/") for c in self.c))
        if args[0] == "inspect":
            return R(0, json.dumps(self.c))
        return R(1)


def main():
    checks = {}
    proxy_ports = {"2375/tcp": [{"HostIp": "0.0.0.0", "HostPort": "2375"}]}
    tls_ports = {"2376/tcp": [{"HostIp": "0.0.0.0", "HostPort": "2376"}]}

    # ── context:// is resolved to the endpoint behind it ───────────
    farm = [box("socket-proxy", ports=proxy_ports,
                nets={"bridge": ("172.17.0.2", [])}),
            box("web", nets={"bridge": ("172.17.0.3", [])})]
    b = Backend("context://nas", farm, context="tcp://10.0.0.5:2375\n")
    got = eg.carriers(b, now=0)
    checks["context://: the proxy behind the stored endpoint is found"] = (
        got is not None and sorted(got) == ["socket-proxy"])
    checks["…by asking the CLI for the context, once"] = (
        sum(1 for c in b.calls if c[:2] == ["context", "inspect"]) == 1)
    b = Backend("context://nas", farm, cli="podman",
                context="other\tssh://x\nnas\ttcp://10.0.0.5:2375\n")
    got = eg.carriers(b, now=0)
    checks["context:// under podman: the connection list is read instead"] = (
        got is not None and sorted(got) == ["socket-proxy"])
    b = Backend("context://nas", farm, context="")
    checks["context:// that gives no endpoint carries nothing, guard idle"] = (
        eg.carriers(b, now=0) == {})
    b = Backend("context://nas", farm, context="ssh://root@nas")
    checks["…and one that points at ssh:// is no tcp:// endpoint either"] = (
        eg.carriers(b, now=0) == {})

    # ── local: by container name, by compose service, shared net ──
    own = box("docksentry", cid="own" + "0" * 61,
              nets={"ds": ("172.20.0.3", [])})

    def local(c, host="socket-proxy"):
        return sorted(eg.match([own, c], host, 2375, local=True,
                               own_id=own["Id"], resolve=NONE))

    checks["local: the container named like the host is the proxy"] = (
        local(box("socket-proxy", nets={"ds": ("172.20.0.2", [])}))
        == ["socket-proxy"])
    checks["local: …so is the one whose compose service has that name"] = (
        local(box("stack-proxy-1", nets={"ds": ("172.20.0.2", [])},
                  labels={"com.docker.compose.service": "socket-proxy"}))
        == ["stack-proxy-1"])
    checks["local: …and one with that network alias"] = (
        local(box("stack-proxy-1",
                  nets={"ds": ("172.20.0.2", ["socket-proxy"])}))
        == ["stack-proxy-1"])
    checks["local: a name on a network Docksentry is not on does not count"] = (
        local(box("socket-proxy", nets={"other": ("172.30.0.2", [])})) == [])
    checks["local: an unrelated container is not a carrier"] = (
        local(box("web", nets={"ds": ("172.20.0.9", [])})) == [])

    # ── no port in the endpoint: 2375, or 2376 with TLS ────────────
    checks["tcp://host without a port is 2375"] = (
        eg.tcp_target("tcp://10.0.0.5") == ("10.0.0.5", 2375))
    checks["…and 2376 when TLS is on"] = (
        eg.tcp_target("tcp://10.0.0.5", tls=True) == ("10.0.0.5", 2376))
    checks["…an explicit port wins over both"] = (
        eg.tcp_target("tcp://10.0.0.5:9999", tls=True) == ("10.0.0.5", 9999))
    keep = os.environ.get("DOCKER_TLS_VERIFY")
    tls_farm = [box("tls-proxy", ports=tls_ports,
                    nets={"bridge": ("172.17.0.2", [])})]
    try:
        os.environ.pop("DOCKER_TLS_VERIFY", None)
        got_plain = eg.carriers(
            Backend("tcp://10.0.0.5", tls_farm), now=0)
        os.environ["DOCKER_TLS_VERIFY"] = "1"
        got_tls = eg.carriers(Backend("tcp://10.0.0.5", tls_farm), now=0)
    finally:
        if keep is None:
            os.environ.pop("DOCKER_TLS_VERIFY", None)
        else:
            os.environ["DOCKER_TLS_VERIFY"] = keep
    checks["DOCKER_TLS_VERIFY set: the proxy on 2376 is the carrier"] = (
        got_tls is not None and sorted(got_tls) == ["tls-proxy"])
    checks["…and without it nothing publishes 2375, so nothing is found"] = (
        got_plain == {})

    # ── container:<id> names its head by a short id ────────────────
    head_id = "a1b2c3d4e5f60718" + "9" * 48
    head = box("proxy", cid=head_id, ports=proxy_ports,
               nets={"bridge": ("172.17.0.2", [])})

    def member(ref):
        m = box("sidecar", mode=f"container:{ref}")
        return sorted(eg.match([head, m], "10.0.0.5", 2375, local=False,
                               resolve=NONE))

    checks["a member naming the head by its full id is held with it"] = (
        member(head_id) == ["proxy", "sidecar"])
    checks["…by a 12-character id prefix"] = (
        member(head_id[:12]) == ["proxy", "sidecar"])
    checks["…not by an 11-character one"] = member(head_id[:11]) == ["proxy"]
    checks["…by its name"] = member("proxy") == ["proxy", "sidecar"]
    checks["…and not by a prefix of its name"] = member("prox") == ["proxy"]

    failed = [k for k, v in checks.items() if not v]
    for k, v in checks.items():
        print(f"  {'PASS' if v else 'FAIL'} {k}")
    print("FAIL" if failed else "PASS")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
