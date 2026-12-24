#!/usr/bin/env python3
"""The container that carries Docksentry's connection to a host is never
stopped from here (srv30, 06.12.2026).

srv30 is reached as tcp://10.10.10.30:2375, and that port is published by
`socket-proxy` on srv30 itself. Docksentry offered its update, pulled, and
sent `docker stop socket-proxy` — through socket-proxy. The daemon
stopped it, the answer died with it, and srv30 was gone for good: every
later start only said the host did not answer, and nothing from here
could ever start the proxy again.

The stand-in below is that host: a stop of the carrier sets it to exited
and answers EOF, and every call after that is refused. What it holds:

  * an update of the carrier is refused before any pull or stop, the
    carrier keeps running, and the answer is in the reader's language and
    says how to do it on the host — remote (published port) and local
    (`DOCKER_HOST=tcp://socket-proxy:2375`, a network alias);
  * a netns dependent and a restart-dependents member are left alone;
  * `/stop` and `/restart` of it are refused before anyone is asked;
  * the scan reports it with that line, the unattended pass leaves it to
    a person, the Telegram offer has no update button for it, and the
    other channels carry the line;
  * an unrelated container on the same host is still updated;
  * a start that finds the note of a stop the host never answered says,
    once the note is older than a day, that it needs a look by hand, not
    that the next start tries again.

`--app DIR` runs it against another tree's app/. A tree from before the
guard (beta.1, b14842c, c40014e) does not end in red checks but in a
traceback (the `strict=` call, the import): that is a run that did not
finish, not a measurement.
"""
import contextlib
import io
import json
import subprocess
import os
import sys
import tempfile
import time
import types

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import test_telegram_dispatch_matrix as m     # noqa: E402  (--app / app on sys.path)

import recovery                                # noqa: E402
import selfupdate                              # noqa: E402
import update_checker                          # noqa: E402
import lifecycle                               # noqa: E402
import notify_text                             # noqa: E402
import auto_select                             # noqa: E402
from i18n import get_translator                # noqa: E402
from update_checker import UpdateChecker       # noqa: E402
from update_engine import UpdateEngine         # noqa: E402

try:
    import endpoint_guard                      # noqa: E402
except ImportError:                            # the old tree has none
    endpoint_guard = None

checks = {}
BASE = tempfile.mkdtemp(prefix="b17-")

R = lambda rc=0, out="", err="": types.SimpleNamespace(  # noqa: E731
    returncode=rc, stdout=out, stderr=err)
EOF_ = ('error during connect: Post "http://10.10.10.30:2375/v1.56/'
        'containers/socket-proxy/stop?t=60": EOF')
REFUSED = ('Cannot connect to the Docker daemon at tcp://10.10.10.30:2375. '
           'Is the docker daemon running?')
CHANGING = {"stop", "kill", "restart", "rm", "rename", "pull", "run",
            "create", "compose"}


class Host:
    """A daemon reached through the container `door`."""

    def __init__(self, name="srv30", endpoint="tcp://10.10.10.30:2375",
                 door="socket-proxy", containers=None):
        self.name = name
        if endpoint is not None:
            self.endpoint = endpoint
        self.cli_binary = "docker"
        self.door_name = door
        self.c = containers
        self.calls = []
        #: Names `ps` still lists that are gone by the `inspect` after it:
        #: a `--rm` job, or a container another tool removes.
        self.ghosts = []
        #: "ps" / "inspect": the guard's own lookup (the listing, or the
        #: inspect of several names) never answers in time. The update's
        #: own calls are other calls and work.
        self.slow = set()
        #: Seconds the host needs per container for one `inspect` of
        #: several names (a far host: the JSON travels). A call whose
        #: `timeout` is shorter than that for the names it was given
        #: times out, as the CLI's does. 0: instant.
        self.per_name = 0
        #: How many names each `inspect` of several names was given.
        self.inspect_sizes = []

    @property
    def door(self):
        return (self.c.get(self.door_name) or {}).get("state") == "running"

    def _gate(self, verb, target):
        self.calls.append((verb, target))
        return None if self.door else R(1, "", REFUSED)

    def changed(self, name):
        return [c for c in self.calls if c[0] in CHANGING
                and (c[1] == name or c[1].startswith(name + "_")
                     or c[1] == "")]

    # typed calls
    def stop(self, n, **k):
        g = self._gate("stop", n)
        if g:
            return g
        self.c[n]["state"] = "exited"
        if n == self.door_name:
            return R(1, "", EOF_)
        return R()

    def kill(self, n, **k):
        return self._gate("kill", n) or R()

    def start(self, n, **k):
        g = self._gate("start", n)
        if g:
            return g
        self.c[n]["state"] = "running"
        return R()

    def restart(self, n, **k):
        g = self._gate("restart", n)
        if g:
            return g
        if n == self.door_name:
            self.c[n]["state"] = "exited"
            return R(1, "", EOF_)
        return R()

    def rm(self, n, **k):
        return self._gate("rm", n if isinstance(n, str) else n[0]) or R()

    def rename(self, s, d, **k):
        return self._gate("rename", s) or R()

    def pull(self, ref, **k):
        return self._gate("pull", "") or R()

    def ps(self, all=False, **k):
        return self.run(["ps"] + (["-a"] if all else [])
                        + ["--format", "{{.Names}}"])

    def inspect(self, names, fmt=None, **k):
        names = [names] if isinstance(names, str) else list(names)
        if fmt:
            return self.run(["inspect", "--format", fmt] + names)
        return self.run(["inspect"] + names)

    def image_inspect(self, *a, **k):
        return R(0, "[]")

    def _doc(self, n):
        c = self.c[n]
        nets = {}
        for net, ip, aliases in c.get("networks", []):
            nets[net] = {"IPAddress": ip, "Aliases": list(aliases),
                         "DNSNames": [n] + list(aliases)}
        return {
            "Id": c.get("id", f"id-{n}"), "Name": f"/{n}",
            "State": {"Running": c["state"] == "running",
                      "Status": c["state"]},
            "Config": {"Image": c.get("image", f"{n}:latest"), "Env": [],
                       "Labels": dict(c.get("labels", {}))},
            "HostConfig": {"RestartPolicy": {"Name": "unless-stopped"},
                           "NetworkMode": c.get("netmode", "bridge"),
                           "Binds": [],
                           "PortBindings": dict(c.get("ports", {}))},
            "NetworkSettings": {"Ports": dict(c.get("ports", {})),
                                "Networks": nets},
            "Mounts": []}

    def run(self, args, timeout=None, **k):
        verb, target = args[0], args[-1]
        g = self._gate(verb, target if len(args) > 1 else "")
        if g:
            return g
        if (verb == "ps" and "ps" in self.slow and "-a" not in args) or (
                verb == "inspect" and "inspect" in self.slow
                and "--format" not in args and len(args) > 2):
            raise subprocess.TimeoutExpired(["docker"] + args, 15)
        if (verb == "inspect" and "--format" not in args
                and len(args) > 2):
            self.inspect_sizes.append(len(args) - 1)
            if (self.per_name and timeout is not None
                    and self.per_name * (len(args) - 1) > timeout):
                raise subprocess.TimeoutExpired(["docker"] + args, timeout)
        if verb == "ps":
            return R(0, "".join(f"{n}\n" for n, c in self.c.items()
                                if c["state"] == "running" or "-a" in args)
                     + "".join(f"{n}\n" for n in self.ghosts))
        if verb == "inspect" and "--format" in args:
            fmt = args[args.index("--format") + 1]
            # A daemon finds a container by its id as well as by name.
            if target.startswith("id-") and target[3:] in self.c:
                target = target[3:]
            if target not in self.c:
                return R(1, "", f"Error: No such object: {target}")
            d = self._doc(target)
            if fmt == "{{.State.Running}}":
                return R(0, "true\n" if d["State"]["Running"] else "false\n")
            if fmt == "{{.Id}}":
                return R(0, d["Id"] + "\n")
            if fmt == "{{.Name}}":
                return R(0, d["Name"] + "\n")
            if fmt == "{{.HostConfig.NetworkMode}}":
                return R(0, d["HostConfig"]["NetworkMode"] + "\n")
            if "Labels" in fmt:
                if "com.docker.compose.project" in fmt:
                    lab = d["Config"]["Labels"]
                    return R(0, "||".join(lab.get(k, "") for k in (
                        "com.docker.compose.project",
                        "com.docker.compose.service",
                        "com.docker.compose.project.config_files",
                        "com.docker.compose.project.working_dir")) + "\n")
                return R(0, json.dumps(d["Config"]["Labels"]))
            return R(0, "\n")
        if verb == "inspect":
            names = [a for a in args[1:] if not a.startswith("-")]
            # As docker 29.5.3 and podman answer (measured): a name that
            # is gone makes the exit non-zero, and the JSON still holds
            # every container that was found.
            missing = [n for n in names if n not in self.c]
            found = json.dumps([self._doc(n) for n in names if n in self.c])
            if missing:
                return R(1, found, "".join(f"error: no such object: {n}\n"
                                           for n in missing))
            return R(0, found)
        if verb == "restart":
            return self.restart(target)
        if verb == "stop":
            return self.stop(target)
        return R()


PROXY_LABELS = {"com.docker.compose.project": "sp",
                "com.docker.compose.service": "socket-proxy",
                "com.docker.compose.project.config_files":
                    "/opt/socket-proxy/proxy.yml",
                "com.docker.compose.project.working_dir": "/opt/socket-proxy"}


def srv30():
    return Host(containers={
        "socket-proxy": {
            "state": "running",
            "image": "ghcr.io/tecnativa/docker-socket-proxy:latest",
            "ports": {"2375/tcp": [{"HostIp": "", "HostPort": "2375"}]},
            "networks": [("bridge", "172.17.0.2", [])],
            "labels": PROXY_LABELS},
        "web": {"state": "running", "image": "nginx:1.25",
                "ports": {"80/tcp": [{"HostIp": "", "HostPort": "8080"}]},
                "networks": [("bridge", "172.17.0.3", [])]},
        "gluetun": {"state": "running", "image": "qmcgaw/gluetun",
                    "networks": [("bridge", "172.17.0.4", [])]},
    })


def local_host():
    """Docksentry and its proxy on one machine, `DOCKER_HOST` naming the
    proxy by its compose service on their shared network."""
    return Host(name="local", endpoint=None, containers={
        "docksentry": {"state": "running", "image": "docksentry:3",
                       "networks": [("ds_proxy", "172.20.0.3", [])]},
        "socket-proxy": {
            "state": "running",
            "image": "ghcr.io/tecnativa/docker-socket-proxy:latest",
            "networks": [("ds_proxy", "172.20.0.2", ["socket-proxy"])],
            "labels": PROXY_LABELS},
        "web": {"state": "running", "image": "nginx:1.25",
                "networks": [("bridge", "172.17.0.3", [])]},
    })


def checker(host, lang="de"):
    data = tempfile.mkdtemp(dir=BASE)
    c = UpdateChecker.__new__(UpdateChecker)
    c.config = types.SimpleNamespace(
        docker_stop_timeout=60, container_cli="docker", debug=False,
        language=lang, monitor_only_containers=[], exclude_containers=[],
        inflight_file=os.path.join(data, "update_inflight.json"),
        pending_file=os.path.join(data, "pending.json"))
    c._backend = host
    for n in ("_debug", "_trace", "_vdebug", "_attach_extra_networks"):
        setattr(c, n, lambda *a, **k: None)
    c.history = []
    c._save_history = lambda *a, **k: c.history.append(a)
    c._lifecycle_timeout = lambda: 30
    c._own_id_cache = "id-docksentry"
    c._get_image_defaults = lambda img: {}
    c._image_config = lambda img: {}
    c._cgroup_version = lambda b: 2
    c._build_run_args = lambda *a, **k: ["run", "-d", "x"]
    c._before_ref = lambda n, i: i
    c._layer_farewell = lambda n: ""
    c._tail_logs = lambda n, lines=10: ""
    c._health_output = lambda n: ""
    c._verify_running_image = lambda n, i: (True, "")
    c._wait_healthy = lambda name, *a, **kw: ("healthy", "running", "healthy")
    c._format_version_arrow = lambda a, b: ""
    c._audit_inspect_coverage = lambda config: None
    return c


selfupdate.wait_while_watching = lambda cfg: None
update_checker.time.sleep = lambda s: None
quiet = lambda: contextlib.redirect_stdout(io.StringIO())   # noqa: E731
_old_env = os.environ.pop("DOCKER_HOST", None)


def update(c, name, image, **kw):
    with quiet():
        try:
            return c.update_container(name, image, **kw)
        except Exception as e:                       # noqa: BLE001
            return None, f"raised {type(e).__name__}: {e}"


# The file and the project as compose recorded them: proxy.yml is no
# name compose finds by itself, and `sp` is not the directory's name.
HOWTO = ("cd /opt/socket-proxy && "
         "docker compose -f /opt/socket-proxy/proxy.yml -p sp "
         "pull socket-proxy && "
         "docker compose -f /opt/socket-proxy/proxy.yml -p sp "
         "up -d socket-proxy")
de = get_translator("de")
en = get_translator("en")

# ── 1. srv30: the update of the carrier never stops it ───────────────
h = srv30()
c = checker(h)
ok, msg = update(c, "socket-proxy",
                 "ghcr.io/tecnativa/docker-socket-proxy:latest",
                 compose_project="socket-proxy",
                 compose_service="socket-proxy")
msg = str(msg)
checks["srv30: the update of socket-proxy is refused"] = ok is False
checks["srv30: no stop, pull, rename, rm or run reached the host"] = (
    h.changed("socket-proxy") == [])
checks["srv30: socket-proxy still runs"] = (
    h.c["socket-proxy"]["state"] == "running")
checks["srv30: the answer is German (language=de)"] = (
    "trägt Docksentrys Verbindung" in msg and "Couldn't" not in msg
    and "Refused" not in msg)
checks["srv30: the answer says how to do it on the host"] = HOWTO in msg
checks["srv30: the refusal is in the history"] = (
    len(c.history) == 1 and c.history[0][2] is False)

# Without compose labels there is no one-line command; it says what to do.
h = srv30()
h.c["socket-proxy"]["labels"] = {}
c = checker(h, lang="en")
ok, msg = update(c, "socket-proxy",
                 "ghcr.io/tecnativa/docker-socket-proxy:latest")
checks["srv30, plain container: refused, nothing changed"] = (
    ok is False and h.changed("socket-proxy") == []
    and h.c["socket-proxy"]["state"] == "running")
checks["srv30, plain container: names the image to pull by hand"] = (
    "ghcr.io/tecnativa/docker-socket-proxy:latest" in str(msg)
    and "compose" not in str(msg))

# A `--rm` job that `ps` still lists and that is gone by the `inspect`:
# the host answers every call, the inspect exits 1 and still holds the
# proxy. Read as "the host did not answer", the guard let the update
# through and it was srv30 again (measured on b14842c: stop sent, proxy
# exited).
h = srv30()
h.ghosts = ["job-1234"]
c = checker(h, lang="en")
ok, msg = update(c, "socket-proxy",
                 "ghcr.io/tecnativa/docker-socket-proxy:latest",
                 compose_project="sp", compose_service="socket-proxy")
checks["srv30, a job gone between ps and inspect: the update is still "
       "refused"] = ok is False and "carries" in str(msg)
checks["srv30, a job gone between ps and inspect: socket-proxy is not "
       "stopped and still runs"] = (
    h.changed("socket-proxy") == []
    and h.c["socket-proxy"]["state"] == "running")

# ── 2. the control: another container on srv30 is still updated ─────
h = srv30()
c = checker(h)
update(c, "web", "nginx:1.25")
checks["control: web on srv30 is still pulled and stopped"] = (
    ("pull", "") in h.calls and ("stop", "web") in h.calls)
checks["control: socket-proxy untouched by web's update"] = (
    h.c["socket-proxy"]["state"] == "running")

# A proxy that publishes 2375 on another address is not the endpoint.
h = srv30()
h.c["socket-proxy"]["ports"] = {
    "2375/tcp": [{"HostIp": "127.0.0.1", "HostPort": "2375"}]}
h.endpoint = "tcp://10.10.10.30:2376"
c = checker(h)
update(c, "socket-proxy", "ghcr.io/tecnativa/docker-socket-proxy:latest")
checks["control: a container on another port is not taken for the door"] = (
    ("stop", "socket-proxy") in h.calls)

# ── 3. local: DOCKER_HOST=tcp://socket-proxy:2375 ────────────────────
os.environ["DOCKER_HOST"] = "tcp://socket-proxy:2375"
try:
    h = local_host()
    c = checker(h)
    ok, msg = update(c, "socket-proxy",
                     "ghcr.io/tecnativa/docker-socket-proxy:latest",
                     compose_project="socket-proxy",
                     compose_service="socket-proxy")
    checks["local: the update of the proxy is refused"] = ok is False
    checks["local: nothing reached the daemon for it"] = (
        h.changed("socket-proxy") == [])
    checks["local: the proxy still runs"] = (
        h.c["socket-proxy"]["state"] == "running")
    checks["local: German, with the command"] = (
        "Verbindung" in str(msg) and HOWTO in str(msg))
    h = local_host()
    c = checker(h)
    update(c, "web", "nginx:1.25")
    checks["local control: web is still stopped for its update"] = (
        ("stop", "web") in h.calls)
finally:
    os.environ.pop("DOCKER_HOST", None)

# ── 4. dependents ─────────────────────────────────────────────────────
h = srv30()
c = checker(h)
with quiet():
    try:
        ok, msg = c.recreate_dependent("socket-proxy", "gluetun")
    except Exception as e:                           # noqa: BLE001
        ok, msg = None, f"raised {e}"
checks["netns dependent: recreate_dependent refuses the carrier"] = (
    ok is False and "Verbindung" in str(msg))
checks["netns dependent: nothing changed on it"] = (
    h.changed("socket-proxy") == []
    and h.c["socket-proxy"]["state"] == "running")

h = srv30()
c = checker(h)
eng = UpdateEngine.__new__(UpdateEngine)
with quiet():
    try:
        out = eng._restart_group_dependents("gluetun", ["socket-proxy", "web"],
                                            c, max_wait=1)
    except Exception as e:                           # noqa: BLE001
        out = f"raised {e}"
checks["group dependents: socket-proxy is not restarted"] = (
    ("restart", "socket-proxy") not in h.calls
    and h.c["socket-proxy"]["state"] == "running")
checks["group dependents: the report says why"] = (
    "socket-proxy" in str(out) and "Verbindung" in str(out))
checks["group dependents: web is restarted as before"] = (
    ("restart", "web") in h.calls)

# ── 5. /stop and /restart ─────────────────────────────────────────────
for action in ("stop", "restart"):
    h = srv30()
    c = checker(h)
    with quiet():
        try:
            outcome, work = lifecycle.plan(
                action, ["srv30"], backend_for=lambda _h: h,
                checker_for=lambda _h: c, store_for=lambda _h: None,
                partial="socket-proxy")
        except Exception as e:                       # noqa: BLE001
            outcome, work = None, f"raised {e}"
    keys = [getattr(r, "key", "") for r in getattr(outcome, "replies", ())]
    checks[f"/{action} socket-proxy: refused before anyone is asked"] = (
        work == [] and f"endpoint_guard_{action}" in keys)
    rend = [de(r.key, **r.params) for r in getattr(outcome, "replies", ())
            if getattr(r, "key", "") == f"endpoint_guard_{action}"]
    checks[f"/{action} socket-proxy: says why, in German"] = (
        bool(rend) and "Verbindung" in rend[0])
    checks[f"/{action} socket-proxy: the verb is German too"] = (
        bool(rend) and ("Stopp" if action == "stop" else "Neustart")
        in rend[0] and f" {action} " not in rend[0])
    with quiet():
        outcome, work = lifecycle.plan(
            action, ["srv30"], backend_for=lambda _h: h,
            checker_for=lambda _h: c, store_for=lambda _h: None,
            partial="web")
    checks[f"/{action} web: still planned"] = work == [("srv30", ["web"])]

# ── 6. the scan, the unattended pass and the offers ──────────────────
h = srv30()
c = checker(h)
cfg = c.config
c.get_running_containers = lambda *a, **k: [
    {"name": "socket-proxy",
     "image": "ghcr.io/tecnativa/docker-socket-proxy:latest"},
    {"name": "web", "image": "nginx:1.25"}]
c._parse_image = lambda img: ("reg", img.split(":")[0], "latest")
c._get_local_digests = lambda img: ["sha256:LOCAL"]
c._container_image_id = lambda name: f"sha256:RUN-{name}"
c._get_local_repo_digests = lambda img: [f"{img.split(':')[0]}@sha256:LOCAL"]
c._registry_environment = lambda: ""
c._get_remote_digest = lambda *a: "sha256:REMOTE"
c._get_image_size = lambda img: 0
c._get_image_created = lambda img: ""
c._get_image_version_label = lambda img: ""
c._parse_semver = lambda t: None
c.get_remote_image_meta = lambda *a, **k: {}
c._get_pinned = lambda: ()
c._save_advisories = lambda a: None
with quiet():
    try:
        found = c.check_all()
    except Exception as e:                           # noqa: BLE001
        found = []
        print(f"check_all raised {e}", file=sys.stderr)
by = {u.get("name"): u for u in found or []}
checks["scan: socket-proxy's update is still reported"] = "socket-proxy" in by
line = (by.get("socket-proxy") or {}).get("endpoint_guard") or ""
checks["scan: it carries the line, in German, with the command"] = (
    "Verbindung" in line and HOWTO in line)
checks["scan: web carries no such line"] = (
    "web" in by and not by["web"].get("endpoint_guard"))

proxy_u = dict(by.get("socket-proxy") or {"name": "socket-proxy",
                                           "image": "x", "host": "srv30"})
web_u = dict(by.get("web") or {"name": "web", "image": "nginx:1.25",
                               "host": "srv30"})
store = types.SimpleNamespace(get_autoupdate=lambda: ["socket-proxy", "web"],
                              get_update_windows=lambda: {})
pick = auto_select.select([proxy_u, web_u], checker=None,
                          store_for=lambda h_: store,
                          host_of=lambda u: u.get("host"), all_auto=True,
                          policy_of=lambda u: None, age_of=lambda u: None)
checks["auto: the unattended pass never applies socket-proxy"] = (
    proxy_u["name"] not in [u["name"] for u in pick.apply])
checks["auto: it is reported for a person instead"] = (
    proxy_u["name"] in [u["name"] for u in pick.manual])
checks["auto: web is still applied"] = "web" in [u["name"] for u in pick.apply]

title, body = notify_text.updates_available([proxy_u, web_u], lang="de")
checks["other channels: the update list carries the line"] = (
    bool(line) and line in body)

from notifiers.discord import DiscordNotifier      # noqa: E402
from notifiers.matrix import MatrixNotifier        # noqa: E402
ncfg = types.SimpleNamespace(language="de", bot_label="")
dn = DiscordNotifier(ncfg)
posted = []
dn.post = lambda payload, *a, **k: posted.append(payload)
dn.send_updates_available([dict(proxy_u), dict(web_u)])
fields = [f for p in posted for e in p.get("embeds", [])
          for f in e.get("fields", [])]
checks["Discord embed: socket-proxy's field carries the line"] = any(
    "socket-proxy" in f["name"] and line and line in f["value"]
    for f in fields)
checks["Discord embed: web's field does not"] = any(
    "web" in f["name"] and "🔌" not in f["value"] for f in fields)
mn = MatrixNotifier(ncfg)
sent_mx = []
mn._send = lambda plain, html=None, **k: sent_mx.append((plain, html))
mn.send_updates_available([dict(proxy_u), dict(web_u)])
checks["Matrix: plain text and list both carry the line"] = (
    bool(sent_mx) and bool(line) and line in sent_mx[0][0]
    and "Verbindung" in (sent_mx[0][1] or ""))

m._TMP_ROOT = tempfile.mkdtemp(prefix="b17-offer-", dir=BASE)
try:
    bot = m.build("one")[0]
    sent = []
    bot.send_message = (lambda text, reply_markup=None, **k:
                        sent.append((text, reply_markup))
                        or {"ok": True, "result": {"message_id": 1}})
    bot.config.language = "de"
    with quiet():
        bot.notify_updates([dict(proxy_u), dict(web_u)])
    text, kb = sent[0] if sent else ("", {})
    btns = [b.get("callback_data", "") for r in (kb or {}).get(
        "inline_keyboard", []) for b in r]
    checks["Telegram offer: the line is under socket-proxy"] = (
        bool(line) and line in text)
    checks["Telegram offer: no update button for socket-proxy"] = (
        bool(btns) and not any(b.startswith("update_one:")
                               and "socket-proxy" in b for b in btns))
    checks["Telegram offer: web keeps its button"] = any(
        b.startswith("update_one:") and "web" in b for b in btns)
finally:
    import shutil
    shutil.rmtree(m._TMP_ROOT, ignore_errors=True)

# ── 7. the matching rules ────────────────────────────────────────────
if endpoint_guard is not None:
    eg = endpoint_guard
    res = lambda h_: set()                           # noqa: E731
    H = Host(containers={}).__class__

    def doc(name, **kw):
        hh = Host(containers={name: dict(state="running", **kw)})
        return hh._doc(name)

    checks["rules: only tcp:// endpoints"] = (
        eg.tcp_target("ssh://root@nas") is None
        and eg.tcp_target("unix:///var/run/docker.sock") is None
        and eg.tcp_target("tcp://10.0.0.5:2375") == ("10.0.0.5", 2375)
        and eg.tcp_target("tcp://box") == ("box", 2375))
    pub_any = doc("p", ports={"2375/tcp": [{"HostIp": "0.0.0.0",
                                            "HostPort": "2375"}]})
    pub_lo = doc("q", ports={"2375/tcp": [{"HostIp": "127.0.0.1",
                                           "HostPort": "2375"}]})
    pub_v6 = doc("r", ports={"2375/tcp": [{"HostIp": "::",
                                           "HostPort": "2375"}]})
    checks["rules: a port published on every address matches"] = set(
        eg.match([pub_any, pub_lo, pub_v6], "10.0.0.5", 2375, local=False,
                 resolve=res)) == {"p", "r"}
    checks["rules: a port on the endpoint's own address matches"] = set(
        eg.match([pub_lo], "127.0.0.1", 2375, local=False,
                 resolve=res)) == {"q"}
    macv = doc("m", networks=[("lan", "10.0.0.9", [])])
    checks["rules: a container that IS the address (macvlan) matches"] = set(
        eg.match([macv, pub_lo], "10.0.0.9", 2375, local=False,
                 resolve=res)) == {"m"}
    hostmode = doc("h", netmode="host")
    checks["rules: host networking cannot be matched"] = eg.match(
        [hostmode], "10.0.0.5", 2375, local=False, resolve=res) == {}
    own = doc("docksentry", networks=[("a", "172.20.0.3", [])])
    other_net = doc("socket-proxy", networks=[("b", "172.21.0.2", [])])
    checks["rules: locally, a name on a network we do not share is not it"] = (
        eg.match([own, other_net], "socket-proxy", 2375, local=True,
                 own_id="id-docksentry", resolve=res) == {})
    same_net = doc("sp", networks=[("a", "172.20.0.2", ["socket-proxy"])])
    checks["rules: locally, an alias on our network is it"] = set(
        eg.match([own, same_net], "socket-proxy", 2375, local=True,
                 own_id="id-docksentry", resolve=res)) == {"sp"}
    checks["rules: we are never our own door"] = eg.match(
        [own], "docksentry", 2375, local=True, own_id="id-docksentry",
        resolve=res) == {}
    hh = srv30()
    hh.endpoint = "ssh://root@srv30"
    eg.carriers(hh)
    checks["rules: an ssh:// host costs no call at all"] = hh.calls == []
    hh = srv30()
    eg.carriers(hh)
    eg.carriers(hh)
    _ps = lambda: len([x for x in hh.calls if x[0] == "ps"])   # noqa: E731
    checks["rules: one listing per host and minute"] = _ps() == 1
    eg.carriers(hh, now=time.monotonic() + eg.TTL_SECONDS + 1)
    checks["rules: …and a fresh one after that"] = _ps() == 2
    # A lookup that itself takes longer than the TTL is stamped when it is
    # in, not when it started: the next check right after is cached.
    hh = srv30()
    _clock = [1000.0]
    _run2 = hh.run
    def _slow(args, timeout=None, **k):                  # noqa: E306
        _clock[0] += 40.0
        return _run2(args, timeout, **k)
    hh.run = _slow
    _real_eg_time = eg.time
    eg.time = types.SimpleNamespace(monotonic=lambda: _clock[0])
    try:
        eg.carriers(hh)
        _n1 = len(hh.calls)
        eg.carriers(hh)
        _n2 = len(hh.calls)
    finally:
        eg.time = _real_eg_time
    checks["rules: a lookup longer than the TTL is cached from when it ended"] = (
        _n1 > 0 and _n2 == _n1)
    hh = srv30()
    hh.c["socket-proxy"]["state"] = "exited"   # the door is shut
    checks["rules: a host that does not answer decides nothing"] = (
        eg.carriers(hh) is None)
    # The host answers the `ps` and is gone by the `inspect`: docker says
    # `[]` and exit 1 then (measured with an unreachable tcp://).
    hh = srv30()
    _run = hh.run
    hh.run = (lambda args, timeout=None, **k:              # noqa: E731
              R(1, "[]\n", REFUSED) if args[0] == "inspect"
              else _run(args, timeout, **k))
    checks["rules: …nor one that is gone by the inspect"] = (
        eg.carriers(hh) is None)
    hh = srv30()
    hh.ghosts = ["job-1234"]
    checks["rules: a container gone by the inspect does not hide the rest"] = (
        set(eg.carriers(hh) or {}) == {"socket-proxy"})

    # Override files, a project named apart from its directory, a space in
    # the path: what `_update_compose` passes, quoted for a shell.
    _c = {"Config": {"Labels": {
        "com.docker.compose.project": "sp",
        "com.docker.compose.service": "socket-proxy",
        "com.docker.compose.project.config_files":
            "/srv/socket proxy/compose.yml,/srv/socket proxy/override.yml",
        "com.docker.compose.project.working_dir": "/srv/socket proxy"}}}
    _f = ("-f '/srv/socket proxy/compose.yml' "
          "-f '/srv/socket proxy/override.yml' -p sp")
    checks["rules: the command keeps every compose file, the project and a "
           "path with a space"] = eg.howto(_c) == (
        f"cd '/srv/socket proxy' && docker compose {_f} pull socket-proxy "
        f"&& docker compose {_f} up -d socket-proxy")
    checks["rules: …with podman compose on podman"] = eg.howto(
        _c, "podman").startswith("cd '/srv/socket proxy' && podman compose -f")
    _c["Config"]["Labels"].pop("com.docker.compose.project.config_files")
    _c["Config"]["Labels"].pop("com.docker.compose.project.working_dir")
    checks["rules: …and without a file or directory, only the project"] = (
        eg.howto(_c) == "docker compose -p sp pull socket-proxy && "
                        "docker compose -p sp up -d socket-proxy")
else:
    checks["rules: endpoint_guard exists"] = False

# ── 8. the next start, when the host never answers again ─────────────
data = tempfile.mkdtemp(dir=BASE)
note = os.path.join(data, "update_inflight.kept.srv30.socket-proxy.json")
rec = {"name": "socket-proxy", "old_name": "socket-proxy_old",
       "image": "x", "host": "srv30", "rename_sent": False, "ran": True,
       "ts": time.time() - 2 * 86400}
with open(note, "w") as f:
    json.dump(rec, f)
dead = srv30()
dead.c["socket-proxy"]["state"] = "exited"
cfg8 = types.SimpleNamespace(
    inflight_file=os.path.join(data, "update_inflight.json"))
with quiet():
    out = recovery.recover_interrupted_updates(
        cfg8, [types.SimpleNamespace(name="srv30", backend=dead)], en)
checks["old note, dead host: something is said"] = bool(out)
checks["old note, dead host: it does not promise the next start"] = (
    "tries again" not in out)
checks["old note, dead host: it says a hand is needed on the host"] = (
    "by hand" in out)
checks["old note, dead host: the note stays"] = os.path.exists(note)
rec["ts"] = time.time() - 60
with open(note, "w") as f:
    json.dump(rec, f)
with quiet():
    out = recovery.recover_interrupted_updates(
        cfg8, [types.SimpleNamespace(name="srv30", backend=dead)], en)
checks["fresh note, dead host: still the next start tries again"] = (
    "tries again" in out)


class _NoInspect:
    """The listing answers, the inspect of `web` does not (a link that
    fails at that very call): the kept note's own path, not the one for
    a host that does not list."""
    name = "srv30"

    def run(self, args, timeout=None, **kw):
        return types.SimpleNamespace(
            returncode=1, stdout="",
            stderr="ssh: connect to host srv30 port 22: Connection timed "
                   "out (255)")

    def ps(self, **kw):
        return types.SimpleNamespace(returncode=0, stdout="web\n", stderr="")


for age, old in ((60, False), (3 * 86400, True)):
    with open(note, "w") as f:
        json.dump({"name": "web", "old_name": "web_old", "image": "x",
                   "host": "srv30", "rename_sent": False, "ran": True,
                   "ts": time.time() - age}, f)
    with quiet():
        out = recovery.recover_interrupted_updates(
            cfg8, [types.SimpleNamespace(name="srv30",
                                         backend=_NoInspect())], en)
    checks[f"a {'day-old' if old else 'fresh'} kept note whose inspect gets "
           f"no answer: {'a hand is needed' if old else 'the next start tries again'}"] = (
        bool(out) and ("tries again" not in out if old
                       else "tries again" in out)
        and ("by hand" in out) is old)
os.remove(note)

# So an update that keeps a note promises the restart's look only if the
# host answers by then (B17: no "within a day" for a host it can't reach).
# The English texts in update_checker are pinned by PROMISE in
# test_rollback_flap/test_dead_host_everywhere; this is the translated one.
checks["the kept note's sentence makes the restart's look conditional "
       "(en, de)"] = (
    "if the host answers by then" in en("dependent_rename_noanswer_kept")
    and "wenn der Host bis dahin antwortet"
        in de("dependent_rename_noanswer_kept"))

# What the old-note sentence says: a note that old starts nothing, even
# with the host answering. `web` was running before the update and is
# stopped now; a fresh note starts it, a day-old one does not.
for age, want_start in ((60, True), (2 * 86400, False)):
    os.remove(note) if os.path.exists(note) else None
    wnote = os.path.join(data, "update_inflight.kept.srv30.web.json")
    with open(wnote, "w") as f:
        json.dump({"name": "web", "old_name": "web_old", "image": "x",
                   "host": "srv30", "rename_sent": False, "ran": True,
                   "ts": time.time() - age}, f)
    live = srv30()
    live.c["web"]["state"] = "exited"
    with quiet():
        recovery.recover_interrupted_updates(
            cfg8, [types.SimpleNamespace(name="srv30", backend=live)], en)
    started = ("start", "web") in live.calls
    checks[f"a {'fresh' if want_start else 'day-old'} note on a host that "
           f"answers: web {'is' if want_start else 'is not'} started"] = (
        started is want_start)

# ── 9. a lookup that times out is no "carries nothing" ───────────────
# A host that is slow, not dead: the lookup's `ps` or bulk `inspect`
# runs out of time while the update's own calls would still go through.
# Measured on c40014e with this stand-in: the update went on, sent the
# stop, and the proxy exited. Now every route that would stop something
# refuses, once the lookup has been tried twice.
for slow in ("ps", "inspect"):
    h = srv30()
    h.slow = {slow}
    c = checker(h, lang="en")
    ok, msg = update(c, "socket-proxy",
                     "ghcr.io/tecnativa/docker-socket-proxy:latest",
                     compose_project="sp", compose_service="socket-proxy")
    checks[f"srv30, {slow} times out: the update of socket-proxy is "
           f"refused"] = ok is False and "held back" in str(msg)
    checks[f"srv30, {slow} times out: nothing was stopped, the proxy "
           f"runs"] = (h.changed("socket-proxy") == []
                       and h.c["socket-proxy"]["state"] == "running")
    h = srv30()
    h.slow = {slow}
    c = checker(h, lang="en")
    ok, msg = update(c, "web", "nginx:1.25")
    checks[f"srv30, {slow} times out: even web waits (nothing says it "
           f"is not the door)"] = (ok is False and h.changed("web") == [])
    h = srv30()
    h.slow = {slow}
    c = checker(h)
    with quiet():
        ok2, msg2 = c.recreate_dependent("socket-proxy", "gluetun")
    checks[f"srv30, {slow} times out: a dependent recreate is refused"] = (
        ok2 is False and h.changed("socket-proxy") == [])
    h = srv30()
    h.slow = {slow}
    c = checker(h)
    for action in ("stop", "restart"):
        with quiet():
            outcome, work = lifecycle.plan(
                action, ["srv30"], backend_for=lambda _h: h,
                checker_for=lambda _h: c, store_for=lambda _h: None,
                partial="web")
        keys = [getattr(r, "key", "") for r in outcome.replies]
        checks[f"srv30, {slow} times out: /{action} is refused as "
               f"unsure"] = work == [] and "endpoint_guard_unsure" in keys
    h = srv30()
    h.slow = {slow}
    c = checker(h)
    checks[f"srv30, {slow} times out: the scan says nothing about it "
           f"(only a stop is held)"] = (
        c.endpoint_words("socket-proxy", "x") == "")

checks["the unsure sentence speaks German and names the container"] = (
    "zurückgehalten" in de("endpoint_guard_unsure", name="socket-proxy")
    and "socket-proxy" in de("endpoint_guard_unsure", name="socket-proxy"))

# One slow answer, then a good one: the second try decides, nothing is held.
class _Once(Host):
    tries = 0

    def run(self, args, timeout=None, **k):
        if args[0] == "ps" and "-a" not in args and not self.tries:
            self.tries = 1
            raise subprocess.TimeoutExpired(["docker"] + args, 15)
        return super().run(args, timeout=timeout, **k)


h = _Once(containers=srv30().c)
c = checker(h, lang="en")
checks["srv30, one lookup times out, the retry answers: the proxy is "
       "still found"] = c.endpoint_carries("socket-proxy") is True
h = _Once(containers=srv30().c)
c = checker(h, lang="en")
checks["srv30, one lookup times out, the retry answers: web is let "
       "through"] = c.endpoint_carries("web") is False

# The scan asks once per pending update and reads a timeout as "nothing",
# so a retry there only doubles the wait on a slow host: 5 scan calls are
# 5 lookups. A stop-like caller (strict) keeps its second try.
h = srv30()
h.slow = {"ps"}
c = checker(h, lang="en")
for _ in range(5):
    c.endpoint_words("web", "x")
checks["srv30 slow: 5 scan lookups cost 5 backend calls, not 10"] = (
    sum(1 for v, _t in h.calls if v == "ps") <= 5)
h = srv30()
h.slow = {"ps"}
c = checker(h, lang="en")
c.endpoint_words("web", "x", strict=True)
checks["srv30 slow: a strict lookup still asks twice"] = (
    sum(1 for v, _t in h.calls if v == "ps") == 2)
h = srv30()
h.slow = {"ps"}
c = checker(h, lang="en")
c.endpoint_check("web")
checks["srv30 slow: the stop-time check still asks twice"] = (
    sum(1 for v, _t in h.calls if v == "ps") == 2)

# ── 10. a proxy that lives in a carrier's network namespace ───────────
# `vpn` publishes 2375; `socket-proxy` runs with `network_mode:
# container:vpn` and has no ports or address of its own. Measured on
# c40014e: only vpn was flagged, socket-proxy's update stopped it.
def netns_host():
    return Host(containers={
        "vpn": {"state": "running", "image": "qmcgaw/gluetun",
                "ports": {"2375/tcp": [{"HostIp": "", "HostPort": "2375"}]},
                "networks": [("bridge", "172.17.0.2", [])]},
        "socket-proxy": {"state": "running",
                         "image": "ghcr.io/tecnativa/docker-socket-proxy",
                         "netmode": "container:id-vpn", "networks": []},
        "viaName": {"state": "running", "image": "x:1",
                    "netmode": "container:vpn", "networks": []},
        "web": {"state": "running", "image": "nginx:1.25",
                "networks": [("bridge", "172.17.0.3", [])]}})


h = netns_host()
c = checker(h, lang="en")
import endpoint_guard                                # noqa: E402
found = endpoint_guard.carriers(h, own_id="id-docksentry")
checks["netns: the head and both members carry the connection"] = (
    sorted(found) == ["socket-proxy", "viaName", "vpn"])
ok, msg = update(c, "socket-proxy", "x:1")
checks["netns: the update of the member is refused and it is not "
       "stopped"] = (ok is False and h.changed("socket-proxy") == []
                     and h.c["socket-proxy"]["state"] == "running")
checks["netns: web, in no one's namespace, is not flagged"] = (
    "web" not in found)

# The words: a member only shares the head's network, so its sentence says
# that and names the head. The head keeps the sentence that it carries.
# Driven through the checker's own output, in both languages.
CARRIES_EN = "carries Docksentry's connection"
for lang, marker in (("en", "shares its network with `vpn`"),
                     ("de", "teilt sein Netzwerk mit `vpn`")):
    h = netns_host()
    c = checker(h, lang=lang)
    with quiet():
        said = {n: c.endpoint_words(n, "x:1") for n in ("socket-proxy", "vpn")}
        refused = {(n, a): c.endpoint_refusal(n, a)
                   for n in ("socket-proxy", "viaName", "vpn")
                   for a in ("stop", "restart", "recreate")}
    old_vpn = {"en": "carries Docksentry", "de": "trägt Docksentrys"}[lang]
    checks[f"member words ({lang}): the update line names the head"] = (
        marker in said["socket-proxy"] and "`socket-proxy`" in said["socket-proxy"])
    checks[f"member words ({lang}): it does not claim to carry it"] = (
        old_vpn not in said["socket-proxy"].split(",", 1)[0])
    checks[f"head words ({lang}): keeps the carrying sentence"] = (
        old_vpn in said["vpn"] and marker not in said["vpn"])
    checks[f"member refusal ({lang}): all actions name the head"] = all(
        marker in refused[(n, a)] for n in ("socket-proxy", "viaName")
        for a in ("stop", "restart", "recreate"))
    checks[f"head refusal ({lang}): all actions keep the old sentence"] = all(
        old_vpn in refused[("vpn", a)] and marker not in refused[("vpn", a)]
        for a in ("stop", "restart", "recreate"))

# /stop and /restart reply with the member key for a member, the old one
# for the head.
for name, want in (("socket-proxy", "endpoint_guard_member"),
                   ("vpn", "endpoint_guard_stop")):
    h = netns_host()
    c = checker(h, lang="en")
    with quiet():
        outcome, work = lifecycle.plan(
            "stop", ["srv30"], backend_for=lambda _h: h,
            checker_for=lambda _h: c, store_for=lambda _h: None,
            partial=name)
    rep = [r for r in outcome.replies
           if getattr(r, "key", "").startswith("endpoint_guard")]
    checks[f"/stop {name}: reply key is {want}"] = (
        work == [] and bool(rep) and rep[0].key == want
        and (want != "endpoint_guard_member"
             or rep[0].params.get("head") == "vpn"))

# A direct match of the port keeps the old sentence too.
h = srv30()
c = checker(h, lang="en")
with quiet():
    direct = c.endpoint_refusal("socket-proxy", "stop")
checks["direct match: keeps the old sentence"] = (
    CARRIES_EN in direct and "shares its network" not in direct)

# ── 11. A2: a label for a proxy nobody can recognise ──────────────────
# `docksentry.connection=true` makes Docksentry treat a container exactly
# like a recognised carrier. A proxy in `network_mode: host` publishes no
# port and has no address (see endpoint_guard's docstring), and one behind
# a TCP forwarder is not the one the endpoint's port belongs to.
def hostmode_proxy(label=None, extra=None):
    labels = dict(PROXY_LABELS)
    if label is not None:
        labels["docksentry.connection"] = label
    d = srv30()
    d.c["socket-proxy"].pop("ports")
    d.c["socket-proxy"]["netmode"] = "host"
    d.c["socket-proxy"]["networks"] = []
    d.c["socket-proxy"]["labels"] = labels
    d.c.update(extra or {})
    return d


h = hostmode_proxy()
c = checker(h, lang="en")
ok, msg = update(c, "socket-proxy", "x:1")
checks["label: control, a host-mode proxy without the label is not "
       "recognised (the update goes through)"] = (
    ("stop", "socket-proxy") in h.calls)

h = hostmode_proxy("true")
c = checker(h, lang="en")
ok, msg = update(c, "socket-proxy", "x:1",
                 compose_project="sp", compose_service="socket-proxy")
checks["label: the update of the labelled container is refused"] = (
    ok is False and "carries Docksentry's connection" in str(msg))
checks["label: …nothing reached the host for it, it still runs"] = (
    h.changed("socket-proxy") == []
    and h.c["socket-proxy"]["state"] == "running")
checks["label: …and the answer gives the command for the host"] = (
    HOWTO in str(msg))
for action in ("stop", "restart"):
    h = hostmode_proxy("true")
    c = checker(h, lang="en")
    with quiet():
        outcome, work = lifecycle.plan(
            action, ["srv30"], backend_for=lambda _h: h,
            checker_for=lambda _h: c, store_for=lambda _h: None,
            partial="socket-proxy")
    rep = [r for r in outcome.replies
           if getattr(r, "key", "").startswith("endpoint_guard")]
    checks[f"label: /{action} of it is refused before anyone is asked"] = (
        work == [] and bool(rep) and rep[0].key == f"endpoint_guard_{action}")
h = hostmode_proxy("true")
c = checker(h, lang="en")
with quiet():
    msg = c.endpoint_refusal("socket-proxy", "recreate")
checks["label: a dependent recreate of it is refused"] = (
    "carries Docksentry's connection" in msg)
with quiet():
    words = c.endpoint_words("socket-proxy", "x:1")
checks["label: the scan's line says it is only reported, with the "
       "command"] = ("only reports" in words and HOWTO in words)
checks["label: web beside it is not touched by the rule"] = (
    c.endpoint_words("web", "nginx:1.25") == ""
    and c.endpoint_carries("web") is False)

# Every spelling label_bool reads as true; anything else is no label.
for val, want in (("true", True), ("TRUE", True), ("1", True),
                  ("yes", True), ("on", True), ("false", False),
                  ("no", False), ("", False), ("maybe", False)):
    h = hostmode_proxy(val)
    c = checker(h, lang="en")
    with quiet():
        got = c.endpoint_carries("socket-proxy")
    checks[f"label: value {val!r} counts as "
           f"{'a carrier' if want else 'no label'}"] = got is want

# `=false` does not switch a recognised carrier off: the label only adds.
h = srv30()
h.c["socket-proxy"]["labels"] = dict(PROXY_LABELS, **{
    "docksentry.connection": "false"})
c = checker(h, lang="en")
with quiet():
    checks["label: =false does not unguard a recognised carrier"] = (
        c.endpoint_carries("socket-proxy") is True)

# monitor-only keeps its own meaning: it is no carrier, and the label is
# no monitor-only.
h = hostmode_proxy(None)
h.c["socket-proxy"]["labels"]["docksentry.monitor-only"] = "true"
c = checker(h, lang="en")
with quiet():
    checks["label: monitor-only alone does not make a carrier"] = (
        c.endpoint_carries("socket-proxy") is False)
h = hostmode_proxy("true")
c = checker(h, lang="en")
checks["label: the label does not make it monitor-only"] = (
    c.is_monitor_only("socket-proxy", h.c["socket-proxy"]["labels"])
    is False)

# A container in the labelled one's network namespace is held with it,
# like a member of a recognised carrier.
h = hostmode_proxy("true", {"viaProxy": {
    "state": "running", "image": "x:1", "netmode": "container:socket-proxy",
    "networks": []}})
found = endpoint_guard.carriers(h, own_id="id-docksentry")
checks["label: its network-namespace member is held with it"] = (
    sorted(found) == ["socket-proxy", "viaProxy"]
    and endpoint_guard.head_of(found["viaProxy"]) == "socket-proxy"
    and endpoint_guard.head_of(found["socket-proxy"]) == "")

# The label is read from the listing the guard already takes: no extra
# call, and none at all on an endpoint that is not tcp://.
h = hostmode_proxy("true")
endpoint_guard.carriers(h, own_id="id-docksentry")
checks["label: costs no call beyond the one ps and one inspect"] = (
    [v for v, _t in h.calls] == ["ps", "inspect"])
h = hostmode_proxy("true")
h.endpoint = "ssh://root@srv30"
checks["label: on an ssh:// endpoint nothing is asked, nothing carries"] = (
    endpoint_guard.carriers(h, own_id="id-docksentry") == {}
    and h.calls == [])

# Locally too (DOCKER_HOST=tcp://…): a labelled container counts.
os.environ["DOCKER_HOST"] = "tcp://127.0.0.1:2375"
try:
    h = local_host()
    h.c["socket-proxy"]["networks"] = [("other", "172.30.0.2", [])]
    h.c["socket-proxy"]["labels"] = dict(PROXY_LABELS, **{
        "docksentry.connection": "true"})
    c = checker(h, lang="en")
    with quiet():
        checks["label: local, behind a name Docksentry cannot match"] = (
            c.endpoint_carries("socket-proxy") is True
            and c.endpoint_carries("web") is False)
finally:
    os.environ.pop("DOCKER_HOST", None)

# ── 12. A2: a name that merely starts like a head is not its member ───
# `container:socket-proxy` names the container `socket-proxy`; the real
# carrier is `socket-proxy-main`. Compared by prefix against the heads'
# NAMES as well as their ids, the 12-letter name matched.
h = srv30()
h.c["socket-proxy-main"] = h.c.pop("socket-proxy")
h.door_name = "socket-proxy-main"
h.c["stray"] = {"state": "running", "image": "x:1",
                "netmode": "container:socket-proxy", "networks": []}
h.c["real"] = {"state": "running", "image": "x:1",
               "netmode": "container:socket-proxy-main", "networks": []}
found = endpoint_guard.carriers(h, own_id="id-docksentry")
checks["M1: a container named like the start of a head's name is no "
       "member"] = "stray" not in found
checks["M1: a container that names the head exactly still is"] = (
    sorted(found) == ["real", "socket-proxy-main"])
FULL_ID = "abcdef0123456789" + "0" * 48
head_doc = Host(containers={"p": dict(
    state="running", ports={"2375/tcp": [{"HostIp": "", "HostPort": "2375"}]},
    networks=[("bridge", "1.2.3.4", [])])})._doc("p")
head_doc["Id"] = FULL_ID
mem_id = Host(containers={"m": dict(
    state="running", netmode="container:abcdef012345", networks=[])})._doc("m")
mem_long = Host(containers={"n": dict(
    state="running", netmode="container:" + FULL_ID, networks=[])})._doc("n")
mem_short = Host(containers={"s": dict(
    state="running", netmode="container:abcdef", networks=[])})._doc("s")
got = endpoint_guard.match([head_doc, mem_id, mem_long, mem_short],
                           "10.0.0.5", 2375, local=False,
                           resolve=lambda h_: set())
checks["M1: an id prefix of 12 letters or more and the full id still "
       "match"] = set(got) == {"p", "m", "n"}
head_named = dict(head_doc, Name="/abcdef012345xyz", Id="f" * 64)
got = endpoint_guard.match([head_named, mem_id], "10.0.0.5", 2375,
                           local=False, resolve=lambda h_: set())
checks["M1: …and a 12-letter prefix of a head's NAME does not"] = (
    set(got) == {"abcdef012345xyz"})


# ── 13. A2: a large host is asked in pages ────────────────────────────
# One `inspect` of every running container has to travel in one answer.
# At 270 containers and a far host it never came back within 30 s, the
# guard read that as "unsure", and every update, stop and restart on the
# host was refused, each after another minute of waiting.
def big_host(n, per_name=0.15):
    d = srv30()
    for i in range(n):
        d.c[f"c{i:03d}"] = {"state": "running", "image": "x:1",
                            "networks": [("bridge", f"10.1.{i // 250}."
                                          f"{i % 250 + 2}", [])]}
    d.per_name = per_name
    return d


h = big_host(270)
timed_out = False
try:
    found = endpoint_guard.carriers(h, own_id="id-docksentry")
except subprocess.TimeoutExpired:
    found, timed_out = None, True
checks["pages: 270 containers at 0.15 s each are answered, not timed out"] = (
    not timed_out and found is not None and "socket-proxy" in found)
checks["pages: no container beside the proxy is taken for a carrier"] = (
    found is not None and set(found) == {"socket-proxy"})
checks["pages: every inspect stays small enough for its own timeout"] = (
    bool(h.inspect_sizes) and max(h.inspect_sizes) * h.per_name <= 30
    and sum(h.inspect_sizes) == 273)
checks["pages: one ps"] = [v for v, _t in h.calls].count("ps") == 1
before = len(h.calls)
try:
    endpoint_guard.carriers(h, own_id="id-docksentry")
except subprocess.TimeoutExpired:
    pass
checks["pages: the answer is kept for the minute (no further call)"] = (
    not timed_out and len(h.calls) == before)

h = big_host(270)
c = checker(h, lang="en")
ok, msg = update(c, "socket-proxy", "x:1")
checks["pages: the update of the proxy on that host says what it is, "
       "not 'unsure'"] = (ok is False and "carries Docksentry's connection"
                          in str(msg) and "couldn't tell" not in str(msg))
h = big_host(270)
c = checker(h, lang="en")
update(c, "c007", "x:1")
checks["pages: another container on that host is updated"] = (
    ("stop", "c007") in h.calls)
h = big_host(270)
c = checker(h, lang="en")
with quiet():
    outcome, work = lifecycle.plan(
        "restart", ["srv30"], backend_for=lambda _h: h,
        checker_for=lambda _h: c, store_for=lambda _h: None, partial="c007")
checks["pages: /restart of another container on that host is planned"] = (
    work == [("srv30", ["c007"])])

# A host so slow that even one page does not come back in time is still
# "unsure", as before: nothing says the proxy is not what stops.
h = big_host(270, per_name=1.0)
c = checker(h, lang="en")
ok, msg = update(c, "c007", "x:1")
checks["pages: a page that still times out keeps the host refused"] = (
    ok is False and h.changed("c007") == [])

# Small hosts: still one ps and one inspect (T3 pins the cost).
h = srv30()
endpoint_guard.carriers(h, own_id="id-docksentry")
checks["pages: a small host costs the one inspect it did"] = (
    [v for v, _t in h.calls] == ["ps", "inspect"])

# ── 14. A2: Update all does not count a reported container as failed ──
import update_result as UR                           # noqa: E402
import result_render                                 # noqa: E402
import threading                                     # noqa: E402
h = srv30()
c = checker(h, lang="en")
ok, msg = update(c, "socket-proxy", "x:1")
checks["reported: the refusal travels as a reported message"] = (
    ok is False and getattr(msg, "reported", False) is True)
h2 = srv30()
c2 = checker(h2, lang="en")
ok2, msg2 = update(c2, "web", "nginx:1.25")
r = UR.of_update({"name": "socket-proxy", "host": "srv30"}, ok, msg)
checks["reported: it is a result of its own, not a failure"] = (
    r.kind == UR.KEPT and r.why == "reported" and r.counted is None)
line = UR.Line(result_render.telegram(r, en), r)
checks["reported: the line carries the words and no cross"] = (
    "carries Docksentry's connection" in line and "❌" not in line)
checks["reported: the closing count leaves it out"] = (
    UR.count([line]) == {})
checks["reported: a failure that is not the guard still counts"] = (
    UR.of_update({"name": "x"}, False, "boom").kind == UR.FAILED)

h = srv30()
c = checker(h, lang="en")


class _Wrap:
    """The real checker for the proxy, a plain one for the rest."""
    backend = types.SimpleNamespace(name="srv30")

    def update_container(self, name, image, **kw):
        if name == "socket-proxy":
            return c.update_container(name, image, **kw)
        return True, "OK (🗓️ a → b, 📦 1 MB)"

    def cleanup_images(self):
        return True, ""

    def get_disk_usage(self):
        return 10.0, 1 << 30, 2 << 30

    def netns_target_name(self, name):
        return None

    def image_version_label(self, image):
        return ""


eng = UpdateEngine.__new__(UpdateEngine)
eng._update_lock = threading.Lock()
eng._update_queue = []
eng._update_queue_lock = threading.Lock()
eng._queued_selfupdate = None
eng._updating = {}
eng._swap_in_flight = False
eng.notifier = None
_wrap = _Wrap()


class _Reg(list):
    is_multi = True

    def get(self, name):
        return next((x for x in self if x.name == name), None)


eng.hosts = _Reg([types.SimpleNamespace(name="srv30", checker=_wrap,
                                        is_local=False)])
eng.config = types.SimpleNamespace(
    pending_file="/nonexistent", auto_update_all=False,
    disk_warn_auto_cleanup=False, disk_warn_percent=85, language="en")
eng.store = types.SimpleNamespace(
    get_groups=lambda: {}, get_cooldown=lambda n: 0, get_pinned=lambda: [],
    get_autoupdate=lambda: [], get_ask_before_major=lambda: [],
    add_pending_major=lambda *a, **k: None)
eng._enrich_with_source_url = lambda updates: None
eng._display_name = lambda u: u["name"]
eng._is_major_bump = lambda u, c_: (False, "", "")
eng.t = lambda k, **kw: en(k, **kw)
cards = []
eng.broadcast = types.SimpleNamespace(
    update_result=lambda name, *a, **k: cards.append(name))
with quiet():
    try:
        res, n_ok, _ = eng._process_update_batch(
            [{"name": "socket-proxy", "image": "x:1", "host": "srv30"},
             {"name": "web", "image": "nginx:1.25", "host": "srv30"}],
            _wrap, auto=False)
    except Exception as e:                           # noqa: BLE001
        res, n_ok = [f"raised {type(e).__name__}: {e}"], -1
cnt = UR.count(res)
checks["Update all: web counts as updated"] = cnt.get(UR.UPDATED) == 1
checks["Update all: the carrier is no failure in the count"] = (
    cnt.get(UR.FAILED, 0) == 0)
checks["Update all: its line says it is only reported"] = any(
    "carries Docksentry's connection" in str(x) and "❌" not in str(x)
    for x in res)
checks["Update all: no failure card goes out for the carrier"] = (
    cards == ["web"])
checks["Update all: the carrier was never stopped"] = (
    h.changed("socket-proxy") == [])
checks["reported: the line names the container and its host"] = (
    str(line).startswith("`socket-proxy` @srv30: "))
# In a group the carrier aborts nothing: the next member is updated and no
# dependent is restarted for it.
_dep = []
eng._restart_group_dependents = lambda *a, **k: _dep.append(a) or ""
eng.hosts.is_multi = False       # the raw store, so the group is seen
eng.store.get_groups = lambda: {"g": {
    "containers": ["socket-proxy", "web"], "restart_dependents": True,
    "wait_seconds": 0}}
with quiet():
    try:
        res_g, _, _ = eng._process_update_batch(
            [{"name": "socket-proxy", "image": "x:1", "host": "srv30"},
             {"name": "web", "image": "nginx:1.25", "host": "srv30"}],
            _wrap, auto=False)
    except Exception as e:                           # noqa: BLE001
        res_g = [f"raised {type(e).__name__}: {e}"]
checks["reported in a group: the next member is not skipped"] = (
    UR.count(res_g).get(UR.UPDATED) == 1
    and not any("aborted" in str(x) for x in res_g))
checks["reported in a group: no dependent is restarted for it"] = _dep == []

# ── 15. Docksentry behind a VPN container ─────────────────────────────
# `network_mode: service:gluetun` on Docksentry itself, the Docker socket
# as a plain unix socket. Since Docksentry tells itself apart from the
# container whose network it uses, that container was an ordinary one: its
# update was offered and sent the stop. Recreated, it has a new network
# namespace and Docksentry keeps running in the old one with loopback
# only (measured with plain containers on Docker 29.5.3, 23.12.2026).
# A network mode that names its owner by an id names it as Docker does: 12
# or more hex digits. The stand-in used "id-gluetun", which no daemon makes,
# and which reads as a name now.
GL_ID = "9c1f04ab77d3" + "e" * 52
OTHER_ID = "5a0b3c9d1e2f" + "d" * 52


def vpn_host(netmode=None):
    netmode = netmode or "container:" + GL_ID
    return Host(name="local", endpoint=None, door="docksentry", containers={
        "gluetun": {"state": "running", "image": "qmcgaw/gluetun", "id": GL_ID,
                    "networks": [("bridge", "172.17.0.2", [])],
                    "labels": {"com.docker.compose.project": "vpn",
                               "com.docker.compose.service": "gluetun"}},
        "docksentry": {"state": "running", "image": "docksentry:3",
                       "netmode": netmode, "networks": []},
        "qbit": {"state": "running", "image": "qbit:1",
                 "netmode": "container:" + GL_ID, "networks": []},
        "web": {"state": "running", "image": "nginx:1.25",
                "networks": [("bridge", "172.17.0.3", [])]}})


h = vpn_host()
c = checker(h, lang="en")
ok, msg = update(c, "gluetun", "qmcgaw/gluetun")
checks["behind a VPN container: its update is refused before any pull or "
       "stop"] = (ok is False and h.changed("gluetun") == []
                  and h.c["gluetun"]["state"] == "running")
checks["…and says that it is only reported, with the command for the "
       "host"] = ("`gluetun`" in str(msg) and "only reports" in str(msg)
                  and "compose" in str(msg))
with quiet():
    checks["…the scan reports it with that line"] = (
        "`gluetun`" in c.endpoint_words("gluetun", "qmcgaw/gluetun"))
for action in ("stop", "restart"):
    h = vpn_host()
    c = checker(h, lang="en")
    with quiet():
        outcome, work = lifecycle.plan(
            action, ["local"], backend_for=lambda _h: h,
            checker_for=lambda _h: c, store_for=lambda _h: None,
            partial="gluetun")
    keys = [getattr(r, "key", "") for r in getattr(outcome, "replies", ())]
    checks[f"…/{action} of it is refused before anyone is asked"] = (
        work == [] and f"endpoint_guard_{action}" in keys
        and h.changed("gluetun") == [])
h = vpn_host()
c = checker(h, lang="en")
ok, msg = update(c, "web", "nginx:1.25")
checks["…a container that has nothing to do with it is still updated"] = (
    ok is True and ("stop", "web") in h.calls)
h = vpn_host()
c = checker(h, lang="en")
ok, msg = update(c, "qbit", "qbit:1")
checks["…and so is another container behind the same VPN: it carries "
       "nothing of mine"] = ok is True and ("stop", "qbit") in h.calls
h = vpn_host(netmode="container:gluetun")
c = checker(h, lang="en")
ok, msg = update(c, "gluetun", "qmcgaw/gluetun")
checks["…the same where my network mode names it by its name"] = (
    ok is False and h.changed("gluetun") == [])
h = vpn_host(netmode="bridge")
c = checker(h, lang="en")
ok, msg = update(c, "gluetun", "qmcgaw/gluetun")
checks["…other way: Docksentry with a network of its own: the VPN "
       "container is updated like any other"] = (
    ok is True and ("stop", "gluetun") in h.calls)
h = vpn_host(netmode="container:" + OTHER_ID)
c = checker(h, lang="en")
ok, msg = update(c, "gluetun", "qmcgaw/gluetun")
checks["…other way: Docksentry in another container's network: this one "
       "is not held"] = ok is True and ("stop", "gluetun") in h.calls
# The guard's own look at the owner can go unanswered. By then my network
# mode has said that I run in another container's network on this very
# host, so no answer about `name` does not mean "not the owner". One such
# timeout let the update through (stand-in: the pull, the stop of gluetun
# and the rename followed).
class _OwnerSlow(Host):
    """`inspect <name>` as the guard asks it (one name, 10 s) gets no
    answer `slow_for` times. The update's own calls are other calls."""
    slow_for = 99

    def run(self, args, timeout=None, **k):
        if (len(args) == 2 and args[0] == "inspect" and timeout == 10
                and self.slow_for > 0):
            self.slow_for -= 1
            self.calls.append(("inspect?", args[1]))
            raise subprocess.TimeoutExpired(["docker"] + args, timeout)
        return super().run(args, timeout=timeout, **k)


def vpn_slow(netmode=None, slow_for=99):
    h = _OwnerSlow(name="local", endpoint=None, door="docksentry",
                   containers=vpn_host(netmode).c)
    h.slow_for = slow_for
    return h


def _guard_asks(h, name):
    return sum(1 for x in h.calls if x == ("inspect?", name))


UNSURE = en("endpoint_guard_unsure", name="gluetun")
h = vpn_slow()
c = checker(h, lang="en")
ok, msg = update(c, "gluetun", "qmcgaw/gluetun")
checks["behind a VPN container, the look at it gets no answer: its update "
       "is refused before any pull or stop"] = (
    ok is False and h.changed("gluetun") == []
    and h.c["gluetun"]["state"] == "running")
checks["…with the sentence for a lookup that got no answer in time"] = (
    UNSURE[:40] in str(msg))
checks["…after a second try, as every stop-like lookup"] = (
    _guard_asks(h, "gluetun") == 2)
for action in ("stop", "restart"):
    h = vpn_slow()
    c = checker(h, lang="en")
    with quiet():
        outcome, work = lifecycle.plan(
            action, ["local"], backend_for=lambda _h: h,
            checker_for=lambda _h: c, store_for=lambda _h: None,
            partial="gluetun")
    keys = [getattr(r, "key", "") for r in getattr(outcome, "replies", ())]
    checks[f"…/{action} of it is refused the same way"] = (
        work == [] and "endpoint_guard_unsure" in keys
        and h.changed("gluetun") == [])
h = vpn_slow(slow_for=1)
c = checker(h, lang="en")
ok, msg = update(c, "gluetun", "qmcgaw/gluetun")
checks["…one look without an answer, the second answers: refused as the "
       "container whose network I use"] = (
    ok is False and h.changed("gluetun") == []
    and "only reports" in str(msg))
h = vpn_slow(netmode="container:gluetun")
c = checker(h, lang="en")
ok, msg = update(c, "gluetun", "qmcgaw/gluetun")
checks["…my network mode names it by its name: that settles it with no "
       "answer at all, refused as that container"] = (
    ok is False and h.changed("gluetun") == []
    and "only reports" in str(msg) and UNSURE[:40] not in str(msg))
h = vpn_slow(netmode="container:gluetun")
c = checker(h, lang="en")
with quiet():
    outcome, work = lifecycle.plan(
        "stop", ["local"], backend_for=lambda _h: h,
        checker_for=lambda _h: c, store_for=lambda _h: None,
        partial="gluetun")
checks["…and so is /stop of it"] = (
    work == [] and h.changed("gluetun") == []
    and "endpoint_guard_stop" in [
        getattr(r, "key", "") for r in getattr(outcome, "replies", ())])
h = vpn_slow()
c = checker(h, lang="en")
ok, msg = update(c, "web", "nginx:1.25")
checks["…the price: while my network mode names the owner by an id and "
       "the daemon gives no answer about a container, that one is held "
       "too: nothing says it is not the owner"] = (
    ok is False and h.changed("web") == [])
h = vpn_slow()
c = checker(h, lang="en")
with quiet():
    _words = c.endpoint_words("gluetun", "qmcgaw/gluetun")
checks["…other way: the scan asks once and says nothing, as for every "
       "lookup that timed out"] = (
    _words == "" and _guard_asks(h, "gluetun") == 1)
h = vpn_slow(netmode="bridge")
c = checker(h, lang="en")
checks["…other way: with a network of my own that look is never made, "
       "and nothing is held"] = (
    c.endpoint_check("gluetun") is None and c.endpoint_check("web") is None
    and not [x for x in h.calls if x[0] == "inspect?"])
# The look at `name` can fail in other ways than a timeout: a daemon that
# is busy, an answer that is no JSON or no container, a call that raises.
# Where my mode names the owner by an id, none of those says that `name`
# is not the owner; only a clear "no such container" does.
class _OwnerOdd(Host):
    """`inspect <name>` as the guard asks it (one name, 10 s) is answered
    the way `how` says, every time. The update's own calls are other
    calls."""
    how = None

    def run(self, args, timeout=None, **k):
        if (len(args) == 2 and args[0] == "inspect" and timeout == 10
                and self.how):
            self.calls.append(("inspect?", args[1]))
            if self.how == "rc":
                return R(1, "", "Error response from daemon: daemon busy")
            if self.how == "nojson":
                return R(0, "not json")
            if self.how == "list3":
                return R(0, "[3]")
            if self.how == "oserror":
                raise OSError("broken pipe")
            if self.how == "valueerror":
                raise ValueError("no")
            if self.how == "suberror":
                raise subprocess.SubprocessError("no")
            if self.how == "gone":
                return R(1, "", f"Error: No such object: {args[1]}")
        return super().run(args, timeout=timeout, **k)


def vpn_odd(how, netmode=None):
    h = _OwnerOdd(name="local", endpoint=None, door="docksentry",
                  containers=vpn_host(netmode).c)
    h.how = how
    return h


for _how in ("rc", "nojson", "list3", "oserror", "valueerror", "suberror"):
    h = vpn_odd(_how)
    c = checker(h, lang="en")
    ok, msg = update(c, "gluetun", "qmcgaw/gluetun")
    checks[f"my mode names the owner by an id, the look at it fails "
           f"({_how}): its update is refused before any pull or stop, "
           f"as 'unsure', after a second try"] = (
        ok is False and h.changed("gluetun") == []
        and UNSURE[:40] in str(msg) and _guard_asks(h, "gluetun") == 2)
h = vpn_odd("rc")
c = checker(h, lang="en")
with quiet():
    outcome, work = lifecycle.plan(
        "stop", ["local"], backend_for=lambda _h: h,
        checker_for=lambda _h: c, store_for=lambda _h: None,
        partial="gluetun")
checks["…and /stop of it is refused the same way"] = (
    work == [] and "endpoint_guard_unsure" in [
        getattr(r, "key", "") for r in getattr(outcome, "replies", ())])
h = vpn_odd("rc")
c = checker(h, lang="en")
ok, msg = update(c, "web", "nginx:1.25")
checks["…and so is another container: nothing says it is not the owner"] = (
    ok is False and h.changed("web") == [])
h = vpn_odd("gone")
c = checker(h, lang="en")
ok, msg = update(c, "web", "nginx:1.25")
checks["…other way: a clear 'no such container' is an answer, asked once: "
       "not the owner, updated"] = (
    ok is True and ("stop", "web") in h.calls
    and _guard_asks(h, "web") == 1)

# Where my mode names the owner by the very name asked about, that settles
# it whatever the look says; the look is only for the words of the refusal.
for _how, _what in (("rc", "a non-zero exit"), ("list3", "no container "
                                                         "in the answer"),
                    ("oserror", "a call that raises")):
    h = vpn_odd(_how, netmode="container:gluetun")
    c = checker(h, lang="en")
    ok, msg = update(c, "gluetun", "qmcgaw/gluetun")
    checks[f"my mode names it by its name, the look gives {_what}: still "
           f"refused as that container, not as 'unsure'"] = (
        ok is False and h.changed("gluetun") == []
        and "only reports" in str(msg) and UNSURE[:40] not in str(msg))

# A ref that is a name and not the name asked about: another container,
# said before any look at `name`.
h = vpn_slow(netmode="container:gluetun")
c = checker(h, lang="en")
ok, msg = update(c, "web", "nginx:1.25")
checks["my mode names a container by its name: another container is "
       "updated, with no look at it and no refusal"] = (
    ok is True and ("stop", "web") in h.calls and _guard_asks(h, "web") == 0)
checks["…its check says nothing and asks nothing"] = (
    c.endpoint_check("web") is None and _guard_asks(h, "web") == 0)
h = vpn_odd("rc", netmode="container:gluetun")
c = checker(h, lang="en")
with quiet():
    outcome, work = lifecycle.plan(
        "stop", ["local"], backend_for=lambda _h: h,
        checker_for=lambda _h: c, store_for=lambda _h: None, partial="web")
checks["…/stop of another container is not refused either"] = (
    work == [("local", ["web"])] and _guard_asks(h, "web") == 0)
h = vpn_slow(netmode="container:gluetun")
h.c["abcdef012345"] = {"state": "running", "image": "x:1", "networks": []}
c = checker(h, lang="en")
ok, msg = update(c, "abcdef012345", "x:1")
checks["…other way: a container whose name is 12 hex digits counts as an "
       "id: the look is made, and two timeouts refuse"] = (
    ok is False and _guard_asks(h, "abcdef012345") == 2)

h = vpn_slow(netmode="container:gluetun")
h.c["abcdef01234"] = {"state": "running", "image": "x:1", "networks": []}
c = checker(h, lang="en")
ok, msg = update(c, "abcdef01234", "x:1")
checks["…and one of 11 hex digits is a name: no look, updated (the line "
       "for an id is 12)"] = (
    ok is True and _guard_asks(h, "abcdef01234") == 0)

# Docksentry as a member behind the head of a group with "restart
# dependents": the recreate of a dependent never had a check for itself.
h = vpn_host()
c = checker(h, lang="en")
with quiet():
    try:
        ok, msg = c.recreate_dependent("docksentry", "gluetun")
    except Exception as e:                           # noqa: BLE001
        ok, msg = None, f"raised {e}"
checks["a recreate of a dependent never takes Docksentry itself"] = (
    ok is False and h.changed("docksentry") == []
    and en("upd_refused_self")[:30] in str(msg))
h = vpn_host()
c = checker(h, lang="en")
with quiet():
    try:
        ok, msg = c.recreate_dependent("qbit", "gluetun")
    except Exception as e:                           # noqa: BLE001
        ok, msg = None, f"raised {e}"
checks["…other way: another dependent is recreated as before"] = (
    ("stop", "qbit") in h.calls)

if _old_env is not None:
    os.environ["DOCKER_HOST"] = _old_env

import shutil                                       # noqa: E402
shutil.rmtree(BASE, ignore_errors=True)

failed = [k for k, v in checks.items() if not v]
for k, v in checks.items():
    print(f"  {'PASS' if v else 'FAIL'}  {k}")
print(f"\n{len(checks) - len(failed)}/{len(checks)} passed")
sys.exit(1 if failed else 0)
