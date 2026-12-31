#!/usr/bin/env python3
"""One pass over the hosts at a time, and none in maintenance mode.

Two things start a pass: the cron minute (`Scheduler._tick`, which
since beta.4 starts it on a worker thread and comes back) and the check
that is resumed after a self-update (`_resume_deferred_check`, on a
thread of its own). `_resumed_minute`
only keeps the two apart for the minute the process started in. Measured
before beta.4: a resumed pass that was still inside a host's check when
the next cron minute came had the cron pass walk the same hosts beside
it, two `check_all` on one host at once; and with maintenance mode on,
the resumed pass ran all the same, checked every host and handed their
updates on.

What holds now, each with its other direction:

- a cron minute that finds a pass running is skipped: one log line that
  names the pass and how long ago it began, no hold on the queue, no
  catch-up afterwards, and the rest of the round goes on; once the pass
  has ended the next cron minute runs;
- the resumed pass takes its turn only after its wait for the helper: a
  cron minute inside that wait runs as before, and a resumed pass that
  then finds it still running is dropped, says nothing and takes no
  hold; one that finds it over runs;
- in maintenance mode the resumed pass does not run and says nothing,
  asked after the wait, not before it; its marker goes either way;
- a resumed pass that does not run (maintenance, or a cron pass at work)
  says the plain start line where the start left it unsaid, and nothing
  where the start said its own;
- a cron minute in maintenance mode leaves the guard alone;
- every way out lets the next pass in: a pass that raises, an opening
  line that cannot be said, a skipped or dropped pass, a worker thread
  that could not be started; after an applied self-update the guard is
  free too, and no cron minute starts another pass;
- the cron pass lets its hold on the queue go before its guard, and
  `_tick` comes back once the pass holds the queue: at once when it
  does, after PASS_HOLD_WAIT when it does not.

The scheduler is the real one, on real threads where two passes meet.
Stand-ins: the hosts' `check_all` (it counts how many run at once and
can hold its first call), the bot (what it was handed and what it
said), the engine's hold on the drainer (recorded), the helper's watch
(`selfupdate.wait_while_watching`, an event), and the clocks: the
loop's `datetime` and `time`, and the clock the guard reads, are one
driven counter. Waiting for another thread has a wall-clock limit; that
is the only place the machine's time is read, and reaching it is a
failed check.

Exits non-zero on any failure.
"""
import ast
import contextlib
import json
import os
import sys
import tempfile
import threading
import types
from datetime import datetime, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
APP = os.path.join(HERE, "..", "app")
sys.path.insert(0, APP)

import hosts                                                 # noqa: E402
import maintenance                                           # noqa: E402
import notify_retry                                          # noqa: E402
import scheduler                                             # noqa: E402
import selfupdate                                            # noqa: E402
import weekly_report                                         # noqa: E402
from i18n import get_translator                              # noqa: E402

checks = {}


def check(label, ok, why=""):
    checks[label] = bool(ok)
    if not ok and why:
        print(f"      → {label}: {why}", file=sys.__stdout__)


def _try(label, fn):
    """One group of checks; a raise is a red check, not a traceback."""
    try:
        fn()
    except Exception as e:                       # noqa: BLE001
        checks[f"{label} (raised {type(e).__name__}: {e})"] = False


#: A Friday, 03:00:00, where the driven counter stands at T0.
BASE = datetime(2026, 11, 20, 3, 0, 0)
T0 = 1000.0
#: How long this waits for another thread before the check fails.
LIMIT = 10


class _Log:
    """What both threads print, line by line, in the order the lines
    were finished."""

    def __init__(self):
        self._lock = threading.Lock()
        self._part = {}
        self.lines = []

    def write(self, s):
        with self._lock:
            me = threading.get_ident()
            text = self._part.pop(me, "") + s
            *done, rest = text.split("\n")
            self.lines.extend(done)
            if rest:
                self._part[me] = rest
        return len(s)

    def flush(self):
        pass


class _SyncOutbox:
    def post(self, fn, *args, key=None):
        fn(*args)

    def drain(self, timeout=None):
        return True


class World:
    """A scheduler over `local` and `nas`, every minute a cron minute.

    `hold_first` names hosts whose first `check_all` waits until
    `let(host)`; `handle`, `announce` and `host_list` can be made to
    raise; `selfupdate` is what the bot's self-update check answers."""

    NAMES = ("local", "nas")

    def __init__(self, hold_first=(), selfupdate=False):
        self.t = T0
        self.lock = threading.Lock()
        self.ev = []
        self.told = []
        self.log = _Log()
        self.calls = {n: 0 for n in self.NAMES}
        self.inside = {n: 0 for n in self.NAMES}
        self.peak = {n: 0 for n in self.NAMES}
        self.entered = {n: threading.Event() for n in self.NAMES}
        self._gate = {n: threading.Event() for n in hold_first}
        self.announce_raises = None
        self.host_list_raises = None
        self.watch = None                  # set by `helper_watches`
        self.in_watch = threading.Event()
        self.marker_in_watch = []
        self.during_watch = None
        tmp = tempfile.mkdtemp(prefix="one-pass-")
        self.cfg = types.SimpleNamespace(
            cron_schedule="* * * * *", monitor_enabled=False,
            disk_check_interval_seconds=300, monitor_interval_seconds=60,
            maintenance_file=os.path.join(tmp, "maintenance.json"),
            deferred_check_file=os.path.join(tmp, "deferred.json"),
            auto_selfupdate=bool(selfupdate), auto_cleanup=False,
            language="en")
        w = self

        class Checker:
            def __init__(self, name):
                self.name = name

            def check_all(self, **kw):
                n = self.name
                with w.lock:
                    w.calls[n] += 1
                    first = w.calls[n] == 1
                    w.inside[n] += 1
                    w.peak[n] = max(w.peak[n], w.inside[n])
                    w.ev.append(f"check {n}")
                w.entered[n].set()
                try:
                    gate = w._gate.get(n)
                    if first and gate is not None:
                        gate.wait(LIMIT * 3)
                    return [{"name": f"{n}-app", "image": "img:1",
                             "host": n}]
                finally:
                    with w.lock:
                        w.inside[n] -= 1

        class Seam:
            def tell(self, text, others=None):
                w.told.append(f"tell {text}")

            def announce(self, text, **k):
                if w.announce_raises is not None:
                    raise w.announce_raises
                w.told.append(f"announce {text}")

        class Bot:
            t = staticmethod(get_translator("en"))
            enabled = True
            notifier = None
            broadcast = Seam()

            def send_message(self, text, **k):
                w.told.append(f"send {text}")

            def handle_autoupdates(self, updates, checker, again=None):
                with w.lock:
                    w.ev.append(f"handle {checker.name}")
                return 1

            def check_selfupdate_auto(self, defer_check=False):
                with w.lock:
                    w.ev.append("selfupdate")
                return selfupdate

        class Engine:
            def hold_drain(self):
                with w.lock:
                    w.ev.append("hold")

            def let_drain_go(self):
                with w.lock:
                    w.ev.append("let go")

            def sweep_queue(self, kick):
                with w.lock:
                    w.ev.append("sweep")

            def kick_drain(self):
                pass

        chk = {n: Checker(n) for n in self.NAMES}
        reg = hosts.HostRegistry([
            hosts.ManagedHost(n, None, chk[n], None,
                              endpoint="" if n == "local" else f"ssh://{n}",
                              is_local=(n == "local"))
            for n in self.NAMES])
        self.s = scheduler.Scheduler(self.cfg, chk["local"], Bot(),
                                     hosts=reg, engine=Engine())
        self.s._outbox = _SyncOutbox()
        self.s._heartbeat = None
        self.s._check_disk_space = lambda: None
        # The clock the guard reads is the driven counter.
        self.s._clock = lambda: w.t
        # How long `_tick` waits for the pass to hold the queue: two
        # real seconds here instead of ten, so that a pass that never
        # says it holds costs a row two seconds.
        self.s.PASS_HOLD_WAIT = 2.0
        real_checkers = self.s._checkers

        def checkers():
            if w.host_list_raises is not None:
                raise w.host_list_raises
            return real_checkers()
        self.s._checkers = checkers
        self.threads = []

    # ── the environment ──────────────────────────────────────────────
    def let(self, host):
        self._gate[host].set()

    def helper_watches(self):
        """The helper still watches: the resumed pass waits until
        `watch` is set, and `during_watch` runs inside that wait."""
        self.watch = threading.Event()

    def marker(self):
        with open(self.cfg.deferred_check_file, "w", encoding="utf-8") as f:
            json.dump({"trigger_time": (
                BASE + timedelta(seconds=self.t - T0 - 5)).isoformat()}, f)

    def has_marker(self):
        return os.path.exists(self.cfg.deferred_check_file)

    @contextlib.contextmanager
    def driven(self):
        """The loop's clocks, the helper's watch and the log, replaced
        for one row; `loop_thread` is whose sleep counts as a round."""
        w = self

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return BASE + timedelta(seconds=w.t - T0)

        class Thread(threading.Thread):
            def start(self):
                w.threads.append(self)
                super().start()

        def sleep(sec):
            if threading.current_thread() is not w.loop_thread:
                return                   # the resumed pass's 3 s
            w.rounds += 1
            hook = w.on_round.get(w.rounds)
            if hook is not None:
                hook()
            w.t += sec
            if w.rounds >= w.stop_after:
                w.s.running = False

        def wait_while_watching(config, *a, **k):
            w.marker_in_watch.append(w.has_marker())
            w.in_watch.set()
            if w.during_watch is not None:
                w.during_watch()
            if w.watch is not None:
                w.watch.wait(LIMIT * 3)
            return 0

        self.loop_thread, self.rounds = None, 0
        self.on_round, self.stop_after = {}, 0
        saved = (scheduler.datetime, scheduler.time, scheduler.threading,
                 weekly_report.maybe_send_weekly_report, notify_retry.flush,
                 selfupdate.wait_while_watching, sys.stdout)
        scheduler.datetime = Clock
        scheduler.time = types.SimpleNamespace(
            monotonic=lambda: w.t, time=lambda: w.t, sleep=sleep)
        scheduler.threading = types.SimpleNamespace(
            Thread=Thread, Lock=threading.Lock, Event=threading.Event)
        weekly_report.maybe_send_weekly_report = lambda *a, **k: False
        notify_retry.flush = lambda *a, **k: (0, 0)
        selfupdate.wait_while_watching = wait_while_watching
        sys.stdout = self.log
        hosts.forget_unreachable()
        try:
            yield
        finally:
            # Nothing of this row may still be waiting when the next
            # one starts.
            for g in self._gate.values():
                g.set()
            if self.watch is not None:
                self.watch.set()
            for th in self.threads:
                th.join(LIMIT)
            (scheduler.datetime, scheduler.time, scheduler.threading,
             weekly_report.maybe_send_weekly_report, notify_retry.flush,
             selfupdate.wait_while_watching, sys.stdout) = saved
            hosts.forget_unreachable()

    def resume(self):
        """The start's `_resume_deferred_check`; its pass runs on its
        own thread, as in the program."""
        self.marker()
        self.s._resume_deferred_check()

    def resumed_done(self):
        for th in self.threads:
            th.join(LIMIT)
        return not any(th.is_alive() for th in self.threads)

    def resumed_done_only(self):
        """Wait for the resumed pass's thread alone (the first one
        started through the scheduler)."""
        th = self.threads[0]
        th.join(LIMIT)
        return not th.is_alive()

    def loop(self, rounds, on_round=None, pass_first=False):
        """`_run` for `rounds` rounds of its 30 s sleep, on this thread.

        `pass_first`: the loop waits for a cron pass it started before
        its round goes on, so a hook at that round's sleep finds the
        pass over."""
        self.loop_thread = threading.current_thread()
        self.rounds, self.stop_after = 0, rounds
        self.on_round = dict(on_round or {})
        self.s.running = True
        if pass_first:
            real_tick = self.s._tick

            def tick(minute):
                got = real_tick(minute)
                self.pass_over()
                return got
            self.s._tick = tick
        self.s._run()

    def pass_over(self):
        """Wait for the cron pass `_tick` started last; whether it is
        over."""
        worker = self.s._worker
        if worker is None:
            return None
        worker.join(LIMIT)
        return not worker.is_alive()

    def tick(self, minute):
        """`_tick(minute)`, which starts the pass on its worker thread
        and comes back; `.result` is what it answered, `.thread` the
        worker it started (None when it started none)."""
        box = types.SimpleNamespace(result=None, error=None, thread=None)
        before = self.s._worker
        try:
            box.result = self.s._tick(minute)
        except Exception as e:                   # noqa: BLE001
            box.error = e
        if self.s._worker is not before:
            box.thread = self.s._worker
        return box

    def tick_to_end(self, minute):
        """`_tick(minute)` and the pass it started, to its end: what
        `_tick` answered, or "the pass did not end"."""
        box = self.tick(minute)
        if box.error is not None:
            raise box.error
        if box.thread is not None:
            box.thread.join(LIMIT)
            if box.thread.is_alive():
                return "the pass did not end"
        return box.result

    # ── what came out ────────────────────────────────────────────────
    def logged(self, part):
        return [x for x in self.log.lines if part in x]

    def walk(self):
        return [e for e in self.ev if e.startswith(("check", "handle"))]


WALK = ["check local", "handle local", "check nas", "handle nas"]
OPENING = ["announce " + get_translator("en")(
    "selfupdate_resumed_check",
    version=__import__("version").VERSION)]
SKIPPED = "skipped — "
DROPPED = "Deferred check dropped"
STARTED = ["announce " + get_translator("en")(
    "startup_message", version=__import__("version").VERSION)]


# ═════ 1. A cron minute while the resumed pass walks ═════════════════
def overlap():
    w = World(hold_first=("nas",))
    snap = {}
    with w.driven():
        w.resume()
        reached = w.entered["nas"].wait(LIMIT)

        def end_resumed():
            w.let("nas")
            snap["ended"] = w.resumed_done()
            snap["calls"] = dict(w.calls)
        # Rounds: 03:00:00, 03:00:30, 03:01:00 (the minute that finds the
        # pass), 03:01:30; the resumed pass ends before 03:02:00.
        w.loop(5, on_round={4: end_resumed})
    check("1 the resumed pass was inside its walk when the cron minute "
          "came", reached and snap.get("ended"),
          f"reached nas {reached}, ended {snap.get('ended')}")
    check("1 at most one check_all per host at a time",
          w.peak == {"local": 1, "nas": 1}, f"at once {w.peak}")
    skipped = w.logged(SKIPPED)
    check("1 the skipped minute is logged once, with the pass that runs "
          "and how long ago it began",
          skipped == ["Scheduled check at 2026-11-20 03:01 skipped — "
                      "the deferred check is still running "
                      "(began 60 s ago)"], f"{skipped}")
    check("1 the skipped minute checked nothing while the pass ran",
          snap.get("calls") == {"local": 1, "nas": 1},
          f"check_all calls when the resumed pass ended {snap.get('calls')}")
    check("1 nothing is queued up: the next minute runs once, not twice",
          w.calls == {"local": 2, "nas": 2}, f"check_all calls {w.calls}")
    check("1 the skipped minute takes no hold on the queue",
          w.ev.count("hold") == 2 and w.ev.count("let go") == 2,
          f"hold {w.ev.count('hold')}, let go {w.ev.count('let go')}")
    check("1 the round of the skipped minute goes on to its end",
          w.ev.count("sweep") == 5, f"sweeps {w.ev.count('sweep')}")
    check("1 other way: once the pass has ended the next cron minute runs",
          w.walk() == WALK + WALK
          and w.logged("Scheduled check triggered at 2026-11-20 03:02")
          != [], f"{w.walk()} / {w.logged('Scheduled check')}")

    # One after the other: nothing is skipped, and the minute the
    # process started in still belongs to the resumed pass.
    w = World()
    snap = {}
    with w.driven():
        w.resume()
        ended = w.resumed_done()
        w.loop(3, on_round={2: lambda: snap.update(calls=dict(w.calls))})
    check("1 other way: one after the other, both passes run and no "
          "minute is skipped",
          ended and w.walk() == WALK + WALK and w.logged(SKIPPED) == []
          and w.peak == {"local": 1, "nas": 1},
          f"ended {ended}, {w.walk()}, {w.logged(SKIPPED)}, {w.peak}")
    check("1 the resumed pass still claims the minute it started in",
          snap.get("calls") == {"local": 1, "nas": 1}
          and w.logged("Scheduled check triggered")
          == ["Scheduled check triggered at 2026-11-20 03:01"],
          f"after 03:00:30 {snap.get('calls')}, "
          f"{w.logged('Scheduled check triggered')}")


# ═════ 2. A cron minute while the resumed pass waits for the helper ══
def during_the_wait():
    w = World(hold_first=("nas",))
    with w.driven():
        w.helper_watches()
        w.resume()
        waiting = w.in_watch.wait(LIMIT)
        tick = w.tick("2026-11-20 03:01")
        in_walk = w.entered["nas"].wait(LIMIT)
        before = (list(w.walk()), list(w.logged(SKIPPED)), w.has_marker())
        w.t += 45
        w.watch.set()                    # the helper is done watching
        ended = w.resumed_done_only()
        mid = (dict(w.peak), list(w.told), w.ev.count("hold"),
               w.has_marker(), list(w.walk()))
        # A second cron minute is turned away the same way: the pass
        # runs on its worker, and the loop's next minute finds it there.
        w.t += 30
        second = w.s._tick("2026-11-20 03:02")
        second_did = (list(w.walk()), w.ev.count("hold"))
        w.let("nas")
        tick.thread.join(LIMIT)
        after = w.tick_to_end("2026-11-20 03:03")
    check("2 a cron minute inside the resumed pass's wait runs as before",
          waiting and in_walk
          and before[0] == ["check local", "handle local", "check nas"]
          and before[1] == [], f"waiting {waiting}, {before}")
    check("2 the marker is still there during that wait",
          w.marker_in_watch == [True] and before[2], f"{w.marker_in_watch}")
    check("2 a resumed pass that finds the cron pass running does not walk",
          ended and mid[0] == {"local": 1, "nas": 1}
          and mid[4] == ["check local", "handle local", "check nas"],
          f"ended {ended}, at once {mid[0]}, walk {mid[4]}")
    dropped = w.logged(DROPPED)
    check("2 …it is dropped with one log line that names the pass that "
          "runs and how long ago it began",
          dropped == ["Deferred check dropped — the scheduled check of "
                      "2026-11-20 03:01 is still running "
                      "(began 45 s ago)"], f"{dropped}")
    check("2 …says nothing, takes no hold, and its marker is gone",
          mid[1] == [] and mid[2] == 1 and mid[3] is False,
          f"said {mid[1]}, holds {mid[2]}, marker {mid[3]}")
    check("2 a cron pass that finds a cron pass running answers "
          "'skipped', touches nothing and logs it",
          second == "skipped"
          and second_did == (["check local", "handle local", "check nas"], 1)
          and w.logged(SKIPPED)
          == ["Scheduled check at 2026-11-20 03:02 skipped — the "
              "scheduled check of 2026-11-20 03:01 is still running "
              "(began 75 s ago)"],
          f"{second!r}, {second_did}, {w.logged(SKIPPED)}")
    check("2 the cron pass does its work to the end",
          tick.error is None and tick.result == "started"
          and w.walk()[:4] == WALK, f"{tick.result!r} {tick.error!r}")
    check("2 …and the minute after it runs",
          after == "started" and w.walk() == WALK + WALK,
          f"{after!r} {w.walk()}")

    # Dropped, on a start that left its start line to this pass: the
    # restart is still said, without claiming a check of its own.
    w = World(hold_first=("nas",))
    with w.driven():
        w.s.restart_unannounced = True
        w.helper_watches()
        w.resume()
        waiting = w.in_watch.wait(LIMIT)
        tick = w.tick("2026-11-20 03:01")
        inside = w.entered["nas"].wait(LIMIT)
        w.watch.set()
        ended = w.resumed_done_only()
        said, held = list(w.told), w.ev.count("hold")
        w.let("nas")
        w.pass_over()
    check("2 a dropped resumed pass whose start said nothing says the "
          "plain start line, once, takes no hold and does not walk",
          waiting and inside and ended and said == STARTED and held == 1
          and w.walk() == WALK and len(w.logged(DROPPED)) == 1,
          f"said {said}, holds {held}, walk {w.walk()}")

    # Other way: the cron pass is over when the wait ends.
    w = World()
    with w.driven():
        w.helper_watches()
        w.resume()
        waiting = w.in_watch.wait(LIMIT)
        first = w.tick_to_end("2026-11-20 03:01")
        w.watch.set()
        ended = w.resumed_done()
    check("2 other way: a resumed pass that finds the cron pass over runs",
          waiting and ended and first == "started"
          and w.walk() == WALK + WALK and w.told == OPENING
          and w.logged(DROPPED) == [] and not w.has_marker(),
          f"{first!r}, {w.walk()}, said {w.told}, {w.logged(DROPPED)}")


# ═════ 3. Maintenance mode ═══════════════════════════════════════════
MAINT = "Deferred check skipped — maintenance mode active"


def in_maintenance():
    w = World()
    with w.driven():
        maintenance.enable(w.cfg)        # "forever": no clock involved
        w.resume()
        ended = w.resumed_done()
        did, said = list(w.ev), list(w.told)
        maintenance.disable(w.cfg)
        nxt = w.tick_to_end("2026-11-20 03:01")
        walked = list(w.walk())
    check("3 maintenance mode: the resumed pass does not walk",
          ended and not [e for e in did if e.startswith(("check", "handle"))],
          f"ended {ended}, it did {did}")
    check("3 …says nothing and takes no hold",
          said == [] and "hold" not in did, f"said {said}, it did {did}")
    check("3 …logs it the way a skipped cron minute does, once",
          w.logged("maintenance mode active") == [MAINT],
          f"{w.logged('maintenance mode active')}")
    check("3 …and its marker is gone", not w.has_marker())

    w = World()
    with w.driven():
        maintenance.enable(w.cfg)
        w.s.restart_unannounced = True
        w.resume()
        ended = w.resumed_done()
    check("3 maintenance mode on a start that said nothing: the plain "
          "start line, no walk, no hold",
          ended and w.told == STARTED and w.walk() == []
          and "hold" not in w.ev and not w.has_marker(),
          f"said {w.told}, it did {w.ev}")
    w = World()
    with w.driven():
        w.s.restart_unannounced = True
        w.resume()
        ended = w.resumed_done()
    check("3 other way: a resumed pass that walks says its own line alone",
          ended and w.told == OPENING and w.walk() == WALK,
          f"said {w.told}, {w.walk()}")
    check("3 the cron minute after maintenance mode ended runs",
          nxt == "started" and walked == WALK, f"{nxt!r} {walked}")

    w = World()
    with w.driven():
        w.resume()
        ended = w.resumed_done()
    check("3 other way: without maintenance mode the resumed pass says "
          "its line once and walks",
          ended and w.walk() == WALK and w.told == OPENING
          and w.logged("maintenance mode active") == []
          and not w.has_marker()
          and w.ev[0] == "hold" and w.ev[-1] == "let go",
          f"{w.walk()}, said {w.told}, events {w.ev}")

    # Asked after the wait, not before it.
    w = World()
    with w.driven():
        w.during_watch = lambda: maintenance.enable(w.cfg)
        w.resume()
        ended = w.resumed_done()
    check("3 maintenance mode switched on during the wait: no walk, "
          "nothing said",
          ended and w.walk() == [] and w.told == []
          and w.logged("maintenance mode active") == [MAINT]
          and not w.has_marker(),
          f"{w.walk()}, said {w.told}, "
          f"{w.logged('maintenance mode active')}")
    w = World()
    with w.driven():
        maintenance.enable(w.cfg)
        w.during_watch = lambda: maintenance.disable(w.cfg)
        w.resume()
        ended = w.resumed_done()
    check("3 other way: switched off during the wait, the pass runs",
          ended and w.walk() == WALK and w.told == OPENING
          and w.marker_in_watch == [True],
          f"{w.walk()}, said {w.told}, marker in the wait "
          f"{w.marker_in_watch}")

    # The cron pass's own maintenance check is where it was.
    w = World()
    with w.driven():
        maintenance.enable(w.cfg)
        got = w.s._tick("2026-11-20 03:01")
    check("3 a cron minute in maintenance mode still answers "
          "'maintenance' and touches nothing",
          got == "maintenance" and w.ev == []
          and w.logged("maintenance mode active")
          == ["Scheduled check at 2026-11-20 03:01 skipped — "
              "maintenance mode active"], f"{got!r} {w.ev}")

    # …and it takes no guard: the minute after maintenance mode runs.
    w = World()
    with w.driven():
        maintenance.enable(w.cfg)
        first = w.s._tick("2026-11-20 03:01")
        maintenance.disable(w.cfg)
        nxt = w.tick_to_end("2026-11-20 03:02")
    check("3 after a cron minute in maintenance mode the next cron minute, "
          "maintenance over, runs",
          first == "maintenance" and nxt == "started" and w.walk() == WALK,
          f"{first!r} {nxt!r} {w.walk()}")

    # `main` tells the scheduler before it starts it, or the resumed
    # pass cannot know that nobody said the start line.
    tree = ast.parse(open(os.path.join(APP, "main.py"),
                          encoding="utf-8").read())
    told = [n.lineno for n in ast.walk(tree)
            if isinstance(n, ast.Assign)
            and ast.unparse(n) == "scheduler.restart_unannounced = "
                                  "post_selfupdate_restart"]
    started = [n.lineno for n in ast.walk(tree)
               if isinstance(n, ast.Call)
               and ast.unparse(n) == "scheduler.start()"]
    check("3 main hands the scheduler 'the start line is yours' before it "
          "starts it",
          len(told) == 1 and len(started) == 1 and told[0] < started[0],
          f"{told} {started}")


# ═════ 4. Every way out lets the next pass in ════════════════════════
def ways_out():
    # A cron pass that raises (its host list breaks), through the loop.
    w = World()
    with w.driven():
        w.host_list_raises = RuntimeError("no host list")

        def mend():
            w.host_list_raises = None
        w.loop(3, on_round={1: mend}, pass_first=True)
    check("4 a cron pass that raised lets the next minute run",
          len(w.logged("Scheduled check at 2026-11-20 03:00 failed")) == 1
          and w.walk() == WALK and w.logged(SKIPPED) == [],
          f"{w.logged('Scheduled check')}, {w.walk()}")

    # A resumed pass that raises inside its walk.
    w = World()
    with w.driven():
        w.host_list_raises = RuntimeError("no host list")
        w.resume()
        ended = w.resumed_done()
        w.host_list_raises = None
        got = w.tick_to_end("2026-11-20 03:01")
    check("4 a resumed pass that raised lets its hold go and the next "
          "minute run",
          ended and w.logged("Deferred check error: no host list") != []
          and w.ev[:2] == ["hold", "let go"] and got == "started"
          and w.walk() == WALK and w.logged(SKIPPED) == [],
          f"ended {ended}, {got!r}, events {w.ev}, "
          f"{w.logged('Deferred check')}")

    # An opening line that cannot be said: no walk, as before, and the
    # next minute runs.
    w = World()
    with w.driven():
        w.announce_raises = RuntimeError("channel broke")
        w.resume()
        ended = w.resumed_done()
        walked = list(w.walk())
        got = w.tick_to_end("2026-11-20 03:01")
    check("4 a resumed pass whose opening line raised does not walk, and "
          "the next minute runs",
          ended and walked == []
          and w.logged("Deferred check error: channel broke") != []
          and got == "started" and w.walk() == WALK
          and w.logged(SKIPPED) == [],
          f"ended {ended}, walked {walked}, {got!r}, {w.walk()}, "
          f"{w.logged(SKIPPED)}")

    # An applied self-update ends the pass early: guard and hold go,
    # and the loop is told. A cron minute that comes after it starts no
    # pass, the helper is about to stop the process; it does not read
    # as "still running" either.
    w = World(selfupdate=True)
    with w.driven():
        first = w.tick_to_end("2026-11-20 03:00")
        told = w.s._restarting
        free = w.s._pass.running()
        after_first = list(w.ev)
        second = w.tick_to_end("2026-11-20 03:01")
        free_again = w.s._pass.running()
    check("4 a pass that ended in an applied self-update is not still "
          "running afterwards",
          first == "started" and told is True and free is None
          and after_first == ["hold", "selfupdate", "let go"]
          and w.logged(SKIPPED) == [],
          f"{first!r} restarting {told} guard {free!r} {after_first} "
          f"{w.logged(SKIPPED)}")
    check("4 …and the cron minute after it starts no pass: it answers "
          "'restarting' and leaves the guard free",
          second == "restarting" and w.ev == after_first
          and free_again is None and w.walk() == [],
          f"{second!r}, events {w.ev}, guard {free_again!r}, {w.walk()}")
    # Other way: without an applied self-update the next minute runs.
    w = World(selfupdate=False)
    with w.driven():
        first = w.tick_to_end("2026-11-20 03:00")
        second = w.tick_to_end("2026-11-20 03:01")
    check("4 other way: after a pass that applied nothing the next cron "
          "minute runs a pass",
          first == second == "started" and w.ev.count("hold") == 2
          and w.s._restarting is False,
          f"{first!r} {second!r} {w.ev}")

    # A worker that cannot be started: the guard `_tick` took for it is
    # let go there, and the next minute runs.
    w = World()
    with w.driven():
        real_thread = scheduler.threading.Thread

        class NoThread:
            def __init__(self, *a, **k):
                raise RuntimeError("can't start new thread")
        scheduler.threading.Thread = NoThread
        box = w.tick("2026-11-20 03:00")
        scheduler.threading.Thread = real_thread
        free = w.s._pass.running()
        got = w.tick_to_end("2026-11-20 03:01")
    check("4 a pass whose worker could not be started is not still "
          "running for the next one",
          isinstance(box.error, RuntimeError) and free is None
          and got == "started" and w.walk() == WALK
          and w.logged(SKIPPED) == [],
          f"{box.error!r}, guard {free!r}, {got!r}, {w.walk()}")

    # The hold goes before the guard. While the guard is held there is
    # no second pass, so the hold that is let go is this pass's; the
    # other way round the next pass could take its hold first and lose
    # it to this one's end.
    w = World()
    with w.driven():
        seen = []
        real_let_go = w.s._pass.let_go

        def let_go():
            seen.append((getattr(w.s, "_queue_held", None), w.ev[-1:]))
            real_let_go()
        w.s._pass.let_go = let_go
        got = w.tick_to_end("2026-11-20 03:00")
    check("4 a pass lets its hold on the queue go before its guard",
          got == "started" and seen == [(False, ["let go"])],
          f"{got!r}, when the guard went: {seen}")

    # The loop's round goes on as soon as the pass holds the queue; it
    # does not sit out PASS_HOLD_WAIT, set to an hour here. The pass
    # stands in its first host's check meanwhile.
    w = World(hold_first=("local",))
    with w.driven():
        w.s.PASS_HOLD_WAIT = 3600
        box = {}
        asks = threading.Thread(
            target=lambda: box.update(got=w.tick("2026-11-20 03:00")),
            daemon=True)
        asks.start()
        asks.join(LIMIT)
        back = not asks.is_alive()
        held = w.ev[:1]
        running = w.s._pass.running()
        w.let("local")
        over = w.pass_over() if back else None
    check("4 the loop's round goes on as soon as the pass holds the "
          "queue, the pass still running",
          back and box["got"].result == "started" and held == ["hold"]
          and running is not None and over is True,
          f"back {back}, first event {held}, pass then {running!r}, "
          f"over {over}")

    # A pass that does not get to its hold keeps the loop for
    # PASS_HOLD_WAIT and no longer. Here the engine's hold stands until
    # the row ends, and the wait is cut to 0.2 s.
    w = World()
    with w.driven():
        stands = threading.Event()
        real_hold = w.s.engine.hold_drain

        def hold_drain():
            stands.wait(LIMIT * 3)
            real_hold()
        w.s.engine.hold_drain = hold_drain
        w.s.PASS_HOLD_WAIT = 0.2
        box = {}
        asks = threading.Thread(
            target=lambda: box.update(got=w.tick("2026-11-20 03:00")),
            daemon=True)
        asks.start()
        asks.join(LIMIT)
        back = not asks.is_alive()
        running = w.s._pass.running()
        stands.set()
        asks.join(LIMIT)
        over = w.pass_over()
    check("4 a pass that does not get to its hold keeps the loop's round "
          "for PASS_HOLD_WAIT, not for good",
          back and box.get("got") is not None
          and box["got"].result == "started" and running is not None
          and over is True and w.walk() == WALK,
          f"back {back}, {box.get('got') and box['got'].result!r}, "
          f"pass then {running!r}, over {over}, {w.walk()}")


# ═════ 5. The guard itself, with hand values ═════════════════════════
def the_guard():
    one = getattr(scheduler, "_OnePass", None)
    check("5 the scheduler has one guard for 'a pass is running'",
          one is not None, "scheduler._OnePass is not there")
    if one is None:
        for label in ("5 the first pass takes it, a second does not, and "
                      "nobody waits",
                      "5 it knows which pass runs and when it began, and "
                      "tells the one it turned away",
                      "5 let go, the next pass takes it with its own time",
                      "5 the scheduler holds one, free before any pass"):
            check(label, False)
        return
    g = one()
    a = g.take("the deferred check", 12.5)
    b = g.take("the scheduled check of 03:01", 20.0)
    check("5 the first pass takes it, a second does not, and nobody waits",
          a is None and b is not None, f"{a!r} {b!r}")
    check("5 it knows which pass runs and when it began, and tells the "
          "one it turned away",
          g.running() == ("the deferred check", 12.5)
          and b == ("the deferred check", 12.5),
          f"{g.running()!r} {b!r}")
    g.let_go()
    free = g.running()
    c = g.take("the scheduled check of 03:02", 99.0)
    check("5 let go, the next pass takes it with its own time",
          free is None and c is None
          and g.running() == ("the scheduled check of 03:02", 99.0),
          f"{free!r} {c!r} {g.running()!r}")
    w = World()
    check("5 the scheduler holds one, free before any pass",
          isinstance(getattr(w.s, "_pass", None), one)
          and w.s._pass.running() is None)

    # Who takes it: the two passes, nobody else.
    with open(os.path.join(APP, "scheduler.py"), encoding="utf-8") as f:
        tree = ast.parse(f.read())
    cls = next(n for n in tree.body
               if isinstance(n, ast.ClassDef) and n.name == "Scheduler")
    takers = sorted(
        m.name for m in cls.body if isinstance(m, ast.FunctionDef)
        and any(isinstance(x, ast.Call)
                and isinstance(x.func, ast.Attribute)
                and x.func.attr == "take"
                and isinstance(x.func.value, ast.Attribute)
                and x.func.value.attr == "_pass"
                for x in ast.walk(m)))
    check("5 the cron pass and the resumed pass take it, and nobody else",
          takers == ["_resume_deferred_check", "_tick"], f"{takers}")


_try("1 a cron minute while the resumed pass walks", overlap)
_try("2 a cron minute while the resumed pass waits", during_the_wait)
_try("3 maintenance mode", in_maintenance)
_try("4 every way out", ways_out)
_try("5 the guard", the_guard)

bad = [k for k, v in checks.items() if not v]
for k, v in checks.items():
    print(f"  {'✅' if v else '❌'} {k}")
print("FAIL" if bad else "PASS")
sys.exit(1 if bad else 0)
