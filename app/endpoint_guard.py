"""The container that carries Docksentry's own connection to a host.

A socket proxy in front of the Docker API (`docs/security.md` recommends
one) is a container on the very host it serves. Stopping it from here
goes through it: the daemon stops it, the answer to the stop dies with
it, and every call after that is refused. On a remote host nothing from
here can reach that host again; locally Docksentry loses its daemon
altogether. The stand-in for the srv30 case (tcp://ADDR:2375 published
by `socket-proxy`) has the proxy end exited and refuse every later call
once the stop arrives; what I measured with it is that the code before
this module sent that stop.

So this finds that container, and the callers that would stop, recreate
or restart a container ask here first and leave a match alone.

Only `tcp://` endpoints are looked at. `ssh://` goes through sshd and
`unix://` is a socket file, and a container can stand behind either (a
proxy that serves a socket through a volume, an sshd in a container):
that is not recognised and not said anywhere else. A `context://` name is
resolved to the endpoint it stores first.

What counts as a match, on that host's own container list. Remote hosts
use the port and the address rules; a local endpoint takes the name and
address rules first and falls back to the port only when they find
nothing. The name rule counts every network of the container, not only
the ones it shares with Docksentry's, when that container is not in the
list or has no network (no `own_id`):

  * a container that publishes the endpoint's port on the endpoint's
    address or on every address (`0.0.0.0`, `::`, empty);
  * a container whose network address IS the endpoint's address (macvlan,
    or a local endpoint reached by a container's address);
  * locally, a container the endpoint's name resolves to through Docker's
    DNS: its name, a network alias or DNS name, or its compose service, on
    a network it shares with Docksentry.

  * a container that shares the network namespace of a matched one
    (`network_mode: container:X`, compose `service:X`): the matched one
    publishes the port, this one answers on it.

  * a container labelled `docksentry.connection=true`. For what cannot be
    recognised from here: a proxy running with `network_mode: host`
    publishes no port and has no address of its own, and behind a TCP
    forwarder (traefik, nginx stream, NAT) the one that holds the port is
    the forwarder, not the proxy. The label says it; the container is
    then treated exactly like a recognised one, members of its network
    namespace included. It only adds: `=false` does not unguard a
    container that is recognised anyway. It is read from the listing
    taken for the other rules, and only on a `tcp://` endpoint, like
    them. `docksentry.monitor-only` keeps its own meaning (no update, the
    rest of the container's life is up to the person) and does not stop
    `/stop` or `/restart`.

Not matched: a proxy running with `network_mode: host` and no label. It
publishes no port and has no address of its own, so only its image would
hint at it, and an image is no proof. `docs/security.md` says to label
such a proxy `docksentry.connection=true`.

The inspect goes out in pages of `PAGE` names, each with its own timeout:
one answer for every running container of a far host with a few hundred
of them did not come back in 30 s, every lookup timed out, and every
update, stop and restart on that host was refused for it, each after
another minute of waiting (stand-in with 0.15 s per container: 270
containers never answered, 40 per page do). The listing is still one
`ps`, and a small host still costs one `ps` and one `inspect`. The cache
is stamped when the last page is in; a host that needs more than
`TTL_SECONDS` for all pages (stand-in: 270 containers at 0.25 s each
took 68 s) is looked up again on every check.

A lookup that fails decides nothing as far as `carriers` goes (None). A
refused or unreachable host fails the update at its first call the same
way, before anything is stopped. A host that is only slow does not: the
update's own calls run with longer timeouts and could still succeed. So
a lookup that TIMES OUT raises `subprocess.TimeoutExpired` out of
`carriers`, and the checker (`endpoint_check`) reads that as a refusal
where something would be stopped. A container that is gone
between the `ps` and the `inspect` (a `--rm` job, one another tool
removes) is no failed lookup: the host answered, and docker and podman
both exit non-zero there and still print every container they found
(measured, docker 29.5.3 and podman). That answer is used. Thrown away,
it let the update stop the proxy of a host that answered every call.
"""

import ipaddress
import json
import os
import shlex
import socket
import time
from urllib.parse import urlsplit

#: How long one host's answer is reused. A pass asks once per container
#: it would touch; one listing per host and minute is enough.
TTL_SECONDS = 60

#: How many names one `inspect` is given. The timeout is per page, so the
#: time a page may take does not depend on how many containers the host
#: runs.
PAGE = 40

#: The label that names a container as the one that carries the
#: connection, for what the rules below cannot recognise.
LABEL = "docksentry.connection"

_WILDCARD = {"", "0.0.0.0", "::"}


def tcp_target(endpoint, *, tls=False):
    """`(host, port)` of a `tcp://` endpoint, or None for anything else.

    Without a port the Docker CLI uses 2375, or 2376 with TLS."""
    e = (endpoint or "").strip()
    if not e.lower().startswith("tcp://"):
        return None
    try:
        u = urlsplit(e)
        host, port = u.hostname, u.port
    except ValueError:
        return None
    if not host:
        return None
    return host, port or (2376 if tls else 2375)


def _context_endpoint(backend):
    """The endpoint a stored context/connection points at, or ""."""
    cli = getattr(backend, "cli_binary", "docker")
    name = (getattr(backend, "endpoint", "") or "")[len("context://"):]
    if not name:
        return ""
    if cli == "podman":
        r = backend.run(["system", "connection", "list", "--format",
                         "{{.Name}}\t{{.URI}}"], timeout=10)
        if getattr(r, "returncode", 1) != 0:
            return ""
        for line in (r.stdout or "").splitlines():
            parts = line.split("\t")
            if len(parts) == 2 and parts[0].strip() == name:
                return parts[1].strip()
        return ""
    r = backend.run(["context", "inspect", name, "--format",
                     "{{.Endpoints.docker.Host}}"], timeout=10)
    if getattr(r, "returncode", 1) != 0:
        return ""
    return (r.stdout or "").strip()


def endpoint_of(backend):
    """`(endpoint, local)` the backend's calls go through.

    A remote backend carries its endpoint; the local one is whatever the
    CLI reads from the environment."""
    ep = getattr(backend, "endpoint", None)
    if ep is None:
        cli = getattr(backend, "cli_binary", "docker")
        var = "CONTAINER_HOST" if cli == "podman" else "DOCKER_HOST"
        return os.environ.get(var, ""), True
    if ep.startswith("context://"):
        ep = _context_endpoint(backend)
    return ep, False


def _resolve(host):
    """Every address `host` resolves to here, as strings; {} on failure."""
    try:
        ipaddress.ip_address(host)
        return {host}
    except ValueError:
        pass
    try:
        return {a[4][0] for a in socket.getaddrinfo(host, None)}
    except (OSError, UnicodeError):
        return set()


def _bindings(c):
    """`(host_ip, host_port)` of every port the container publishes."""
    out = set()
    for src in ((c.get("NetworkSettings") or {}).get("Ports"),
                (c.get("HostConfig") or {}).get("PortBindings")):
        for binds in (src or {}).values():
            for b in binds or []:
                if not isinstance(b, dict):
                    continue
                hip = (b.get("HostIp") or "").strip("[]")
                out.add((hip, str(b.get("HostPort") or "")))
    return out


def _networks(c):
    return (c.get("NetworkSettings") or {}).get("Networks") or {}


def _name(c):
    return (c.get("Name") or "").lstrip("/")


def labelled(c):
    """Whether `c` carries `docksentry.connection` with a true value, read
    the way `UpdateChecker.label_bool` reads every `docksentry.*` label
    (true, 1, yes, on; any case)."""
    v = ((c.get("Config") or {}).get("Labels") or {}).get(LABEL)
    return isinstance(v, str) and v.strip().lower() in (
        "true", "1", "yes", "on")


def _is_head(ref, c):
    """Whether `ref`, as `container:<ref>` names it, is the container `c`:
    its exact name, its id, or an id prefix of 12 letters or more. Never a
    prefix of its name: `container:socket-proxy` is not a member of
    `socket-proxy-main`."""
    cid = c.get("Id") or ""
    return ref == _name(c) or (bool(cid) and (
        ref == cid or (len(ref) >= 12 and cid.startswith(ref))))


# Key under which `match` notes the head on a member (not a Docker field).
MEMBER_OF = "_docksentry_member_of"


def match(containers, host, port, *, local, own_id="", resolve=_resolve):
    """The names in `containers` (inspect dicts) that carry `host:port`.

    Pure: the listing and the name lookup come in, so the rules can be
    tested without a daemon."""
    addrs = set(resolve(host)) | {host}
    own = next((c for c in containers
                if own_id and (c.get("Id") or "") == own_id), None)
    own_nets = set(_networks(own)) if own else set()
    others = [c for c in containers if c is not own]

    def by_address(c):
        return any((n or {}).get("IPAddress") in addrs
                   for n in _networks(c).values()
                   if (n or {}).get("IPAddress"))

    def by_port(c):
        return any(hp == str(port) and (hip in _WILDCARD or hip in addrs)
                   for hip, hp in _bindings(c))

    def by_name(c):
        nets = _networks(c)
        shared = [k for k in nets if not own_nets or k in own_nets]
        if not shared:
            return False
        if _name(c) == host:
            return True
        labels = (c.get("Config") or {}).get("Labels") or {}
        if labels.get("com.docker.compose.service") == host:
            return True
        for k in shared:
            n = nets.get(k) or {}
            if host in (n.get("Aliases") or []) or host in (n.get("DNSNames") or []):
                return True
        return False

    if local:
        found = [c for c in others if by_name(c) or by_address(c)]
        if not found:
            found = [c for c in others if by_port(c)]
    else:
        found = [c for c in others if by_port(c) or by_address(c)]
    # What the rules cannot see, the label says (`LABEL`).
    taken = {id(c) for c in found}
    found = list(found) + [c for c in others
                           if labelled(c) and id(c) not in taken]
    # A container that shares a found one's network namespace
    # (`network_mode: container:X`, compose `service:X`) is reached through
    # the same published port: the head publishes it, the member serves it.
    # Stopping the member cuts the connection just as stopping the head
    # does, and it has no ports or address of its own to match on.
    taken = {id(c) for c in found}
    grew = True
    while grew:
        grew = False
        for c in others:
            if id(c) in taken:
                continue
            mode = (c.get("HostConfig") or {}).get("NetworkMode") or ""
            ref = mode[len("container:"):] if mode.startswith("container:") else ""
            # Which found container it hangs on, so the words can say
            # that it only shares the head's network (`head_of`).
            via = next((f for f in found if _is_head(ref, f)),
                       None) if ref else None
            if via is not None:
                # A copy: the host's inspect dict stays as it was.
                root = (via or {}).get(MEMBER_OF) or _name(via or {})
                found.append(dict(c, **{MEMBER_OF: root}))
                taken.add(id(c))
                grew = True
    return {_name(c): c for c in found if _name(c)}


def head_of(c):
    """The head's name when `c` counts only because it shares the head's
    network namespace, "" for the head and for a direct match."""
    return (c or {}).get(MEMBER_OF) or ""


def carriers(backend, *, own_id="", now=None):
    """`{name: inspect dict}` of the containers carrying this backend's
    connection; {} when its endpoint is not `tcp://`; None when the host
    could not be asked.

    `own_id` may be a callable: it is asked only for a local `tcp://`
    endpoint, so every other setup costs no call at all.

    Cached on the backend for `TTL_SECONDS`; a failed lookup is not."""
    ep, local = endpoint_of(backend)
    target = tcp_target(ep, tls=bool(os.environ.get("DOCKER_TLS_VERIFY")))
    if target is None:
        return {}
    stamp_at_end = now is None
    now = time.monotonic() if now is None else now
    seen = getattr(backend, "_endpoint_guard_seen", None)
    if seen and seen[1] == ep and now - seen[0] < TTL_SECONDS:
        return seen[2]
    r = backend.run(["ps", "--format", "{{.Names}}"], timeout=15)
    if getattr(r, "returncode", 1) != 0:
        return None
    names = [n.strip() for n in (r.stdout or "").splitlines() if n.strip()]
    if not names:
        return {}
    data = []
    for i in range(0, len(names), PAGE):
        r = backend.run(["inspect"] + names[i:i + PAGE], timeout=30)
        try:
            page = json.loads(r.stdout or "[]")
        except ValueError:
            return None
        page = [c for c in page if isinstance(c, dict)] if isinstance(
            page, list) else []
        # Non-zero with containers in the answer: some listed names were
        # gone by now, the rest is the host's word. Non-zero with none: no
        # answer (an unreachable tcp:// prints `[]`, measured).
        if getattr(r, "returncode", 1) != 0 and not page:
            return None
        data.extend(page)
    if callable(own_id):
        own_id = (own_id() if local else "") or ""
    found = match(data, target[0], target[1], local=local, own_id=own_id)
    try:
        # Stamped when the answer is in: a lookup that took longer than
        # `TTL_SECONDS` would otherwise be stale the moment it is stored.
        backend._endpoint_guard_seen = (
            time.monotonic() if stamp_at_end else now, ep, found)
    except Exception:                                       # noqa: BLE001
        pass
    return found


def manual_up(project, service, config_file, working_dir, cli="docker"):
    """The command that recreates `service` by hand on its host, found the
    way Docksentry finds the project: its files with -f, the project name,
    from its directory, then `up -d --force-recreate`. Docksentry's own
    recreate also passes --no-deps and its stop timeout. `config_file` is the label's value (a comma
    separates several files). Quoted for a shell. Without the files and
    the directory a bare `compose -p` fails anywhere but in the project
    folder ("no configuration file provided")."""
    quote = shlex.quote
    files = [f.strip() for f in (config_file or "").split(",") if f.strip()]
    argv = [f"{cli} compose"]
    for f in files:
        argv.append(f"-f {quote(f)}")
    argv.append(f"-p {quote(project)}")
    chdir = f"cd {quote(working_dir)} && " if working_dir else ""
    return f"{chdir}{' '.join(argv)} up -d --force-recreate {quote(service)}"


def howto(c, cli="docker"):
    """The command that updates the carrier by hand on its host, or ""
    when it is not a compose container.

    With the files and the project compose recorded, as `_update_compose`
    passes them: a file compose doesn't find by itself (`proxy.yml`, an
    override) or a project named apart from its directory would make a
    bare `docker compose pull` fail or `up -d` start a second project.
    Quoted for a shell. A comma in `config_files` is read as the
    separator; whether the pieces exist can only be seen on that host."""
    labels = (c.get("Config") or {}).get("Labels") or {}
    svc = labels.get("com.docker.compose.service") or ""
    project = labels.get("com.docker.compose.project") or ""
    if not svc or not project:
        return ""
    q = shlex.quote
    wd = labels.get("com.docker.compose.project.working_dir") or ""
    files = [f.strip() for f in (labels.get(
        "com.docker.compose.project.config_files") or "").split(",")
        if f.strip()]
    base = " ".join([f"{cli} compose"] + [f"-f {q(f)}" for f in files]
                    + [f"-p {q(project)}"])
    cd = f"cd {q(wd)} && " if wd else ""
    return f"{cd}{base} pull {q(svc)} && {base} up -d {q(svc)}"
