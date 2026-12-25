#!/usr/bin/env python3
"""Web UI actions on several hosts (#7).

Until now the status table LISTED every managed host but only ever acted on
the local one — remote rows deliberately rendered a muted "—" where the
buttons belong, because /api/update, /api/pin, /api/lifecycle & co. all ran
against the local backend and a button there would have done the right
thing to the wrong machine.

This file pins down the rules that let those buttons exist:

  * the `name` field of every action POST is a HOST KEY
    (`container_store.host_key`): `nginx` locally, `nas/nginx` remotely —
    the same identifier the Telegram callbacks carry, not a second format.
  * a request WITHOUT a host in it is the local host. Always. That is what
    bookmarked POSTs and single-host forms send.
  * a request naming a host this instance does not manage does NOTHING.
    It never falls back to local — an action on the wrong machine is the
    one failure mode this feature must not have.
  * per-host isolation: pinning `web` on `nas` leaves the local `web`
    alone, and vice versa.
  * a SINGLE-host install renders byte-identically with and without a
    registry, carries no host in any form field, and gets no filter.

Real `ContainerStore` on a temp dir (so the per-host key isolation is
tested against the actual files), fake backends/checkers, fake bot. No
Docker, no network, no sockets. Exits non-zero on any failure.
"""
import io
import json
import os
import sys
import tempfile
import threading
import types

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

import web_ui                                            # noqa: E402
from i18n import get_translator                          # noqa: E402
from hosts import HostRegistry, ManagedHost              # noqa: E402
from update_engine import UpdateEngine                   # noqa: E402
from container_store import ContainerStore, HostScopedStore, host_key  # noqa: E402
from monitor import ContainerMonitor                     # noqa: E402

# The status page shows this machine's memory (/proc/meminfo), and two
# renders of it are compared byte for byte below. Under load the figure
# moved between the two renders ("57%" and "4.9G free" against "56%" and
# "5.0G free"), measured in 9 of 400 runs beside 24 busy loops. The
# ratchet's baseline of this procedure was red once in a full run; that
# the memory tile was the cause is my reading, not something I saw: the
# ratchet does not keep which row was red. What is compared here is the
# page, not the machine, so the figures are fixed (0 of 400 runs after).
ContainerMonitor._meminfo = staticmethod(
    lambda: {"MemTotal": 8 * 1024 ** 3, "MemAvailable": 5 * 1024 ** 3})

checks = {}


# ── Fakes ─────────────────────────────────────────────────────────────

class CP:
    def __init__(self, stdout="", returncode=0, stderr=""):
        self.stdout, self.returncode, self.stderr = stdout, returncode, stderr


def _inspect_json(name):
    return {"Name": "/" + name,
            "Config": {"Image": f"reg/{name}:1", "Labels": {}},
            "State": {"Status": "running", "Health": {"Status": "healthy"}},
            "Image": "sha256:" + "a" * 64}


class FakeBackend:
    """Answers ps/inspect for a fixed container list. `dead=True` makes
    every call raise, which is how an unreachable endpoint behaves once
    the CLI times out."""

    def __init__(self, name, names, dead=False, error=None):
        self.name, self.names, self.dead = name, list(names), dead
        self.error = error or "unreachable"
        self.calls = []

    def _guard(self):
        if self.dead:
            raise OSError(self.error)

    def ps(self, **kw):
        self.calls.append(("ps", kw))
        self._guard()
        if kw.get("quiet"):
            return CP("\n".join("id-" + n for n in self.names))
        return CP("\n".join(self.names))

    def inspect(self, refs, **kw):
        self.calls.append(("inspect", refs))
        self._guard()
        refs = [refs] if isinstance(refs, str) else list(refs)
        return CP(json.dumps(
            [_inspect_json(r[3:] if r.startswith("id-") else r) for r in refs]))

    def image_inspect(self, images, **kw):
        self.calls.append(("image_inspect", images))
        self._guard()
        return CP("[]")

    def run(self, args, **kw):
        self.calls.append(tuple(args))
        self._guard()
        # `lifecycle.resolve_container` asks the backend what it is
        # running. Answering here is what lets the Web UI tests drive the
        # REAL core instead of a stub method on the bot — which is how a
        # dead Start/Stop button stayed invisible for a whole release.
        if args[:1] == ["ps"]:
            return CP("\n".join(self.names))
        return CP("")


class FakeChecker:
    def __init__(self, name, own=""):
        self.name, self._own = name, own
        self.checked = []
        self.updated = []
        self.stopped = []
        self.debug_log = []

    # ── what `lifecycle.act` needs of a checker ──
    def _stop_container(self, name):
        self.stopped.append(name)
        return True, ""

    def get_container_labels(self, name):
        return {}

    def label_bool(self, labels, key):
        return labels.get(key)

    def _own_container_name(self):
        return self._own

    def get_disk_usage(self):
        return 10.0, 1 << 30, 2 << 30

    def check_all(self, bot=None, only=None):
        self.checked.append(sorted(only or []))
        return []

    def _would_kill_self(self, name):
        return bool(self._own) and name == self._own

    #: Names whose stop would cut Docksentry's connection to this host.
    carries = ()

    def endpoint_check(self, name):
        return "carries" if name in self.carries else None

    def endpoint_head(self, name):
        return ""

    def update_container(self, name, image, **kw):
        self.updated.append((name, image))
        return True, "updated"


class FakeEngine:
    def __init__(self):
        self._update_lock = threading.Lock()
        self.batches = []
        self.waits = []
        self.claims = 0
        # The engine's queue, for claim_or_queue_many (Q14).
        self._update_queue = []
        self._update_queue_lock = threading.Lock()
        self._queued_at = {}
        self._updating = {}

    def claim_update(self, **kw):
        # Counted, so "one claim runs the whole request" can be asked.
        won = UpdateEngine.claim_update(self, **kw)
        self.claims += won
        return won

    @property
    def update_running(self):
        """The lock IS the answer, same as the real engine — a fixed
        `False` here would let a guard that reads it pass while doing
        nothing."""
        return self._update_lock.locked()

    # The engine's own door, borrowed rather than re-written: what the
    # Web worker and the banner ask is the real answer on this real Lock.
    release_update = UpdateEngine.release_update
    # Claim or queue (Q14), with the queue it fills.
    claim_or_queue_many = UpdateEngine.claim_or_queue_many
    enqueue_updates = UpdateEngine.enqueue_updates
    queued_updates = UpdateEngine.queued_updates
    queued_waiting_seconds = UpdateEngine.queued_waiting_seconds
    _queue_answer = UpdateEngine._queue_answer
    # Pinned or excluded keys stay off the queue (Q16f); with no host
    # registry and no local checker here, nobody is held back.
    held_back = UpdateEngine.held_back
    _held_answer = UpdateEngine._held_answer
    _unqueue_held = UpdateEngine._unqueue_held
    _checker_for_key = UpdateEngine._checker_for_key
    # Queued keys go on in the batch's order (review of Q14); no store
    # here, so they keep the order asked.
    _in_group_order = UpdateEngine._in_group_order
    updating = UpdateEngine.updating
    UPDATE_QUEUE_MAX = UpdateEngine.UPDATE_QUEUE_MAX
    # The release kicks the queue drain since Q13; with no queue here it
    # starts nothing.
    kick_drain = UpdateEngine.kick_drain
    update_claimed = UpdateEngine.update_claimed
    # What the lifecycle buttons ask, per host: the real question on
    # this real lock.
    host_busy = UpdateEngine.host_busy

    def _process_update_batch(self, updates, checker, *, auto, held=None,
                              snapshot_fails_entry=False,
                              wait_cooldown=False):
        # Record WHICH checker recreated WHICH containers — the whole
        # point of the routing under test.
        assert self._update_lock.locked(), "batch ran without the update lock"
        self.waits.append(wait_cooldown)
        self.batches.append((checker.name,
                             [(u.get("host"), u["name"]) for u in updates]))
        return ([f"ok {u['name']}" for u in updates], len(updates), [])


class FakeBot:
    enabled = False
    notifier = None

    def __init__(self):
        self.engine = FakeEngine()
        self.t = get_translator("en")
        self.removed = []
        self.major = []

    @property
    def update_running(self):
        return self.engine.update_running

    def _remove_from_pending(self, keys):
        self.removed.extend(keys)

    def _run_queued_selfupdate(self):
        pass

    def _confirm_major_update(self, checker, container_key):
        self.major.append(container_key)


# ── Harness ───────────────────────────────────────────────────────────

def make_config(tmp):
    def p(n):
        return os.path.join(tmp, n)
    return types.SimpleNamespace(
        language="en", auto_selfupdate=False, ui_mode="advanced", debug=False,
        disk_warn_percent=85, web_password="", web_setup_done=True,
        # Set up without a password; a first run asks every change for
        # the setup code (test_setup_code_gate).
        web_auth_disabled=True,
        pending_file=p("pending.json"), history_file=p("history.json"),
        maintenance_file=p("maintenance.json"),
        pinned_file=p("pinned.json"), autoupdate_file=p("autoupdate.json"),
        update_windows_file=p("windows.json"),
        ask_before_major_file=p("askmajor.json"),
        trust_running_file=p("trust.json"), cooldown_file=p("cooldown.json"),
        protect_stop_file=p("protect.json"),
        major_pending_file=p("major.json"), groups_file=p("groups.json"),
        notes_file=p("notes.json"), links_file=p("links.json"),
    )


def handler_for(config, store, hosts, local_backend, local_checker, bot):
    hc = web_ui.create_handler(config, local_checker, bot, store,
                               backend=local_backend, hosts=hosts)
    h = hc.__new__(hc)
    h.path = "/"
    h.rendered = []
    h.redirects = []
    h._send_html = lambda html, status=200: h.rendered.append(html)
    h._send_redirect = lambda path="/": h.redirects.append(path)
    return h


def post(h, path, body):
    """Drive one POST through the real do_POST dispatch."""
    h.path = path
    h.headers = {"Content-Length": str(len(body)), "Host": "ds.local",
                 "Origin": "http://ds.local"}
    h.rfile = io.BytesIO(body.encode())
    h.wfile = io.BytesIO()
    h.send_response = lambda *a, **k: None
    h.send_header = lambda *a, **k: None
    h.end_headers = lambda *a, **k: None
    h.do_POST()


def render(h):
    h.rendered = []
    h.path = "/"
    h._page_status()
    return h.rendered[-1] if h.rendered else ""


#: What podman 4.9.3 actually writes when it reaches an ssh host and the
#: key is refused — copied from a run against a local sshd whose
#: authorized_keys held a different key. Two lines, and the useful one is
#: the SECOND: line one sends the reader to `podman machine`, which has
#: nothing to do with a refused key. The Web UI used to print neither and
#: say only "dead: unreachable", which fits a refused key, a closed port,
#: a DNS typo and a wrong socket path equally badly.
PODMAN_SSH_ERROR = (
    "Cannot connect to Podman. Please verify your connection to the Linux "
    "system using `podman system connection list`, or try `podman machine "
    "init` and `podman machine start` to manage a new Linux VM\n"
    "Error: unable to connect to Podman socket: failed to connect: ssh: "
    "handshake failed: ssh: unable to authenticate, attempted methods "
    "[none publickey], no supported methods remain: ssh://root@dead/run/"
    "podman/podman.sock"
)


def build(tmp, multi=True, pending=()):
    """local(web, db) + nas(web, plex) + an unreachable `dead`."""
    config = make_config(tmp)
    store = ContainerStore(config)
    with open(config.pending_file, "w") as f:
        json.dump(list(pending), f)
    lb, lc = FakeBackend("local", ["web", "db"]), FakeChecker("local")
    nb, nc = FakeBackend("nas", ["web", "plex"]), FakeChecker("nas")
    entries = [ManagedHost("local", lb, lc, HostScopedStore(store, "local"),
                           is_local=True)]
    if multi:
        entries.append(ManagedHost("nas", nb, nc, HostScopedStore(store, "nas"),
                                   endpoint="ssh://nas"))
        entries.append(ManagedHost(
            "dead", FakeBackend("dead", [], dead=True, error=PODMAN_SSH_ERROR),
            FakeChecker("dead"),
            HostScopedStore(store, "dead"), endpoint="ssh://dead"))
    hosts = HostRegistry(entries)
    bot = FakeBot()
    h = handler_for(config, store, hosts, lb, lc, bot)
    return types.SimpleNamespace(h=h, config=config, store=store, bot=bot,
                                 hosts=hosts, lb=lb, lc=lc, nb=nb, nc=nc)


def row_hosts(html):
    """{container name: host} read back off the rendered table."""
    import re
    body = html.split('<tbody id="ctblBody">')[1].split("</tbody>")[0]
    out = {}
    for chunk in body.split("<tr")[1:]:
        m = re.search(r'class="bulk-cb" value="([^"]*)"', chunk)
        hm = re.search(r'data-host="([^"]*)"', chunk)
        if m:
            out[m.group(1)] = hm.group(1) if hm else None
    return out


# ── 1. single-host: unchanged, in every visible respect ───────────────

tmp = tempfile.mkdtemp()
PENDING = [{"name": "web", "image": "reg/web:1", "host": "local"},
           {"name": "web", "image": "reg/web:9", "host": "nas"},
           {"name": "plex", "image": "reg/plex:9", "host": "nas"}]

one = build(tempfile.mkdtemp(), multi=False, pending=PENDING)
one_html = render(one.h)

# The exact same config/store rendered with NO registry at all — what an
# embedder or a render test builds.
noreg_cfg = make_config(tempfile.mkdtemp())
noreg_store = ContainerStore(noreg_cfg)
with open(noreg_cfg.pending_file, "w") as f:
    json.dump(PENDING, f)
noreg_h = handler_for(noreg_cfg, noreg_store, None,
                      FakeBackend("local", ["web", "db"]),
                      FakeChecker("local"), FakeBot())
noreg_html = render(noreg_h)

checks["single host: a one-host registry renders byte-identically to none"] = (
    one_html == noreg_html)
checks["single host: no host column"] = "<th>Host</th>" not in one_html
checks["single host: no host filter"] = 'id="hostFilter"' not in one_html

def table_only(html):
    """Just the container TABLE, without the card list beside it.

    The status page renders every container twice — once as a table row and
    once as a card for narrow screens, both from the same locals so they
    cannot disagree about state. Any assertion that COUNTS occurrences has
    to say which of the two it means, or it silently doubles.
    """
    start = html.find('<table id="ctbl"')
    end = html.find("</table>", start)
    return html[start:end] if start >= 0 else html


checks["single host: no data-host on any row"] = "data-host=" not in one_html
import re as _re  # noqa: E402
_one_table = table_only(one_html)
_form_values = set(_re.findall(r'name="name" value="([^"]*)"', _one_table))
_cb_values = set(_re.findall(r'class="bulk-cb" value="([^"]*)"', _one_table))
checks["single host: form fields carry the bare container name"] = (
    _form_values == {"web", "db"} and _cb_values == {"web", "db"})
checks["single host: only the LOCAL pending entry lights a row up"] = (
    _one_table.count("/api/update") == 1)

# ── 2. multi-host rendering: rows, hosts, actions ─────────────────────

m = build(tmp, pending=PENDING)
html = render(m.h)
hosts_by_key = row_hosts(html)

checks["multi: every host's containers are listed"] = (
    hosts_by_key == {"web": "local", "db": "local",
                     "nas/web": "nas", "nas/plex": "nas"})
checks["multi: the host column is back"] = "<th>Host</th>" in html
checks["multi: the host filter offers every host plus 'all'"] = (
    'id="hostFilter"' in html
    and '<option value="">All hosts</option>' in html
    and '<option value="nas">nas</option>' in html
    and '<option value="dead">dead</option>' in html)
checks["multi: an unreachable host is one line, not a broken page"] = (
    "dead: unreachable" in html and 'class="host-unreachable"' in html)
# …and that line now carries WHY. "unreachable" alone was the same word
# for a refused SSH key, a closed port and a DNS typo; only the CLI's own
# text tells them apart, and Telegram/Discord have quoted it all along.
_dead_row = [r for r in html.split("<tr") if 'data-host="dead"' in r]
checks["multi: the unreachable row quotes what the CLI said"] = (
    len(_dead_row) == 1
    and "Reason:" in _dead_row[0]
    and "unable to authenticate" in _dead_row[0])
# The last line only. Podman's first line points at `podman machine`,
# which is never the answer for a remote host, and printing it would send
# the reader somewhere unrelated — the exact failure this row is for.
checks["multi: and drops podman's `podman machine` boilerplate"] = (
    "podman machine" not in _dead_row[0])

_nas_web = [c for c in table_only(html).split("<tr") if 'value="nas/web"' in c]
checks["multi: a remote row has the same actions as a local one"] = (
    len(_nas_web) == 1
    and all(a in _nas_web[0] for a in ("/api/update", "/api/pin",
                                       "/api/autoupdate", "/api/lifecycle",
                                       "/api/ask_major", "dsCheckOne"))
    and '<td class="actions-cell"><span class="muted">—</span></td>'
        not in _nas_web[0])
checks["multi: every form on a remote row carries that host's key"] = (
    _nas_web[0].count('name="name" value="nas/web"') >= 5
    and 'name="name" value="web"' not in _nas_web[0])
checks["multi: a remote row's update button follows that host's pending"] = (
    '/api/update' in _nas_web[0])
_local_db = [c for c in html.split("<tr") if 'value="db"' in c][0]
checks["multi: a local row with no pending update has no update button"] = (
    "/api/update" not in _local_db)

# ── 3. target resolution ──────────────────────────────────────────────

from urllib.parse import parse_qs  # noqa: E402


def target(h, key):
    return h._action_target(parse_qs(f"name={key}") if key else {})


t_local = target(m.h, "web")
t_nas = target(m.h, "nas/web")
checks["no host in the request resolves to the local objects"] = (
    t_local is not None and t_local[0] == "local" and t_local[1] == "web"
    and t_local[2] is m.lb and t_local[3] is m.lc)
checks["an explicit `local` resolves the same way"] = (
    target(m.h, "local/web")[:2] == ("local", "web"))
checks["a remote key resolves that host's backend and checker"] = (
    t_nas is not None and t_nas[0] == "nas" and t_nas[1] == "web"
    and t_nas[2] is m.nb and t_nas[3] is m.nc)
checks["a remote key resolves that host's store view"] = (
    t_nas[4] is m.hosts.get("nas").store)
checks["an unmanaged host resolves to nothing — never to local"] = (
    target(m.h, "typo/web") is None)
checks["an empty name resolves to nothing"] = (
    target(m.h, "") is None and target(m.h, "nas/") is None)

single = build(tempfile.mkdtemp(), multi=False)
checks["single host: a remote key is refused, not taken as local"] = (
    target(single.h, "nas/web") is None)

# ── 4. pin isolation through the real POST path ───────────────────────

m2 = build(tempfile.mkdtemp(), pending=PENDING)
post(m2.h, "/api/pin", "name=nas%2Fweb")
checks["pin on a remote host writes that host's key"] = (
    m2.store.get_pinned() == ["nas/web"])
checks["pin on host A does not pin on host B"] = (
    not HostScopedStore(m2.store, "local").is_pinned("web")
    and HostScopedStore(m2.store, "nas").is_pinned("web"))

post(m2.h, "/api/pin", "name=web")
checks["pin with no host given pins locally"] = (
    sorted(m2.store.get_pinned()) == ["nas/web", "web"])
post(m2.h, "/api/unpin", "name=nas%2Fweb")
checks["unpin on a remote host leaves the local pin alone"] = (
    m2.store.get_pinned() == ["web"])

post(m2.h, "/api/pin", "name=typo%2Fweb")
checks["pin naming an unmanaged host changes nothing"] = (
    m2.store.get_pinned() == ["web"])

# auto-update, ask-major, trust, protect, cooldown, note, link: same rule
post(m2.h, "/api/autoupdate", "name=nas%2Fplex")
post(m2.h, "/api/ask_major", "name=nas%2Fplex")
post(m2.h, "/api/trust_running", "name=nas%2Fplex")
post(m2.h, "/api/protect", "name=nas%2Fplex")
post(m2.h, "/api/cooldown", "name=nas%2Fplex&seconds=42")
post(m2.h, "/api/note", "name=nas%2Fplex&note=hi")
post(m2.h, "/api/link", "name=nas%2Fplex&url=https%3A%2F%2Fexample.com%2Fx")
_nas = HostScopedStore(m2.store, "nas")
_loc = HostScopedStore(m2.store, "local")
checks["every per-container toggle lands on the named host only"] = (
    _nas.is_auto("plex") and not _loc.is_auto("plex")
    and _nas.is_ask_before_major("plex") and not _loc.is_ask_before_major("plex")
    and _nas.is_trust_running("plex") and not _loc.is_trust_running("plex")
    and _nas.is_protect_stop("plex") and not _loc.is_protect_stop("plex")
    and _nas.get_cooldown("plex") == 42 and _loc.get_cooldown("plex") == 0
    and _nas.get_note("plex") == "hi" and _loc.get_note("plex") == ""
    and _nas.get_link("plex") and not _loc.get_link("plex"))
checks["a remote per-container form returns to the table, not to a "
       "local detail URL"] = all(
    not r.startswith("/container/") for r in m2.h.redirects)

# ── 5. lifecycle routes to the right host ─────────────────────────────
# Read off the real backends and checkers, not off a stub method on the
# bot. That stub is why nobody noticed the Web UI's Start/Stop/Restart
# buttons had been dead since the lifecycle move: the bot no longer had
# the method the Web UI called, the AttributeError was swallowed, and
# this file was asserting against its own invention.

def restarts(be):
    return [c for c in be.calls if c[:1] == ("restart",)]


m3 = build(tempfile.mkdtemp())
post(m3.h, "/api/lifecycle", "name=nas%2Fplex&action=restart")
checks["lifecycle on a remote row uses that host's backend"] = (
    restarts(m3.nb) == [("restart", "-t", "30", "plex")])
checks["…and leaves the local host alone"] = restarts(m3.lb) == []
post(m3.h, "/api/lifecycle", "name=db&action=restart")
checks["lifecycle with no host given stays local"] = (
    restarts(m3.lb) == [("restart", "-t", "30", "db")]
    and len(restarts(m3.nb)) == 1)
post(m3.h, "/api/lifecycle", "name=typo%2Fdb&action=restart")
checks["lifecycle naming an unmanaged host does nothing"] = (
    len(restarts(m3.lb)) == 1 and len(restarts(m3.nb)) == 1)

# The self-kill guard is about THIS process, which is local by definition.
m4 = build(tempfile.mkdtemp())
m4.lc._own = "web"
m4.nc._own = ""
post(m4.h, "/api/lifecycle", "name=web&action=stop")
checks["the self-kill guard still refuses a local stop of ourselves"] = (
    m4.lc.stopped == [])
post(m4.h, "/api/lifecycle", "name=nas%2Fweb&action=stop")
checks["the self-kill guard does not refuse a same-named remote container"] = (
    m4.nc.stopped == ["web"])

# The two guards the Web UI never had. It only ever asked "would this
# stop me?" — so its Stop button could take down a container both chats
# refuse to touch, which for most people is the VPN carrying their
# remote access (#38).
m5b = build(tempfile.mkdtemp())
HostScopedStore(m5b.store, "local").toggle_protect_stop("db")
post(m5b.h, "/api/lifecycle", "name=db&action=stop")
checks["a stop-protected container is refused in the Web UI too"] = (
    m5b.lc.stopped == [])
post(m5b.h, "/api/lifecycle", "name=db&action=restart")
checks["…and restart is still allowed on it"] = (
    restarts(m5b.lb) == [("restart", "-t", "30", "db")])

m5c = build(tempfile.mkdtemp())
m5c.bot.engine._update_lock.acquire()
post(m5c.h, "/api/lifecycle", "name=db&action=stop")
checks["nothing runs while an update holds the lock"] = m5c.lc.stopped == []
m5c.bot.engine._update_lock.release()
post(m5c.h, "/api/lifecycle", "name=db&action=stop")
checks["…and it works again once the lock is free"] = m5c.lc.stopped == ["db"]

# What the chats say when the endpoint guard refuses a stop or restart,
# the Web UI says too: the click used to end in a redirect and a line on
# stdout, and the page looked as it had before.
m5d = build(tempfile.mkdtemp())
m5d.nc.carries = ("plex",)
post(m5d.h, "/api/lifecycle", "name=nas%2Fplex&action=stop")
checks["a refused stop sends the page to the answer"] = (
    m5d.h.redirects[-1] == "/?update=refused")
checks["…and nothing was stopped"] = m5d.nc.stopped == []
m5d.h.path = "/?update=refused"
m5d.h._page_status()
_banner = m5d.h.rendered[-1]
checks["the card has a real title, not a missing key"] = (
    "Not done" in _banner and "web_update_refused_title" not in _banner)
checks["the page says why: it carries Docksentry's connection"] = (
    "carries Docksentry&#x27;s connection" in _banner
    or "carries Docksentry's connection" in _banner)
checks["…naming the container, in the page's language"] = (
    "Stop of plex refused" in _banner)
m5d.h.path = "/"
m5d.h._page_status()
checks["the answer is not on the page unless the redirect asks for it"] = (
    "carries Docksentry" not in m5d.h.rendered[-1])
_said = getattr(web_ui, "_lifecycle_said", None)
if _said is None:                 # old code: red, not a crash
    _said = {"at": 0, "replies": []}
    checks["the refusal is kept for the page (_lifecycle_said)"] = False
_said["at"] -= 10000
m5d.h.path = "/?update=refused"
m5d.h._page_status()
checks["…and an old answer is not shown again after a few minutes"] = (
    "carries Docksentry" not in m5d.h.rendered[-1])
post(m5d.h, "/api/lifecycle", "name=nas%2Fplex&action=restart")
checks["a refused restart goes the same way"] = (
    m5d.h.redirects[-1] == "/?update=refused"
    and restarts(m5d.nb) == [])
post(m5d.h, "/api/lifecycle", "name=nas%2Fweb&action=stop")
checks["a stop that is allowed redirects as before"] = (
    m5d.h.redirects[-1] != "/?update=refused" and m5d.nc.stopped == ["web"])
_said["replies"] = []
m5e = build(tempfile.mkdtemp())
m5e.h.path = "/?update=refused"
m5e.h._page_status()
checks["…and with nothing said, ?update=refused shows no card"] = (
    "card-warn" not in m5e.h.rendered[-1])

# D5: a second "Update all" for the batch that runs is one answer.
m5f = build(tempfile.mkdtemp())
checks["a second 'Update all' goes to its own banner"] = (
    m5f.h._queue_redirect([("web", "update_batch_running", {}),
                           ("db", "update_batch_running", {})])
    == "/?update=batch_running")
m5f.h.path = "/?update=batch_running"
m5f.h._page_status()
checks["…which says the batch is already running, calmly"] = (
    "already running" in m5f.h.rendered[-1].lower()
    and "card-warn" not in m5f.h.rendered[-1])

# ── 6. updates: right pending entries, right checker, one lock ────────

m5 = build(tempfile.mkdtemp(), pending=PENDING)
post(m5.h, "/api/update", "name=nas%2Fweb")
for _ in range(50):
    if m5.bot.engine.batches:
        break
    import time
    time.sleep(0.02)
checks["update on a remote row runs that host's entry through its checker"] = (
    m5.bot.engine.batches == [("nas", [("nas", "web")])])
checks["update on a remote row drops only that host's pending entry"] = (
    m5.bot.removed == [("nas", "web")])

# The worker runs under the claim the handler took for it (Q14) and
# gives it back; reached directly, the claim is taken here first.
m6 = build(tempfile.mkdtemp(), pending=PENDING)
m6.bot.engine.claim_update()
m6.h._run_web_update_batch(["web"])
checks["update with no host given uses the local entry and local checker"] = (
    m6.bot.engine.batches == [("local", [("local", "web")])])

m7 = build(tempfile.mkdtemp(), pending=PENDING)
m7.bot.engine.claim_update()
m7.h._run_web_update_batch(["web", "nas/plex"])
checks["a mixed batch is one call per host, each with its own checker"] = (
    m7.bot.engine.batches == [("local", [("local", "web")]),
                              ("nas", [("nas", "plex")])])
checks["a mixed batch removes both hosts' entries, keyed by host"] = (
    sorted(m7.bot.removed) == [("local", "web"), ("nas", "plex")])
checks["the update lock is released again afterwards"] = (
    not m7.bot.engine._update_lock.locked())
checks["a bulk of two asks each host's batch to wait out the cooldown (D5)"] = (
    m7.bot.engine.waits == [True, True])
checks["a single row's update does not (D5)"] = m6.bot.engine.waits == [False]

m8 = build(tempfile.mkdtemp(), pending=PENDING)
m8.bot.engine.claim_update()
m8.h._run_web_update_batch(["typo/web"])
checks["an update naming an unmanaged host runs nothing at all"] = (
    m8.bot.engine.batches == [] and m8.bot.removed == [])
checks["…and still gives the claim back"] = (
    not m8.bot.engine._update_lock.locked())


def _settle(env):
    import time
    for _ in range(100):
        if not env.bot.engine._update_lock.locked():
            return
        time.sleep(0.02)


# Three containers on two hosts, lock free: one claim for the request,
# one engine batch per host, nothing on the queue.
m8b = build(tempfile.mkdtemp(), pending=PENDING)
post(m8b.h, "/api/bulk", "action=update&names=web%2Cnas%2Fweb%2Cnas%2Fplex")
_settle(m8b)
checks["a bulk update of three on a free lock is one claim"] = (
    m8b.bot.engine.claims == 1 and m8b.h.redirects == ["/?update=started"])
checks["…runs all three, one batch per host"] = (
    m8b.bot.engine.batches == [("local", [("local", "web")]),
                               ("nas", [("nas", "web"), ("nas", "plex")])])
checks["…and queues nothing"] = m8b.bot.engine._update_queue == []
checks["…and gives the lock back"] = not m8b.bot.engine._update_lock.locked()

# A busy lock queues every key of the selection, all of them (Q14).
m9 = build(tempfile.mkdtemp(), pending=PENDING)
m9.bot.engine._update_lock.acquire()
post(m9.h, "/api/bulk", "action=update&names=web%2Cnas%2Fweb")
checks["a busy update lock queues the whole selection, both hosts"] = (
    m9.bot.engine.batches == []
    and m9.bot.engine._update_queue == ["web", "nas/web"])
checks["…and the page says how many wait"] = (
    m9.h.redirects == ["/?update=queued&n=2"])
checks["…and the holder keeps its lock"] = m9.bot.engine._update_lock.locked()
m9.bot.engine._update_lock.release()

# A selection that does not fit goes nowhere, and the page says why.
m9b = build(tempfile.mkdtemp(), pending=PENDING)
m9b.bot.engine._update_lock.acquire()
_others = [f"x{i}" for i in range(m9b.bot.engine.UPDATE_QUEUE_MAX - 1)]
m9b.bot.engine.enqueue_updates(_others)
post(m9b.h, "/api/bulk", "action=update&names=web%2Cnas%2Fweb")
checks["a selection that does not fit the queue is reported full"] = (
    m9b.h.redirects
    == [f"/?update=queue_full&max={m9b.bot.engine.UPDATE_QUEUE_MAX}"])
checks["…and none of it is queued"] = (
    m9b.bot.engine._update_queue == _others and m9b.bot.engine.batches == [])
m9b.bot.engine._update_lock.release()

# ── 7. bulk actions across hosts ──────────────────────────────────────

m10 = build(tempfile.mkdtemp(), pending=PENDING)
post(m10.h, "/api/bulk", "action=pin&names=web%2Cnas%2Fplex")
for _ in range(500):
    if sorted(m10.store.get_pinned()) == ["nas/plex", "web"]:
        break
    import time
    time.sleep(0.02)
checks["bulk pin splits a mixed selection per host"] = (
    sorted(m10.store.get_pinned()) == ["nas/plex", "web"])

m11 = build(tempfile.mkdtemp(), pending=PENDING)
m11.h._api_bulk("autoupdate_on", ["nas/web", "typo/x"])
checks["bulk auto-update-on lands on the named host only"] = (
    m11.store.get_autoupdate() == ["nas/web"])
m11.h._api_bulk("autoupdate_off", ["nas/web"])
checks["bulk auto-update-off removes only that host's entry"] = (
    m11.store.get_autoupdate() == [])

# ── 8. per-container check runs on the named host ─────────────────────

m12 = build(tempfile.mkdtemp())
r = m12.h._api_check_one("plex", m12.nc)
checks["check-one on a remote row uses that host's checker"] = (
    r["ok"] and m12.nc.checked == [["plex"]] and m12.lc.checked == [])
m12.h._api_check_one("db")
checks["check-one with no checker given uses the local one"] = (
    m12.lc.checked == [["db"]])

# ── 9. deferred major updates are resumed on their own host ───────────

m13 = build(tempfile.mkdtemp())
HostScopedStore(m13.store, "nas").add_pending_major(
    "plex", {"image": "reg/plex:2", "old_version": "1", "new_version": "2"})
HostScopedStore(m13.store, "local").add_pending_major(
    "plex", {"image": "reg/plex:2", "old_version": "1", "new_version": "2"})
html13 = render(m13.h)
checks["a deferred major shows up once per host, with its host key"] = (
    'name="name" value="nas/plex"' in html13
    and 'name="name" value="plex"' in html13
    and html13.count("/api/major_confirm") == 4)
post(m13.h, "/api/major_confirm", "name=nas%2Fplex&action=reject")
checks["rejecting a remote major clears that host's entry only"] = (
    "plex" in m13.store.get_pending_major()
    and "nas/plex" not in m13.store.get_pending_major())
post(m13.h, "/api/major_confirm", "name=nas%2Fplex&action=confirm")
for _ in range(50):
    if m13.bot.major:
        break
    import time
    time.sleep(0.02)
checks["confirming a major hands the host key to the shared resumer"] = (
    m13.bot.major == ["nas/plex"])

# ── 10. host_key is the one identifier, not a second format ───────────

checks["the rendered keys ARE container_store.host_key output"] = (
    host_key("local", "web") == "web" and host_key("nas", "web") == "nas/web"
    and set(row_hosts(html)) == {host_key("local", "web"),
                                 host_key("local", "db"),
                                 host_key("nas", "web"),
                                 host_key("nas", "plex")})


def main():
    for k, v in checks.items():
        print(("  ✅" if v else "  ❌"), k)
    if not all(checks.values()):
        print("FAIL")
        return 1
    print("PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
