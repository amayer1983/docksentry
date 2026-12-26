#!/usr/bin/env python3
"""A queued self-update, the swap's records, and the cleanup queue (F4).

Audit 3.0, findings A02, A85, A87/A91, A88, A89 and A92. Each measured
on a5b226e before anything changed (scratchpad f4):

  * A02: a self-update queued behind a release that hands nothing on
    stayed queued with the lock free. The automatic self-update check
    gives its lock back without `after`; a /selfupdate asked during it
    answered "queued" and then nothing, and a /cleanup asked during it
    waited behind that self-update with no end. The same behind a
    direct /selfupdate that found nothing new: its own release kicks
    the drainer and the cleanup, never the self-update queued during
    it. And when the last release came between the failed claim of a
    /selfupdate and the line that queues it, nothing was left to start
    it either. When the automatic check itself breaks, the queued
    self-update is now cancelled and says so (it stayed queued, unsaid).
  * A87/A91: `swap` writes the marker, and the caller has written the
    history row ("→ ?", success), before `_build_run_args` and the
    `docker rm -f <name>_updater` with its 10-second timeout. When one
    of those raised, the exception went up through `start`, the
    records stayed, nobody was told after "restarting", and the next
    start turned the row into a successful "vX → vX".
  * A88: a /cleanup that came while a scheduled pass held the drainer
    between two hosts' batches pruned at once, holding every host; the
    next host's claim, asked during that prune, was refused.
    docs/configuration.md says a cleanup waits for a scheduled run to
    finish all its hosts.
  * A89: a cleanup asked for during a self-update's swap is not queued.
    Right on a5b226e, but no procedure saw the swap test go missing.
  * A92: "I'll do it manually" rewrote pending_updates.json without
    `pending.LOCK`; a single update's removal that landed between its
    read and its write came back.
  * A85: a container that was already unhealthy before the updates, or
    a one-shot job that exits while the cleanup waits, keeps the queued
    cleanup's gate from passing. Measured, and it is what my decision of
    28.11.2026 asks for ("erst wenn die Container alle sauber laufen und
    sicher auf healthy stehen"): pinned here as it is, not changed.

Real `UpdateEngine`, real claim, release, queue and cleanup gate, the
real `selfupdate.start`/`run_queued`/`swap`, the real
`TelegramBot.check_selfupdate_auto` and `_cb_update_skip` on stand-in
`self`s. Stand-ins replace the environment only: hosts answering `ps`
and `inspect` from a table, `docker` answering from a script, a clock
handed to the gate.
"""

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import types

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

checks = {}
_OUT = sys.stdout


def attempt(fn, *a, **kw):
    """`(True, result)`, or `(False, the exception)`: what raised on the
    old code is a red line here, not a traceback."""
    try:
        return True, fn(*a, **kw)
    except Exception as e:                                  # noqa: BLE001
        return False, e


def quiet(fn, *a, **kw):
    with contextlib.redirect_stdout(io.StringIO()):
        return fn(*a, **kw)


def en(key, **kw):
    from i18n import get_translator
    return get_translator("en")(key, **kw)


# ── the world (the shape of test_cleanup_queue.py's) ────────────────────
class Clock:
    def __init__(self):
        self.now = 0.0
        self.lock = threading.Lock()
        self.sleeps = 0
        self.on_sleep = None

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
    def __init__(self, host):
        self.host = host
        self.ctr = {}

    def add(self, name, health="", status="running"):
        self.ctr[name] = {"status": status, "health": health,
                          "restarts": 0, "started": "2026-11-28T10:00:00Z"}

    def ps(self, *, all=False, quiet=False, fmt=None, timeout=None):
        return R(0, "".join(f"{n}\n" for n, c in self.ctr.items()
                            if c["status"] == "running"))

    def inspect(self, refs, *, fmt=None, timeout=None):
        refs = [refs] if isinstance(refs, str) else list(refs)
        out, rc = [], 0
        for n in refs:
            c = self.ctr.get(n)
            if c is None:
                rc = 1
                continue
            out.append(f"/{n}\t{c['status']}\t{c['health']}\t"
                       f"{c['restarts']}\t{c['started']}")
        return R(rc, "".join(x + "\n" for x in out),
                 "" if rc == 0 else "Error: no such object")


class World:
    def __init__(self):
        self.lock = threading.Lock()
        self.pruned = []
        # `(in_prune, go)`: a prune sets the first and waits for the
        # second, so a claim can be made while it runs (A88).
        self.gap = None


class Checker:
    def __init__(self, host, world, engine_ref):
        self.host = host
        self.world = world
        self.backend = Backend(host)
        self.engine_ref = engine_ref

    def _is_trust_running(self, name):
        return False

    def cleanup_images(self):
        gap = self.world.gap
        if gap is not None:
            gap[0].set()
            gap[1].wait(10)
        with self.world.lock:
            self.world.pruned.append(self.host)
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
    from config import Config
    from container_store import ContainerStore
    from update_engine import UpdateEngine
    tmp = tempfile.mkdtemp(prefix="f4-")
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
    eng._enrich_with_source_url = lambda us: None
    clk = Clock()
    eng._gate_clock = clk.clock
    eng._gate_sleep = clk.sleep
    return eng, world, reg, config, clk


def ask(eng, reg, hosts, got, channel="telegram"):
    """A cleanup through the walk every front end uses."""
    import container_flags
    return container_flags.cleanup(
        [reg.get(h) for h in hosts], checker_for=lambda h: h.checker,
        guarded_run=eng.cleanup_guarded,
        queue=lambda hs: eng.queue_cleanup(
            hs, checker_for=lambda h: h.checker, deliver=got.append,
            channel=channel))


def keys_of(outcome):
    return [r.key or r.text for r in getattr(outcome, "replies", ())]


def flat(got):
    out = []
    for o in got:
        for r in getattr(o, "replies", ()):
            out.append((r.key or r.text, getattr(r.host, "name", None)))
    return out


def settle(eng, flag, timeout=8.0):
    """Until `flag()` holds and no gate thread runs, or nothing more can
    come: no gate alive and nothing that would start one (`kick` finds
    the waiting cleanup blocked, or none waits) for half a second."""
    import cleanup_queue
    end = time.monotonic() + timeout
    idle_since = None
    while time.monotonic() < end:
        t = getattr(eng, "_cleanup_thread", None)
        idle = t is None or not t.is_alive()
        if flag() and idle:
            return True
        if idle:
            if idle_since is None:
                idle_since = time.monotonic()
            elif time.monotonic() - idle_since > 0.5:
                return flag()
        else:
            idle_since = None
        time.sleep(0.005)
    return False


def snapped(eng, timeout=5.0):
    e = getattr(eng, "_queued_cleanup", None)
    for t in list(getattr(e, "snappers", ()) or ()):
        t.join(timeout)


import selfupdate                                            # noqa: E402
from telegram_bot import TelegramBot                         # noqa: E402

REAL_RUN = selfupdate.run


def su_ctx(eng, cfg, told):
    ctx = selfupdate.Context(eng, cfg,
                             say=lambda text, skip=(): told.append(text))
    eng.selfupdate_ctx = ctx            # as main.py wires it
    return ctx


# ═════ 1. A02: the automatic check releases without `after` ═════════════
eng, w, reg, cfg, clk = build()
told, ran, got = [], [], []
ctx = su_ctx(eng, cfg, told)
mid = {}


def _nothing_new(ctx_, target=None, reply_to=None):
    ran.append(target)


def _auto_locked(defer_check=False):
    # What happens while the check pulls our own image (up to 300 s):
    # somebody sends /selfupdate, somebody sends /cleanup.
    quiet(selfupdate.start, ctx)
    mid["queued"] = eng._queued_selfupdate is not None
    mid["cleanup"] = attempt(quiet, ask, eng, reg, ["local", "nas"], got)
    return False


bot = types.SimpleNamespace(
    engine=eng, _check_selfupdate_auto_locked=_auto_locked,
    _run_queued_selfupdate=lambda: selfupdate.run_queued(ctx))
selfupdate.run = _nothing_new
try:
    ok1, applied1 = attempt(quiet, TelegramBot.check_selfupdate_auto, bot,
                            defer_check=True)
    done1 = settle(eng, lambda: bool(w.pruned))
    for _ in range(3):
        quiet(eng.sweep_queue, eng.kick_drain)
    done1 = settle(eng, lambda: bool(w.pruned)) or done1
finally:
    selfupdate.run = REAL_RUN
_c1 = mid.get("cleanup", (False, None))
checks["a /selfupdate and a /cleanup during the automatic self-update "
       "check are both answered 'queued'"] = (
    ok1 and mid.get("queued") is True and _c1[0]
    and keys_of(_c1[1]) == ["cleanup_queued"])
checks["…the queued self-update starts once the check gives the lock "
       "back, although that release hands nothing on"] = (
    ok1 and ran == [None] and eng._queued_selfupdate is None)
checks["…and the queued cleanup runs after it, on every host it was "
       "asked for"] = (
    done1 and sorted(w.pruned) == ["local", "nas"]
    and getattr(eng, "_queued_cleanup", "missing") is None
    and not eng._update_lock.locked())
if not (ran == [None] and sorted(w.pruned) == ["local", "nas"]):
    print(f"      → auto check: ran {ran}, queued "
          f"{eng._queued_selfupdate!r}, pruned {w.pruned}", file=_OUT)

# ═════ 1a. …and when the automatic check itself breaks ═════════════════
# The same release, in the check's exception unwind: the queued
# self-update is not started on top of the crash but cancelled, and
# whoever asked for it hears that. On a5b226e it stayed queued for good
# with nothing said; F4's release default hands it to `run_queued`,
# which cancels it in a crash (measured on 7861c6d in the F4 review).
eng, w, reg, cfg, clk = build()
told, ran = [], []
ctx = su_ctx(eng, cfg, told)


def _auto_breaks(defer_check=False):
    quiet(selfupdate.start, ctx)     # /selfupdate during the pull
    raise RuntimeError("pull broke")


bot = types.SimpleNamespace(
    engine=eng, _check_selfupdate_auto_locked=_auto_breaks,
    _run_queued_selfupdate=lambda: selfupdate.run_queued(ctx))
selfupdate.run = _nothing_new
try:
    ok1a, out1a = attempt(quiet, TelegramBot.check_selfupdate_auto, bot)
finally:
    selfupdate.run = REAL_RUN
checks["a /selfupdate queued during an automatic check that breaks is "
       "cancelled, not started on top of it nor left queued, and says so"] = (
    not ok1a and isinstance(out1a, RuntimeError) and ran == []
    and eng._queued_selfupdate is None
    and en("selfupdate_queued") in told
    and en("selfupdate_queue_cancelled") in told
    and not eng._update_lock.locked())
if en("selfupdate_queue_cancelled") not in told:
    print(f"      → broken auto check: ran {ran}, queued "
          f"{eng._queued_selfupdate!r}, told {told}", file=_OUT)

# ═════ 1b. A02: a direct /selfupdate that finds nothing new ════════════
eng, w, reg, cfg, clk = build()
told, ran = [], []
ctx = su_ctx(eng, cfg, told)


def _second_during(ctx_, target=None, reply_to=None):
    ran.append(target)
    if len(ran) == 1:
        # A second /selfupdate while the first one pulls.
        selfupdate.start(ctx, "latest")


selfupdate.run = _second_during
try:
    ok1b, _ = attempt(quiet, selfupdate.start, ctx)
finally:
    selfupdate.run = REAL_RUN
checks["a /selfupdate asked while another one runs starts once that one "
       "finds nothing new and gives the lock back"] = (
    ok1b and ran == [None, "latest"] and eng._queued_selfupdate is None
    and not eng._update_lock.locked())
checks["…saying it is queued, then that it starts"] = (
    ok1b and en("selfupdate_queued") in told
    and en("selfupdate_dequeued") in told
    and told.index(en("selfupdate_queued"))
    < told.index(en("selfupdate_dequeued")))

# ═════ 1c. A02: the last release lands between its claim and its queue ══
eng, w, reg, cfg, clk = build()
told, ran = [], []
ctx = su_ctx(eng, cfg, told)


class RacyLock:
    """The engine's lock, but the first failed `acquire` lets the holder
    give it back before it answers: the moment between `start`'s failed
    claim and the line that queues the self-update."""

    def __init__(self, lock, on_fail):
        self._lock = lock
        self.on_fail = on_fail

    def acquire(self, blocking=True, timeout=-1):
        got = self._lock.acquire(blocking=blocking)
        f = self.on_fail
        if not got and f is not None:
            self.on_fail = None
            f()
        return got

    def __getattr__(self, name):
        return getattr(self._lock, name)


quiet(eng.claim_update)                     # a batch holds every host
eng._update_lock = RacyLock(
    eng._update_lock,
    lambda: eng.release_update(after=lambda: selfupdate.run_queued(ctx)))
selfupdate.run = _nothing_new
try:
    ok1c, _ = attempt(quiet, selfupdate.start, ctx)
finally:
    selfupdate.run = REAL_RUN
checks["a /selfupdate whose claim fails just before the last release "
       "still starts, instead of waiting queued with the lock free"] = (
    ok1c and ran == [None] and eng._queued_selfupdate is None
    and not eng._update_lock.locked())

# ═════ 2. A87/A91: a swap that breaks after the marker and the row ══════
HELPER = "docksentry_updater"


class Daemon:
    """`docker` for `run` and `swap`. `rm_raises`: the removal of a
    leftover helper times out."""

    def __init__(self, rm_raises=True, run_rc=0, run_hangs=False,
                 on_launch=None):
        self.rm_raises = rm_raises
        self.run_rc = run_rc            # what the helper's launch answers
        self.run_hangs = run_hangs      # …or it times out
        self.on_launch = on_launch      # called when the helper launches
        self.launched = False

    def run(self, args, **kw):
        a = list(args)
        if a[:2] == ["docker", "inspect"]:
            return R(0, "sha256:new||2026-11-30")
        if a[:3] == ["docker", "image", "inspect"]:
            return R(1)
        if a == ["docker", "rm", "-f", HELPER] and self.rm_raises:
            raise subprocess.TimeoutExpired(a, 10)
        if a[:3] == ["docker", "run", "-d"]:
            if self.run_hangs:
                raise subprocess.TimeoutExpired(a, 30)
            self.launched = self.run_rc == 0
            if self.on_launch is not None:
                self.on_launch()
            return R(self.run_rc, err="" if self.run_rc == 0
                     else "Error: no such image docker:cli")
        return R(0)


@contextlib.contextmanager
def daemon(d, build_raises=False):
    from update_checker import UpdateChecker as UC
    saved = (selfupdate.subprocess, UC.inspect_self, UC._image_config,
             UC._cgroup_version, UC.image_version_label, UC._build_run_args)
    selfupdate.subprocess = types.SimpleNamespace(
        run=d.run, SubprocessError=subprocess.SubprocessError,
        TimeoutExpired=subprocess.TimeoutExpired)
    UC.inspect_self = staticmethod(lambda *a, **k: {
        "Name": "/docksentry", "Image": "sha256:old",
        "Created": "2026-11-01T00:00:00Z",
        "Config": {"Image": "ghcr.io/x/docksentry:latest", "Env": [],
                   "Labels": {}},
        "HostConfig": {"Binds": [], "NetworkMode": "bridge"},
        "Mounts": [], "NetworkSettings": {"Networks": {}}})
    UC._image_config = staticmethod(lambda *a, **k: {})
    UC._cgroup_version = classmethod(lambda cls, backend=None: 2)
    UC.image_version_label = staticmethod(lambda *a, **k: "")
    if build_raises:
        def _broken(*a, **k):
            raise ValueError("HostConfig has no Binds list")
        UC._build_run_args = staticmethod(_broken)
    try:
        yield
    finally:
        (selfupdate.subprocess, UC.inspect_self, UC._image_config,
         UC._cgroup_version, UC.image_version_label,
         UC._build_run_args) = saved


def _rows(cfg):
    try:
        with open(cfg.history_file, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return []


for label, rm_raises, build_raises, err in (
        ("the removal of a leftover helper times out",
         True, False, "timed out after 10 seconds"),
        ("the run arguments cannot be built",
         False, True, "HostConfig has no Binds list")):
    eng, w, reg, cfg, clk = build()
    told = []
    ctx = su_ctx(eng, cfg, told)
    d = Daemon(rm_raises=rm_raises)
    with daemon(d, build_raises=build_raises):
        ok2, out2 = attempt(quiet, selfupdate.start, ctx)
    rows = _rows(cfg)
    last = rows[-1] if rows else {}
    restarting = any(en("selfupdate_restarting") in t for t in told)
    said_off = [t for t in told
                if t.startswith(en("selfupdate_not_happened", error="")
                                .split("(")[0])]
    checks[f"{label} in the swap: the self-update says, on every channel "
           f"that heard 'restarting', that it did not happen"] = (
        ok2 and restarting and len(said_off) == 1 and err in said_off[0]
        and not d.launched)
    checks[f"…({label}) its marker is taken back"] = (
        ok2 and not os.path.exists(cfg.selfupdate_marker_file))
    checks[f"…({label}) and its history row says it did not happen, "
           f"which the next start leaves alone"] = (
        ok2 and last.get("success") is False
        and "did not happen" in (last.get("detail") or "")
        and selfupdate.fill_in_version(cfg.history_file, "9.9.9") is False)
    # Pinned, not part of the fix: on a5b226e `start`'s `finally` gave
    # the lock back too, and the flag was not up yet, whether or not
    # `start` raised. So no `ok2` here.
    checks[f"…({label}) the lock is free and the swap flag down, "
           f"as before"] = (
        not eng._update_lock.locked() and eng._swap_in_flight is False)
    if not ok2:
        print(f"      → {label}: start raised {out2!r}; marker "
              f"{os.path.exists(cfg.selfupdate_marker_file)}, row "
              f"{last.get('success')} {last.get('detail')!r}", file=_OUT)

# ═════ 2a. …the same in the automatic check, and the scheduler after it ═
# F4 review: once `swap` stopped raising here (A87/A91), the automatic
# check still answered "applied" after a swap that had not happened, and
# the scheduler's loop ended with that tick: no more scheduled checks,
# disk checks or monitor until a restart, while every channel had just
# heard that the self-update did not happen, and the deferred-check
# marker stayed behind. Measured on 5e04b2d (the review's probe): loop
# sleeps after the tick 0, hosts walked none. On a5b226e `swap` raised,
# the tick caught it and walked the hosts. The other ways `swap` says
# "did not happen" (a helper that fails to start, a launch that times
# out) already returned "applied" there.
# Real `Scheduler._run` and `_tick`, the real `check_selfupdate_auto`
# and its body on a stand-in bot, the real `swap`.
import scheduler                                             # noqa: E402
import telegram_bot                                          # noqa: E402
from datetime import datetime as _datetime                   # noqa: E402


class _Minute(_datetime):
    """The scheduler's clock in `_auto_tick`, held on one minute. With the
    real `datetime.now()` the loop's three rounds ran a second tick
    whenever they crossed a minute, and four cells read two answers and
    two walks: measured by handing the loop a clock that moves from
    12:00:59 to 12:01:01 after its first round (scratchpad probe), and
    in 4 of 2000 runs beside the full suite."""
    @classmethod
    def now(cls, tz=None):
        return _datetime(2026, 12, 1, 12, 0, 30)


def _auto_tick(d, build_raises=False):
    """One scheduled tick with AUTO_SELFUPDATE on, a newer image found,
    and `swap` meeting `d`. The loop is let round three times and then
    stopped. What the body answered, what the loop did, what was said."""
    eng, w, reg, cfg, clk = build(hosts=("local",))
    told, answered, walked, sleeps = [], [], [], []
    ctx = su_ctx(eng, cfg, told)
    bot = types.SimpleNamespace(engine=eng, config=cfg, t=ctx.t,
                                enabled=False, notifier=None)
    bot.announce_urgent = told.append
    bot._selfupdate_ctx = lambda: ctx

    def _body(defer_check=False):
        answered.append(TelegramBot._check_selfupdate_auto_locked(
            bot, defer_check))
        return answered[-1]
    bot._check_selfupdate_auto_locked = _body
    bot.check_selfupdate_auto = (
        lambda defer_check=False:
        TelegramBot.check_selfupdate_auto(bot, defer_check))
    bot.handle_autoupdates = lambda u, c: 0

    def _tg_run(args, **kw):
        a = list(args)
        if a[:2] == ["docker", "inspect"]:
            return R(0, "sha256:new||2026-11-30")
        return R(0)                     # the pull of our own image
    cfg.auto_selfupdate = True
    cfg.auto_cleanup = False
    cfg.cron_schedule = "* * * * *"
    cfg.monitor_enabled = False

    class _Chk:
        name = "local"

        def check_all(self):
            walked.append("local")
            return []
    s = scheduler.Scheduler(cfg, _Chk(), bot, hosts=None, engine=eng)
    s._heartbeat = None
    s._check_disk_space = lambda: None
    s._post = lambda *a, **k: None
    # The tick's pass runs on a worker thread of its own. The loop waits
    # for it here before its round goes on, so what the pass answered
    # is known at the first sleep, as it was while the pass ran on the
    # loop's thread; the loop's rounds beside a pass that is still at
    # its self-update are scripts/test_scheduler_offthread.py.
    _real_tick = s._tick

    def _tick_then_wait(minute):
        got = _real_tick(minute)
        worker = getattr(s, "_worker", None)
        if worker is not None:
            worker.join(10)
        return got
    s._tick = _tick_then_wait

    def _sleep(x):
        sleeps.append(x)
        if len(sleeps) >= 3:
            s.running = False
    saved = (telegram_bot.subprocess, scheduler.time, scheduler.datetime,
             selfupdate.older_than_running, selfupdate.HELPER_WAIT)
    telegram_bot.subprocess = types.SimpleNamespace(
        run=_tg_run, SubprocessError=subprocess.SubprocessError,
        TimeoutExpired=subprocess.TimeoutExpired)
    scheduler.time = types.SimpleNamespace(
        sleep=_sleep, monotonic=time.monotonic, time=time.time)
    scheduler.datetime = _Minute
    selfupdate.older_than_running = lambda img: ""
    selfupdate.HELPER_WAIT = 0
    out = io.StringIO()
    try:
        with daemon(d, build_raises=build_raises), \
                contextlib.redirect_stdout(out):
            s.running = True
            t = threading.Thread(target=s._run, daemon=True)
            t.start()
            t.join(10)
            s.running = False
    finally:
        (telegram_bot.subprocess, scheduler.time, scheduler.datetime,
         selfupdate.older_than_running, selfupdate.HELPER_WAIT) = saved
        selfupdate.stopping.clear()
    return types.SimpleNamespace(
        answered=answered, walked=walked, sleeps=len(sleeps),
        alive=t.is_alive(), told=told, log=out.getvalue(),
        deferred=os.path.exists(cfg.deferred_check_file),
        locked=eng._update_lock.locked(), flag=eng._swap_in_flight)


_off = en("selfupdate_not_happened", error="").split("(")[0]
_unsure = en("selfupdate_not_confirmed", seconds="30")[:40]
for label, d, build_raises, said in (
        ("the removal of a leftover helper times out",
         Daemon(rm_raises=True), False, _off),
        ("the run arguments cannot be built",
         Daemon(rm_raises=False), True, _off),
        ("the helper container does not start",
         Daemon(rm_raises=False, run_rc=125), False, _off),
        ("the helper's launch times out",
         Daemon(rm_raises=False, run_hangs=True), False, _unsure)):
    r = _auto_tick(d, build_raises=build_raises)
    heard = any(t.startswith(said) for t in r.told)
    checks[f"automatic self-update, {label}: the check answers that no "
           f"update was applied"] = (r.answered == [False] and heard)
    checks[f"…({label}) and the scheduler goes on: this tick checks the "
           f"hosts, and the loop keeps running"] = (
        r.walked == ["local"] and r.sleeps >= 3 and not r.alive)
    checks[f"…({label}) the deferred-check marker is not left behind"] = (
        r.answered == [False] and not r.deferred)
    checks[f"…({label}) the lock is free and the swap flag down"] = (
        not r.locked and r.flag is False)
    if r.answered != [False] or r.walked != ["local"]:
        print(f"      → {label}: answered {r.answered}, hosts walked "
              f"{r.walked}, loop rounds {r.sleeps}, marker {r.deferred}, "
              f"log {[l for l in r.log.splitlines() if 'elf' in l][-1:]}",
              file=_OUT)

# The control: a helper that starts and stops us is a swap. The tick
# ends there, the marker stays for the new process, the lock stays held.
r = _auto_tick(Daemon(rm_raises=False,
                      on_launch=selfupdate.stopping.set))
checks["automatic self-update whose helper starts and stops us: the check "
       "answers applied, and the tick ends there"] = (
    r.answered == [True] and r.walked == [] and r.sleeps == 0
    and not r.alive)
checks["…its deferred-check marker stays for the new process, and the "
       "lock stays held"] = (r.deferred and r.locked and r.flag is True)

# ═════ 3. A88: a /cleanup between two hosts' batches of a pass ═════════
eng, w, reg, cfg, clk = build()
got, out3 = [], {}
_in_prune, _go3 = threading.Event(), threading.Event()
w.gap = (_in_prune, _go3)            # a prune in the gap stops midway
eng.hold_drain()                     # the pass, on this thread


def _user_cleanup():
    out3["r"] = attempt(quiet, ask, eng, reg, ["local", "nas"], got)


th = threading.Thread(target=_user_cleanup)
th.start()
# Until the /cleanup has answered, or is in the middle of a prune: then
# the pass's next host asks for its claim (nas/web), from this thread.
_end3 = time.monotonic() + 10
while (th.is_alive() and not _in_prune.is_set()
       and time.monotonic() < _end3):
    time.sleep(0.005)
_pruning3 = _in_prune.is_set()
nas_claim = attempt(quiet, eng.claim_update, keys=["nas/web"])
if nas_claim == (True, True):
    quiet(eng.release_update, keys=["nas/web"])
w.gap = None
_go3.set()
th.join(10)
_r3 = out3.get("r", (False, None))
snapped(eng)
time.sleep(0.05)
_early3 = list(w.pruned)
checks["a /cleanup that comes while a scheduled pass is between two "
       "hosts' batches is queued, not run in the gap"] = (
    _r3[0] and keys_of(_r3[1]) == ["cleanup_queued"] and _early3 == [])
checks["…so the pass's next host still gets its claim"] = (
    nas_claim == (True, True))
if nas_claim != (True, True):
    print(f"      → gap: next host's claim {nas_claim!r}, asked while "
          f"the /cleanup was pruning: {_pruning3}", file=_OUT)
quiet(eng.let_drain_go)              # the pass is done
done3 = settle(eng, lambda: len(w.pruned) >= 2)
checks["…and the cleanup runs once the pass is done, on every host it was "
       "asked for"] = (
    done3 and sorted(w.pruned) == ["local", "nas"]
    and flat(got) == [("pruned local", "local"), ("pruned nas", "nas")])

# The pass's own cleanup still runs inside the pass, at once.
eng, w, reg, cfg, clk = build(hosts=("local",))
eng.hold_drain()
ok3b, r3b = attempt(quiet, eng.cleanup_guarded, reg.local.checker)
quiet(eng.let_drain_go)
checks["…while the pass's own cleanup, on the pass's thread, still runs "
       "at once"] = (ok3b and r3b == (True, "pruned local")
                     and w.pruned == ["local"])

# A hold on another thread (the deferred check after a restart) keeps a
# cleanup asked for here back just the same.
eng, w, reg, cfg, clk = build(hosts=("local",))
_held, _go = threading.Event(), threading.Event()


def _deferred():
    eng.hold_drain()
    _held.set()
    _go.wait(10)
    eng.let_drain_go()


th = threading.Thread(target=_deferred)
th.start()
_held.wait(10)
got = []
ok3c, r3c = attempt(quiet, ask, eng, reg, ["local"], got)
snapped(eng)
time.sleep(0.05)
_early3c = list(w.pruned)
_go.set()
th.join(10)
done3c = settle(eng, lambda: bool(w.pruned))
checks["…a pass held on another thread keeps it back too, until that "
       "pass is done"] = (
    ok3c and keys_of(r3c) == ["cleanup_queued"] and _early3c == []
    and done3c and w.pruned == ["local"])

# Two holds on two threads (a pass and the deferred check overlapping):
# the one that lets go first takes only its own hold with it.
eng, w, reg, cfg, clk = build(hosts=("local",))
eng.hold_drain()                     # the pass, on this thread
_held, _go, _gone = threading.Event(), threading.Event(), threading.Event()


def _deferred_d():
    eng.hold_drain()
    _held.set()
    _go.wait(10)
    eng.let_drain_go()
    _gone.set()


th = threading.Thread(target=_deferred_d)
th.start()
_held.wait(10)
_go.set()
_gone.wait(10)
th.join(10)
ok3d, r3d = attempt(quiet, eng.cleanup_guarded, reg.local.checker)
quiet(eng.let_drain_go)
checks["…and when another thread's hold ends first, the pass's own "
       "cleanup still runs at once"] = (
    ok3d and r3d == (True, "pruned local") and w.pruned == ["local"])

# ═════ 4. A89: nothing is queued during a self-update's swap ═══════════
eng, w, reg, cfg, clk = build()
got = []
quiet(eng.claim_update)
eng._swap_in_flight = True           # the helper is swapping us
ok4, out4 = attempt(quiet, ask, eng, reg, ["local", "nas"], got)
checks["a /cleanup during a self-update's swap is not answered "
       "'queued': nothing would ever run it"] = (
    ok4 and "cleanup_queued" not in keys_of(out4)
    and getattr(eng, "_queued_cleanup", "missing") is None
    and w.pruned == [])
checks["…it says busy for each host instead, as before the queue"] = (
    ok4 and keys_of(out4) == ["cleanup_busy"] * 2)
if not (ok4 and keys_of(out4) == ["cleanup_busy"] * 2):
    print(f"      → swap: {keys_of(out4) if ok4 else out4!r}", file=_OUT)
eng._swap_in_flight = False
quiet(eng.release_update)

# ═════ 5. A85, pinned: what the gate counts ════════════════════════════
# Already unhealthy before the updates: the gate does not pass, names
# it, keeps the rollback images; a /cleanup with nothing running then
# prunes at once — what the message tells you to do.
eng, w, reg, cfg, clk = build()
got = []
reg.local.checker.backend.add("legacy", health="unhealthy")
quiet(eng.claim_or_queue, "nas/web")
attempt(quiet, ask, eng, reg, ["local", "nas"], got)
snapped(eng)
quiet(eng.release_update, keys=["nas/web"])
done5 = settle(eng, lambda: bool(got))
p5 = (got[0].replies[0].params or {}) if done5 and got else {}
checks["a container already unhealthy before the updates keeps the "
       "queued cleanup from running, and is named"] = (
    done5 and w.pruned == []
    and [k for k, _h in flat(got)] == ["cleanup_gate_failed"]
    and p5.get("containers") == en("cleanup_gate_unhealthy",
                                   name="`legacy`"))
got2 = []
ok5, out5 = attempt(quiet, ask, eng, reg, ["local", "nas"], got2)
checks["…and /cleanup asked again afterwards runs at once"] = (
    ok5 and keys_of(out5) == ["pruned local", "pruned nas"])

# A one-shot job that ends while the cleanup waits: named as not running.
eng, w, reg, cfg, clk = build(hosts=("local",))
got = []
reg.local.checker.backend.add("backup-job")
quiet(eng.claim_or_queue, "web")
attempt(quiet, ask, eng, reg, ["local"], got)
snapped(eng)
reg.local.checker.backend.ctr["backup-job"]["status"] = "exited"
quiet(eng.release_update, keys=["web"])
done5b = settle(eng, lambda: bool(got))
p5b = (got[0].replies[0].params or {}) if done5b and got else {}
checks["a container that ran when the cleanup was queued and has "
       "stopped since keeps it from running, and is named"] = (
    done5b and w.pruned == []
    and p5b.get("containers") == en("cleanup_gate_down",
                                    name="`backup-job`"))

# ═════ 6. A92: "I'll do it manually" under the pending lock ════════════
import pending                                               # noqa: E402

d6 = tempfile.mkdtemp(prefix="f4-pending-")
pf = os.path.join(d6, "pending_updates.json")
pending.write(pf, [{"name": "web", "host": "local"},
                   {"name": "web", "host": "nas"},
                   {"name": "db", "host": "nas"}])
stub = types.SimpleNamespace(
    hosts=types.SimpleNamespace(is_multi=True),
    config=types.SimpleNamespace(pending_file=pf),
    t=lambda k, **kw: k, remove_buttons=lambda *a: None,
    answer_callback=lambda *a: None, send_message=lambda *a, **k: None)
_real_read = pending.read
_rm = {}


def _read_then_remove(path, **kw):
    data = _real_read(path, **kw)
    if "t" not in _rm:
        # nas/web's update ends right now, on another thread.
        def _remove():
            _rm["left"] = pending.remove(pf, [("nas", "web")],
                                         delete_when_empty=False)
        _rm["t"] = threading.Thread(target=_remove)
        _rm["t"].start()
        _rm["t"].join(0.3)
        _rm["during"] = not _rm["t"].is_alive()
    return data


pending.read = _read_then_remove
try:
    ok6, _ = attempt(quiet, TelegramBot._cb_update_skip, stub,
                     {"id": "cb"}, "update_skip", 1, 9, 1, None, None)
finally:
    pending.read = _real_read
if "t" in _rm:
    _rm["t"].join(5)
left6 = sorted(f"{e['name']}@{e['host']}" for e in _real_read(pf))
checks["\"I'll do it manually\" on a multi-host install keeps the other "
       "hosts' entries"] = (ok6 and "db@nas" in left6
                            and "web@local" not in left6)
checks["…and an update that ends while it rewrites the file is not "
       "undone: its entry stays gone"] = (ok6 and left6 == ["db@nas"])
checks["…because the removal waits for the rewrite (pending.LOCK)"] = (
    ok6 and _rm.get("during") is False)
if left6 != ["db@nas"]:
    print(f"      → skip: left {left6}, removal ran during the "
          f"rewrite: {_rm.get('during')}", file=_OUT)

failed = [k for k, v in checks.items() if not v]
for k, v in checks.items():
    print(f"  {'✅' if v else '❌'} {k}", file=_OUT)
print("FAIL" if failed else "PASS", file=_OUT)
_OUT.flush()
sys.exit(1 if failed else 0)
