#!/usr/bin/env python3
"""Updates on different hosts run side by side (P1).

Until P1 there was one update lock for every host. Tapping `web @nas`
while the local batch ran queued it behind containers it has nothing to
do with. My decision of 19.11.2026: the lock is one per host. A host
never runs twice at once, every host works its own queue off, and what
needs everything takes them all: the self-update waits until no host is
updating, a cleanup asked for while one is still answers "busy" here
(the engine's `cleanup_guarded`; the waiting is the cleanup queue's,
test_cleanup_queue.py, C1). What runs
side by side are separate requests for different hosts: one request
over several hosts ("Update all" in Telegram, the Web UI's bulk update,
Discord's /updateall) holds all of them and still runs its host
batches one after the other on one thread.

Driven here on a real `UpdateEngine` with a real host registry, real
threads, the real queue and drainers, the real `run_keys` and batch,
the real `selfupdate.start`/`run_queued`, the real pending file and the
real `UpdateChecker` history and journal writers. Stand-ins replace the
environment only: a checker per host whose `update_container` records
when it starts and waits for a gate, so "both at once" is something
measured rather than inferred from timing.

And the state that only the one lock used to protect, each found by
reading what an update writes and each driven here with two hosts at
once:

* `pending_updates.json` — a single update rewrote it from a copy read
  before its update; two hosts finishing close together put each
  other's entry back (`run_keys`, the check's merge). The scheduled
  pass's rewrite is not driven here: the pass holds every host, and
  it does not take `pending.LOCK`;
* the update history — read, appended, written: one of two entries
  finishing in the same moment was lost;
* the crash-recovery journal — one file for every host: the second
  recreate overwrote the first one's note, the first to finish deleted
  the other's;
* the cooldown the next single update owes the last recreate — one
  "last recreate" for all hosts, so a nas update waited out a local
  container's cooldown;
* the "did this batch prune" flag "Update all" reads between its host
  batches — one flag, reset by a batch starting on another thread;
* the proactive prune of the local disk, which a remote batch ran while
  a local update could be between its pull and its run;
* which entry a drain took last, for "already updated" — one slot for
  two drainers.

Also from the list in my decision and read, not changed: the checker
caches are per host already (one `UpdateChecker` per registry host);
group ids are global but a group's members are resolved per host, and
the cascade runs on the batch's own host; `update_running` and the
/status "updating" line read "any host" — they say an update is running,
which stays true; the report goes out per container through the seam.
"""

import contextlib
import io
import json
import os
import sys
import tempfile
import threading
import time
import types

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

checks = {}
GATE_S = 3.0
#: Where the verdict goes. `redirect_stdout` swaps the one process-wide
#: `sys.stdout`, and with threads entering and leaving it out of order
#: it can be left pointing at somebody's StringIO — the lines printed at
#: the end then went nowhere.
_OUT = sys.stdout


def attempt(fn, *a, **kw):
    """`(True, result)`, or `(False, the exception)` — the old code has
    no per-host door, and a missing keyword must be a red line here, not
    a traceback."""
    try:
        return True, fn(*a, **kw)
    except Exception as e:                                  # noqa: BLE001
        return False, e


# ── the world ──────────────────────────────────────────────────────────
class Seam:
    """The broadcast seam: everything said, in order."""

    def __init__(self):
        self.said = []

    def update_result(self, name, image, success, detail, source_url=""):
        self.said.append(("result", name, success))

    def update_line(self, text):
        self.said.append(("line", text))

    def tell(self, text, skip=()):
        self.said.append(("tell", text))


class World:
    """Who updated what, when, on which host; and a gate to hold them."""

    def __init__(self):
        self.lock = threading.Lock()
        self.order = []             # ("start"|"done", host, name)
        self.inflight = set()
        self.peak = {}              # host → most at once on that host
        self.peak_all = 0
        self.go = threading.Event()
        self.go.set()
        self.pruned = []
        self.during = {}            # what a hook saw, by name

    def started(self, host, name):
        with self.lock:
            self.order.append(("start", host, name))
            self.inflight.add((host, name))
            mine = sum(1 for h, _n in self.inflight if h == host)
            self.peak[host] = max(self.peak.get(host, 0), mine)
            self.peak_all = max(self.peak_all, len(self.inflight))

    def done(self, host, name):
        with self.lock:
            self.order.append(("done", host, name))
            self.inflight.discard((host, name))

    def starts(self, host=None):
        with self.lock:
            return [(h, n) for k, h, n in self.order
                    if k == "start" and (host is None or h == host)]

    def wait_for(self, pred, timeout=GATE_S):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if pred():
                return True
            time.sleep(0.01)
        return pred()


class Checker:
    """One host's checker: the environment, nothing that decides."""

    def __init__(self, host, world, config):
        self.host = host
        self.world = world
        self.config = config
        self.backend = types.SimpleNamespace(name=host)
        self.disk = (10, 90, 100)
        self.on_prune = None

    def netns_target_name(self, name):
        return None

    def _get_pinned(self):
        return []

    def get_container_labels(self, name):
        return {}

    @staticmethod
    def label_bool(labels, key):
        return None

    def update_container(self, name, image, **kw):
        self.world.started(self.host, name)
        self.world.go.wait(GATE_S)
        self.world.done(self.host, name)
        return True, "updated"

    def cleanup_images(self):
        if self.on_prune is not None:
            self.on_prune()
        self.world.pruned.append(self.host)
        return True, "pruned"

    def get_disk_usage(self):
        return self.disk


class Host:
    def __init__(self, name, checker):
        self.name = name
        self.is_local = name == "local"
        self.checker = checker
        self.store = None
        self.backend = None


class Registry:
    is_multi = True

    def __init__(self, hosts):
        self._hosts = hosts

    def __iter__(self):
        return iter(self._hosts)

    def __len__(self):
        return len(self._hosts)

    def get(self, name):
        for h in self._hosts:
            if h.name == name:
                return h
        return None

    @property
    def names(self):
        return [h.name for h in self._hosts]

    @property
    def local(self):
        return self.get("local")


def bounded(eng, most=60):
    """At most `most` drainer runs on `eng`. Far more than any row here
    needs; a mutation that never lets a drainer claim its host would have
    one start the next on its way out for ever, and a hang is not red."""
    real, runs = eng._drain_on_thread, []

    def once_more(*a, **kw):
        runs.append(1)
        if len(runs) > most:
            return None
        return real(*a, **kw)
    eng._drain_on_thread = once_more


def build(pending=(), hosts=("local", "nas", "srv30")):
    """A real engine on a real registry and a temp data dir."""
    from config import Config
    from container_store import ContainerStore
    from update_engine import UpdateEngine
    tmp = tempfile.mkdtemp(prefix="p1-")
    os.environ["DATA_DIR"] = tmp
    config = Config.from_env()
    os.environ.pop("DATA_DIR", None)
    config.language = "en"
    config.disk_warn_auto_cleanup = False
    store = ContainerStore(config)
    world = World()
    reg = Registry([Host(h, Checker(h, world, config)) for h in hosts])
    eng = UpdateEngine(config, store, hosts=reg, sleep=lambda s: None)
    eng._clock = lambda: 1000.0
    eng.broadcast = Seam()
    eng._enrich_with_source_url = lambda us: None
    bounded(eng)
    with open(config.pending_file, "w", encoding="utf-8") as fh:
        json.dump([{"name": n, "image": f"{n}:2", "host": h}
                   for h, n in pending], fh)
    return eng, world, reg, config


def checker_of(reg, host):
    return reg.get(host).checker


def pending_now(config):
    try:
        with open(config.pending_file, encoding="utf-8") as fh:
            return sorted((e.get("host"), e.get("name"))
                          for e in json.load(fh))
    except (OSError, ValueError):
        return None


def join_drainers(eng, timeout=10):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if getattr(eng, "_drainer", None) is None and not eng._update_queue:
            return True
        time.sleep(0.02)
    return getattr(eng, "_drainer", None) is None


def quiet(fn, *a, **kw):
    with contextlib.redirect_stdout(io.StringIO()):
        return fn(*a, **kw)


# ═════ 1. two hosts' queues drain side by side, each in its order ═══════
eng, w, reg, cfg = build(pending=[("local", "web"), ("local", "db"),
                                  ("nas", "web"), ("nas", "media")])
held = quiet(eng.claim_update)              # a flow holding everything
keys = ["web", "db", "nas/web", "nas/media"]
ok_q, got_q = attempt(quiet, eng.claim_or_queue_many, keys)
w.go.clear()
quiet(eng.release_update)                   # → the drainers
both = w.wait_for(lambda: {h for h, _n in w.starts()} >= {"local", "nas"})
w.go.set()
drained = join_drainers(eng)
checks["two hosts' queued updates run at the same time, each on its own "
       "drainer"] = (held and ok_q and both and w.peak_all >= 2)
checks["…a host never runs two updates at once"] = (
    w.peak.get("local") == 1 and w.peak.get("nas") == 1)
checks["…each host keeps the order it was queued in"] = (
    w.starts("local") == [("local", "web"), ("local", "db")]
    and w.starts("nas") == [("nas", "web"), ("nas", "media")])
checks["…every entry ran and left the pending file, and no host stays "
       "held"] = (drained and len(w.starts()) == 4
                  and pending_now(cfg) == []
                  and not eng._update_lock.locked())

# ═════ 2. the door: another host is free, the same host is not ══════════
eng, w, reg, cfg = build(pending=[("local", "web"), ("local", "db"),
                                  ("nas", "web")])
a = quiet(eng.claim_or_queue, "web")
b = quiet(eng.claim_or_queue, "nas/web")
c = quiet(eng.claim_or_queue, "db")
checks["while one host updates, a claim on another host is granted"] = (
    a[0] is True and b[0] is True)
checks["…a claim on the same host is queued, first on that host's queue"] = (
    c == (False, "update_queued", {"pos": 1}))
checks["…and an update still reads as running while only one host is "
       "held"] = eng.update_running is True
ok_rel, _ = attempt(quiet, eng.release_update, keys=["nas/web"])
_busy = getattr(eng, "host_busy", None)
checks["…giving one host back leaves the other held"] = (
    ok_rel and _busy is not None and _busy("local") and not _busy("nas")
    and eng.update_running is True)
# The same host twice from two flows at once: one wins, the other queues.
eng2, w2, _r2, _c2 = build(pending=[("nas", "web")])
_wins = []
_bar = threading.Barrier(2)


def _race():
    _bar.wait(2)
    _wins.append(quiet(eng2.claim_or_queue, "nas/web")[0])


_ts = [threading.Thread(target=_race) for _ in range(2)]
for _t in _ts:
    _t.start()
for _t in _ts:
    _t.join(5)
checks["two claims on one host at the same moment: exactly one wins"] = (
    sorted(_wins) == [False, True])
eng3, w3, reg3, cfg3 = build(pending=[("local", "web"), ("nas", "web"),
                                      ("nas", "media")])
quiet(eng3.claim_or_queue, "web")           # local is busy
w3.go.set()
ok_m, got_m = attempt(quiet, eng3.claim_or_queue_many,
                      ["web", "nas/web", "nas/media"])
ran_nas = w3.wait_for(lambda: len(w3.starts("nas")) == 2)
checks["…and a request spanning a busy and a free host is queued whole, "
       "the free host's part starting at once"] = (
    ok_m and got_m[0] is False and ran_nas and w3.starts("local") == []
    and [k for k, _w in eng3.queued_updates()] == ["web"])
checks["…its answer counts places per host"] = (
    ok_m and [(k, p.get("pos")) for k, _a, p in got_m[1]]
    == [("web", 1), ("nas/web", 1), ("nas/media", 2)])
_rel3 = attempt(quiet, eng3.release_update, keys=["web"])
checks["…and the busy host's part runs once that host is given back"] = (
    _rel3[0] and join_drainers(eng3)
    and w3.starts("local") == [("local", "web")])

# A sweep (the poll loop's, the scheduler's) picks up an entry whose host
# is free while another host is busy — the one a release elsewhere would
# not have kicked.
eng4, w4, _r4, cfg4 = build(pending=[("nas", "web")])
quiet(eng4.claim_or_queue, "web")           # local is busy
eng4.enqueue_update("nas/web")              # on the queue, nobody kicked
quiet(eng4.sweep_queue, eng4.kick_drain)
checks["a sweep starts a free host's queued entry while another host is "
       "busy"] = (hasattr(eng4, "host_busy")
                  and w4.wait_for(lambda: w4.starts("nas") == [("nas", "web")])
                  and eng4.host_busy("local"))

# The chats hand the engine a ManagedHost or None, the Web a string: all
# three spellings name a host, and the answer is that host's.
import types as _types
_ns = lambda n: _types.SimpleNamespace(name=n)                # noqa: E731
def _ask(fn, *a):
    """The answer, or "raised": a wrong key is a red row, not a crash."""
    try:
        return fn(*a)
    except Exception:                                       # noqa: BLE001
        return "raised"


# The sweep's drainer was only seen to start. It gives nas back a moment
# later, and under load that moment was long enough for the questions
# below to find nas still held (7 of 8 runs red beside 16 busy loops,
# green alone). Wait for it, then ask.
w4.wait_for(lambda: _ask(eng4.host_busy, "nas") is False)
checks["host_busy takes a host object, None and a name alike"] = (
    _ask(eng4.host_busy, _ns("local")) is True
    and _ask(eng4.host_busy, None) is True
    and _ask(eng4.host_busy, "") is True
    and _ask(eng4.host_busy, "local") is True
    and _ask(eng4.host_busy, _ns("nas")) is False
    and _ask(eng4.host_busy, "nas") is False
    and _ask(eng4.hosts_busy, [_ns("nas")]) is False
    and _ask(eng4.hosts_busy, [_ns("nas"), _ns("local")]) is True)

# Two kicks before that host's drainer has claimed anything start one
# drainer, not two: the slot is per host, and the host is still free.
eng5, w5, _r5, _c5 = build(pending=[("local", "web")])
eng5.enqueue_update("web")
_gate5 = threading.Event()
_real5 = eng5._drain_on_thread


def _not_yet(*a, **kw):
    _gate5.wait(3)
    return _real5(*a, **kw)


eng5._drain_on_thread = _not_yet
_k1, _k2 = quiet(eng5.kick_drain), quiet(eng5.kick_drain)
_gate5.set()
checks["two kicks for a free host start one drainer for it"] = (
    _k1 is not None and _k2 is None and join_drainers(eng5)
    and w5.starts() == [("local", "web")])

# ═════ 3. a self-update waits for every host, then takes them all ═══════
import selfupdate  # noqa: E402

eng, w, reg, cfg = build(pending=[("local", "web"), ("nas", "web"),
                                  ("srv30", "app")])
said = []
ctx = selfupdate.Context(eng, cfg, say=lambda text, skip=(): said.append(
    text))
ran = []
_real_run = selfupdate.run


def _fake_run(ctx_, target=None, reply_to=None):
    lock = eng._update_lock
    ran.append({
        "whole": bool(getattr(lock, "whole", lock.locked())),
        "host claim refused": attempt(quiet, eng.claim_update,
                                      keys=["web"]) == (True, False)})


selfupdate.run = _fake_run
try:
    h_local = quiet(eng.claim_or_queue, "web")[0]
    h_nas = attempt(quiet, eng.claim_or_queue, "nas/web")
    nas_ok = h_nas[0] and h_nas[1][0] is True
    quiet(selfupdate.start, ctx)
    queued_su = eng._queued_selfupdate is not None and ran == []
    # A third host while it waits: kept back, so the self-update is not
    # starved by hosts taking turns. On the queue, not run.
    w.go.set()
    third = quiet(eng.claim_or_queue, "srv30/app")
    time.sleep(0.2)
    third_waits = (third[0] is False and w.starts("srv30") == []
                   and [k for k, _w in eng.queued_updates()]
                   == ["srv30/app"])
    after = lambda: selfupdate.run_queued(ctx)   # noqa: E731
    n_said = len(said)
    attempt(quiet, eng.release_update, after=after, keys=["web"])
    still = (ran == [] and eng._queued_selfupdate is not None
             and not any("starting the queued self-update" in s_
                         for s_ in said[n_said:]))
    attempt(quiet, eng.release_update, after=after, keys=["nas/web"])
    went = len(ran) == 1
    drained3 = join_drainers(eng)
finally:
    selfupdate.run = _real_run
checks["a self-update asked for while two hosts update is queued, not "
       "started"] = (h_local and h_nas == (True, (True, None, {}))
                     and queued_su)
checks["…while it waits, no other host starts an update; that one queues"] = (
    nas_ok and third_waits)
checks["…the first host to finish does not start it, nor says it does"] = (
    nas_ok and still)
checks["…the last one does, and it holds every host while it runs"] = (
    nas_ok and went and ran[0]["whole"] and ran[0]["host claim refused"])
checks["…and what queued behind it runs after it, nothing dropped"] = (
    nas_ok and drained3 and w.starts("srv30") == [("srv30", "app")]
    and not any("did not run" in str(x) for x in eng.broadcast.said))

# A drainer that already handed one self-update on in this run (the one
# queued with the lock free, `check_selfupdate_auto`'s) and finds a second
# one waiting for another host. Until the P1 review it skipped the "another
# host is busy" look because it had handed on once, and dropped its queue
# as "restarts now" for a self-update that had not run yet (measured on
# 0351e8f: `b @nas` dropped, the self-update ran afterwards).
eng, w, reg, cfg = build(pending=[("local", "web"), ("nas", "a"),
                                  ("nas", "b")])
ctx = selfupdate.Context(eng, cfg, say=lambda text, skip=(): None)
eng.selfupdate_ctx = ctx
ran = []
selfupdate.run = lambda c, target=None, reply_to=None: ran.append(1)
# Red, not a traceback, on a tree without per-host claims: the defaults
# stand until the section gets that far.
a_runs = second_waits = nas_left = kept = drained_h = False
tap = (False,)
try:
    quiet(eng.claim_update, keys=["nas/x"])
    quiet(eng.enqueue_updates, ["nas/a", "nas/b"])
    w.go.clear()
    # Since F4 every release hands a queued self-update on itself, so the
    # one that waits with the lock free is put there after the release,
    # and the drainer is kicked by hand (as a sweep does): its own
    # hand-over is the fallback this row is about.
    quiet(eng.release_update, keys=["nas/x"], kick=False)
    eng._queued_selfupdate = (None,)        # queued with the lock free
    quiet(eng.kick_drain)                   # → the nas drainer
    a_runs = w.wait_for(lambda: ("nas", "a") in w.starts())
    tap = quiet(eng.claim_or_queue, "web")      # local busy now
    quiet(selfupdate.start, ctx)                # waits for local
    second_waits = eng._queued_selfupdate is not None and len(ran) == 1
    w.go.set()
    nas_left = w.wait_for(lambda: "nas" not in (eng._drainers or {}))
    kept = [k for k, _w in eng.queued_updates()] == ["nas/b"]
    attempt(quiet, eng.release_update,
            after=lambda: selfupdate.run_queued(ctx), keys=["web"])
    drained_h = join_drainers(eng)
except Exception as e:                                      # noqa: BLE001
    print(f"  (a second self-update after a handoff: broke on {e!r})",
          file=_OUT)
finally:
    selfupdate.run = _real_run
checks["a drainer that handed one self-update on keeps its queue when a "
       "second one waits for another host"] = (
    a_runs and tap[0] is True and second_waits and nas_left and kept
    and not any("did not run" in str(x) for x in eng.broadcast.said))
checks["…and that queue runs once the self-update has"] = (
    a_runs and drained_h and len(ran) == 2
    and w.starts("nas") == [("nas", "a"), ("nas", "b")])

# A host's batch that crashes while another host still updates cancels
# the queued self-update, as a crash always did (`run_queued`): restarting
# on top of a batch whose state is unknown is what the rule is there to
# prevent. Measured on 0351e8f: the self-update stayed queued through the
# crash and ran at the other host's ordinary release.
eng, w, reg, cfg = build(pending=[("local", "web"), ("nas", "a")])
said = []
ctx = selfupdate.Context(eng, cfg, say=lambda text, skip=(): said.append(
    text))
ran = []
selfupdate.run = lambda c, target=None, reply_to=None: ran.append(1)
after = lambda: selfupdate.run_queued(ctx)   # noqa: E731
su_waits = gone = told = local_held = False
try:
    quiet(eng.claim_update, keys=["web"])
    quiet(eng.claim_update, keys=["nas/a"])
    quiet(selfupdate.start, ctx)
    su_waits = eng._queued_selfupdate is not None
    try:
        try:
            raise RuntimeError("nas batch crashed")
        finally:
            attempt(quiet, eng.release_update, after=after, keys=["nas/a"])
    except RuntimeError:
        pass
    gone = eng._queued_selfupdate is None
    told = any("cancelled" in s_ for s_ in said)
    local_held = eng.host_busy("local") and not eng.host_busy("nas")
    attempt(quiet, eng.release_update, after=after, keys=["web"])
except Exception as e:                                      # noqa: BLE001
    print(f"  (a crash while another host updates: broke on {e!r})",
          file=_OUT)
finally:
    selfupdate.run = _real_run
checks["a crash on one host while another still updates cancels the "
       "queued self-update and says so"] = (
    su_waits and gone and told and local_held)
checks["…and the other host's release does not start it after all"] = (
    su_waits and ran == []
    and not any("starting the queued self-update" in s_ for s_ in said))

# The two last hosts giving back at the same moment both call
# `run_queued`. It read the queued self-update, found every host free
# and only then took it off, with nothing around the three steps: both
# started it, and the one that lost found the lock taken and queued it
# again with nobody left to hand it on — "starting the queued
# self-update" twice, then "queued" (P1 review: 3 of 12000 runs of two
# threads on c896381). Made to happen every time here: the lock as
# `run_queued` sees it waits at a meeting point for both callers, up to
# a second, then answers what the real lock says.


class _Meet:
    def __init__(self, real):
        self.real = real
        self.met = threading.Barrier(2, timeout=1.0)

    def locked(self):
        try:
            self.met.wait()
        except threading.BrokenBarrierError:
            pass
        return self.real.locked()

    def __getattr__(self, name):
        return getattr(self.real, name)


class _MeetCtx(selfupdate.Context):
    @property
    def _update_lock(self):
        return self._meet


eng, w, reg, cfg = build(pending=[("local", "web"), ("nas", "a")])
said = []
ctx = _MeetCtx(eng, cfg, say=lambda text, skip=(): said.append(text))
# The meeting point goes in once the self-update is queued: since F4
# `start` looks at the lock after queuing itself, and that look alone at
# a barrier for two would break it for the releases.
ctx._meet = eng._update_lock
ran = []
selfupdate.run = lambda c, target=None, reply_to=None: ran.append(1)
after = lambda: selfupdate.run_queued(ctx)   # noqa: E731
su_waits_m = False
try:
    _c1 = attempt(quiet, eng.claim_update, keys=["web"])
    _c2 = attempt(quiet, eng.claim_update, keys=["nas/a"])
    quiet(selfupdate.start, ctx)
    ctx._meet = _Meet(eng._update_lock)
    su_waits_m = (_c1 == (True, True) and _c2 == (True, True)
                  and eng._queued_selfupdate is not None)
    if su_waits_m:
        _rel = [threading.Thread(target=attempt, args=(
            eng.release_update,), kwargs={"after": after, "keys": [k]})
            for k in ("web", "nas/a")]
        with contextlib.redirect_stdout(io.StringIO()):
            [t_.start() for t_ in _rel]
            [t_.join(10) for t_ in _rel]
except Exception as e:                                      # noqa: BLE001
    print(f"  (two last releases at once: broke on {e!r})", file=_OUT)
finally:
    selfupdate.run = _real_run
checks["two hosts giving back at the same moment start the queued "
       "self-update once"] = (
    su_waits_m and len(ran) == 1
    and sum("starting the queued self-update" in s_ for s_ in said) == 1)
checks["…and leave nothing queued, with every host free"] = (
    su_waits_m and eng._queued_selfupdate is None
    and not eng._update_lock.locked())

# ═════ 4. a cleanup does not run beside any host's update ═══════════════
eng, w, reg, cfg = build()
ck = checker_of(reg, "local")
h1 = quiet(eng.claim_or_queue, "web")[0]
h2 = attempt(quiet, eng.claim_or_queue, "nas/web")
h2ok = h2[0] and h2[1][0] is True
busy_both = quiet(eng.cleanup_guarded, ck)
pruned_both = list(w.pruned)
ok_r1, _ = attempt(quiet, eng.release_update, keys=["web"])
busy_one = quiet(eng.cleanup_guarded, ck)
pruned_one = list(w.pruned)
refused_during = []
ck.on_prune = lambda: refused_during.append(
    attempt(quiet, eng.claim_update, keys=["nas/web"]) == (True, False))
attempt(quiet, eng.release_update, keys=["nas/web"])
ran_free = quiet(eng.cleanup_guarded, ck)
checks["a cleanup asked for while two hosts update does not run"] = (
    h1 and h2 == (True, (True, None, {})) and busy_both == (None, "cleanup_busy")
    and pruned_both == [])
checks["…nor while one of them still does"] = (
    h2ok and ok_r1 and busy_one == (None, "cleanup_busy")
    and pruned_one == [])
checks["…once both are done it runs, holding every host"] = (
    h2ok and ran_free == (True, "pruned") and refused_during == [True]
    and not eng._update_lock.locked())

# ═════ 5. shared state: the pending file ════════════════════════════════
eng, w, reg, cfg = build(pending=[("local", "web"), ("nas", "web"),
                                  ("local", "db")])
w.go.clear()


def _one(key):
    quiet(eng.run_keys, [key], checker_for=eng._checker_for_key)


import pending as _pend  # noqa: E402

_real_pwrite = _pend.atomic_write_json


def _slow_pending_write(path, data, **kw):
    # A write that takes a moment, so the other host's read lands inside
    # it: what a merge without the file's lock got wrong is then not a
    # matter of luck.
    time.sleep(0.3)
    return _real_pwrite(path, data, **kw)


_pend.atomic_write_json = _slow_pending_write
try:
    _t1 = threading.Thread(target=_one, args=("web",))
    _t2 = threading.Thread(target=_one, args=("nas/web",))
    _t1.start()
    _t2.start()
    _both5 = w.wait_for(lambda: len(w.starts()) == 2)
    w.go.set()
    _t1.join(10)
    _t2.join(10)
finally:
    _pend.atomic_write_json = _real_pwrite
checks["two hosts' updates finishing side by side each take only their own "
       "entry out of the pending file"] = (
    _both5 and pending_now(cfg) == [("local", "db")])

# The removal every front end goes through (`pending.remove`): Discord's
# nas batch and Telegram's local one taking their entries out at once.
eng, w, reg, cfg = build(pending=[("local", "web"), ("nas", "web"),
                                  ("local", "db")])
_pend.atomic_write_json = _slow_pending_write
try:
    _r1 = threading.Thread(target=_pend.remove, args=(
        cfg.pending_file, [("local", "web")]),
        kwargs={"delete_when_empty": True})
    _r2 = threading.Thread(target=_pend.remove, args=(
        cfg.pending_file, [("nas", "web")]),
        kwargs={"delete_when_empty": True})
    _r1.start()
    time.sleep(0.05)
    _r2.start()
    _r1.join(5)
    _r2.join(5)
finally:
    _pend.atomic_write_json = _real_pwrite
checks["…and two removals at once both stick"] = (
    pending_now(cfg) == [("local", "db")])

# A check writing its result while a nas update takes its entry out: the
# check's merge is read and written under the same lock.
import test_check_scoped as _tcs  # noqa: E402

_chk, _pf, _calls = _tcs.make_checker(["a"], outdated={"a"})
_tcs.seed(_pf, [{"name": "web", "image": "web:2", "host": "nas"},
                {"name": "a", "image": "reg/a:tag", "host": "local"}])
import container_store  # noqa: E402

_real_cwrite = container_store.atomic_write_json
_check_writes = threading.Event()   # the check has read the list
_taken_out = threading.Event()      # the removal is through


def _slow_check_write(path, data, **kw):
    if path == _pf:
        # The check has read the list and is about to write its merge.
        # It holds that write back until the removal is through, or for
        # a second when the removal waits for the check's lock (as it
        # should).
        _check_writes.set()
        _taken_out.wait(1.0)
    return _real_cwrite(path, data, **kw)


container_store.atomic_write_json = _slow_check_write
try:
    _tc = threading.Thread(target=lambda: quiet(_chk.check_all))
    _tc.start()
    # The removal starts once the check has read the list, not after a
    # fixed 0.1 s: beside twelve busy loops the check had not read it
    # by then in 15 of 15 runs, the removal went first, and a merge
    # with the lock taken away stayed green (25.12.2026, on this tree
    # and on the one before it).
    _check_read = _check_writes.wait(10)
    _pend.remove(_pf, [("nas", "web")], delete_when_empty=False)
    _taken_out.set()
    _tc.join(10)
finally:
    container_store.atomic_write_json = _real_cwrite
try:
    with open(_pf, encoding="utf-8") as fh:
        _after_check = sorted((e.get("host"), e.get("name"))
                              for e in json.load(fh))
except (OSError, ValueError):
    _after_check = None
checks["…and a check writing its result meanwhile does not put a taken "
       "entry back"] = _check_read and _after_check == [("local", "a")]

# ═════ 6. shared state: the update history ══════════════════════════════
import container_store  # noqa: E402
from update_checker import UpdateChecker  # noqa: E402

eng, w, reg, cfg = build()
_hist = []
for _h in ("local", "nas"):
    _c = UpdateChecker.__new__(UpdateChecker)
    _c.config = cfg
    _c._backend = types.SimpleNamespace(name=_h)
    _c._debug = lambda *a, **k: None
    _hist.append(_c)
_real_write = container_store.atomic_write_json


def _slow_write(path, data, **kw):
    if path == cfg.history_file:
        time.sleep(0.3)        # the write lands after the other's read
    return _real_write(path, data, **kw)


container_store.atomic_write_json = _slow_write
try:
    _ta = threading.Thread(target=_hist[0]._save_history,
                           args=("web", "web:2", True, "ok"))
    _tb = threading.Thread(target=_hist[1]._save_history,
                           args=("web", "web:2", True, "ok"))
    _ta.start()
    time.sleep(0.05)
    _tb.start()
    _ta.join(5)
    _tb.join(5)
finally:
    container_store.atomic_write_json = _real_write
try:
    with open(cfg.history_file, encoding="utf-8") as fh:
        _rows = json.load(fh)
except (OSError, ValueError):
    _rows = []
checks["two hosts writing their update history at once keep both "
       "entries"] = (sorted(r.get("host", "local") for r in _rows)
                     == ["local", "nas"])

# ═════ 7. shared state: the crash-recovery journal ══════════════════════
import recovery  # noqa: E402

eng, w, reg, cfg = build()
_jl, _jn = _hist[0], _hist[1]
_jl.config = _jn.config = cfg
_jl._mark_inflight("web", "web_old", "web:2")
_jn._mark_inflight("web", "web_old", "web:2")
_jl._clear_inflight()
_ok_read, _rec = attempt(recovery.read_inflight, cfg, "nas")
checks["one host finishing its recreate leaves another host's journal "
       "standing"] = (_ok_read and isinstance(_rec, dict)
                      and _rec.get("host") == "nas"
                      and _rec.get("name") == "web")


class _Backend:
    def __init__(self, names):
        self.names = set(names)
        self.calls = []

    def ps(self, all=False, fmt="", timeout=30):
        self.calls.append("ps")
        return types.SimpleNamespace(returncode=0,
                                     stdout="\n".join(sorted(self.names)))

    def rename(self, old, new, timeout=15):
        self.calls.append(f"rename {old} {new}")
        return types.SimpleNamespace(returncode=0)

    def run(self, args, timeout=60):
        self.calls.append(" ".join(args))
        return types.SimpleNamespace(returncode=0)

    def rm(self, name, force=False, timeout=30):
        self.calls.append(f"rm {name}")
        return types.SimpleNamespace(returncode=0)


_bl, _bn = _Backend({"web", "web_old"}), _Backend({"web_old"})
_reg7 = Registry([types.SimpleNamespace(name="local", backend=_bl),
                  types.SimpleNamespace(name="nas", backend=_bn)])
_ok_rec, _msg = attempt(getattr(recovery, "recover_interrupted_updates",
                                None) or (lambda *a: 1 / 0), cfg, _reg7)
# main.py hands the boot recovery the whole registry, each host's own
# backend with it. Read from the source: the boot path is not something
# a procedure can start.
import ast as _ast  # noqa: E402

_main = _ast.parse(open(os.path.join(os.path.dirname(__file__), "..", "app",
                                     "main.py"), encoding="utf-8").read())
_rec_calls = [n for n in _ast.walk(_main) if isinstance(n, _ast.Call)
              and getattr(n.func, "id", None) == "recover_interrupted_updates"]
checks["…and main.py hands the boot recovery every managed host"] = (
    len(_rec_calls) == 1 and len(_rec_calls[0].args) >= 2
    and isinstance(_rec_calls[0].args[1], _ast.Name)
    and _rec_calls[0].args[1].id == "host_registry")
checks["…and the next boot brings it back on that host, not on this one"] = (
    _ok_rec and "rename web_old web" in _bn.calls
    and not any(c.startswith(("rename", "rm")) for c in _bl.calls)
    and recovery.read_inflight(cfg, "nas") is None if _ok_rec else False)


# A host that cannot be reached at boot — the NAS coming up slower than
# Docksentry after a power cut. Its journal was deleted with the "could
# not be restored" message, so no later boot looked again, and the
# message said `web` on an install where every host may have one (P1
# review, measured on c896381). Kept now, and the host named; since F1
# the message says nothing was tried rather than "needs a hand".
class _Down(_Backend):
    def ps(self, all=False, fmt="", timeout=30):
        self.calls.append("ps")
        return types.SimpleNamespace(returncode=1, stdout="",
                                     stderr="Cannot connect")


_jn._mark_inflight("web", "web_old", "web:2")
_bd = _Down({"web_old"})
_reg7d = Registry([types.SimpleNamespace(name="local", backend=_Backend(
    {"web"})), types.SimpleNamespace(name="nas", backend=_bd)])
_ok_d, _msg_d = attempt(getattr(recovery, "recover_interrupted_updates",
                                None) or (lambda *a, **k: 1 / 0), cfg,
                        _reg7d, t=lambda k, **kw: f"{k} {kw}")
_kept_d = _ok_d and recovery.read_inflight(cfg, "nas") is not None
checks["a host unreachable at boot keeps its journal for the next boot"] = (
    _kept_d and str(_msg_d).startswith("recovery_host_unreachable")
    and not any(c.startswith(("rename", "rm")) for c in _bd.calls))
checks["…and the message names the host"] = (
    _ok_d and "web @nas" in str(_msg_d))
_bu = _Backend({"web_old"})
_ok_u, _msg_u = attempt(getattr(recovery, "recover_interrupted_updates",
                                None) or (lambda *a, **k: 1 / 0), cfg,
                        Registry([types.SimpleNamespace(name="nas",
                                                        backend=_bu)]),
                        t=lambda k, **kw: f"{k} {kw}")
checks["…which brings it back once the host answers"] = (
    _kept_d and _ok_u and "rename web_old web" in _bu.calls
    and str(_msg_u).startswith("recovery_restored")
    and "web @nas" in str(_msg_u)
    and recovery.read_inflight(cfg, "nas") is None)

# ═════ 8. shared state: the cooldown a single update owes ═══════════════
eng, w, reg, cfg = build(pending=[("local", "web"), ("nas", "web"),
                                  ("local", "db")])
from update_engine import host_store  # noqa: E402

host_store(eng, "local").set_cooldown("web", 60)
_waited = []
eng._sleep = _waited.append
quiet(eng.run_keys, ["web"], checker_for=eng._checker_for_key)
quiet(eng.run_keys, ["nas/web"], checker_for=eng._checker_for_key)
_nas_waits = list(_waited)
quiet(eng.run_keys, ["db"], checker_for=eng._checker_for_key)
checks["an update on one host does not wait out another host's cooldown"] = (
    _nas_waits == [])
checks["…the next one on the same host still does"] = _waited == [60]

# ═════ 9. shared state: the prune between updates ═══════════════════════
eng, w, reg, cfg = build()
_seen = []
eng._batch_cleaned = True
_tb9 = threading.Thread(target=lambda: _seen.append(quiet(
    eng._process_update_batch, [], checker_of(reg, "nas"), auto=False)))
_tb9.start()
_tb9.join(5)
checks["a batch on another thread does not reset this thread's "
       "'already pruned'"] = bool(_seen) and eng._batch_cleaned is True

cfg.disk_warn_auto_cleanup = True
checker_of(reg, "local").disk = (95, 5, 100)
quiet(eng.claim_or_queue, "web")            # another flow updates local
quiet(eng._process_update_batch, [{"name": "web", "image": "web:2",
                                   "host": "nas"}],
      checker_of(reg, "nas"), auto=False)
checks["a nas batch does not prune the local disk while a local update "
       "runs"] = "local" not in w.pruned
attempt(quiet, eng.release_update, keys=["web"])
w.pruned.clear()
quiet(eng.claim_update)                     # the scheduled pass: everything
quiet(eng._process_update_batch, [{"name": "web", "image": "web:2",
                                   "host": "nas"}, {"name": "media",
                                   "image": "media:2", "host": "nas"}],
      checker_of(reg, "nas"), auto=True)
quiet(eng.release_update)
checks["…the scheduled pass, holding every host, still does"] = (
    w.pruned == ["local"])

# ═════ 10. shared state: which entry a drain took ═══════════════════════
eng, w, reg, cfg = build()
for _k in ("old", "nas/other"):
    eng.enqueue_update(_k)
quiet(eng.take_queued_update)               # local's drainer takes "old"
quiet(eng.take_queued_update)               # nas's drainer takes the other
with open(cfg.history_file, "w", encoding="utf-8") as fh:
    json.dump([{"timestamp": time.strftime("%Y-%m-%d %H:%M:%S",
                                           time.localtime(time.time() + 2)),
                "container": "old", "image": "old:2", "success": True,
                "detail": "ok"}], fh)
eng.broadcast.said.clear()
quiet(eng._drain_one, "old")
_told = [x[1] for x in eng.broadcast.said if x[0] == "tell"]
checks["a drain names its entry 'already updated' from that entry's own "
       "queue time, though another host's drain took one after it"] = (
    len(_told) == 1 and "already" in _told[0].lower())

# ═════ 11. through Telegram's tap ═══════════════════════════════════════
import test_telegram_callback_matrix as t3  # noqa: E402

t3.m.EVENTS.clear()
row = t3.Row("multi")
bounded(row.bot.engine)
_lok = attempt(quiet, row.bot.engine.claim_update, keys=["web"])
quiet(row.do, ("tap", "update_one:nas/web"))
quiet(t3._join)
_ev = list(t3.m.EVENTS)
_out = [x[1] for x in row.log if x[0] == "send"]
checks["Telegram: a tap on nas runs while a local update holds local"] = (
    _lok == (True, True)
    and any(e.startswith("update_container@nas:web") for e in _ev)
    and not any("queued" in o for o in _out))
_eng = row.bot.engine
checks["…and gives nas back, leaving local to the flow that holds it"] = (
    _lok[0] and getattr(_eng, "host_busy", lambda h: None)("nas") is False
    and _eng.host_busy("local") is True)
attempt(quiet, _eng.release_update, keys=["web"])
quiet(row.do, ("tap", "update_one:web"))
quiet(t3._join)
checks["…and with local free again a local tap runs too"] = any(
    e.startswith("update_container@local:web") for e in t3.m.EVENTS)

# Telegram's queued answer counts each host's places: with local busy,
# `db` is local's second while `web @nas` is nas's first.
t3.m.EVENTS.clear()
row = t3.Row("multi")
bounded(row.bot.engine)
quiet(row.do, ("add_pending", "db", "postgres:16", "local"))
_lok2 = attempt(quiet, row.bot.engine.claim_update, keys=["web"])
quiet(row.do, ("tap", "update_all"))
quiet(t3._join)
_said2 = "\n".join(x[1] for x in row.log if x[0] == "send")
checks["Telegram's queued answer counts the places on each host"] = (
    _lok2 == (True, True)
    and "`db` — position 2" in _said2 and "`web` — position 1" in _said2
    and "`web @nas` — position 1" in _said2)
attempt(quiet, row.bot.engine.release_update, keys=["web"])
quiet(t3._join)

# "Update all" without a snapshot reads the file twice: once to know
# what to claim, once under the claim. A check that writes another host's
# entry in between hands it a host it never claimed — another update may
# be running there — and the old clear threw that entry away after.
import pending as _pend  # noqa: E402

t3.m.EVENTS.clear()
row = t3.Row("multi")
bounded(row.bot.engine)
_real_read, _reads = _pend.read, []


def _read_and_a_check_writes(path, **kw):
    _reads.append(1)
    if len(_reads) == 2:                    # the read under the claim
        from container_store import atomic_write_json
        atomic_write_json(path, _real_read(path) + [{
            "name": "app", "image": "app:2", "host": "flaky",
            "old_version": "1.0.0", "new_version": "1.1.0"}])
    return _real_read(path, **kw)


_pend.read = _read_and_a_check_writes
try:
    quiet(row.do, ("tap", "update_all"))
    quiet(t3._join)
finally:
    _pend.read = _real_read
_left = [(e.get("host"), e.get("name"))
         for e in _real_read(row.bot.config.pending_file)]
checks["Telegram 'Update all' runs only the hosts it claimed; an entry "
       "written meanwhile for another host is left for its next run"] = (
    len(_reads) >= 2
    and not any("@flaky:app" in e for e in t3.m.EVENTS)
    and any(e.startswith("update_container@local:web") for e in t3.m.EVENTS)
    and _left == [("flaky", "app")]
    and not row.bot.engine.update_running)

failed = [k for k, v in checks.items() if not v]
for k, v in checks.items():
    print(f"  {'PASS' if v else 'FAIL'} {k}", file=_OUT)
print("FAIL" if failed else "PASS", file=_OUT)
_OUT.flush()
sys.exit(1 if failed else 0)
