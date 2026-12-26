#!/usr/bin/env python3
"""A cleanup asked for while updates run waits for them (C1).

Until C1 a cleanup during an update answered `cleanup_busy` and did
nothing: "try again once they finish". My decision of 28.11.2026: it
goes in the queue instead, as an entry of its own, and runs once no
host updates and nothing is queued before it — and only when every
container that ran before the updates runs cleanly again: healthy with
a healthcheck, without one stable (no restart in the window, the same
check an update ends with). Not green within the gate's time, and no
cleanup runs: the message names what is not clean, and the rollback
images stay. An update asked for while it waits goes first, and the
cleanup waits again.

Driven on a real `UpdateEngine` with a real host registry, the real
claim, release and queue, the real `container_flags.cleanup` walk and
the real `selfupdate.start`/`run_queued`. Stand-ins replace the
environment only: per host a backend answering `ps` and `inspect` from
a table of containers (the shape `docker inspect --format` and podman
print, measured on both on 28.11.2026), a checker whose
`cleanup_images` records which host it pruned and what it saw while it
did, and a clock the gate is handed — the gate's ten minutes are
numbers here, not seconds of the suite.

Section 23 goes one floor down: there the checker is the real
`UpdateChecker`, and the stand-in is a daemon that takes its stops,
renames, creates and starts and keeps a table of what is there after
them. It drives every place that stops, starts or recreates a
container, down to the daemon call, and asks what a waiting cleanup
heard of it.
"""

import contextlib
import io
import os
import sys
import tempfile
import threading
import time
import types

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

checks = {}
_OUT = sys.stdout


def attempt(fn, *a, **kw):
    """`(True, result)`, or `(False, the exception)` — the old code has
    no queue for a cleanup, and a missing door must be a red line here,
    not a traceback."""
    try:
        return True, fn(*a, **kw)
    except Exception as e:                                  # noqa: BLE001
        return False, e


def quiet(fn, *a, **kw):
    with contextlib.redirect_stdout(io.StringIO()):
        return fn(*a, **kw)


# ── the world ──────────────────────────────────────────────────────────
class Seam:
    def __init__(self):
        self.said = []

    def update_result(self, name, image, success, detail="", source_url=""):
        self.said.append(("result", name, success))

    def update_line(self, text):
        self.said.append(("line", text))

    def tell(self, text, skip=(), others=None):
        self.said.append(("tell", text))

    def announce(self, text, **kw):
        self.said.append(("announce", text))


class Clock:
    """The gate's clock and its sleep. `on_sleep` runs once per poll, on
    the gate's thread, after the time moved on."""

    def __init__(self):
        self.now = 0.0
        self.lock = threading.Lock()
        self.on_sleep = None
        self.sleeps = 0

    def clock(self):
        with self.lock:
            return self.now

    def sleep(self, s):
        with self.lock:
            self.now += s
            self.sleeps += 1
        hook = self.on_sleep
        if hook is not None:
            hook(self)
        time.sleep(0.001)


def R(rc, out="", err=""):
    return types.SimpleNamespace(returncode=rc, stdout=out, stderr=err)


class Backend:
    """`ps` and `inspect` from a table. A container is
    `{status, health, restarts, started, exit}`; `dead` is a host that does not
    answer at all."""

    def __init__(self, host):
        self.host = host
        self.ctr = {}
        self.dead = False
        self.on_inspect = None
        self.inspects = 0
        #: The look (1-based) that fails with nothing printed.
        self.fail_at = None
        #: {look: (names, rc)}: at that look these names get no line
        #: (the rest print) and the exit code is `rc`.
        self.lose = {}
        #: How often `ps -a` was asked.
        self.ps_all = 0

    def add(self, name, health="", status="running", exit_code=0):
        self.ctr[name] = {"status": status, "health": health,
                          "restarts": 0, "started": "2026-11-28T10:00:00Z",
                          "exit": exit_code}

    def ps(self, *, all=False, quiet=False, fmt=None, timeout=None):
        if self.dead:
            return R(1, "", "Cannot connect to the Docker daemon")
        self.ps_all += bool(all)
        return R(0, "".join(f"{n}\n" for n, c in self.ctr.items()
                            if all or c["status"] == "running"))

    def inspect(self, refs, *, fmt=None, timeout=None):
        if self.dead:
            return R(1, "", "Cannot connect to the Docker daemon")
        self.inspects += 1
        if self.on_inspect is not None:
            self.on_inspect(self)
        if self.fail_at == self.inspects:
            return R(1, "", "")
        refs = [refs] if isinstance(refs, str) else list(refs)
        out, rc = [], 0
        lost, lost_rc = self.lose.get(self.inspects, ((), 0))
        for n in refs:
            c = self.ctr.get(n)
            if n in lost:
                rc = lost_rc
                continue
            if c is None:
                rc = 1
                continue
            out.append(f"/{n}\t{c['status']}\t{c['health']}\t"
                       f"{c['restarts']}\t{c['started']}\t{c['exit']}")
        return R(rc, "".join(x + "\n" for x in out),
                 "" if rc == 0 else "Error: no such object")

    def run(self, args, **kw):
        return R(1, "", "not driven here")


class World:
    def __init__(self):
        self.lock = threading.Lock()
        self.pruned = []
        self.during = []            # what each prune saw
        self.order = []             # ("prune", host) / ("update", key)


class Checker:
    def __init__(self, host, world, engine_ref):
        self.host = host
        self.world = world
        self.backend = Backend(host)
        self.engine_ref = engine_ref
        self.trusted = set()

    def _is_trust_running(self, name):
        return name in self.trusted

    def cleanup_images(self):
        eng = self.engine_ref[0]
        other = "nas/web" if self.host == "local" else "web"
        refused = attempt(quiet, eng.claim_update, keys=[other])
        with self.world.lock:
            self.world.pruned.append(self.host)
            self.world.order.append(("prune", self.host))
            self.world.during.append(refused == (True, False))
        return True, f"pruned {self.host}"


class Host:
    def __init__(self, name, checker):
        self.name = name
        self.is_local = name == "local"
        self.checker = checker
        self.backend = checker.backend
        self.store = None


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


def build(hosts=("local", "nas")):
    """A real engine on a real registry; every host runs `web` and `db`,
    no healthcheck, never restarting."""
    from config import Config
    from container_store import ContainerStore
    from update_engine import UpdateEngine
    tmp = tempfile.mkdtemp(prefix="c1-")
    os.environ["DATA_DIR"] = tmp
    config = Config.from_env()
    os.environ.pop("DATA_DIR", None)
    config.language = "en"
    store = ContainerStore(config)
    world = World()
    ref = [None]
    reg = Registry([Host(h, Checker(h, world, ref)) for h in hosts])
    for h in reg:
        h.checker.backend.add("web")
        h.checker.backend.add("db")
    eng = UpdateEngine(config, store, hosts=reg, sleep=lambda s: None)
    ref[0] = eng
    eng._clock = lambda: 1000.0
    eng.broadcast = Seam()
    eng._enrich_with_source_url = lambda us: None
    clk = Clock()
    eng._gate_clock = clk.clock
    eng._gate_sleep = clk.sleep
    return eng, world, reg, config, clk


def ask(eng, reg, hosts, got, channel="telegram"):
    """A cleanup through the walk every front end uses, with the queue
    the front ends hand it. Returns the immediate Outcome."""
    import container_flags
    targets = [reg.get(h) for h in hosts]
    return container_flags.cleanup(
        targets, checker_for=lambda h: h.checker,
        guarded_run=eng.cleanup_guarded,
        queue=lambda hs: eng.queue_cleanup(
            hs, checker_for=lambda h: h.checker, deliver=got.append,
            channel=channel))


def keys_of(outcome):
    return [r.key or r.text for r in getattr(outcome, "replies", ())]


def settle(eng, got, n=1, timeout=10.0):
    """Until `n` deliveries arrived and the gate's thread is gone."""
    if not hasattr(eng, "queue_cleanup"):
        return False                # the old code: nothing will come
    end = time.monotonic() + timeout
    idle_since = None
    while time.monotonic() < end:
        t = getattr(eng, "_cleanup_thread", None)
        idle = t is None or not t.is_alive()
        if len(got) >= n and idle:
            return True
        # Nothing waits and no gate runs, or a cleanup waits that nothing
        # goes before and no gate runs for: nothing is coming either
        # way. Given up after a short grace instead of the full timeout,
        # so a mutation that keeps the cleanup from queueing, or one that
        # drops a kick, turns this red in seconds and not after one
        # timeout per check (the ratchet has 240 s).
        if idle and _stranded(eng):
            if idle_since is None:
                idle_since = time.monotonic()
            elif time.monotonic() - idle_since > 0.5:
                return False
        else:
            idle_since = None
        time.sleep(0.005)
    return False


def _stranded(eng):
    """No cleanup waits, or one waits with nothing before it — with no
    gate thread alive, nothing will start one in these rows."""
    if getattr(eng, "_queued_cleanup", None) is None:
        return True
    try:
        import cleanup_queue
        return not cleanup_queue.blocked(eng)
    except Exception:                                       # noqa: BLE001
        return False


def wait_for(eng, flag, timeout=10.0):
    """Until `flag()` holds, or nothing is coming any more (`settle`'s
    rule); then until no gate thread runs."""
    end = time.monotonic() + timeout
    idle_since = None
    while time.monotonic() < end and not flag():
        t = getattr(eng, "_cleanup_thread", None)
        if (t is None or not t.is_alive()) and _stranded(eng):
            if idle_since is None:
                idle_since = time.monotonic()
            elif time.monotonic() - idle_since > 0.5:
                break
        else:
            idle_since = None
        time.sleep(0.005)
    gone(eng)


def gone(eng, timeout=5.0):
    """Until no gate thread runs (for the rows that expect none)."""
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        t = getattr(eng, "_cleanup_thread", None)
        if t is None or not t.is_alive():
            return True
        time.sleep(0.005)
    return False


def snapped(eng, timeout=5.0):
    """Until the list of what ran when the cleanup was queued is taken."""
    e = getattr(eng, "_queued_cleanup", None)
    for t in list(getattr(e, "snappers", ()) or ()):
        t.join(timeout)


def flat(got):
    """Every delivered reply as (key or text, host name)."""
    out = []
    for o in got:
        for r in getattr(o, "replies", ()):
            out.append((r.key or r.text, getattr(r.host, "name", None)))
    return out


def en(key, **kw):
    from i18n import get_translator
    return get_translator("en")(key, **kw)


# ═════ 0. nothing runs: the cleanup runs at once, as before ═════════════
eng, w, reg, cfg, clk = build()
got = []
ok0, out0 = attempt(quiet, ask, eng, reg, ["local", "nas"], got)
checks["with no update running, a cleanup runs at once on every host it "
       "names"] = (ok0 and w.pruned == ["local", "nas"]
                   and keys_of(out0) == ["pruned local", "pruned nas"])
checks["…without a gate: no poll, no thread, nothing delivered later"] = (
    ok0 and clk.sleeps == 0 and gone(eng) and got == []
    and getattr(eng, "_queued_cleanup", "missing") is None)

# ═════ 1. behind a running update: queued, then the gate, then it runs ══
eng, w, reg, cfg, clk = build()
got = []
held = quiet(eng.claim_or_queue, "web")[0]
ok1, out1 = attempt(quiet, ask, eng, reg, ["local", "nas"], got)
checks["a cleanup asked for while an update runs is answered 'queued', "
       "once, not 'skipped' per host"] = (
    held and ok1 and keys_of(out1) == ["cleanup_queued"])
checks["…the answer says it runs after the updates"] = (
    "queued" in en("cleanup_queued") and "cleanup_queued" != en(
        "cleanup_queued"))
checks["…and nothing is pruned while the update runs"] = (
    ok1 and w.pruned == [] and got == [])
time.sleep(0.05)
checks["…nor does a gate start while the host is still held"] = (
    clk.sleeps == 0 and w.pruned == [])
t_release = clk.clock()
quiet(eng.release_update, keys=["web"])
done1 = settle(eng, got)
checks["once the update is done, the queued cleanup runs on every host "
       "it was asked for, once each"] = (
    done1 and sorted(w.pruned) == ["local", "nas"])
checks["…after the containers were watched for the stability window "
       "(30 s, the update's own)"] = (
    done1 and clk.clock() - t_release >= 30 and clk.sleeps >= 3)
checks["…holding every host while it prunes"] = (
    done1 and w.during == [True, True])
checks["…and the asker hears what each host freed"] = (
    done1 and flat(got) == [("pruned local", "local"),
                            ("pruned nas", "nas")])
checks["…leaving nothing held and nothing queued"] = (
    done1 and not eng._update_lock.locked()
    and getattr(eng, "_queued_cleanup", "missing") is None)

# ═════ 1b. queued updates count as running ═════════════════════════════
eng, w, reg, cfg, clk = build()
got = []
quiet(eng.enqueue_updates, ["nas/web"])
ok1b, out1b = attempt(quiet, ask, eng, reg, ["local"], got)
gone(eng)
checks["a cleanup asked for while updates are queued (none running) "
       "waits behind them too"] = (
    ok1b and keys_of(out1b) == ["cleanup_queued"] and w.pruned == []
    and clk.sleeps == 0)
quiet(eng.drop_queued_updates)
attempt(quiet, getattr(eng, "kick_cleanup", lambda: None))
checks["…and runs once the queue is empty"] = (
    ok1b and settle(eng, got) and w.pruned == ["local"])

# ═════ 2. a container unhealthy after the updates: no cleanup ══════════
eng, w, reg, cfg, clk = build()
got = []
reg.get("nas").checker.backend.add("web", health="unhealthy")
quiet(eng.claim_or_queue, "nas/web")
ok2, out2 = attempt(quiet, ask, eng, reg, ["local", "nas"], got)
t0 = clk.clock()
quiet(eng.release_update, keys=["nas/web"])
done2 = settle(eng, got)
f2 = flat(got)
p2 = (got[0].replies[0].params if done2 and got and got[0].replies
      else {})
checks["a container unhealthy after the updates: no host is cleaned up"] = (
    ok2 and done2 and w.pruned == [])
checks["…the asker is told it did not run, as one message"] = (
    done2 and [k for k, _h in f2] == ["cleanup_gate_failed"])
checks["…naming the container with its host and why"] = (
    done2 and "`web` @nas" in str(p2.get("containers", ""))
    and en("cleanup_gate_unhealthy", name="`web` @nas")
    in str(p2.get("containers", "")))
checks["…and only that one: the healthy ones are not listed"] = (
    done2 and "db" not in str(p2.get("containers", ""))
    and "local" not in str(p2.get("containers", "")))
checks["…the sentence says the rollback images stay"] = (
    "rollback" in en("cleanup_gate_failed", containers="x").lower())
checks["…after the gate's full time (10 min), not before"] = (
    done2 and 600 <= clk.clock() - t0 < 600 + 20)
checks["…and the queue is empty afterwards"] = (
    done2 and getattr(eng, "_queued_cleanup", "missing") is None
    and not eng._update_lock.locked())

# A healthcheck still starting at the end is named as such.
eng, w, reg, cfg, clk = build(hosts=("local",))
got = []
reg.get("local").checker.backend.add("web", health="starting")
quiet(eng.claim_or_queue, "web")
attempt(quiet, ask, eng, reg, ["local"], got)
quiet(eng.release_update, keys=["web"])
done2s = settle(eng, got)
p2s = (got[0].replies[0].params if done2s and got and got[0].replies
       else {})
checks["a healthcheck that never leaves 'starting': no cleanup, named "
       "'still starting'"] = (
    done2s and w.pruned == [] and en("cleanup_gate_starting", name="`web`")
    in str(p2s.get("containers", "")))

# trust_running relaxes the health rule the same way the update check does.
eng, w, reg, cfg, clk = build(hosts=("local",))
got = []
ck = reg.get("local").checker
ck.backend.add("web", health="unhealthy")
ck.trusted.add("web")
quiet(eng.claim_or_queue, "web")
attempt(quiet, ask, eng, reg, ["local"], got)
quiet(eng.release_update, keys=["web"])
checks["a container marked trust-running counts as clean while running "
       "unhealthy, as after an update"] = (
    settle(eng, got) and w.pruned == ["local"])

# A healthcheck that turns healthy within the time: cleaned.
eng, w, reg, cfg, clk = build(hosts=("local",))
got = []
ck = reg.get("local").checker
ck.backend.add("web", health="starting")


def _turns_healthy(b):
    if b.inspects >= 5:
        b.ctr["web"]["health"] = "healthy"


ck.backend.on_inspect = _turns_healthy
quiet(eng.claim_or_queue, "web")
attempt(quiet, ask, eng, reg, ["local"], got)
quiet(eng.release_update, keys=["web"])
checks["a healthcheck that turns healthy within the time: the cleanup "
       "runs once it stayed so for the window"] = (
    settle(eng, got) and w.pruned == ["local"] and clk.clock() >= 70)

# ═════ 3. no healthcheck, but a restart loop: no cleanup ═══════════════
eng, w, reg, cfg, clk = build(hosts=("local",))
got = []
ck = reg.get("local").checker


def _loop(b):
    c = b.ctr["db"]
    c["restarts"] += 1
    c["started"] = f"2026-11-28T10:{c['restarts']:02d}:00Z"
    c["status"] = "running" if c["restarts"] % 2 else "restarting"


ck.backend.on_inspect = _loop
quiet(eng.claim_or_queue, "db")
attempt(quiet, ask, eng, reg, ["local"], got)
quiet(eng.release_update, keys=["db"])
done3 = settle(eng, got)
p3 = (got[0].replies[0].params if done3 and got and got[0].replies
      else {})
checks["no healthcheck, but restarting over and over: no cleanup"] = (
    done3 and w.pruned == [])
checks["…named 'restarted', not 'running fine'"] = (
    done3 and en("cleanup_gate_restarted", name="`db`")
    in str(p3.get("containers", "")))

# One restart, then stable for the window: clean.
eng, w, reg, cfg, clk = build(hosts=("local",))
got = []
ck = reg.get("local").checker


def _once(b):
    if b.inspects == 2:
        b.ctr["db"]["restarts"] += 1
        b.ctr["db"]["started"] = "2026-11-28T10:05:00Z"


ck.backend.on_inspect = _once
quiet(eng.claim_or_queue, "db")
attempt(quiet, ask, eng, reg, ["local"], got)
t3b = clk.clock()
quiet(eng.release_update, keys=["db"])
checks["one restart, then a full window without one: the cleanup runs, "
       "and the window started again at the restart"] = (
    settle(eng, got) and w.pruned == ["local"]
    and clk.clock() - t3b >= 40)

# A container gone after the update (it ran before): not clean.
eng, w, reg, cfg, clk = build(hosts=("local",))
got = []
ck = reg.get("local").checker


quiet(eng.claim_or_queue, "web")
attempt(quiet, ask, eng, reg, ["local"], got)
snapped(eng)                        # the list of what ran is taken
ck.backend.ctr.pop("web")           # gone before the gate lists anything
quiet(eng.release_update, keys=["web"])
done3c = settle(eng, got)
p3c = (got[0].replies[0].params if done3c and got and got[0].replies
       else {})
checks["a container that ran before the updates, is gone after them and "
       "that no update touched (a job removed by its --rm): the cleanup "
       "goes through"] = (
    done3c and w.pruned == ["local"]
    and [k for k, _h in flat(got)] != ["cleanup_gate_failed"])

# Gone, and an update touched it after the cleanup was queued: a recreate
# in progress, not a finished job.
eng, w, reg, cfg, clk = build(hosts=("local",))
got = []
ck = reg.get("local").checker
quiet(eng.claim_or_queue, "web")
attempt(quiet, ask, eng, reg, ["local"], got)
snapped(eng)
eng.mark_updating("web")
ck.backend.ctr.pop("web")
eng.clear_updating("web")
quiet(eng.release_update, keys=["web"])
done3c2 = settle(eng, got)
p3c2 = (got[0].replies[0].params if done3c2 and got and got[0].replies
        else {})
checks["a container gone that an update touched since the cleanup was "
       "queued: no cleanup, named 'not running'"] = (
    done3c2 and w.pruned == [] and en("cleanup_gate_down", name="`web`")
    in str(p3c2.get("containers", "")))

# Mid-recreate when the cleanup is queued: not in `ps`, but it ran
# before the updates — what updates then is watched too.
eng, w, reg, cfg, clk = build(hosts=("local",))
got = []
ck = reg.get("local").checker
quiet(eng.claim_or_queue, "web")
eng.mark_updating("web")
ck.backend.ctr.pop("web")               # renamed away, the new one not up
attempt(quiet, ask, eng, reg, ["local"], got)
snapped(eng)
eng.clear_updating("web")
quiet(eng.release_update, keys=["web"])
done3e = settle(eng, got)
p3e = (got[0].replies[0].params if done3e and got and got[0].replies
       else {})
checks["a container mid-update when the cleanup is queued (not in `ps`) "
       "is watched too: gone after it, no cleanup"] = (
    done3e and w.pruned == [] and en("cleanup_gate_down", name="`web`")
    in str(p3e.get("containers", "")))
eng, w, reg, cfg, clk = build(hosts=("local",))
got = []
ck = reg.get("local").checker
ck.backend.add("app", status="exited")  # not running when queued
quiet(eng.claim_or_queue, "db")
attempt(quiet, ask, eng, reg, ["local"], got)
snapped(eng)
eng.mark_updating("app")                # an update starts on it later
quiet(eng.release_update, keys=["db"])
done3f = settle(eng, got)
p3f = (got[0].replies[0].params if done3f and got and got[0].replies
       else {})
checks["…and so is one an update starts on after the cleanup was "
       "queued"] = (
    done3f and w.pruned == [] and en("cleanup_gate_down", name="`app`")
    in str(p3f.get("containers", "")))
eng.clear_updating("app")

# The gate's time follows HEALTHCHECK_MAX_STARTING when that is longer.
eng, w, reg, cfg, clk = build(hosts=("local",))
got = []
cfg.healthcheck_max_starting = 900
reg.get("local").checker.backend.add("web", health="unhealthy")
quiet(eng.claim_or_queue, "web")
attempt(quiet, ask, eng, reg, ["local"], got)
t3d = clk.clock()
quiet(eng.release_update, keys=["web"])
checks["with HEALTHCHECK_MAX_STARTING above 10 min the gate waits that "
       "long, as an update does"] = (
    settle(eng, got) and 900 <= clk.clock() - t3d < 920)

# ═════ 4. an update asked for while the cleanup waits goes first ═══════
eng, w, reg, cfg, clk = build()
got = []
quiet(eng.claim_or_queue, "web")
attempt(quiet, ask, eng, reg, ["local", "nas"], got)
_tap = {}


def _tap_once(c):
    if c.sleeps == 1 and not _tap:
        _tap["claim"] = attempt(quiet, eng.claim_or_queue, "nas/web")
        _tap["at"] = c.now


clk.on_sleep = _tap_once
quiet(eng.release_update, keys=["web"])
waited = gone(eng)
clk.on_sleep = None
_claim4 = _tap.get("claim", (False, None))
checks["an update asked for while the cleanup waits for its gate runs "
       "at once"] = (
    _claim4[0] and isinstance(_claim4[1], tuple) and _claim4[1][0] is True)
checks["…the cleanup steps aside: no prune while it runs, and it hears "
       "nothing yet"] = (waited and w.pruned == [] and got == []
                         and getattr(eng, "_queued_cleanup", None)
                         is not None)
t4 = clk.clock()
quiet(eng.release_update, keys=["nas/web"])
done4 = settle(eng, got)
checks["…once that update is done it waits again, a full window, then "
       "runs"] = (done4 and sorted(w.pruned) == ["local", "nas"]
                  and clk.clock() - t4 >= 30)

# ═════ 5. a second wish merges with the waiting one ════════════════════
eng, w, reg, cfg, clk = build()
tg1, tg2, dc = [], [], []
quiet(eng.claim_or_queue, "web")
okA, oA = attempt(quiet, ask, eng, reg, ["nas"], tg1, "telegram")
okB, oB = attempt(quiet, ask, eng, reg, ["local"], dc, "discord:1")
okC, oC = attempt(quiet, ask, eng, reg, ["local"], tg2, "telegram")
checks["a second and a third wish are answered 'queued' as well"] = (
    okA and okB and okC and keys_of(oB) == ["cleanup_queued"]
    and keys_of(oC) == ["cleanup_queued"])
quiet(eng.release_update, keys=["web"])
done5 = settle(eng, tg2) and settle(eng, dc)
checks["…they run as one cleanup: each host pruned once"] = (
    done5 and sorted(w.pruned) == ["local", "nas"])
checks["…each asker hears about the hosts it asked for, a chat that "
       "asked twice once, for both"] = (
    done5 and sorted(flat(tg2)) == [("pruned local", "local"),
                                    ("pruned nas", "nas")]
    and tg1 == [] and flat(dc) == [("pruned local", "local")])

# A cleanup waiting for its gate keeps a new one from running past it.
eng, w, reg, cfg, clk = build(hosts=("local",))
got, got2 = [], []
quiet(eng.claim_or_queue, "web")
attempt(quiet, ask, eng, reg, ["local"], got)
_mid = {}


def _ask_mid(c):
    if c.sleeps == 1 and not _mid:
        _mid["out"] = attempt(quiet, ask, eng, reg, ["local"], got2,
                              "web")


clk.on_sleep = _ask_mid
quiet(eng.release_update, keys=["web"])
done5b = settle(eng, got) and settle(eng, got2)
clk.on_sleep = None
_o = _mid.get("out", (False, None))
checks["a cleanup asked for while another waits for its gate does not "
       "run past the gate: it joins it"] = (
    _o[0] and keys_of(_o[1]) == ["cleanup_queued"] and done5b
    and w.pruned == ["local"])

# ═════ 6. a stop while it waits ════════════════════════════════════════
import selfupdate  # noqa: E402

eng, w, reg, cfg, clk = build()
got = []
quiet(eng.claim_or_queue, "web")
attempt(quiet, ask, eng, reg, ["local", "nas"], got)
selfupdate.stopping.set()
try:
    quiet(eng.release_update, keys=["web"])
    time.sleep(0.05)
    gone(eng)
finally:
    selfupdate.stopping.clear()
checks["Docksentry stopped while a cleanup waits behind an update: it "
       "does not run, and the asker is told why"] = (
    w.pruned == [] and [k for k, _h in flat(got)]
    == ["cleanup_queue_dropped_stopping"])
attempt(quiet, eng._update_lock.release)

# A stop during the gate itself.
eng, w, reg, cfg, clk = build()
got = []
quiet(eng.claim_or_queue, "web")
attempt(quiet, ask, eng, reg, ["local", "nas"], got)


def _stop_at_2(c):
    if c.sleeps == 2:
        selfupdate.stopping.set()


clk.on_sleep = _stop_at_2
try:
    quiet(eng.release_update, keys=["web"])
    done6 = settle(eng, got)
finally:
    selfupdate.stopping.clear()
    clk.on_sleep = None
checks["…a stop while it watches the containers ends it the same way"] = (
    done6 and w.pruned == [] and [k for k, _h in flat(got)]
    == ["cleanup_queue_dropped_stopping"])

# ═════ 7. a self-update while it waits ═════════════════════════════════
eng, w, reg, cfg, clk = build()
got = []
ctx = selfupdate.Context(eng, cfg, say=lambda text, skip=(): None)
eng.selfupdate_ctx = ctx
_real_run = selfupdate.run
_su = []


def _swap_run(ctx_, target=None, reply_to=None):
    # What `swap` does once the helper has started: the flag up, then
    # the queue named and dropped.
    _su.append(1)
    ctx_._swap_in_flight = True
    selfupdate._drop_queue(ctx_)


selfupdate.run = _swap_run
try:
    quiet(eng.claim_or_queue, "web")
    attempt(quiet, ask, eng, reg, ["local", "nas"], got)
    quiet(selfupdate.start, ctx)            # queues behind `web`
    queued_su = eng._queued_selfupdate is not None
    quiet(eng.release_update, keys=["web"],
          after=lambda: selfupdate.run_queued(ctx))
    time.sleep(0.05)
    gone(eng)
finally:
    selfupdate.run = _real_run
checks["a self-update that comes up while a cleanup waits: the cleanup "
       "does not run, and the asker is told Docksentry restarts"] = (
    queued_su and _su == [1] and w.pruned == []
    and [k for k, _h in flat(got)] == ["cleanup_queue_dropped_selfupdate"])
eng._swap_in_flight = False
attempt(quiet, eng._update_lock.release)

# A self-update queued while the cleanup could go: it is not passed.
eng, w, reg, cfg, clk = build(hosts=("local",))
got = []
quiet(eng.claim_or_queue, "web")
attempt(quiet, ask, eng, reg, ["local"], got)
eng._queued_selfupdate = (None,)
quiet(eng.release_update, keys=["web"])
time.sleep(0.05)
checks["…while a self-update is queued, the cleanup's gate does not "
       "start"] = (gone(eng) and clk.sleeps == 0 and w.pruned == []
                   and got == [])
eng._queued_selfupdate = None

# ═════ 8. a host that does not answer ══════════════════════════════════
eng, w, reg, cfg, clk = build()
got = []
reg.get("nas").checker.backend.dead = True
quiet(eng.claim_or_queue, "web")
attempt(quiet, ask, eng, reg, ["local", "nas"], got)
quiet(eng.release_update, keys=["web"])
done8 = settle(eng, got)
f8 = flat(got)
checks["a host that does not answer is left out: the others are cleaned "
       "once they run cleanly"] = (done8 and w.pruned == ["local"])
checks["…and the asker hears that host was not cleaned up"] = (
    done8 and ("cleanup_gate_host_skipped", "nas") in f8
    and ("pruned local", "local") in f8)

# A host that answered when the cleanup was queued and goes silent before
# the gate (F6, A32): its list of what ran is taken, so the gate asks its
# `inspect` — which must count as no answer, not as every container down.
eng, w, reg, cfg, clk = build()
got = []
quiet(eng.claim_or_queue, "web")
attempt(quiet, ask, eng, reg, ["local", "nas"], got)
snapped(eng)
_seen8b = dict(getattr(getattr(eng, "_queued_cleanup", None), "seen",
                       {}) or {})
reg.get("nas").checker.backend.dead = True
t8b = clk.clock()
quiet(eng.release_update, keys=["web"])
done8b = settle(eng, got)
f8b = flat(got)
checks["a host that answered at the queue and not at the gate is left out, "
       "the others are cleaned"] = (
    done8b and bool(_seen8b.get("nas")) and w.pruned == ["local"]
    and ("cleanup_gate_host_skipped", "nas") in f8b)
checks["…within the stability window, not after the gate's 10 minutes"] = (
    done8b and clk.clock() - t8b < 60)

# What a host showed before a gap is no evidence for after it (A33): two
# looks without an answer, then healthy again — it needs a fresh 30 s.
eng, w, reg, cfg, clk = build()
got = []
_nasb = reg.get("nas").checker.backend
quiet(eng.claim_or_queue, "web")
attempt(quiet, ask, eng, reg, ["local", "nas"], got)
snapped(eng)


def _gap(c, _b=_nasb):
    _b.dead = c.sleeps in (1, 2)


clk.on_sleep = _gap
t8c = clk.clock()
quiet(eng.release_update, keys=["web"])
done8c = settle(eng, got)
clk.on_sleep = None
checks["a host that missed two looks needs a fresh 30 s after it answers "
       "again"] = (done8c and clk.clock() - t8c >= 60
                   and sorted(w.pruned) == ["local", "nas"])

# ═════ 9. the scheduled cleanup after automatic updates queues too ═════
eng, w, reg, cfg, clk = build(hosts=("local",))
import scheduler as _sched  # noqa: E402
_told = []
_bot = types.SimpleNamespace(
    engine=eng, enabled=True, notifier=None, broadcast=None,
    t=lambda k, **kw: en(k, **kw),
    send_message=lambda text, **kw: _told.append(text),
    cleanup_guarded=lambda c: (lambda r: (r[0], en(r[1]) if r[0] is None
                                          else r[1]))(
        eng.cleanup_guarded(c)))
_s = object.__new__(_sched.Scheduler)
_s.bot = _bot
_s.checker = reg.get("local").checker
_s.config = cfg
quiet(eng.claim_or_queue, "web")
ok9, _r9 = attempt(quiet, getattr(_s, "_auto_cleanup", None))
checks["the cleanup after automatic updates, met by a running update, "
       "is queued instead of skipped"] = (
    ok9 and w.pruned == [] and getattr(eng, "_queued_cleanup", None)
    is not None)
quiet(eng.release_update, keys=["web"])
wait_for(eng, lambda: w.pruned)
checks["…and runs after it, telling Telegram what it freed"] = (
    ok9 and w.pruned == ["local"] and _told == ["pruned local"])

# ═════ 10. queued when nothing goes before it any more ═════════════════
# The last release can come between the walk's "busy" and the entry:
# queued then, it starts by itself instead of waiting for a release.
eng, w, reg, cfg, clk = build(hosts=("local",))
got = []
okq, rq = attempt(quiet, getattr(eng, "queue_cleanup", None),
                  [reg.get("local")], checker_for=lambda h: h.checker,
                  deliver=got.append, channel="telegram")
checks["a cleanup queued with nothing running starts its gate by itself"] = (
    okq and settle(eng, got) and w.pruned == ["local"])

# ═════ 11. a wish while the queued cleanup prunes, or tells, runs after ══
# The gate's own release kicks the queue while its thread still runs:
# until the review of C1 that kick saw a gate alive and did nothing, the
# thread then ended, and the new wish waited for a kick that never came
# — "queued", then silence, and every later cleanup answered busy with
# nothing running at all.
eng, w, reg, cfg, clk = build(hosts=("local",))
got, got2 = [], []
_ck11 = reg.get("local").checker
_orig11 = _ck11.cleanup_images
_mid11, _at11 = {}, []


def _ask_in_prune():
    _at11.append(clk.clock())
    if "out" not in _mid11:
        _mid11["out"] = attempt(quiet, ask, eng, reg, ["local"], got2,
                                "web")
    return _orig11()


_ck11.cleanup_images = _ask_in_prune
quiet(eng.claim_or_queue, "web")
attempt(quiet, ask, eng, reg, ["local"], got)
quiet(eng.release_update, keys=["web"])
done11 = settle(eng, got) and settle(eng, got2)
_o11 = _mid11.get("out", (False, None))
checks["a cleanup asked for while the queued one prunes is answered "
       "'queued'"] = (_o11[0] and keys_of(_o11[1]) == ["cleanup_queued"])
checks["…and runs after it by itself, with a window of its own"] = (
    done11 and w.pruned == ["local", "local"]
    and flat(got2) == [("pruned local", "local")]
    and len(_at11) == 2 and _at11[1] - _at11[0] >= 30)
_left11 = gone(eng) and getattr(eng, "_queued_cleanup", None) is None
_now11 = attempt(quiet, eng.cleanup_guarded, _ck11)
checks["…and nothing is left waiting: a cleanup with nothing running "
       "runs at once"] = (
    _left11 and _now11[0] and _now11[1][0] is True)


class _AskOnFirst(list):
    """A deliver during which an update runs and a cleanup is asked for
    behind it: both on the gate's own thread, while it tells its result,
    so the update's release kicks a gate that is still alive."""

    def append(self, o):
        super().append(o)
        if len(self) == 1:
            ok = attempt(quiet, eng.claim_or_queue, "web")
            _mid11b["out"] = attempt(quiet, ask, eng, reg, ["local"],
                                     got2, "web")
            if ok[0] and ok[1][0] is True:
                quiet(eng.release_update, keys=["web"])


eng, w, reg, cfg, clk = build(hosts=("local",))
got, got2, _mid11b = _AskOnFirst(), [], {}
quiet(eng.claim_or_queue, "web")
attempt(quiet, ask, eng, reg, ["local"], got)
quiet(eng.release_update, keys=["web"])
done11b = settle(eng, got) and settle(eng, got2)
_o11b = _mid11b.get("out", (False, None))
checks["a cleanup queued behind an update while the queued one tells "
       "its result runs after both by itself"] = (
    _o11b[0] and keys_of(_o11b[1]) == ["cleanup_queued"] and done11b
    and w.pruned == ["local", "local"]
    and flat(got2) == [("pruned local", "local")])

# ═════ 12. an update that comes and goes inside one look ═══════════════
# The gate looks at the hosts one after the other, and a host that hangs
# costs up to a minute (inspect and ps, 30 s each). An update on a host
# already looked at can start and finish in that time: the gate then
# found the lock free, saw nothing of it, and pruned right after — the
# rollback image of the container just updated with it.
eng, w, reg, cfg, clk = build()
got = []
_nas12 = reg.get("nas").checker.backend
_loc12 = reg.get("local").checker.backend
_ck12 = reg.get("local").checker
_orig12 = _ck12.cleanup_images
_log12, _at12 = [], []


def _update_local_web():
    ok = quiet(eng.claim_or_queue, "web")[0]
    eng.mark_updating("web")
    _loc12.ctr["web"]["started"] = "2026-11-28T11:00:00Z"
    _log12.append((ok, clk.clock()))
    eng.clear_updating("web")
    quiet(eng.release_update, keys=["web"])


def _nas_slow(b):
    # Past the window already: this look would have been the green one.
    if clk.sleeps >= 3 and not _log12:
        t = threading.Thread(target=_update_local_web)
        t.start()
        t.join()


def _prune12():
    _at12.append(clk.clock())
    return _orig12()


_nas12.on_inspect = _nas_slow
_ck12.cleanup_images = _prune12
quiet(eng.claim_or_queue, "nas/db")
attempt(quiet, ask, eng, reg, ["local", "nas"], got)
quiet(eng.release_update, keys=["nas/db"])
done12 = settle(eng, got)
checks["an update that starts and ends while the gate looks at another "
       "host ran"] = (len(_log12) == 1 and _log12[0][0] is True)
checks["…and the gate does not prune right after it: it starts over, a "
       "full window"] = (
    done12 and len(_log12) == 1 and len(_at12) == 1
    and _at12[0] - _log12[0][1] >= 30
    and sorted(w.pruned) == ["local", "nas"])

# ═════ 13. a gate whose own look keeps failing ═════════════════════════
eng, w, reg, cfg, clk = build(hosts=("local",))
got = []
_okcq, _cq = attempt(__import__, "cleanup_queue")
quiet(eng.claim_or_queue, "web")
attempt(quiet, ask, eng, reg, ["local"], got)
if _okcq:
    _real_poll = _cq._poll

    def _broken_poll(*a, **kw):
        raise RuntimeError("inspect output unreadable")

    _cq._poll = _broken_poll
try:
    # Quiet: the gate logs each failed look, sixty of them.
    with contextlib.redirect_stdout(io.StringIO()):
        eng.release_update(keys=["web"])
        done13 = settle(eng, got)
finally:
    if _okcq:
        _cq._poll = _real_poll
_r13 = [r for o in got for r in getattr(o, "replies", ())]
# My decision of 28.11. (C1 Nachtrag): not the bare error, but that the
# containers' state could not be read, and on which host.
checks["a gate whose every look fails prunes nothing and says the state "
       "could not be read, with the host, instead of naming no "
       "container"] = (
    done13 and w.pruned == [] and len(_r13) == 1
    and _r13[0].key == "cleanup_gate_unread"
    and _r13[0].params.get("hosts") == "`local`"
    and "could not be read" in en(_r13[0].key, **_r13[0].params))

# One host whose look breaks, the other clean: the broken one is named,
# and nothing is pruned — a look that broke is not "did not answer".
eng, w, reg, cfg, clk = build()
got = []
_nas13 = reg.get("nas").checker.backend
_inspect13 = _nas13.inspect
_nas13.inspect = lambda refs, **kw: types.SimpleNamespace(
    returncode=0, stdout=123, stderr="")     # output no line split reads
quiet(eng.claim_or_queue, "web")
attempt(quiet, ask, eng, reg, ["local", "nas"], got)
with contextlib.redirect_stdout(io.StringIO()):
    eng.release_update(keys=["web"])
    done13b = settle(eng, got)
_nas13.inspect = _inspect13
_r13b = [r for o in got for r in getattr(o, "replies", ())]
checks["a host whose look breaks keeps the queued cleanup from running "
       "and is the host the message names"] = (
    done13b and w.pruned == [] and len(_r13b) == 1
    and _r13b[0].key == "cleanup_gate_unread"
    and _r13b[0].params.get("hosts") == "`nas`")

# Clean right at the end of its time, but an update claims first: that
# is not a failed gate. It used to say "not every container runs
# cleanly — ." with nothing named; now the update goes first and the
# gate starts again after it.
eng, w, reg, cfg, clk = build(hosts=("local",))
got = []
_b13c = reg.get("local").checker.backend
_b13c.add("web", health="starting")
_took13c = []


def _late_healthy(b):
    if clk.clock() >= 570:
        b.ctr["web"]["health"] = "healthy"
    if clk.clock() >= 600 and not _took13c:
        _took13c.append(quiet(eng.claim_update))


_b13c.on_inspect = _late_healthy
quiet(eng.claim_or_queue, "web")
attempt(quiet, ask, eng, reg, ["local"], got)
quiet(eng.release_update, keys=["web"])
gone(eng)
_said13c = list(got)
_still13c = getattr(eng, "_queued_cleanup", None) is not None
if _took13c and _took13c[0]:
    quiet(eng.release_update)
done13c = settle(eng, got)
checks["a gate that is clean at its very end but loses the claim to an "
       "update says nothing, and runs after that update"] = (
    _took13c == [True] and _said13c == [] and _still13c and done13c
    and w.pruned == ["local"])

# The same, but the update is quick: it recreates `web` and gives the
# lock back before the gate's next look. Its release found the gate
# alive and left it, and the gate, at its end, failed with "`web`
# restarted" — the update's own restart (C1 review 4, on 77fe105). A
# claim between two looks starts the gate over, a full window.
eng, w, reg, cfg, clk = build(hosts=("local",))
got = []
_b13d = reg.get("local").checker.backend
_b13d.add("web", health="starting")
_took13d = []


def _late_healthy_d(b):
    if clk.clock() >= 570:
        b.ctr["web"]["health"] = "healthy"
    if clk.clock() >= 600 and not _took13d:
        _took13d.append(quiet(eng.claim_update, keys=["web"]))


def _quick_update(c):
    if _took13d == [True]:
        _b13d.ctr["web"]["started"] = "2026-11-28T10:20:00Z"
        quiet(eng.release_update, keys=["web"])
        _took13d.append("released")


_b13d.on_inspect = _late_healthy_d
clk.on_sleep = _quick_update
quiet(eng.claim_or_queue, "web")
attempt(quiet, ask, eng, reg, ["local"], got)
quiet(eng.release_update, keys=["web"])
done13d = settle(eng, got)
checks["a quick update at the gate's very end, done before its next "
       "look, starts the gate over instead of failing it"] = (
    _took13d == [True, "released"] and done13d and w.pruned == ["local"]
    and [k for k, _h in flat(got)] == ["pruned local"])

# ═════ 14. lock releases that go around release_update ═════════════════
# Second review of C1: two ways the lock comes free without
# `release_update`, and so without its kick. The entry stayed, and every
# later cleanup answered busy with nothing running at all.

# A direct /selfupdate hands its lock back by hand. One that finds
# nothing new leaves a /cleanup asked for meanwhile to that hand-back.
eng, w, reg, cfg, clk = build()
got = []
ctx = selfupdate.Context(eng, cfg, say=lambda text, skip=(): None)
eng.selfupdate_ctx = ctx
_mid14 = {}


def _uptodate_run(ctx_, target=None, reply_to=None):
    _mid14["out"] = attempt(quiet, ask, eng, reg, ["local", "nas"], got)


selfupdate.run = _uptodate_run
try:
    quiet(selfupdate.start, ctx)
    done14 = settle(eng, got)
finally:
    selfupdate.run = _real_run
_ok14, _o14 = _mid14.get("out", (False, None))
checks["a cleanup asked for during a self-update that finds nothing new "
       "runs once that self-update gives the lock back"] = (
    _ok14 and keys_of(_o14) == ["cleanup_queued"] and done14
    and sorted(w.pruned) == ["local", "nas"]
    and getattr(eng, "_queued_cleanup", "missing") is None)

# The drainer drops a failed head's group-mates and returns without a
# release of its own: the last release came while they were still queued.
eng, w, reg, cfg, clk = build(hosts=("local",))
got = []
quiet(eng.claim_or_queue, "web")
quiet(eng.claim_or_queue, "db")             # queued behind `web`
attempt(quiet, ask, eng, reg, ["local"], got)
snapped(eng)
_said14 = []
quiet(eng.release_update, kick=False, keys=["web"])
time.sleep(0.05)
_early14 = bool(w.pruned)
quiet(eng.drain_queue, lambda k: None, group_of=lambda k: "grp",
      say=lambda k, p=None: _said14.append(k), last_group="grp",
      host="local")
done14b = settle(eng, got)
checks["a cleanup queued behind a group the drain drops after a failure "
       "runs once the queue is empty"] = (
    not _early14 and _said14 == ["update_queue_skipped_group"]
    and done14b and w.pruned == ["local"]
    and getattr(eng, "_queued_cleanup", "missing") is None)

# Whatever else strands it: the sweeps (poll loop, scheduler tick) pick
# a waiting cleanup up as they pick up a stranded update.
eng, w, reg, cfg, clk = build(hosts=("local",))
got = []
quiet(eng.claim_or_queue, "web")
attempt(quiet, ask, eng, reg, ["local"], got)
snapped(eng)
eng._update_lock.release_hosts(["local"])   # around release_update
time.sleep(0.05)
_early14c = bool(w.pruned)
quiet(eng.sweep_queue, eng.kick_drain)
done14c = settle(eng, got)
checks["a sweep starts a waiting cleanup that no release kicked"] = (
    not _early14c and done14c and w.pruned == ["local"])

# ═════ 15. the scheduled cleanup tells when it does not run ════════════
# My decision of 28.11. names the scheduled cleanup among the paths and
# wants a message naming what is not clean. Telegram and the plugins
# heard only what it freed; a failed gate went to the log.
eng, w, reg, cfg, clk = build(hosts=("local",))
reg.get("local").checker.backend.add("web", health="unhealthy")
_told15, _plug15 = [], []
_bot15 = types.SimpleNamespace(
    engine=eng, enabled=True, broadcast=None,
    notifier=types.SimpleNamespace(has_channels=lambda: True,
                                   send_message=_plug15.append),
    t=lambda k, **kw: en(k, **kw),
    send_message=lambda text, **kw: _told15.append(text),
    cleanup_guarded=lambda c: (lambda r: (r[0], en(r[1]) if r[0] is None
                                          else r[1]))(
        eng.cleanup_guarded(c)))
_s15 = object.__new__(_sched.Scheduler)
_s15.bot = _bot15
_s15.checker = reg.get("local").checker
_s15.config = cfg
quiet(eng.claim_or_queue, "web")
attempt(quiet, getattr(_s15, "_auto_cleanup", None))
quiet(eng.release_update, keys=["web"])
wait_for(eng, lambda: _told15)
checks["the queued automatic cleanup whose gate fails tells Telegram "
       "which container is not clean"] = (
    w.pruned == [] and len(_told15) == 1 and "`web`" in _told15[0]
    and _told15[0].startswith(en("cleanup_gate_failed", containers="")[:12]))
checks["…and the plugins, with the automatic run's prefix"] = (
    len(_plug15) == 1 and "`web`" in _plug15[0]
    and _plug15[0] == en("cleanup_auto_prefix", message=_told15[0]
                         if _told15 else ""))

# ═════ 16. a scheduled pass is not cut in two by a queued cleanup ══════
# Third review of C1, measured with its probe on e447323: a /cleanup
# asked for during the first host's batch of a scheduled pass was
# queued, the batch's release started the gate, the gate pruned in the
# gap before the next host's batch, and that batch failed its claim —
# "Auto-update skipped" until the next cron match. The pass holds the
# drainer for exactly that gap (`hold_drain`); the cleanup waits for
# the hold as well.
eng, w, reg, cfg, clk = build()
got = []
_gap16 = []
_ci16 = reg.get("local").checker.cleanup_images


def _batch_mid_prune():
    # Host nas's batch, coming while a prune holds the lock in the gap.
    if getattr(eng, "_drain_holds", 0):
        ok = quiet(eng.claim_update)
        _gap16.append(ok)
        if ok:
            quiet(eng.release_update)
    return _ci16()


reg.get("local").checker.cleanup_images = _batch_mid_prune
eng.hold_drain()                            # the pass (`_hold_queue`)
quiet(eng.claim_update)                     # host local's batch
_o16 = attempt(quiet, ask, eng, reg, ["local", "nas"], got)
snapped(eng)
quiet(eng.release_update)                   # host local's batch done
gone(eng)
_mid16 = list(w.pruned)
_claim16 = quiet(eng.claim_update)          # host nas's batch
if _claim16:
    quiet(eng.release_update)
gone(eng)
_mid16b = list(w.pruned)
checks["a cleanup queued during a scheduled pass does not prune between "
       "two hosts' batches"] = (
    _o16[0] and keys_of(_o16[1]) == ["cleanup_queued"]
    and _mid16 == [] and _mid16b == [])
checks["…so the next host's batch gets its claim"] = (
    # `_gap16` is empty when the hold works: the prune never runs in the
    # gap, so `_batch_mid_prune` is never asked to claim. `all(_gap16)`
    # said the same by being true of nothing (measured empty, 974813e);
    # an empty list is what is meant, and any entry is a prune in the gap.
    _claim16 is True and _gap16 == [])
quiet(eng.let_drain_go)                     # the pass ends
done16 = settle(eng, got)
checks["…and the end of the pass starts it"] = (
    done16 and sorted(w.pruned) == ["local", "nas"]
    and getattr(eng, "_queued_cleanup", "missing") is None)

# The scheduler's own end of a pass. The pass runs on a worker thread
# since beta.4 and the hold is the pass's: its end lets it go
# (`_let_queue_go`, in `_run_pass`'s way out), and the cleanup runs from
# there. `_after_tick` comes round every 30 s beside the pass and sweeps;
# it leaves the hold alone, so the cleanup does not prune in the gap
# between two hosts. Until then `_after_tick` was the end of the pass
# and let the hold go.
eng, w, reg, cfg, clk = build(hosts=("local",))
got = []
_s16 = object.__new__(_sched.Scheduler)
_s16.engine = eng
_s16.bot = types.SimpleNamespace(engine=eng)
_s16.config = cfg
quiet(_s16._hold_queue)
quiet(eng.claim_update)
attempt(quiet, ask, eng, reg, ["local"], got)
snapped(eng)
quiet(eng.release_update)
gone(eng)
_mid16c = list(w.pruned)
quiet(_s16._after_tick)                     # the loop's round, mid-pass
gone(eng)
_mid16d = (list(w.pruned), getattr(eng, "_drain_holds", None))
quiet(_s16._let_queue_go)                   # the pass ends
done16c = settle(eng, got)
checks["a cleanup queued during a scheduled pass runs once the pass lets "
       "its hold go"] = (
    _mid16c == [] and done16c and w.pruned == ["local"])
checks["…and the loop's _after_tick beside the pass neither ends the hold "
       "nor starts the cleanup"] = (_mid16d == ([], 1))

# The pass begins during the gate's last look, clean and at the end of
# its window: `blocked` at the top of that turn saw no hold yet. The gate
# claimed and pruned in the middle of the pass (C1 review 4, measured on
# 77fe105: pruned with one hold, and the batch's claim refused).
eng, w, reg, cfg, clk = build()
got = []
_held16e = []


def _pass_begins(b):
    if clk.clock() >= 30 and not _held16e:
        eng.hold_drain()
        _held16e.append(clk.clock())


reg.get("local").checker.backend.on_inspect = _pass_begins
_ci16e = reg.get("local").checker.cleanup_images
_during16e = []


def _prune16e():
    _during16e.append(getattr(eng, "_drain_holds", 0))
    return _ci16e()


reg.get("local").checker.cleanup_images = _prune16e
quiet(eng.claim_or_queue, "web")
attempt(quiet, ask, eng, reg, ["local", "nas"], got)
quiet(eng.release_update, keys=["web"])
wait_for(eng, lambda: bool(w.pruned) or bool(_held16e))
gone(eng)
_mid16e = list(w.pruned)
_still16e = getattr(eng, "_queued_cleanup", None) is not None
quiet(eng.let_drain_go)
done16e = settle(eng, got)
checks["a pass that begins during the gate's last look keeps the gate "
       "from pruning, and its end runs it"] = (
    _held16e == [30.0] and _mid16e == [] and _still16e and done16e
    and sorted(w.pruned) == ["local", "nas"] and _during16e == [0])

# A /cleanup asked for directly in that gap, with nothing queued, prunes
# at once — as in 2.x, and the next batch can lose its claim to it. The
# hold lets it through because the pass's own cleanups go the same way
# (`cleanup_guarded`). Pinned as measured; whether the hold should hold
# it too is open (C1 review 4).
eng, w, reg, cfg, clk = build()
got = []
eng.hold_drain()
quiet(eng.claim_update)
quiet(eng.release_update)                   # host local's batch done
_o16f = attempt(quiet, ask, eng, reg, ["local", "nas"], got)
quiet(eng.let_drain_go)
checks["a cleanup asked for directly between two hosts' batches still "
       "prunes at once, as in 2.x"] = (
    _o16f[0] and keys_of(_o16f[1]) == ["pruned local", "pruned nas"]
    and sorted(w.pruned) == ["local", "nas"])

# ═════ 17. a prune that itself fails stays in the log, as in 2.x ═══════
# My decision of 28.11.: the scheduled cleanup reports a gate that
# fails or an entry dropped, but a prune that breaks goes to the log
# only, as the automatic cleanup's error always did ("Auto cleanup
# error").


def _sched_bot(eng):
    told, plug = [], []
    bot = types.SimpleNamespace(
        engine=eng, enabled=True,
        notifier=types.SimpleNamespace(has_channels=lambda: True,
                                       send_message=plug.append),
        t=lambda k, **kw: en(k, **kw),
        send_message=lambda text, **kw: told.append(text),
        cleanup_guarded=lambda c: (lambda r: (r[0], en(r[1])
                                              if r[0] is None
                                              else r[1]))(
            eng.cleanup_guarded(c)))
    bot.broadcast = None
    s = object.__new__(_sched.Scheduler)
    s.bot = bot
    s.checker = reg.get("local").checker
    s.config = cfg
    return s, told, plug


def _wait_gone(eng, flag):
    wait_for(eng, flag)


eng, w, reg, cfg, clk = build(hosts=("local",))
_s17, _told17, _plug17 = _sched_bot(eng)


def _prune_breaks():
    with w.lock:
        w.pruned.append("broke")
    raise RuntimeError("no space left on device")


reg.get("local").checker.cleanup_images = _prune_breaks
quiet(eng.claim_or_queue, "web")
attempt(quiet, getattr(_s17, "_auto_cleanup", None))
_log17 = io.StringIO()
with contextlib.redirect_stdout(_log17):
    eng.release_update(keys=["web"])
    _wait_gone(eng, lambda: w.pruned)
    time.sleep(0.05)
checks["the queued automatic cleanup whose prune breaks tells neither "
       "Telegram nor the plugins"] = (
    w.pruned == ["broke"] and _told17 == [] and _plug17 == [])
checks["…and says it in the log"] = (
    "no space left on device" in _log17.getvalue()
    and "Auto cleanup" in _log17.getvalue())

# The same for the walk itself breaking inside the gate (`cleanup_error`
# from the gate, no host).
eng, w, reg, cfg, clk = build(hosts=("local",))
_s17b, _told17b, _plug17b = _sched_bot(eng)
import container_flags as _cf  # noqa: E402
_real_cf_cleanup = _cf.cleanup
quiet(eng.claim_or_queue, "web")
attempt(quiet, getattr(_s17b, "_auto_cleanup", None))
_hit17b = []


def _walk_breaks(*a, **kw):
    _hit17b.append(1)
    raise RuntimeError("walk broke")


_cf.cleanup = _walk_breaks
_log17b = io.StringIO()
try:
    with contextlib.redirect_stdout(_log17b):
        eng.release_update(keys=["web"])
        _wait_gone(eng, lambda: _hit17b)
        time.sleep(0.05)
finally:
    _cf.cleanup = _real_cf_cleanup
checks["…nor when the gate's own prune walk breaks"] = (
    _hit17b == [1] and _told17b == [] and _plug17b == []
    and "walk broke" in _log17b.getvalue())

# ═════ 18. the scheduled cleanup reports a dropped entry ═══════════════
eng, w, reg, cfg, clk = build(hosts=("local",))
_s18, _told18, _plug18 = _sched_bot(eng)
quiet(eng.claim_or_queue, "web")
attempt(quiet, getattr(_s18, "_auto_cleanup", None))
selfupdate.stopping.set()
try:
    quiet(eng.release_update, keys=["web"])
    _wait_gone(eng, lambda: _told18)
finally:
    selfupdate.stopping.clear()
checks["the queued automatic cleanup dropped by a stop tells Telegram "
       "and the plugins"] = (
    w.pruned == []
    and _told18 == [en("cleanup_queue_dropped_stopping")]
    and _plug18 == [en("cleanup_auto_prefix",
                       message=en("cleanup_queue_dropped_stopping"))])

# ═════ 19. the disk-warning cleanup queues as well ═════════════════════
# C1 left it skipping, on the reading that the disk check fires again a
# few minutes later. It does not: the warning, and the cleanup behind
# it, are held back for 23 hours (`_disk_warned_at` and the state file),
# so a skipped one waited a day. Measured here on the old code: skipped,
# and a second check right after neither warns nor cleans.


class _Announce:
    def __init__(self):
        self.said = []

    def announce(self, text, **kw):
        self.said.append(text)


def _disk_sched(eng, ck):
    s, told, plug = _sched_bot(eng)
    s.bot.broadcast = _Announce()
    s.checker = ck
    s._disk_warned_at = None
    s.config = types.SimpleNamespace(disk_warn_auto_cleanup=True,
                                     healthcheck_max_starting=0)
    ck.check_disk_usage = lambda: ("warn", 93, 1.5)
    ck.reclaimable_bytes = lambda: 0
    return s


eng, w, reg, cfg, clk = build(hosts=("local",))
_ck19 = reg.get("local").checker
_s19 = _disk_sched(eng, _ck19)
quiet(eng.claim_or_queue, "web")
_ok19 = attempt(quiet, _s19._check_disk_space)
_early19 = list(w.pruned)
quiet(eng.release_update, keys=["web"])
_wait_gone(eng, lambda: w.pruned)
quiet(_s19._check_disk_space)               # the next disk check
gone(eng)
_said19 = _s19.bot.broadcast.said
checks["the disk-warning cleanup met by a running update is queued and "
       "runs after it"] = (
    _ok19[0] and _early19 == [] and w.pruned == ["local"])
checks["…and announces what it freed with the low-disk prefix"] = (
    en("cleanup_disk_prefix", message="pruned local") in _said19)

eng, w, reg, cfg, clk = build(hosts=("local",))
_ck19b = reg.get("local").checker
_ck19b.backend.add("web", health="unhealthy")
_s19b = _disk_sched(eng, _ck19b)
quiet(eng.claim_or_queue, "web")
attempt(quiet, _s19b._check_disk_space)
quiet(eng.release_update, keys=["web"])
_wait_gone(eng, lambda: len(_s19b.bot.broadcast.said) > 1)
_said19b = _s19b.bot.broadcast.said
checks["…and a gate that fails is announced with the container"] = (
    w.pruned == [] and len(_said19b) == 2
    and "`web`" in _said19b[1]
    and _said19b[1].startswith(en("cleanup_disk_prefix", message="")))

eng, w, reg, cfg, clk = build(hosts=("local",))
_ck19c = reg.get("local").checker
_s19c = _disk_sched(eng, _ck19c)


def _disk_prune_breaks():
    with w.lock:
        w.pruned.append("broke")
    raise RuntimeError("read-only file system")


_ck19c.cleanup_images = _disk_prune_breaks
quiet(eng.claim_or_queue, "web")
attempt(quiet, _s19c._check_disk_space)
_log19c = io.StringIO()
with contextlib.redirect_stdout(_log19c):
    eng.release_update(keys=["web"])
    _wait_gone(eng, lambda: w.pruned)
    time.sleep(0.05)
checks["…and one whose prune breaks stays in the log, as in 2.x"] = (
    w.pruned == ["broke"] and len(_s19c.bot.broadcast.said) == 1
    and "read-only file system" in _log19c.getvalue())

# ═════ 20. a hold ended by another thread than the one that took it ═════
# The pass takes the hold on one thread and the end of the pass can come
# on another (the deferred check after a restart walks the hosts on a
# thread of its own). Then the oldest holder goes, not nobody: left in the
# list it would make `_cleanup_must_wait` think that thread still holds
# the drain for ever. Nothing held `holders.pop(0)` before (found by
# mutation in the beta.3 audit: every other check stayed green).
eng, w, reg, cfg, clk = build()
_ids20 = []
_stay20 = threading.Event()
_took20 = threading.Semaphore(0)


def _take20():
    eng.hold_drain()
    _ids20.append(threading.get_ident())
    _took20.release()
    _stay20.wait(30)        # alive: a finished thread's id is handed out again


_th20 = [threading.Thread(target=_take20) for _ in range(2)]
for _t in _th20:
    _t.start()
    _took20.acquire(timeout=30)
quiet(eng.let_drain_go)                 # this thread took none
checks["a hold ended on another thread drops the oldest holder, not none"] = (
    len(set(_ids20)) == 2 and eng._drain_holds == 1
    and eng._drain_holders == [_ids20[1]])
quiet(eng.let_drain_go)
checks["…and the last end leaves no holder"] = (
    eng._drain_holds == 0 and eng._drain_holders == [])
_stay20.set()
for _t in _th20:
    _t.join()

# ═════ 21. a scheduled pass that begins inside a prune waits for it ═════
# The pass's hold keeps a prune from starting; one that already holds
# the lock is not stopped by it. Measured before beta.4 with the gate's
# prune stood still: the pass that began then lost the batch of both of
# its hosts ("Auto-update skipped"), until the next cron match. Now the
# batch is put back, the walk tries it once more after its last host,
# and that try waits for a prune: 180 s for the whole pass, the limit
# one `docker image prune` has, counted in what the engine's sleep was
# asked for. The real `Scheduler._walk_hosts` under the pass's hold,
# the real `handle_autoupdates` on a stand-in bot, the real gate and
# `cleanup_guarded`; stood in are the hosts' checks, the batch's own
# work and the sleeps.
import json as _json  # noqa: E402
from telegram_bot import TelegramBot as _TB  # noqa: E402

SKIP21 = ("Auto-update skipped: another update flow is running "
          "(will retry next tick)")


class _Ck21:
    """What the walk checks one host with: one update, on auto."""

    def __init__(self, name, ev):
        self.name, self.ev = name, ev

    def check_all(self):
        self.ev.append(("check", self.name))
        return [{"name": "web", "image": "nginx:1", "host": self.name}]

    def get_container_labels(self, name):
        return {}

    def label_bool(self, labels, key):
        return None


def _world21():
    """`build()` with a scheduler on it whose pass auto-updates `web` on
    both hosts, a prune of `local` that stands still until `leave`, and
    the engine's sleep written down."""
    eng, w, reg, cfg, clk = build()
    cfg.auto_update_all = True
    x = types.SimpleNamespace(eng=eng, w=w, reg=reg, cfg=cfg, clk=clk,
                              ev=[], slept=[], got=[],
                              entered=threading.Event(),
                              leave=threading.Event(), on_sleep=None)
    real = reg.get("local").checker.cleanup_images

    def stands_still():
        x.entered.set()
        x.leave.wait(30)
        return real()
    reg.get("local").checker.cleanup_images = stands_still

    def sleep(sec):
        x.slept.append(sec)
        if x.on_sleep is not None:
            x.on_sleep(x)
    eng._sleep = sleep

    bot = types.SimpleNamespace(
        config=cfg, engine=eng, enabled=True, notifier=None,
        store=types.SimpleNamespace(get_autoupdate=lambda: set(),
                                    get_update_windows=lambda: {}),
        t=lambda k, **kw: en(k, **kw),
        _run_queued_selfupdate=lambda: None,
        send_message=lambda text, **k: None,
        announce=lambda text, **k: None,
        _display_name=lambda u: f"`{u['name']}`",
        notify_updates=lambda upd, **k: None,
        _policy_decision=lambda u, c: None,
        _age_decision=lambda u, c: None)

    def batch(items, checker, *, auto, **_k):
        with w.lock:
            x.ev.append(("batch", items[0]["host"], tuple(w.pruned)))
        return ([f"ok {u['name']}" for u in items], len(items), [])
    bot._process_update_batch = batch
    bot.handle_autoupdates = lambda updates, checker, **kw: (
        _TB.handle_autoupdates(bot, updates, checker, **kw))
    sch = object.__new__(_sched.Scheduler)
    sch.bot, sch.config, sch.engine = bot, cfg, eng
    cks = [(_Ck21(h, x.ev), h) for h in ("local", "nas")]
    sch._checkers = lambda: list(cks)
    x.s = sch
    with open(cfg.pending_file, "w", encoding="utf-8") as f:
        _json.dump([{"name": "web", "image": "nginx:1", "host": h}
                    for h in ("local", "nas")], f)
    return x


def _gate_prunes21(x):
    """The queued cleanup's gate reaches its prune and stands in it."""
    quiet(x.eng.claim_or_queue, "web")
    attempt(quiet, ask, x.eng, x.reg, ["local", "nas"], x.got)
    quiet(x.eng.release_update, keys=["web"])
    return x.entered.wait(10)


def _pass21(x):
    """One pass: the hold, the walk, the hold's end. Returns what the
    walk counted, the log's "skipped" lines and the batches."""
    log = io.StringIO()
    with contextlib.redirect_stdout(log):
        x.s._hold_queue()
        try:
            n = attempt(x.s._walk_hosts, lambda c, _n: c.check_all(),
                        what="Scheduled check", scheduled=True)
        finally:
            x.s._let_queue_go()
    said = [ln for ln in log.getvalue().splitlines()
            if ln.startswith("Auto-update skipped")]
    return n, said, [e for e in x.ev if e[0] == "batch"]


def _free21(eng, timeout=10.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end and eng.update_claimed:
        time.sleep(0.005)
    return not eng.update_claimed


def _prune_ends21(x):
    # At the pass's first look: the prune comes to its end meanwhile.
    if len(x.slept) == 1:
        x.leave.set()
        _free21(x.eng)


# The gate's prune holds the lock when the pass begins, and ends while
# the pass waits.
x = _world21()
_in21 = _gate_prunes21(x)
x.on_sleep = _prune_ends21
_n21, _said21, _b21 = _pass21(x)
x.leave.set()
settle(x.eng, x.got)
checks["a pass that begins inside the gate's prune runs both hosts' "
       "batches after it"] = (
    _in21 and _b21 == [("batch", "local", ("local", "nas")),
                       ("batch", "nas", ("local", "nas"))])
checks["…counts them, and says of none that it was skipped"] = (
    _n21 == (True, 2) and _said21 == [])
checks["…after one look of two seconds, the prune being over by then"] = (
    x.slept == [2])
checks["…and the prune's mark is gone with its release"] = (
    getattr(x.eng, "_pruning", None) is False)
# An update somebody started holds the lock at the next pass. The prune
# is long over: nothing is waited for.
quiet(x.eng.claim_update)
x.on_sleep = None
_n21b, _said21b, _b21b = _pass21(x)
quiet(x.eng.release_update)
checks["after a prune has run, an update that holds the lock is not "
       "taken for one: the pass skips without waiting"] = (
    _said21b == [SKIP21, SKIP21] and len(_b21b) == 2 and x.slept == [2])

# The bound: a prune that does not end. One limit for the whole pass.
x = _world21()
_in21c = _gate_prunes21(x)
_n21c, _said21c, _b21c = _pass21(x)
_pruned21c = list(x.w.pruned)
x.leave.set()
settle(x.eng, x.got)
checks["a prune that outlasts the pass's wait: skipped, once per host, "
       "in the old words"] = (
    _in21c and _said21c == [SKIP21, SKIP21] and _b21c == []
    and _n21c == (True, 0) and _pruned21c == [])
checks["…after 180 seconds for both hosts together, a look every two"] = (
    sum(x.slept) == 180 and set(x.slept) == {2})
checks["…which is the engine's own limit for it"] = (
    getattr(sys.modules.get("update_engine"), "PRUNE_WAIT_MAX", None)
    == 180)

# A /cleanup that found the lock free prunes at once (`cleanup_guarded`),
# on the asker's thread: the same wait.
x = _world21()
_th21 = threading.Thread(
    target=lambda: attempt(quiet, ask, x.eng, x.reg, ["local", "nas"],
                           x.got), daemon=True)
_th21.start()
_in21d = x.entered.wait(10)
x.on_sleep = _prune_ends21
_n21d, _said21d, _b21d = _pass21(x)
x.leave.set()
_th21.join(10)
checks["a pass that begins inside a /cleanup's own prune waits for that "
       "one too"] = (
    _in21d and _n21d == (True, 2) and _said21d == []
    and [b[:2] for b in _b21d] == [("batch", "local"), ("batch", "nas")]
    and x.slept == [2])

# The other direction: no prune, an update holds the lock. No wait.
x = _world21()
quiet(x.eng.claim_update)
_n21e, _said21e, _b21e = _pass21(x)
quiet(x.eng.release_update)
checks["an update that holds the lock is not waited for: skipped at the "
       "end of the walk, nothing slept"] = (
    _said21e == [SKIP21, SKIP21] and _b21e == [] and x.slept == [])
# …and nothing holding it: every batch in its host's turn.
x = _world21()
_n21f, _said21f, _b21f = _pass21(x)
checks["with the lock free each host's batch runs right after its "
       "check"] = (
    _n21f == (True, 2) and _said21f == [] and x.slept == []
    and [e[:2] for e in x.ev] == [("check", "local"), ("batch", "local"),
                                  ("check", "nas"), ("batch", "nas")])

# The claim itself, with the lock's states set by hand. The release
# takes the mark back a moment before the lock is free: a look that
# lands between the two is followed by one more.
_walk21 = types.SimpleNamespace(waited=0.0)


def _claim21(eng, walk):
    fn = getattr(eng, "claim_update_behind_prune", None)
    return attempt(fn, walk) if fn is not None else (False, "no such claim")


x = _world21()
quiet(x.eng.claim_update)
x.eng._pruning = True


def _mark_then_lock(x):
    if len(x.slept) == 1:
        x.eng._pruning = False          # the mark goes…
    elif len(x.slept) == 2:
        x.eng._update_lock.release()    # …the lock a look later


x.on_sleep = _mark_then_lock
_r21g = _claim21(x.eng, _walk21)
checks["a look between the mark's end and the lock's is followed by one "
       "more, which claims"] = (
    _r21g == (True, True) and x.slept == [2, 2] and _walk21.waited == 4
    and x.eng.update_claimed)
quiet(x.eng.release_update)

# The mark gone and the lock still held: somebody else has it now. One
# more look, then no.
x = _world21()
quiet(x.eng.claim_update)
x.eng._pruning = True


def _mark_only(x):
    if len(x.slept) == 1:
        x.eng._pruning = False


x.on_sleep = _mark_only
_w21h = types.SimpleNamespace(waited=0.0)
_r21h = _claim21(x.eng, _w21h)
checks["…and when the lock stays held after the mark is gone, that look "
       "is the last"] = (
    _r21h == (True, False) and x.slept == [2, 2])
quiet(x.eng.release_update)

# What an earlier host of the walk waited counts against the limit.
x = _world21()
quiet(x.eng.claim_update)
x.eng._pruning = True
_w21i = types.SimpleNamespace(waited=177.0)
_r21i = _claim21(x.eng, _w21i)
checks["what the walk has waited before counts: 177 s in, three more and "
       "no further"] = (
    _r21i == (True, False) and x.slept == [2, 1] and _w21i.waited == 180)
quiet(x.eng.release_update)

# A stop while the pass waits: the wait ends at its next look.
x = _world21()
quiet(x.eng.claim_update)
x.eng._pruning = True


def _stop21(x):
    selfupdate.stopping.set()


x.on_sleep = _stop21
try:
    _r21j = _claim21(x.eng, types.SimpleNamespace(waited=0.0))
finally:
    selfupdate.stopping.clear()
checks["Docksentry stopped while the pass waits for a prune: the wait "
       "ends at the next look"] = (
    _r21j == (True, False) and x.slept == [2])
attempt(quiet, x.eng._update_lock.release)

# ═════ 22. a job that ends with 0 leaves the watch ════════════════════
def _job(status="exited", code=0, restarts=0, touch=False, at=1):
    """`web` runs when the cleanup is queued; at the gate's `at`-th look
    it has ended as told. Returns (world, got, done, params)."""
    eng, w, reg, cfg, clk = build(hosts=("local",))
    got = []
    ck = reg.get("local").checker

    def _end(b):
        if b.inspects == at:
            if status is None:
                b.ctr.pop("web", None)
                return
            c = b.ctr["web"]
            c["status"] = status
            c["exit"] = code
            c["restarts"] += restarts
            if restarts:
                c["started"] = "2026-11-28T10:07:00Z"

    ck.backend.on_inspect = _end
    quiet(eng.claim_or_queue, "db")
    attempt(quiet, ask, eng, reg, ["local"], got)
    snapped(eng)
    if touch:
        eng.mark_updating("web")
        eng.clear_updating("web")
    quiet(eng.release_update, keys=["db"])
    done = settle(eng, got)
    p = (got[0].replies[0].params if done and got and got[0].replies
         else {})
    return w, got, done, p


_w, _g, _d, _p = _job("exited", 0)
checks["a one-shot that exited with 0 while the gate watches: the cleanup "
       "goes through"] = (_d and _w.pruned == ["local"])
checks["…and the asker is told what was freed, not that it gave up"] = (
    _d and "cleanup_gate_failed" not in [k for k, _h in flat(_g)])
_w, _g, _d, _p = _job("exited", 0, at=3)
checks["…also when it ends a few looks in"] = (_d and _w.pruned == ["local"])
_w, _g, _d, _p = _job(None)
checks["a job removed by its --rm while the gate watches: the cleanup "
       "goes through"] = (_d and _w.pruned == ["local"])
_w, _g, _d, _p = _job("exited", 1)
checks["a container that exited with 1 holds the gate: no cleanup, "
       "named 'not running'"] = (
    _d and _w.pruned == [] and en("cleanup_gate_down", name="`web`")
    in str(_p.get("containers", "")))
_w, _g, _d, _p = _job("exited", 137)
checks["…and one that was killed (137) too"] = (_d and _w.pruned == [])
_w, _g, _d, _p = _job("exited", 0, touch=True)
checks["a container an update touched that exited with 0 (a recreate "
       "that ends at once) holds the gate"] = (
    _d and _w.pruned == [] and en("cleanup_gate_down", name="`web`")
    in str(_p.get("containers", "")))
_w, _g, _d, _p = _job(None, touch=True)
checks["a container an update touched that is gone holds the gate"] = (
    _d and _w.pruned == [])
_w, _g, _d, _p = _job("exited", 0, restarts=1, at=2)
checks["a container that restarted and then exited with 0 holds the "
       "gate (the restart count rose)"] = (
    _d and _w.pruned == [] and en("cleanup_gate_restarted", name="`web`")
    in str(_p.get("containers", "")))
_w, _g, _d, _p = _job("created", 0)
checks["a container that never ran (created, exit code 0) holds the "
       "gate"] = (_d and _w.pruned == [])
_w, _g, _d, _p = _job("restarting", 0)
checks["a container that is restarting holds the gate"] = (
    _d and _w.pruned == [])
_w, _g, _d, _p = _job("running", 0)
checks["…and one that keeps running is clean as before"] = (
    _d and _w.pruned == ["local"])

import cleanup_queue as _cq

# One look that fails with nothing printed while `ps` answers: the names
# are not "gone", they were not answered for. A crash-looping or
# unhealthy container still holds the gate.
def _blip(status, health="", loop=False, at=4, vanish=False):
    eng, w, reg, cfg, clk = build(hosts=("local",))
    got = []
    ck = reg.get("local").checker
    b = ck.backend
    b.ctr["web"]["status"] = status
    b.ctr["web"]["health"] = health

    def _spin(bb):
        if loop:
            bb.ctr["web"]["restarts"] += 1
        if vanish and bb.inspects == at:
            bb.ctr.clear()          # every name gone: rc 1, nothing printed
    b.on_inspect = _spin
    b.fail_at = None if vanish else at
    quiet(eng.claim_or_queue, "db")
    attempt(quiet, ask, eng, reg, ["local"], got)
    snapped(eng)
    quiet(eng.release_update, keys=["db"])
    done = settle(eng, got)
    p = (got[0].replies[0].params if done and got and got[0].replies
         else {})
    return w, got, done, p


_w, _g, _d, _p = _blip("running")
checks["one failed look that prints nothing while every container is "
       "fine: the gate waits one more window and the cleanup goes through"
       ] = (_d and _w.pruned == ["local"]
            and "cleanup_gate_host_skipped" not in [k for k, _h in flat(_g)])
_w, _g, _d, _p = _blip("running", vanish=True)
checks["every name gone and `ps -a` confirms it: they left, the cleanup "
       "goes through"] = (_d and _w.pruned == ["local"])

# A look that prints some lines and none for one name, while `ps -a` still
# lists it, says nothing about that name, whatever the exit code.
def _lost(status, health="", rc=1, loop=False):
    eng, w, reg, cfg, clk = build(hosts=("local",))
    got = []
    b = reg.get("local").checker.backend
    b.lose[4] = ({"web"}, rc)

    def _spin(bb):
        # web runs when the cleanup is queued, and goes bad at look 3.
        if bb.inspects >= 3:
            bb.ctr["web"]["status"] = status
            bb.ctr["web"]["health"] = health
            if loop:
                bb.ctr["web"]["restarts"] += 1
    b.on_inspect = _spin
    quiet(eng.claim_or_queue, "db")
    attempt(quiet, ask, eng, reg, ["local"], got)
    snapped(eng)
    quiet(eng.release_update, keys=["db"])
    done = settle(eng, got)
    return w, got, done


for _rc in (1, 0):
    _w, _g, _d = _lost("restarting", loop=True, rc=_rc)
    checks[f"one look without web's line (exit {_rc}) while it crash-loops "
           "and `ps -a` lists it: not pruned"] = (_d and _w.pruned == [])
    _w, _g, _d = _lost("running", health="unhealthy", rc=_rc)
    checks[f"…and while it is unhealthy (exit {_rc}): not pruned"] = (
        _d and _w.pruned == [])
_w, _g, _d = _lost("running")
checks["the same lost line for a healthy container: the gate waits one more "
       "window and the cleanup goes through"] = (_d and _w.pruned == ["local"])


# The other answer `ps -a` can give: the name really is gone. Until
# 25.12.2026 a row stood here that lost the line of a name nobody
# watched, so no line was ever missing and `ps -a` was never asked: a
# second copy of the healthy run.
def waits(eng, what="touched", host=None):
    """What the waiting cleanup holds, sorted — its `touched`, or with
    `host` the names it listed there; None when no cleanup waits (a
    red line then, not a traceback)."""
    e = getattr(eng, "_queued_cleanup", None)
    if e is None:
        return None
    got = getattr(e, what)
    return sorted((got.get(host) or ()) if host else got)


def _vanishes(gone):
    """`job` runs beside web and db when the cleanup is queued. With
    `gone` it is removed before the gate's 4th look: that look prints the
    other two lines, none for `job`, and exits 1."""
    eng, w, reg, cfg, clk = build(hosts=("local",))
    got = []
    b = reg.get("local").checker.backend
    b.add("job")

    def _rm(bb):
        if gone and bb.inspects == 4:
            bb.ctr.pop("job", None)
    b.on_inspect = _rm
    quiet(eng.claim_or_queue, "db")
    attempt(quiet, ask, eng, reg, ["local"], got)
    snapped(eng)
    _asked = waits(eng, "seen", "local")
    quiet(eng.release_update, keys=["db"])
    done = settle(eng, got)
    return w, done, b, _asked


_w, _d, _b, _a = _vanishes(True)
checks["a watched name gone at one look while the other lines print: "
       "`ps -a` is asked, does not list it, and the cleanup goes "
       "through"] = (_d and _a == ["db", "job", "web"]
                     and _b.ps_all >= 1 and _w.pruned == ["local"])
_w, _d, _b, _a = _vanishes(False)
checks["…and while every watched name gets its line `ps -a` is never "
       "asked"] = (_d and _a == ["db", "job", "web"] and _b.ps_all == 0
                   and _w.pruned == ["local"])

# The cascade of a group's head recreates its dependents: a cleanup that
# waits watches them like the update's own containers.
def _cascade(recreate_ok, via_cascade=True):
    eng, w, reg, cfg, clk = build(hosts=("local",))
    got = []
    ck = reg.get("local").checker
    b = ck.backend
    b.add("dep")

    def _recreate(dep, head):
        if not recreate_ok:
            b.ctr.pop(dep, None)
            return False, "create failed"
        return True, ""

    stub = types.SimpleNamespace(
        _wait_healthy=lambda n, w_: ("healthy", None, None),
        recreate_dependent=_recreate,
        backend=types.SimpleNamespace(
            name="local", inspect=lambda ref, fmt=None, timeout=None:
            R(0, "container:web\n")))
    quiet(eng.claim_or_queue, "db")
    attempt(quiet, ask, eng, reg, ["local"], got)
    snapped(eng)
    if via_cascade:
        quiet(eng._restart_group_dependents, "web", ["dep"], stub)
    else:
        b.ctr.pop("dep", None)
    quiet(eng.release_update, keys=["db"])
    done = settle(eng, got)
    return w, got, done


_w, _g, _d = _cascade(False)
checks["a dependent the cascade lost while the cleanup waits holds the "
       "gate"] = (_d and _w.pruned == [])
_w, _g, _d = _cascade(False, via_cascade=False)
checks["…the same dependent gone without any cascade is a finished job"] = (
    _d and _w.pruned == ["local"])
_w, _g, _d = _cascade(True)
checks["a dependent the cascade recreated fine: the cleanup goes through"] = (
    _d and _w.pruned == ["local"])

# A container that was seen coming back with a new start and is gone at a
# later look still flaps (a supervisor starts it again): it holds.
_t = _cq.Track()
_t.see(("running", "", "0", "T1", ""), 0, False, False)
_t.see(("running", "", "0", "T2", ""), 1, False, False)
_t.see(None, 2, False, False)
checks["gone at a look after it was seen restarting: not finished"] = (
    not _t.finished and not _t.clean(2, 600))
_t = _cq.Track()
_t.see(("running", "", "0", "T1", ""), 0, False, False)
_t.see(None, 1, False, False)
checks["…gone at a look without a restart seen is finished"] = _t.finished

# The decision itself: a container that ended once and then does
# something else is not finished, and an exit code that is not there is
# unknown, not 0.
_t = _cq.Track()
_t.see(("exited", "", "0", "T1", "0"), 0, False, False)
_t.see(("exited", "", "0", "T1", "1"), 1, False, False)
checks["a job that ended once and then exits with 1 is not finished"] = (
    not _t.finished and not _t.clean(1, 600))
_t = _cq.Track()
_t.see(("exited", "", "0", "T1", "0"), 0, False, False)
_t.see(("running", "", "0", "T2", "0"), 1, False, False)
checks["…and one that ended once and runs again is back in the watch"] = (
    not _t.finished and not _t.clean(1, 600))
_t = _cq.Track()
_t.see(("exited", "", "0", "T1", "0"), 0, False, False)
_t.see(("exited", "", "0", "T2", "0"), 1, False, False)
checks["a job started again by hand (same count, new start) that ended "
       "with 0 again is finished"] = _t.finished
_t = _cq.Track()
_t.see(("exited", "", "0", "T1", "0"), 0, False, False)
_t.see(("exited", "", "1", "T2", "0"), 1, False, False)
checks["…but one whose restart count rose is not"] = (
    not _t.finished and _t.reason() == "restarted")


_t = _cq.Track()
_t.see(("exited", "", "0", "T1"), 0, False, False)
checks["a row without the exit code is unknown, not 0, in the decision "
       "too"] = not _t.finished


class _Say:
    def __init__(self, out, rc=0):
        self.out, self.rc = out, rc

    def inspect(self, refs, *, fmt=None, timeout=None):
        return R(self.rc, self.out, "")


_t = _cq.Track()
_t.see(_cq._inspect(_Say("/web\texited\t\t0\tT1\n"), {"web"})["web"],
       0, False, False)
checks["a line without the exit code column is unknown, not 0"] = (
    not _t.finished)
# The format's columns against the parser: a line built from the format
# itself, each placeholder filled by its own name.
_fill = {"{{.Name}}": "/web", "{{.State.Status}}": "SSTATE",
         "{{if .State.Health}}{{.State.Health.Status}}{{end}}": "HHEALTH",
         "{{.RestartCount}}": "7", "{{.State.StartedAt}}": "TSTART",
         "{{.State.ExitCode}}": "42"}
_line = "\t".join(_fill.get(c, "?") for c in _cq.INSPECT_FMT.split("\t"))
checks["the inspect format's columns are the ones the parser reads"] = (
    _cq._inspect(_Say(_line + "\n"), {"web"})["web"]
    == ("SSTATE", "HHEALTH", "7", "TSTART", "42"))

checks["the inspect format asks for the exit code"] = (
    "{{.State.ExitCode}}" in _cq.INSPECT_FMT)

# ═════ 23. whoever stops, starts or recreates a container tells the cleanup ═
# Until this section the rows above said "an update touched it" by setting
# the engine's mark by hand. Who sets it in the program was never driven,
# and a confirmed major sets none: its update failed, the container was
# gone, and the waiting cleanup pruned (measured on d3e4f75). The word to
# the cleanup now comes from where the work is done. Driven here on the
# real `UpdateChecker`, the real `lifecycle.act`, the real cascade and
# the real start-up recovery, against a daemon that keeps a table: what
# is stood in is what the daemon answers, and which of its steps fails.
import ast as _ast
import json as _json

import lifecycle as _lifecycle
import recovery as _recovery
from container_store import host_key as _hk
from update_checker import UpdateChecker as _UC

_APP = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app")


class Daemon(Backend):
    """The world's `Backend` plus what an update, a dependent's recreate,
    the lifecycle verbs and the recovery send. `breaks` names the steps
    that fail: `run` (the create), `up` (compose up, which has removed
    the old container by then), `pull` (compose pull), `start`,
    `restart` (the container stays down, ended with 0), and `probe` (the
    Id the rollback asks for gets no answer, so it puts nothing back)."""

    def __init__(self, host, breaks=()):
        super().__init__(host)
        self.name = host
        self.breaks = set(breaks)
        self.sent = []
        self.born = 0
        #: compose service → container name.
        self.service = {"websvc": "web"}
        #: Called with each step that changes something, before it does.
        self.on_step = None

    def add(self, name, health="", status="running", exit_code=0,
            netns=""):
        super().add(name, health, status, exit_code)
        self.born += 1
        self.ctr[name].update(id=f"id{self.born}", netns=netns or "bridge")

    def inspect(self, refs, *, fmt=None, timeout=None):
        if fmt == "{{.HostConfig.NetworkMode}}":
            c = self.ctr.get(refs)
            return (R(1, "", "Error: no such object") if c is None
                    else R(0, c["netns"] + "\n"))
        return super().inspect(refs, fmt=fmt, timeout=timeout)

    def _step(self, *what):
        self.sent.append(what)
        if self.on_step is not None:
            self.on_step(*what)

    def _up(self, name):
        self.ctr[name].update(status="running", exit=0,
                              started="2026-11-28T10:09:00Z")

    def stop(self, name, *, time=None, timeout=None):
        self._step("stop", name)
        if name not in self.ctr:
            return R(1, "", "No such container")
        self.ctr[name].update(status="exited", exit=0)
        return R(0)

    def kill(self, name, *, timeout=None):
        self._step("kill", name)
        return R(0)

    def start(self, name, *, timeout=None, text=False):
        self._step("start", name)
        if name not in self.ctr or "start" in self.breaks:
            return R(1, "", "start failed")
        self._up(name)
        return R(0)

    def restart(self, name, *, time=None, timeout=None):
        self._step("restart", name)
        if name not in self.ctr:
            return R(1, "", "No such container")
        if "restart" in self.breaks:
            self.ctr[name].update(status="exited", exit=0)
            return R(1, "", "restart failed")
        self._up(name)
        return R(0)

    def rename(self, src, dst, *, timeout=None):
        self._step("rename", src, dst)
        if src not in self.ctr:
            return R(1, "", "No such container")
        self.ctr[dst] = self.ctr.pop(src)
        return R(0)

    def rm(self, names, *, force=False, timeout=None):
        for n in ([names] if isinstance(names, str) else list(names)):
            self._step("rm", n)
            self.ctr.pop(n, None)
        return R(0)

    def pull(self, ref, *, timeout=None):
        return R(0)

    def run(self, args, timeout=None, **kw):
        args = list(args)
        verb = args[0]
        if verb == "ps":
            return R(0, "".join(f"{n}\n" for n in self.ctr))
        if verb == "inspect" and "--format" in args:
            fmt, c = args[args.index("--format") + 1], self.ctr.get(args[-1])
            if c is None:
                return R(1, "", "Error: no such object")
            if fmt == "{{.Id}}":
                return (R(1, "", "") if "probe" in self.breaks
                        else R(0, c["id"] + "\n"))
            if fmt == "{{.State.ExitCode}}":
                return R(0, f"{c['exit']}\n")
            if fmt == "{{.State.Running}}":
                return R(0, "true\n" if c["status"] == "running"
                         else "false\n")
            return R(1, "", "not driven here")
        if verb == "inspect" and len(args) == 2:
            c = self.ctr.get(args[1])
            if c is None:
                return R(1, "", "Error: no such object")
            return R(0, _json.dumps([{
                "Name": "/" + args[1], "Id": c["id"], "Image": "sha256:old",
                "State": {"Running": c["status"] == "running"},
                "Config": {"Image": "img:1", "Env": [], "Labels": {}},
                "HostConfig": {"RestartPolicy": {"Name": "no"},
                               "Binds": [], "PortBindings": {},
                               "NetworkMode": c["netns"]},
                "Mounts": []}]))
        if verb in ("start", "restart"):
            return getattr(self, verb)(args[-1])
        if verb == "run":
            n = args[args.index("--name") + 1]
            self._step("run", n)
            if "run" in self.breaks:
                return R(1, "", "create failed")
            self.add(n)
            self._up(n)
            return R(0, "new\n")
        if verb == "compose" and "pull" in args:
            return R(1 if "pull" in self.breaks else 0, "", "pull failed")
        if verb == "compose" and "up" in args:
            n = self.service[args[-1]]
            self._step("up", n)
            if "up" in self.breaks:
                self.ctr.pop(n, None)
                return R(1, "", "up failed")
            self._up(n)
            return R(0)
        return R(1, "", "not driven here")


class RealChecker(_UC):
    """The real checker; only the prune is the world's, as in `Checker`."""

    def cleanup_images(self):
        with self.world.lock:
            self.world.pruned.append(self.host)
        return True, f"pruned {self.host}"


def doors(hosts=("local",), breaks=()):
    """`build`, with every host's checker the real one on a `Daemon`."""
    eng, w, reg, cfg, clk = build(hosts=hosts)
    for h in reg:
        d = Daemon(h.name, breaks)
        d.add("web")
        d.add("db")
        ck = RealChecker(cfg, backend=d)
        ck.host, ck.world = h.name, w
        h.checker, h.backend = ck, d
    return eng, w, reg, cfg, clk


def _told(eng, w, got, seen, d):
    done = settle(eng, got)
    params = [r.params for o in got for r in o.replies]
    return types.SimpleNamespace(
        done=done, touched=seen[0] if seen else None,
        pruned=list(w.pruned), keys=[k for k, _h in flat(got)],
        names=str(params[0].get("containers", "")) if params else "",
        sent=d.sent, daemon=d,
        # None when `act` came back, else what it raised.
        raised=None if getattr(d, "raised", (True,))[0] else d.raised[1])


def _watch(act, *, on="local", breaks=(), prepare=None, claim=True):
    """A cleanup waits behind an update of `db` on host `on`. Once the
    gate watches, between two of its looks, `act(eng, ck, d)` runs —
    under a claim of its own, as the caller of an update holds one
    (`claim`; the lifecycle verbs and a confirmed major take none from
    their caller). Returns what the cleanup had been told to watch right
    after `act`, what was pruned, and the replies."""
    eng, w, reg, cfg, clk = doors(("local", "nas"), breaks)
    ck = reg.get(on).checker
    d = ck.backend
    if prepare is not None:
        prepare(d)
    got, seen, ran = [], [], []

    def _between(c):
        if c.sleeps != 2 or ran:
            return
        ran.append(1)
        e = eng._queued_cleanup
        if claim:
            quiet(eng.claim_update, keys=[_hk(on, "web")])
        # `attempt`: this is the gate's thread, and an `act` that raises
        # there would be a traceback, not a red line.
        d.raised = attempt(quiet, act, eng, ck, d)
        seen.append(sorted(getattr(e, "touched", ())))
        if claim:
            quiet(eng.release_update, keys=[_hk(on, "web")])
    clk.on_sleep = _between
    quiet(eng.claim_or_queue, _hk(on, "db"))
    attempt(quiet, ask, eng, reg, [on], got)
    snapped(eng)
    quiet(eng.release_update, keys=[_hk(on, "db")])
    return _told(eng, w, got, seen, d)


def _held(r, key, name=None):
    """The cleanup heard of `key`, did not prune, and named it."""
    return bool(r.done and r.raised is None and r.touched == [key]
                and r.pruned == [] and r.keys == ["cleanup_gate_failed"]
                and en("cleanup_gate_down", name=name or f"`{key}`")
                in r.names)


def _through(r, key, on="local"):
    """The cleanup heard of `key`, and pruned once it ran again."""
    return bool(r.done and r.raised is None and r.touched == [key]
                and r.pruned == [on])


def _row(name, ok, r):
    checks[name] = ok
    if not ok:
        print(f"      → {name}: touched={r.touched} pruned={r.pruned} "
              f"replies={r.keys} {r.names} sent={r.sent} "
              f"raised={r.raised!r}", file=_OUT)


# ── an update, by each of its callers, down to the real recreate ──────────
def _major(eng, ck, d):
    """A confirmed major: Telegram's button and the Web UI's
    /api/major_confirm both end in `_confirm_major_update`, which claims
    the lock itself and sets no mark."""
    from telegram_bot import TelegramBot
    bot = TelegramBot(eng.config, eng.store, engine=eng)
    bot.send_message = lambda text, *a, **k: None
    bot.notifier = None
    bot.link_resolver = types.SimpleNamespace(
        resolve_container_link=lambda *a, **k: "")
    eng.store.add_pending_major("web", {"image": "img:2", "compose": {}})
    bot._confirm_major_update(ck, "web")


def _tap(eng, ck, d):
    """A tap or a drained queue entry: `run_keys`, which sets the mark."""
    import pending
    pending.write(eng.config.pending_file,
                  [{"name": "web", "image": "img:2"}])
    eng.run_keys(["web"], checker_for=lambda k: ck,
                 enrich=lambda us: None,
                 pending_file=eng.config.pending_file)


def _all(eng, ck, d):
    """Update all and the scheduled pass: the batch, which sets the mark."""
    eng._process_update_batch([{"name": "web", "image": "img:2"}], ck,
                              auto=False, enrich=lambda us: None)


def _bare(eng, ck, d):
    """`update_container` from a caller that sets no mark and is not on
    any list: the next one somebody writes."""
    ck.update_container("web", "img:2")


_recreated = [("stop", "web"), ("rename", "web", "web_old"), ("run", "web")]
for _who, _act, _claim in (("a confirmed major", _major, False),
                           ("a tap", _tap, True),
                           ("Update all", _all, True),
                           ("update_container called bare", _bare, True)):
    _r = _watch(_act, breaks=("run", "probe"), claim=_claim)
    _row(f"{_who}, the recreate fails and nothing is put back: the "
         "waiting cleanup heard of the container, does not prune and names "
         "it", _held(_r, "web")
         and [s for s in _r.sent if s in _recreated] == _recreated
         and "web" not in _r.daemon.ctr, _r)
    _r = _watch(_act, breaks=("run",), claim=_claim)
    _row(f"…{_who}, the recreate fails and the rollback puts it back: the "
         "cleanup runs once it is up again", _through(_r, "web")
         and ("rename", "web_old", "web") in _r.sent, _r)


def _compose(eng, ck, d):
    tmp = tempfile.mkdtemp(prefix="c1-compose-")
    path = os.path.join(tmp, "compose.yml")
    with open(path, "w", encoding="utf-8") as f:
        f.write("services:\n  websvc:\n    image: img:2\n")
    ck.update_container("web", "img:2", compose_project="p",
                        compose_service="websvc", compose_file=path,
                        compose_dir=tmp)


_r = _watch(_compose, breaks=("up",))
_row("a compose update whose `up` fails after it removed the container: "
     "the cleanup heard of it and does not prune",
     _held(_r, "web") and _r.sent == [("up", "web")], _r)
_r = _watch(_compose, breaks=("pull",))
_row("…a compose update whose pull fails: nothing was recreated, the "
     "cleanup runs", _through(_r, "web") and _r.sent == [], _r)


# ── the cascade of a group's head, and its three ways to fix a member ────
def _deps(eng, ck, d):
    # max_wait 0: the head's health is not what these rows are about.
    eng._restart_group_dependents("web", ["dep"], ck, 0)


def _sidecar(d):
    d.add("dep", netns="container:web")


def _member(d):
    d.add("dep")


def _cut_off(d):
    # What an interrupted recreate leaves: `dep_old`, stopped, no `dep`.
    d.add("dep_old", status="exited")


for _on in ("local", "nas"):
    _k = _hk(_on, "dep")
    _n = "`dep`" if _on == "local" else "`dep` @nas"
    _r = _watch(_deps, on=_on, prepare=_sidecar, breaks=("run", "probe"))
    _row(f"the cascade on {_on}: a netns member whose recreate fails and "
         f"is not put back holds the cleanup, under the key {_k}",
         _held(_r, _k, _n) and ("rename", "dep", "dep_old") in _r.sent, _r)
    _r = _watch(_deps, on=_on, prepare=_sidecar, breaks=("run",))
    _row(f"…on {_on}: put back by the rollback, the cleanup runs",
         _through(_r, _k, _on), _r)
    _r = _watch(_deps, on=_on, prepare=_member, breaks=("restart",))
    _row(f"the cascade on {_on}: a member whose plain restart leaves it "
         "down holds the cleanup",
         _held(_r, _k, _n) and _r.sent == [("restart", "dep")], _r)
    _r = _watch(_deps, on=_on, prepare=_member)
    _row(f"…on {_on}: restarted fine, the cleanup runs",
         _through(_r, _k, _on), _r)
    _r = _watch(_deps, on=_on, prepare=_cut_off, breaks=("start",))
    _row(f"the cascade on {_on}: a member recovered from `dep_old` that "
         "does not start holds the cleanup",
         _held(_r, _k, _n) and ("rename", "dep_old", "dep") in _r.sent, _r)
    _r = _watch(_deps, on=_on, prepare=_cut_off)
    _row(f"…on {_on}: recovered and started, the cleanup runs",
         _through(_r, _k, _on), _r)

# The checker's two own doors without the cascade's loop around them:
# whoever calls them next is covered as well.
_r = _watch(lambda eng, ck, d: ck.recreate_dependent("dep", "web"),
            prepare=_sidecar, breaks=("run", "probe"))
_row("recreate_dependent called bare tells the cleanup itself",
     _held(_r, "dep"), _r)
_r = _watch(lambda eng, ck, d: ck.recover_dependent("dep"),
            prepare=_cut_off, breaks=("start",))
_row("recover_dependent called bare tells the cleanup itself",
     _held(_r, "dep"), _r)


# ── stop, start and restart by hand ───────────────────────────────────────
def _by_hand(verb, name="web"):
    def act(eng, ck, d):
        host = [h for h in eng.hosts if h.checker is ck][0]
        out = _lifecycle.act(verb, [host], partial=name,
                             backend_for=lambda h: h.backend,
                             checker_for=lambda h: h.checker,
                             store_for=lambda h: None)
        d.said = [r.key for r in out.replies]
    return act


def _stopped_job(d):
    d.add("job", status="exited")


for _on in ("local", "nas"):
    _k = _hk(_on, "web")
    _n = "`web`" if _on == "local" else "`web` @nas"
    _r = _watch(_by_hand("stop"), on=_on, claim=False)
    _row(f"/stop on {_on} while the cleanup waits: the container ended "
         "with 0, and that is no finished job: not pruned, and named",
         _held(_r, _k, _n) and _r.sent == [("stop", "web")]
         and _r.daemon.said == ["lifecycle_stopped"], _r)
    _r = _watch(_by_hand("restart"), on=_on, claim=False,
                breaks=("restart",))
    _row(f"/restart on {_on} that leaves the container down: not pruned",
         _held(_r, _k, _n) and _r.sent == [("restart", "web")], _r)
    _r = _watch(_by_hand("restart"), on=_on, claim=False)
    _row(f"…/restart on {_on} that brings it back: the cleanup runs",
         _through(_r, _k, _on)
         and _r.daemon.said == ["lifecycle_restarted"], _r)
_r = _watch(_by_hand("start", "job"), claim=False, prepare=_stopped_job,
            breaks=("start",))
_row("/start of a container that does not come up: the cleanup heard of "
     "it and does not prune", _held(_r, "job")
     and _r.sent == [("start", "job")], _r)
_r = _watch(_by_hand("start", "job"), claim=False, prepare=_stopped_job)
_row("…/start of one that comes up: the cleanup runs",
     _through(_r, "job") and _r.daemon.said == ["lifecycle_started"], _r)


def _ends_by_itself(eng, ck, d):
    d.ctr["web"].update(status="exited", exit=0)


_r = _watch(_ends_by_itself, claim=False)
_row("the counter-direction: the same container ended with 0 by itself, "
     "nobody stopped it: the cleanup heard nothing and runs",
     _r.done and _r.touched == [] and _r.pruned == ["local"], _r)


# A container that was already stopped (or gone) when the cleanup was
# queued is not in what it saw running. `begin` asks no daemon, so a touch
# on it is not told from a container that is mid-recreate and so not in
# `ps` either: it is watched from then on and holds the gate. Measured on
# b5ace3e: the cleanup gives up after its ten minutes and names it; the
# cost is a second /cleanup, not an image. Pinned as it is.
def _already_stopped(d):
    d.ctr["web"].update(status="exited", exit=0)


def _removed_before(d):
    d.ctr.pop("web")


for _name, _arg in (("/stop web", "web"), ("/stop we* (a glob)", "we*")):
    _r = _watch(_by_hand("stop", _arg), prepare=_already_stopped,
                claim=False)
    _row(f"{_name} on a container that was already stopped when the "
         "cleanup was queued: it is watched from the touch on, holds the "
         "gate and is named (the cleanup does not run)",
         _held(_r, "web") and _r.sent == [("stop", "web")], _r)
_r = _watch(_bare, prepare=_removed_before)
_row("an update of a container that no longer exists, nothing sent to the "
     "daemon: it is watched from the touch on and holds the gate",
     _held(_r, "web") and _r.sent == [], _r)


# ── the recovery at the start of the process ──────────────────────────────
def _recover(eng, ck, d):
    with open(eng.config.inflight_file, "w", encoding="utf-8") as f:
        _json.dump({"name": "web", "old_name": "web_old",
                    "ts": time.time()}, f)
    d.said = _recovery.recover_interrupted_update(eng.config, d)


def _mid_swap(d):
    # Killed between the rename and the create: `web_old`, stopped.
    d.ctr["web_old"] = d.ctr.pop("web")
    d.ctr["web_old"].update(status="exited")


_r = _watch(_recover, prepare=_mid_swap, breaks=("start",), claim=False)
_row("the recovery puts `web_old` back and it does not start: the "
     "cleanup heard of it and does not prune",
     _held(_r, "web") and ("rename", "web_old", "web") in _r.sent, _r)
_r = _watch(_recover, prepare=_mid_swap, claim=False)
_row("…the recovery puts it back and it starts: the cleanup runs",
     _through(_r, "web"), _r)


# ── a cleanup asked for while one of them is at work ──────────────────────
def _asked_mid(act, breaks, at, claim):
    """`act` runs first, under its caller's claim; the cleanup is asked
    for at the daemon step `at`, in the middle of it."""
    eng, w, reg, cfg, clk = doors(("local",), breaks)
    ck = reg.get("local").checker
    d = ck.backend
    got, seen = [], []

    def _ask(*what):
        if what == at and not seen:
            seen.append(None)
            attempt(quiet, ask, eng, reg, ["local"], got)
            snapped(eng)
            seen[0] = waits(eng)
    d.on_step = _ask
    if claim:
        quiet(eng.claim_update, keys=["web"])
    d.raised = attempt(quiet, act, eng, ck, d)
    if claim:
        quiet(eng.release_update, keys=["web"])
    r = _told(eng, w, got, seen, d)
    # `attempt`: the old code has no such list, and that is a red line.
    r.left = attempt(lambda: sorted(_cq._in_flight()))
    return r


_r = _asked_mid(_major, ("run", "probe"), ("rename", "web", "web_old"),
                False)
_row("a cleanup asked for while a confirmed major is mid-recreate (the "
     "container is stopped, not in `ps`, and no mark is set) watches it: "
     "the recreate fails, nothing is pruned", _held(_r, "web"), _r)
checks["…and once that update is over nothing is left in flight"] = (
    _r.left == (True, []))
_r = _asked_mid(_major, ("run",), ("rename", "web", "web_old"), False)
_row("…the same with the rollback putting it back: the cleanup runs",
     _through(_r, "web"), _r)

# What was over before the cleanup was asked for is not in it: the rule
# as it stands (whether such an update should be protected too is open).
eng, w, reg, cfg, clk = doors(("local",), ("run",))
_ck = reg.get("local").checker
quiet(eng.claim_update, keys=["web"])
quiet(_ck.update_container, "web", "img:2")
quiet(eng.release_update, keys=["web"])
got = []
quiet(eng.claim_or_queue, "db")
attempt(quiet, ask, eng, reg, ["local"], got)
snapped(eng)
_t23 = waits(eng)
quiet(eng.release_update, keys=["db"])
_d23 = settle(eng, got)
checks["an update that was over before the cleanup was asked for is not "
       "among what it watches as touched"] = (
    _d23 and _t23 == [] and ("rename", "web_old", "web")
    in _ck.backend.sent and w.pruned == ["local"])

# Two engines in one process: both waiting cleanups hear of it. (There is
# one engine in the program; the word goes to every engine a cleanup was
# queued on because the checker knows none.)
_e1, _w1, _reg1, _c1, _k1 = doors(("local",))
_e2, _w2, _reg2, _c2, _k2 = doors(("local",))
_g1, _g2 = [], []
for _e, _rg, _g in ((_e1, _reg1, _g1), (_e2, _reg2, _g2)):
    quiet(_e.claim_or_queue, "db")
    attempt(quiet, ask, _e, _rg, ["local"], _g)
    snapped(_e)
attempt(lambda: _cq.end(_cq.begin(_reg1.get("local").backend, "web")))
checks["the word reaches every engine a cleanup waits on"] = (
    waits(_e1) == ["web"] and waits(_e2) == ["web"])
for _e, _g in ((_e1, _g1), (_e2, _g2)):
    quiet(_e.release_update, keys=["db"])
    settle(_e, _g)


def _raises():
    with _cq.touching(_reg1.get("local").backend, "web"):
        raise RuntimeError("the step broke")


_x23 = attempt(_raises)
checks["a step that raises is over as well: nothing stays in flight"] = (
    _x23[0] is False and isinstance(_x23[1], RuntimeError)
    and attempt(lambda: sorted(_cq._in_flight())) == (True, []))


# `begin` answers None when it failed, and `end(None)` ignores it, so a
# name that is no name must not be counted under the key None.
_bk = _reg1.get("local").backend
for _bad in (None, "", 5):
    attempt(lambda n=_bad: _cq.end(_cq.begin(_bk, n)))
    _k = attempt(_cq.begin, _bk, _bad)
    checks[f"a door called with the name {_bad!r} is not counted, and "
           "begin answers None"] = (
        _k == (True, None) and attempt(_cq._in_flight) == (True, []))
with _cq.touching(_bk, None):
    pass
checks["…touching(backend, None) leaves nothing in flight"] = (
    attempt(_cq._in_flight) == (True, []))
_ex, _wx, _rgx, _cx, _kx = doors(("local", "nas"))
with _cq.touching(_rgx.get("local").backend, None):
    pass
_gx = []
quiet(_ex.claim_or_queue, "db")
attempt(quiet, ask, _ex, _rgx, ["local", "nas"], _gx)
snapped(_ex)
_tx = attempt(waits, _ex)
quiet(_ex.release_update, keys=["db"])
_dx = settle(_ex, _gx)
checks["…and a cleanup queued afterwards watches nothing of it and prunes "
       "both hosts"] = (_dx and _tx == (True, []) and sorted(_wx.pruned)
                        == ["local", "nas"])

# Doors nest on one key (the cascade around a recreate, compose falling
# back to standalone, two hands on the same /stop): the count has to go
# down one step at a time.
_k1 = _cq.begin(_bk, "web")
_k2 = _cq.begin(_bk, "web")
checks["two steps at one container are two in flight, under one key"] = (
    _k1 == _k2 and _cq._IN_FLIGHT.get(_k1) == 2)
_cq.end(_k1)
checks["…one of them over: the container is still in flight"] = (
    _cq._in_flight() == [_k1] and _cq._IN_FLIGHT.get(_k1) == 1)
_cq.end(_k2)
checks["…both over: nothing is"] = (
    _cq._in_flight() == [] and _k1 not in _cq._IN_FLIGHT)


# `_look` reads `touched` while `touch` adds under the engine's cleanup
# lock: it takes its copy under that lock.
class _Spy:
    """A `touched` that notes whether the lock was held while it was read."""

    def __init__(self, inner, lock):
        self.inner, self.lock, self.locked = set(inner), lock, []

    def __iter__(self):
        self.locked.append(self.lock.locked())
        return iter(set(self.inner))

    def __contains__(self, k):
        return k in self.inner

    def add(self, k):
        self.inner.add(k)

    def update(self, it):
        self.inner.update(it)


_ey, _wy, _rgy, _cy, _ky = doors(("local",))
_gy = []
quiet(_ey.claim_or_queue, "db")
attempt(quiet, ask, _ey, _rgy, ["local"], _gy)
snapped(_ey)
_spy = _Spy({"web"}, _cq._lock(_ey))
# No queued cleanup is a red row, not a crash: a gate that queues nothing
# has nothing to spy on.
if _ey._queued_cleanup is not None:
    _ey._queued_cleanup.touched = _spy
quiet(_ey.release_update, keys=["db"])
_dy = settle(_ey, _gy)
checks["the gate copies `touched` under the cleanup lock, at every look"] = (
    _dy and bool(_spy.locked) and all(_spy.locked))
checks["…and a look sees what was added to it under that lock"] = (
    _dy and _wy.pruned == ["local"])


# ── the list: every place in app/ that sends a daemon such a step ─────────
# The rows above drive the doors that exist. This keeps the list: a new
# place that stops, starts, restarts, renames, removes, creates or
# composes up a container fails here until it is put on it — with the
# word to the cleanup, or with the reason it needs none.
_VERBS = {"stop", "kill", "start", "restart", "rename", "rm"}
_ARGV = _VERBS | {"run", "create", "up", "down", "update", "pause",
                  "unpause"}


def _scan(sources):
    """`(sites, namers, defs)` over `{file: source}`. A site is a
    function holding a call `x.<verb>(something)` or a list that begins
    with a verb (or with docker/podman and a verb, or compose); `namers`
    is, per bare name, the functions that mention it; `defs` is, per
    function, whether it says the word itself (the decorator, or a call
    of `cleanup_queue.touching` / `cleanup_queue.begin`)."""
    sites, namers, defs = {}, {}, {}

    def walk(rel, node, where):
        for ch in _ast.iter_child_nodes(node):
            w = where
            if isinstance(ch, (_ast.FunctionDef, _ast.AsyncFunctionDef,
                               _ast.ClassDef)):
                w = where + [ch.name]
                if not isinstance(ch, _ast.ClassDef):
                    defs[(rel, ".".join(w))] = any(
                        getattr(d, "id", "") == "_tells_cleanup"
                        for d in ch.decorator_list)
            here = (rel, ".".join(w))
            if isinstance(ch, _ast.Call):
                f = ch.func
                if (isinstance(f, _ast.Attribute) and f.attr in _VERBS
                        and (ch.args or ch.keywords)):
                    sites.setdefault(here, set()).add(f".{f.attr}()")
                if _ast.unparse(f) in ("cleanup_queue.touching",
                                       "cleanup_queue.begin"):
                    defs[here] = True
            if isinstance(ch, _ast.List) and ch.elts:
                c = [e.value for e in ch.elts[:2]
                     if isinstance(e, _ast.Constant)]
                if c and (c[0] in _ARGV or (
                        c[0] in ("docker", "podman") and len(c) > 1
                        and c[1] in _ARGV | {"compose"})):
                    sites.setdefault(here, set()).add(
                        "[" + " ".join(map(str, c)) + " …]")
            if isinstance(ch, (_ast.Attribute, _ast.Name)):
                nm = ch.attr if isinstance(ch, _ast.Attribute) else ch.id
                namers.setdefault(nm, set()).add(here)
            walk(rel, ch, w)

    for rel, src in sources.items():
        walk(rel, _ast.parse(src), [])
    return sites, namers, defs


_C = "update_checker.py"
#: They say it themselves. Each has rows above.
_TELL = {
    (_C, "UpdateChecker._update_standalone"),
    (_C, "UpdateChecker._update_compose"),
    (_C, "UpdateChecker.recreate_dependent"),
    (_C, "UpdateChecker.recover_dependent"),
    ("update_engine.py", "UpdateEngine._restart_group_dependents"),
    ("lifecycle.py", "_run"),
    ("recovery.py", "recover_interrupted_update"),
}
#: Reached only through the ones above: function → who mentions its name.
_VIA = {
    (_C, "UpdateChecker._stop_container"): {
        (_C, "UpdateChecker._update_standalone"),
        (_C, "UpdateChecker.recreate_dependent"), ("lifecycle.py", "_verb")},
    (_C, "UpdateChecker._rename_container"): {
        (_C, "UpdateChecker._rollback_to_old"),
        (_C, "UpdateChecker.recover_dependent"),
        (_C, "UpdateChecker.recreate_dependent")},
    (_C, "UpdateChecker._rollback_to_old"): {
        (_C, "UpdateChecker._update_standalone"),
        (_C, "UpdateChecker.recreate_dependent")},
    (_C, "UpdateChecker._start_and_look"): {
        (_C, "UpdateChecker._rollback_to_old"),
        (_C, "UpdateChecker._unrenamed_words"),
        (_C, "UpdateChecker._update_standalone")},
    (_C, "UpdateChecker._unrenamed_words"): {
        (_C, "UpdateChecker._update_standalone")},
    # Builds the `run` argv and sends nothing; the self-update's helper
    # borrows it for Docksentry's own container.
    (_C, "UpdateChecker._build_run_args"): {
        (_C, "UpdateChecker._update_standalone"),
        (_C, "UpdateChecker.recreate_dependent"),
        ("selfupdate.py", "_prepare_helper")},
    ("lifecycle.py", "_verb"): {("lifecycle.py", "_run")},
    ("recovery.py", "_recover"): {
        ("recovery.py", "recover_interrupted_update")},
    ("recovery.py", "_kept_alone"): {("recovery.py", "_recover")},
}
#: No cleanup has to hear of these, and why.
_NONE = {}
_NONE.update({("container_backend.py", f"ContainerBackend.{v}"):
              "the seam: the argv for whoever called it"
              for v in sorted(_VERBS)})
_NONE.update({(_C, "UpdateChecker.get_highest_semver_tag"):
              "a regex match's start()"})
# Docksentry's own container: its self-update, its restart, and the one
# instance per data folder. A cleanup that waits is dropped before the
# swap (section 7) and at a stop (section 6), and is gone with the process.
_NONE.update({k: "Docksentry's own container" for k in (
    ("selfrestart.py", "go_down"),
    ("selfupdate.py", "_prepare_helper"), ("selfupdate.py", "policy_back"),
    ("selfupdate.py", "swap"),
    ("telegram_bot.py", "TelegramBot._handle_selfupdate"),
    ("web_ui.py", "create_handler.WebHandler._api_selfupdate"),
    ("single_instance.py", "_finish_pending"),
    ("single_instance.py", "_half_swap_back"),
    ("single_instance.py", "_hand_back"),
    ("single_instance.py", "_restart_off"),
    ("single_instance.py", "_stand_aside"),
    ("single_instance.py", "_step_down"),
    ("single_instance.py", "_stop_old"),
    ("single_instance.py", "_take_back"),
    ("single_instance.py", "_take_policy"))})


def _judge(sources, tell=_TELL, via=_VIA, none=_NONE):
    """What is wrong with the list against `sources`, as sentences."""
    sites, namers, defs = _scan(sources)
    known = set(tell) | set(via) | set(none)
    wrong = [f"new: {f} {fn} {sorted(what)}"
             for (f, fn), what in sorted(sites.items())
             if (f, fn) not in known]
    wrong += [f"no longer there: {f} {fn}" for f, fn in sorted(known)
              if (f, fn) not in defs]
    wrong += [f"says nothing to the cleanup: {f} {fn}"
              for f, fn in sorted(tell) if not defs.get((f, fn))]
    for (f, fn), who in sorted(via.items()):
        got = {n for n in namers.get(fn.rsplit(".", 1)[-1], set())
               if n != (f, fn)}
        if got != who:
            wrong.append(f"{fn} is named by {sorted(got ^ who)} too/no more")
        wrong += [f"{fn} is reached from {n}, which is on no list"
                  for n in sorted(got) if n not in known]
    return wrong


_srcs = {}
for _f in sorted(os.listdir(_APP)):
    if _f.endswith(".py"):
        with open(os.path.join(_APP, _f), encoding="utf-8") as _fh:
            _srcs[_f] = _fh.read()
_wrong = _judge(_srcs)
for _line in _wrong:
    print(f"      → {_line}", file=_OUT)
checks["every place in app/ that stops, starts, restarts, renames, "
       "removes, creates or composes up a container is on the list: it "
       "tells a waiting cleanup, is reached only through one that does, "
       "or is Docksentry's own"] = _wrong == []
# The list can fail: a new sender, a door that lost its word, a helper
# with a new caller.
_new = dict(_srcs, **{"new_door.py": (
    "def swap_in(backend, name):\n"
    "    backend.stop(name, timeout=30)\n")})
checks["…a new function that stops a container is found"] = (
    _judge(_new) == ["new: new_door.py swap_in ['.stop()']"])
_new = dict(_srcs, **{"new_door.py": (
    "def argv(name):\n    return ['restart', '-t', '30', name]\n")})
checks["…and one that only builds the argv for it"] = (
    _judge(_new) == ["new: new_door.py argv ['[restart -t …]']"])
_new = dict(_srcs, **{"lifecycle.py": _srcs["lifecycle.py"].replace(
    "    with cleanup_queue.touching(backend, name):\n"
    "        return _verb(", "    if True:\n        return _verb(")})
checks["…a door that no longer says the word is found"] = (
    _judge(_new) == ["says nothing to the cleanup: lifecycle.py _run"])
_new = dict(_srcs, **{"new_door.py": (
    "def by_the_side(checker, name):\n"
    "    return checker._stop_container(name)\n")})
checks["…and a new caller of a helper that sits behind the doors"] = (
    len(_judge(_new)) == 2
    and all("_stop_container" in x and "new_door.py" in x
            for x in _judge(_new)))

failed = [k for k, v in checks.items() if not v]
for k, v in checks.items():
    print(f"  {'PASS' if v else 'FAIL'} {k}", file=_OUT)
print("FAIL" if failed else "PASS", file=_OUT)
_OUT.flush()
sys.exit(1 if failed else 0)
