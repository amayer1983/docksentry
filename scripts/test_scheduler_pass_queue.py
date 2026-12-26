#!/usr/bin/env python3
"""A queued update waits for the whole scheduled pass, not its first host.

Since Q13 every release of the update lock kicks the engine's drainer.
The scheduler's pass is not one claim, though: the automatic
self-update check claims and releases, then `handle_autoupdates` claims
and releases once per host, then the post-update cleanup and the
disk-warning cleanup claim and release again. Each of those releases
kicked the drainer, and a queued update (one somebody tapped while the
pass held the lock) took the lock in the gap on its own thread. The
next host's `handle_autoupdates` then failed its claim and printed
"Auto-update skipped: another update flow is running" — every host
after the first lost its unattended updates until the next cron match,
usually a day later (Q13 review, measured on d165e6e: 6 of 6 runs).

So the scheduler holds the drainer back for the length of a pass: kicks
that land meanwhile are kept, and the end of the pass lets them go
(`_run_pass`, on the pass's worker thread since beta.4; until then
`_after_tick` did). Driven here through the real `_run` with a real
TelegramBot and engine; stood in for are the wall clock and the sleep,
the hosts' `check_all`, the container work (`_process_update_batch`),
the queued update's work (`_drain_one`) and the docker calls behind
the cleanup and the disk check.

- three hosts, a tap queued during the first host's batch: both hosts
  with updates run, nothing says "skipped", the cleanup after the
  updates runs, and the tap runs once, after all of it;
- a tap during the last host's batch: the post-update cleanup still
  runs, and the tap after it;
- the disk warning's cleanup is no step of the pass any more: the loop
  asks for it, and after a pass with a tap queued it waits in the
  cleanup queue behind that tap; with nothing queued it runs at once;
- the same with the queue filled during the automatic self-update
  check, which releases first;
- an applied self-update ends the pass and the loop, and leaves no hold
  behind: the tap still runs;
- the deferred check after a self-update restart walks the hosts the
  same way, on its own thread, and holds the drainer back too;
- a pass that raises after its hold lets the hold go on its way out,
  and later releases kick as before;
- the other direction: outside a pass, a release still starts the
  drainer at once, and so does a hold that is let go.

The hold stops a new drainer, not one that already runs, and that one
holds its host while the pass claims every host: measured before
beta.4, a pass that began while a drainer was inside its first entry
skipped both of two hosts. Since then a batch that finds the lock held
is put back and tried once more after the walk's last host:

- a drainer that is through by then: every put-back batch runs, in the
  walk's order, nothing says "skipped", the cleanups run;
- a drainer still at work then, or somebody's update holding the lock
  through the whole pass: "skipped", once per host, in the old words,
  and nothing waited;
- what the drainer updated meanwhile is not updated a second time, a
  major update answered meanwhile is left alone, and a pending list
  that cannot be read updates nothing;
- the "updates available" message of a put-back host is sent once;
- a walk that breaks after its first host still gives that host's
  batch its second try, and a second try that raises is that host's
  error and leaves the next one to run.

Exits non-zero on any failure.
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
from datetime import datetime, timedelta

HERE = os.path.dirname(__file__)
APP = os.path.join(HERE, "..", "app")
sys.path.insert(0, APP)

import notify_retry                                          # noqa: E402
import scheduler                                             # noqa: E402
import weekly_report                                         # noqa: E402
from container_store import ContainerStore                   # noqa: E402
from telegram_bot import TelegramBot                         # noqa: E402

checks = {}


def check(label, ok, why=""):
    checks[label] = bool(ok)
    if not ok and why:
        print(f"      → {label}: {why}")


#: How long a host's `check_all` and the docker df behind the disk check
#: take. Long enough that a drainer started by the release before it has
#: claimed the lock by then (it did on the old code in every run), short
#: enough to keep the procedure quick.
LATENCY = 0.15
#: How long the queued update's own work takes: longer than the last
#: host's check and the disk check together, so a drainer started at the
#: last host's release would still hold the lock at both cleanups.
DRAIN_TIME = 0.6


def _world(auto_selfupdate=False, tap_on="web"):
    d = tempfile.mkdtemp()
    cfg = types.SimpleNamespace(
        bot_token="x", chat_id="1", language="en", debug=False,
        container_cli="docker", auto_update_all=False, update_policy="all",
        channel_telegram_enabled=True, bot_label="", telegram_topic_id="",
        quiet_hours_start="", quiet_hours_end="",
        data_dir=d, pending_file=os.path.join(d, "p.json"),
        history_file=os.path.join(d, "h.json"),
        maintenance_file=os.path.join(d, "maintenance.json"),
        deferred_check_file=os.path.join(d, "deferred.json"),
        cron_schedule="* * * * *", monitor_enabled=False,
        disk_check_interval_seconds=300, monitor_interval_seconds=60,
        auto_selfupdate=auto_selfupdate, auto_cleanup=True,
        disk_warn_auto_cleanup=True)
    for n in ("pinned", "autoupdate", "update_windows", "ask_before_major",
              "trust_running", "cooldown", "protect_stop", "major_pending",
              "groups", "notes", "links"):
        setattr(cfg, f"{n}_file", os.path.join(d, f"{n}.json"))
    store = ContainerStore(cfg)
    bot = TelegramBot(cfg, store)
    bot.send_message = lambda text, *a, **k: None
    bot.announce = lambda text, *a, **k: None
    bot.notify_updates = lambda upd, **k: None
    bot.notifier = None
    bot.link_resolver = types.SimpleNamespace(
        resolve_container_link=lambda *a, **k: "")
    eng = bot.engine
    w = types.SimpleNamespace(cfg=cfg, bot=bot, eng=eng, events=[],
                              ev_lock=threading.Lock(), tapped=False)

    def ev(name):
        with w.ev_lock:
            w.events.append(name)
    w.ev = ev

    def tap():
        # Somebody taps a container while the pass holds the lock.
        if not w.tapped:
            w.tapped = True
            claimed, _busy, _p = eng.claim_or_queue("tapped")
            ev("queued" if not claimed else "tap claimed?!")

    w.tap = tap

    def drain_one(key):
        ev(f"drain:{key}")
        time.sleep(DRAIN_TIME)
        return None
    eng._drain_one = drain_one

    def batch(updates, checker, *, auto, **_k):
        names = [u["name"] for u in updates]
        ev("batch:" + ",".join(names))
        if names == [tap_on]:
            tap()
        return ([f"ok {n}" for n in names], len(names), [])
    bot._process_update_batch = batch

    for n in ("web", "db"):
        store.toggle_auto(n)

    class _Host:
        def __init__(self, name, updates):
            self.name, self.updates = name, updates

        def check_all(self):
            time.sleep(LATENCY)
            ev(f"check:{self.name}")
            return [dict(u) for u in self.updates]

        def get_container_labels(self, name):
            return {}

        def label_bool(self, labels, key):
            return None

    class _Local:
        def check_disk_usage(self):
            time.sleep(LATENCY)
            return "warn", 95, 1.0

        def reclaimable_bytes(self):
            return 0

        def cleanup_images(self):
            ev("cleanup")
            return True, "✅ cleaned"

    w.hosts = [(_Host("a", [{"name": "web", "image": "nginx:1",
                             "host": "local"}]), "a"),
               (_Host("b", [{"name": "db", "image": "pg:1",
                             "host": "local"}]), "b"),
               (_Host("c", []), "c")]
    s = scheduler.Scheduler(cfg, _Local(), bot, engine=eng)
    s._checkers = lambda: list(w.hosts)
    w.s = s
    return w


def _settle(w, timeout=5.0):
    """Wait until the drainer has finished (or never started)."""
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if getattr(w.eng, "_drainer", None) is None:
            time.sleep(0.05)
            if getattr(w.eng, "_drainer", None) is None:
                return True
        time.sleep(0.02)
    return False


def _pass_over(w, timeout=20.0):
    """Wait for the cron pass the loop started (its worker thread)."""
    worker = getattr(w.s, "_worker", None)
    if worker is None:
        return True
    worker.join(timeout)
    return not worker.is_alive()


def _disk_cleanup_waits(w):
    """Whether a cleanup waits in the engine's cleanup queue, taken off
    again: its gate looks at the containers for at least 30 s of real
    time before it prunes, which no row here waits for, and a gate left
    behind would go on looking at this world's stand-in checker."""
    if getattr(w.eng, "_queued_cleanup", None) is None:
        return False
    import cleanup_queue
    cleanup_queue.drop(w.eng, "cleanup_queue_dropped_stopping")
    return True


_BASE = datetime(2026, 11, 20, 3, 0, 0)


def run_pass(w):
    """One round of the real `_run` in a cron minute, with the pass it
    starts; returns the log.

    The pass runs on a worker thread of its own since beta.4. Here the
    loop waits for it right after starting it and then goes on with its
    round, so "the disk check" is the first thing after the pass, as it
    was while the pass ran on the loop's thread, and the rows that hang
    a hook on it still mean "after the walk". The round beside a pass
    that is still running is scripts/test_scheduler_offthread.py."""
    clk = {"t": 1000.0}
    real_tick = w.s._tick

    def tick(minute):
        got = real_tick(minute)
        w.pass_over = _pass_over(w)
        return got
    w.s._tick = tick

    class _Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return _BASE + timedelta(seconds=clk["t"] - 1000.0)

    def fake_sleep(sec):
        # What the pass left behind at its own sleep, before `_run`'s
        # way out has had a say: a pass must let its hold go itself.
        w.at_sleep = dict(
            holds=getattr(w.eng, "_drain_holds", None),
            drainer=getattr(w.eng, "_drainer", None) is not None
            or "drain:tapped" in w.events)
        clk["t"] += sec
        w.s.running = False

    saved = (scheduler.time, weekly_report.maybe_send_weekly_report,
             notify_retry.flush, scheduler.datetime)
    scheduler.datetime = _Clock
    scheduler.time = types.SimpleNamespace(
        monotonic=lambda: clk["t"], sleep=fake_sleep, time=lambda: clk["t"])
    weekly_report.maybe_send_weekly_report = lambda *a, **k: False
    notify_retry.flush = lambda *a, **k: (0, 0)
    w.s.running = True
    log = io.StringIO()
    try:
        with contextlib.redirect_stdout(log):
            w.s._run()
            _settle(w)
            w.disk_cleanup_queued = _disk_cleanup_waits(w)
    finally:
        (scheduler.time, weekly_report.maybe_send_weekly_report,
         notify_retry.flush, scheduler.datetime) = saved
        w.s._tick = real_tick
    return log.getvalue()


def _skips(log):
    return [line for line in log.splitlines() if "skipped" in line]


# ── three hosts, a tap during the first host's batch ─────────────────
w = _world()
log = run_pass(w)
ev = list(w.events)
check("every host with updates runs its unattended batch",
      "batch:web" in ev and "batch:db" in ev, f"events {ev}")
check("…and nothing in the pass says it skipped",
      not _skips(log), f"skips {_skips(log)}")
check("the cleanup after the updates runs inside the pass, before the tap",
      ev.count("cleanup") == 1 and "drain:tapped" in ev
      and ev.index("cleanup") < ev.index("drain:tapped"), f"events {ev}")
# The disk warning's cleanup was a step of the pass while the loop ran
# the pass itself: it pruned under the pass's hold, before the tap. The
# loop asks for it now, the hold is the pass's worker's, and after the
# pass the tap goes first: the cleanup waits in the cleanup queue, as
# any cleanup does that finds an update ahead of it.
check("the disk warning's cleanup is the loop's: it finds the tap ahead "
      "and waits in the cleanup queue",
      getattr(w, "disk_cleanup_queued", False)
      and "Disk auto cleanup queued" in log
      and "Disk auto cleanup skipped" not in log,
      f"queued {getattr(w, 'disk_cleanup_queued', None)}, log {log!r}")
check("the tapped update runs once, after the whole pass",
      ev.count("drain:tapped") == 1 and ev[-1] == "drain:tapped"
      and ev.index("drain:tapped") > ev.index("check:c"),
      f"events {ev}")
check("…and the queue is empty afterwards",
      w.eng.queued_updates() == [], f"left {w.eng.queued_updates()}")
# The hold is the pass's and ends with it; the loop goes round and
# `_run`'s own way out only comes when the scheduler stops. So the kept
# kick has to be gone when the pass is over (here: by the round's
# sleep, the loop having waited for the pass), or the next passes would
# all run under the hold.
_at = getattr(w, "at_sleep", {})
check("…and the pass let its hold go and started the drainer by the "
      "round's sleep",
      _at.get("holds") == 0 and _at.get("drainer"), f"at sleep {_at}")

# ── a tap during the last host's batch, and the two cleanups ─────────
# The last host's release is the one right before the cleanups. On the
# old code it started the drainer, which held the lock through both of
# them, and each said it skipped.
w = _world(tap_on="db")
log = run_pass(w)
ev = list(w.events)
check("a tap during the last host's batch leaves the cleanup after the "
      "updates to run, and the disk warning's is queued behind the tap",
      ev.count("cleanup") == 1 and not _skips(log)
      and getattr(w, "disk_cleanup_queued", False)
      and "Disk auto cleanup queued" in log,
      f"events {ev}, skips {_skips(log)}, "
      f"queued {getattr(w, 'disk_cleanup_queued', None)}")
check("…and runs once after them",
      ev.count("drain:tapped") == 1 and ev[-1] == "drain:tapped",
      f"events {ev}")

# ── the queue filled during the automatic self-update check ──────────
w = _world(auto_selfupdate=True)


def _su_locked(defer_check=False):
    w.ev("selfupdate")
    w.tap()
    return False


w.bot._check_selfupdate_auto_locked = _su_locked
log = run_pass(w)
ev = list(w.events)
check("a tap during the self-update check does not take the first "
      "host's batch",
      ev[:2] == ["selfupdate", "queued"] and "batch:web" in ev
      and "batch:db" in ev and not _skips(log),
      f"events {ev}, skips {_skips(log)}")
check("…and runs once after the pass",
      ev.count("drain:tapped") == 1 and ev[-1] == "drain:tapped",
      f"events {ev}")

# ── an applied self-update leaves no hold behind ─────────────────────
w = _world(auto_selfupdate=True)


def _su_applied(defer_check=False):
    w.ev("selfupdate")
    w.tap()
    return True


w.bot._check_selfupdate_auto_locked = _su_applied
log = run_pass(w)
ev = list(w.events)
check("an applied self-update leaves the pass before any host",
      "batch:web" not in ev and "Self-update applied" in log,
      f"events {ev}")
check("…and the drainer is not held back after it",
      ev.count("drain:tapped") == 1, f"events {ev}")

# ── the deferred check after a restart ───────────────────────────────
w = _world()
with open(w.cfg.deferred_check_file, "w", encoding="utf-8") as f:
    json.dump({"trigger_time": datetime.now().isoformat()}, f)
started = []
_real_threading, _real_time = scheduler.threading, scheduler.time


class _Thread(threading.Thread):
    def start(self):
        started.append(self)
        super().start()


scheduler.threading = types.SimpleNamespace(Thread=_Thread)
scheduler.time = types.SimpleNamespace(sleep=lambda s: None,
                                       monotonic=time.monotonic,
                                       time=time.time)
log = io.StringIO()
try:
    with contextlib.redirect_stdout(log):
        w.s._resume_deferred_check()
        for t in started:
            t.join(5)
        _settle(w)
finally:
    scheduler.threading, scheduler.time = _real_threading, _real_time
ev = list(w.events)
check("the deferred check runs every host with updates",
      len(started) == 1 and "batch:web" in ev and "batch:db" in ev
      and not _skips(log.getvalue()),
      f"threads {len(started)}, events {ev}, skips {_skips(log.getvalue())}")
check("…and the tap runs once, after its last host",
      ev.count("drain:tapped") == 1 and ev[-1] == "drain:tapped",
      f"events {ev}")

# ── a pass that raises after its hold ────────────────────────────────
# The hold is the pass's, and so is letting it go. Measured on cbd4790:
# a host list that raised after the first host left `_run` with the hold
# still counted, and from then on no release anywhere (Telegram, Web,
# Discord) started a drainer — the queue stayed frozen for good. Whether
# the error then ends `_run` is not what this pins; that the hold does
# not outlive the pass is.
w = _world()
_hosts = list(w.hosts)


def _raising_hosts():
    yield _hosts[0]
    raise RuntimeError("host list blew up")


w.s._checkers = _raising_hosts
try:
    log = run_pass(w)
except RuntimeError:
    log = ""
_settle(w)
ev = list(w.events)
check("a pass that raises after its first host still lets the queue go",
      ev.count("drain:tapped") == 1 and ev[-1] == "drain:tapped",
      f"events {ev}")
check("…and leaves no hold behind on the engine",
      getattr(w.eng, "_drain_holds", 0) == 0
      and not getattr(w.s, "_queue_held", False),
      f"holds {getattr(w.eng, '_drain_holds', None)}, "
      f"pass holds {getattr(w.s, '_queue_held', None)}")
with contextlib.redirect_stdout(io.StringIO()):
    w.eng.claim_update()
    w.eng.claim_or_queue("tapped2")
    w.eng.release_update()
    kicked = getattr(w.eng, "_drainer", None) is not None
    _settle(w)
check("…so a later release outside a pass starts the drainer again",
      kicked and w.events.count("drain:tapped2") == 1
      and w.eng.queued_updates() == [],
      f"started {kicked}, events {w.events}, "
      f"left {w.eng.queued_updates()}")

# ── the other direction: outside a pass a release kicks at once ──────
w = _world()
eng = w.eng
eng.claim_update()
eng.claim_or_queue("tapped")
with contextlib.redirect_stdout(io.StringIO()):
    eng.release_update()
    kicked = getattr(eng, "_drainer", None) is not None
    _settle(w)
check("outside a pass a release starts the drainer at once",
      kicked and w.events.count("drain:tapped") == 1,
      f"started {kicked}, events {w.events}")

w = _world()
eng = w.eng
hold = getattr(eng, "hold_drain", None)
let_go = getattr(eng, "let_drain_go", None)
if hold is not None and let_go is not None:
    with contextlib.redirect_stdout(io.StringIO()):
        hold()
        eng.claim_update()
        eng.claim_or_queue("tapped")
        eng.release_update()
        held = getattr(eng, "_drainer", None) is None
        let_go()
        went = getattr(eng, "_drainer", None) is not None
        _settle(w)
else:
    held = went = False
check("a release while the drainer is held starts nothing",
      held, "no hold_drain/let_drain_go" if hold is None else "")
check("…and letting the hold go starts the drainer it kept",
      went and w.events.count("drain:tapped") == 1,
      f"started {went}, events {w.events}")

w = _world()
eng = w.eng
if hold is not None:
    with contextlib.redirect_stdout(io.StringIO()):
        eng.hold_drain()
        eng.hold_drain()
        eng.claim_update()
        eng.claim_or_queue("tapped")
        eng.release_update()
        eng.let_drain_go()
        still = getattr(eng, "_drainer", None) is None
        eng.let_drain_go()
        went = getattr(eng, "_drainer", None) is not None
        _settle(w)
else:
    still = went = False
check("two holds (a pass and a deferred check) need both let go",
      still and went and w.events.count("drain:tapped") == 1,
      f"held after one {still}, started after two {went}, "
      f"events {w.events}")

# ── a drainer that already runs when the pass begins ─────────────────
# The hold keeps a new drainer back; one that runs goes on, as decided.
# It holds its host, the pass claims every host, and so each host's
# batch found the lock held and was "skipped" until the next cron match
# (measured before beta.4 with a drainer stood still in its first entry:
# two of two). Now the walk puts such a batch back and tries it once
# more after its last host.
SKIP = ("Auto-update skipped: another update flow is running "
        "(will retry next tick)")
WEB = {"name": "web", "image": "nginx:1", "host": "local"}
DB = {"name": "db", "image": "pg:1", "host": "local"}


def _auto_skips(log):
    return [line for line in log.splitlines()
            if line.startswith("Auto-update skipped")]


def _seed(w, entries=(WEB, DB)):
    """The pending file as the hosts' checks leave it."""
    with open(w.cfg.pending_file, "w", encoding="utf-8") as f:
        json.dump([dict(e) for e in entries], f)


def _busy_drainer(w, key="q1", work=None):
    """A drainer inside its first entry: a tap holds the host, `key` is
    queued behind it, and the tap's release starts the drainer, whose
    work waits for the event this returns."""
    go, inside = threading.Event(), threading.Event()

    def drain_one(k):
        w.ev(f"drain:{k}")
        inside.set()
        go.wait(20)
        if work is not None:
            work(k)
        return None
    w.eng._drain_one = drain_one
    with contextlib.redirect_stdout(io.StringIO()):
        w.eng.claim_or_queue("tap")
        w.eng.claim_or_queue(key)
        w.eng.release_update(keys=["tap"])
    inside.wait(10)
    return go


def _through_at_c(w, go):
    """The drainer finishes while the last host is being checked."""
    def check_all():
        w.ev("check:c")
        go.set()
        _settle(w)
        return []
    w.hosts[2][0].check_all = check_all


def _slept(w):
    out = []
    w.eng._sleep = out.append
    return out


w = _world(tap_on="nobody")
_seed(w)
_told = []
w.bot.notify_updates = lambda upd, **k: _told.append(
    sorted(u["name"] for u in upd))
# Host a also has an update nobody put on auto: that one is only said.
w.hosts[0][0].updates.append({"name": "cache", "image": "redis:7",
                              "host": "local"})
_waits = _slept(w)
_through_at_c(w, _busy_drainer(w))
log = run_pass(w)
ev = list(w.events)
check("a pass that meets a running drainer runs each host's batch after "
      "its last host",
      [e for e in ev if e.startswith(("check:", "batch:"))]
      == ["check:a", "check:b", "check:c", "batch:web", "batch:db"],
      f"events {ev}")
check("…and says of none that it was skipped",
      not _auto_skips(log), f"said {_auto_skips(log)}")
check("…and both cleanups still run after them",
      ev.count("cleanup") == 2 and ev.index("cleanup") > ev.index("batch:db")
      if "batch:db" in ev else False, f"events {ev}")
check("…the drainer's own entry ran once",
      ev.count("drain:q1") == 1, f"events {ev}")
check("…a host whose batch was put back says its other updates once",
      _told == [["cache"]], f"told {_told}")
check("…and a drainer is not waited for",
      _waits == [], f"slept {_waits}")

# The other direction: the drainer is still inside its entry when the
# walk is through. The second try is the last one.
w = _world(tap_on="nobody")
_seed(w)
_waits = _slept(w)
_go = _busy_drainer(w)
_disk = w.s._check_disk_space


def _let_drainer_end():
    # After the walk: the row is over, the drainer may end.
    _go.set()
    _settle(w)
    return _disk()


w.s._check_disk_space = _let_drainer_end
log = run_pass(w)
ev = list(w.events)
check("a drainer still at work after the last host: skipped, once per "
      "host, in the old words",
      _auto_skips(log) == [SKIP, SKIP]
      and not [e for e in ev if e.startswith("batch:")],
      f"said {_auto_skips(log)}, events {ev}")
check("…and the pass waited for nothing",
      _waits == [], f"slept {_waits}")

# Somebody's own update holds the lock through the whole pass.
w = _world(tap_on="nobody")
_seed(w)
_waits = _slept(w)
w.eng.claim_update()
_disk2 = w.s._check_disk_space
_eng2 = w.eng


def _update_ends():
    with contextlib.redirect_stdout(io.StringIO()):
        _eng2.release_update()
    return _disk2()


w.s._check_disk_space = _update_ends
log = run_pass(w)
ev = list(w.events)
check("an update that holds the lock through the pass still makes it "
      "skip, once per host, in the old words",
      _auto_skips(log) == [SKIP, SKIP]
      and not [e for e in ev if e.startswith("batch:")],
      f"said {_auto_skips(log)}, events {ev}")
check("…without waiting for it",
      _waits == [], f"slept {_waits}")
with open(w.cfg.pending_file, encoding="utf-8") as _f:
    _left = sorted(e["name"] for e in json.load(_f))
check("…and what it skipped stays pending",
      _left == ["db", "web"], f"pending {_left}")

# What the drainer updated while the pass went round is not updated a
# second time: its entry was `web`, and a finished update takes its
# container off the pending list.
w = _world(tap_on="nobody")
_seed(w)


def _web_done(_k):
    _seed(w, (DB,))


_through_at_c(w, _busy_drainer(w, key="web", work=_web_done))
log = run_pass(w)
ev = list(w.events)
check("a container the drainer updated meanwhile is not updated again",
      ev.count("drain:web") == 1 and "batch:web" not in ev, f"events {ev}")
check("…the other host's batch runs, and nothing says skipped",
      "batch:db" in ev and not _auto_skips(log),
      f"events {ev}, said {_auto_skips(log)}")

# A confirmed major update does not take its entry off the pending
# list (it stays until the next check), so the list alone would hand
# that container to the second try. Whose confirmation waited when the
# batch was put back and waits no longer was answered meanwhile.
def _major_world(answered):
    w = _world(tap_on="nobody")
    _seed(w)
    # Both on host a, so they are one batch.
    w.hosts[0][0].updates.append(dict(DB))
    w.hosts[1][0].updates = []
    w.bot.store.add_pending_major("web", {"image": "nginx:1",
                                          "old_version": "1",
                                          "new_version": "2"})
    go = _busy_drainer(w)

    def check_all():
        w.ev("check:c")
        go.set()
        _settle(w)
        if answered:
            w.bot.store.remove_pending_major("web")
        return []
    w.hosts[2][0].check_all = check_all
    log = run_pass(w)
    return list(w.events), log


ev, log = _major_world(answered=True)
check("a major update confirmed or declined between the two tries is "
      "left alone at the second",
      "batch:db" in ev and not [e for e in ev if e.startswith("batch:")
                                and "web" in e],
      f"events {ev}")
ev, log = _major_world(answered=False)
check("…and one whose confirmation still waits stays in the batch, for "
      "the batch's own gate",
      "batch:web,db" in ev, f"events {ev}")

# No pending list at the second try: nothing says what is still open.
# Two different things: a file the holder of the lock deleted (everything
# was updated and its door took the last entry off, which deletes it:
# nothing is left, nothing is skipped, nothing is unreadable), and a file
# that is there and cannot be read (nothing is updated on a guess, and
# the log says that).
w = _world(tap_on="nobody")
_seed(w)
_go = _busy_drainer(w)


def _c_loses_file():
    w.ev("check:c")
    _go.set()
    _settle(w)
    os.remove(w.cfg.pending_file)
    return []


w.hosts[2][0].check_all = _c_loses_file
log = run_pass(w)
ev = list(w.events)
check("a pending list the holder of the lock emptied (the file is gone) "
      "at the second try updates nothing",
      not [e for e in ev if e.startswith("batch:")], f"events {ev}")
check("…and the log does not call that skipped or unreadable",
      not _auto_skips(log) and "could not be read" not in log,
      f"said {_auto_skips(log)}")

w = _world(tap_on="nobody")
_seed(w)
_go = _busy_drainer(w)


def _c_garbles_file():
    w.ev("check:c")
    _go.set()
    _settle(w)
    with open(w.cfg.pending_file, "w", encoding="utf-8") as f:
        f.write("{not json")
    return []


w.hosts[2][0].check_all = _c_garbles_file
log = run_pass(w)
ev = list(w.events)
check("a pending list that is there and cannot be read at the second try "
      "updates nothing",
      not [e for e in ev if e.startswith("batch:")], f"events {ev}")
check("…and the log says that, not that an update was running",
      len(_auto_skips(log)) == 2 and SKIP not in _auto_skips(log)
      and all("pending list" in x for x in _auto_skips(log)),
      f"said {_auto_skips(log)}")

# A walk that breaks after its first host: that host's batch was put
# back, and the way out still gives it its second try.
w = _world(tap_on="nobody")
_seed(w)
_go = _busy_drainer(w)
_hosts = list(w.hosts)


def _breaks_after_a():
    yield _hosts[0]
    _go.set()
    _settle(w)
    raise RuntimeError("host list blew up")


w.s._checkers = _breaks_after_a
try:
    log = run_pass(w)
except RuntimeError:
    log = ""
_settle(w)
ev = list(w.events)
check("a walk that breaks after its first host still tries that host's "
      "put-back batch",
      "batch:web" in ev and ev.index("batch:web") > ev.index("drain:q1"),
      f"events {ev}")

# A put-back batch that raises at its second try is that host's error,
# as a batch that raises in the walk is: said, and the next one runs.
w = _world(tap_on="nobody")
_seed(w)
_through_at_c(w, _busy_drainer(w))
_batch = w.bot._process_update_batch


def _web_raises(updates, checker, **k):
    if [u["name"] for u in updates] == ["web"]:
        w.ev("batch:web raises")
        raise RuntimeError("daemon went away")
    return _batch(updates, checker, **k)


w.bot._process_update_batch = _web_raises
_dropped = []
w.s._host_failed = lambda name, err: _dropped.append((name, str(err)))
try:
    log = run_pass(w)
except RuntimeError as _e:
    log = f"the pass itself raised: {_e}"
_settle(w)
ev = list(w.events)
check("a put-back batch that raises at its second try does not take the "
      "next one with it",
      "batch:web raises" in ev and "batch:db" in ev
      and ev.index("batch:db") > ev.index("batch:web raises"),
      f"events {ev}, log {log[-200:]!r}")
check("…and is said as that host's error, in the log and to the channels",
      "Scheduled check error on a: daemon went away" in log
      and _dropped == [("a", "daemon went away")],
      f"told {_dropped}, log {log[-300:]!r}")
check("…with the lock given back",
      not w.eng.update_claimed, "the lock is still held")

# Two hosts' batches put back: the notices that touch no container (a
# closed maintenance window) are said by the first call of each batch and
# not again at its second try.
def _window_world():
    w = _world(tap_on="nobody")
    _seed(w)
    for n in ("cache", "media"):
        w.bot.store.toggle_auto(n)
    w.hosts[0][0].updates.append({"name": "cache", "image": "redis:7",
                                  "host": "local"})
    w.hosts[1][0].updates.append({"name": "media", "image": "jf:1",
                                  "host": "local"})
    w.said = []
    w.bot.announce = lambda text, *a, **k: w.said.append(text)
    w.bot.store.get_update_windows = lambda: {"cache": "closed",
                                              "media": "closed"}
    return w


import update_window  # noqa: E402
_open0 = update_window.is_window_open
update_window.is_window_open = lambda win: win is None
try:
    w = _window_world()
    log = run_pass(w)
    _free = [x for x in w.said if "cache" in x or "media" in x]
    w = _window_world()
    _through_at_c(w, _busy_drainer(w))
    log = run_pass(w)
    _back = [x for x in w.said if "cache" in x or "media" in x]
    ev = list(w.events)
finally:
    update_window.is_window_open = _open0
check("with the lock free each host's closed window is said once",
      len(_free) == 2, f"said {_free}")
check("two put-back batches: the window sentences are said as often as "
      "with the lock free, not once more at each second try",
      "batch:web" in ev and "batch:db" in ev and len(_back) == 2,
      f"said {_back}, events {ev}")

# The walk's `more`, asked inside a second-try batch: another put-back
# batch follows the first, so a failure on its last container is said
# before it, not held for the closing line after the later one.
w = _world(tap_on="nobody")
_seed(w)
_through_at_c(w, _busy_drainer(w))
_more = []
_inner = w.bot._process_update_batch


def _asks_more(updates, checker, **k):
    from telegram_bot import _auto_pass_of
    p = _auto_pass_of(w.bot)
    _more.append((updates[0]["name"],
                  None if p is None else p.box["more"]()))
    return _inner(updates, checker, **k)


w.bot._process_update_batch = _asks_more
_pass = w.bot.auto_pass_begin()
try:
    log = run_pass(w)
finally:
    w.bot.auto_pass_end(_pass)
check("two put-back batches: the first is told another follows, the last "
      "that none does",
      _more == [("web", True), ("db", False)], f"asked {_more}")

# After a walk the place for put-back batches is gone: a call outside a
# walk skips at once, with the old sentence, and puts nothing back.
w = _world(tap_on="nobody")
_seed(w)
run_pass(w)
check("after a walk the bot keeps no place for put-back batches",
      getattr(w.bot, "_auto_put_back", "unset") is None,
      f"{getattr(w.bot, '_auto_put_back', 'unset')!r}")
w.eng.claim_update()
_out = io.StringIO()
with contextlib.redirect_stdout(_out):
    w.bot.handle_autoupdates([dict(WEB)], w.hosts[0][0])
w.eng.release_update()
check("…so a batch handed to it outside a walk is skipped at once, in the "
      "old words, and not put back",
      SKIP in _out.getvalue() and "put back" not in _out.getvalue(),
      f"said {_out.getvalue()!r}")

# The counter-check to all of it: no drainer, nobody holding the lock.
w = _world(tap_on="nobody")
_seed(w)
_waits = _slept(w)
log = run_pass(w)
ev = list(w.events)
check("with the lock free every batch runs in its host's turn, as before",
      [e for e in ev if e.startswith(("check:", "batch:"))]
      == ["check:a", "batch:web", "check:b", "batch:db", "check:c"]
      and not _auto_skips(log) and _waits == [],
      f"events {ev}, said {_auto_skips(log)}, slept {_waits}")

bad = [k for k, v in checks.items() if not v]
for k, v in checks.items():
    print(f"  {'✅' if v else '❌'} {k}")
print("FAIL" if bad else "PASS")
sys.exit(1 if bad else 0)
