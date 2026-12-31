#!/usr/bin/env python3
"""The scheduler's loop does not wait for its own messages.

Everything the loop has to say — a host that dropped out of the
scheduled check, a container the monitor saw die, a full disk, the
cleanup after the automatic updates, the weekly report, the retry of
held notifications — was sent on the loop's own thread. A plugin gives
a dead channel three tries of 15 s plus 2 s and 4 s between them, so
one message to one dead webhook held the loop for up to 51 s and six
dead channels for five minutes, with no monitor pass, no disk check and
no cron minute in between.

Driven here with the real `Scheduler`, its real loop and its real
`Outbox`, and a real `ContainerMonitor` for the alert. What is stood in
is the environment: the clock and the sleep, a channel that does not
answer until the procedure lets it (an Event), and the docker reads.
Each case asks two things: did the loop (or the call) come back while
the channel was still stuck, and did the message arrive afterwards,
once, off the loop's thread. The second half is the one that keeps the
first honest: a scheduler that dropped its messages would pass the
first on its own.

Since 3.0.0-beta.4 the loop does not wait for the scheduled pass
either: the pass runs on a worker thread. Sections 9 to 15 drive that
on one driven clock, with the real bot and engine: a channel that hangs
on every send, an update that is held for half an hour, a container
that dies meanwhile, a disk warning between two hosts' batches, a
self-update applied by the pass, a stop. What they pin that did not
change is said there too: the monitors pause while a batch holds its
claim, and a container that dies in those minutes is reported
afterwards.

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

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "app"))

import i18n                                                  # noqa: E402
import monitor                                               # noqa: E402
import notify_retry                                          # noqa: E402
import scheduler                                             # noqa: E402
import weekly_report                                         # noqa: E402

try:
    import outbox                                            # noqa: E402
except ImportError:                                          # old tree
    outbox = None

checks = {}
T = i18n.get_translator("en")
#: How long the loop may take to reach its sleep while a channel hangs.
#: The loop's own work here is microseconds; a send on its thread waits
#: for the gate, which opens only after this.
PATIENCE = 2.0


def check(label, ok, why=""):
    checks[label] = bool(ok)
    if not ok and why:
        print(f"      → {label}: {why}")


def _config(tmp, **kw):
    base = dict(
        cron_schedule="0 0 31 2 *", auto_selfupdate=False, auto_cleanup=False,
        monitor_enabled=False, monitor_interval_seconds=15,
        monitor_events_enabled=False, monitor_mass_stop_enabled=True,
        exclude_containers=[], disk_check_interval_seconds=300,
        disk_warn_auto_cleanup=False, language="en",
        maintenance_file=os.path.join(tmp, "maintenance.json"),
        deferred_check_file=os.path.join(tmp, "deferred.json"),
        monitor_events_file=os.path.join(tmp, "events.json"))
    base.update(kw)
    return types.SimpleNamespace(**base)


class Channel:
    """A channel that hangs until `open()`; records what it was given
    and on which thread."""

    def __init__(self):
        self.gate = threading.Event()
        self.got = []
        self.lock = threading.Lock()

    def take(self, what, text):
        self.gate.wait(15)
        with self.lock:
            self.got.append((what, text, threading.current_thread().name))

    def open(self):
        self.gate.set()


class Seam:
    def __init__(self, ch):
        self.ch = ch

    def tell(self, text, skip=(), others=None):
        self.ch.take("tell", text)

    def announce(self, text, reply_markup=None, detail="", others=None,
                 telegram=True):
        self.ch.take("announce", text)


class Notifier:
    def __init__(self, ch):
        self.ch = ch

    def has_channels(self):
        return True

    def send_message(self, text, skip=(), urgent=False):
        self.ch.take("notifier", text)


class Bot:
    def __init__(self, ch, seam=True):
        self.ch = ch
        self.enabled = True
        self.t = T
        self.update_running = False
        self.broadcast = Seam(ch) if seam else None
        self.notifier = Notifier(ch)

    def send_message(self, text, **k):
        self.ch.take("telegram", text)
        return True

    def check_selfupdate_auto(self, defer_check=False):
        return False

    def handle_autoupdates(self, updates, checker):
        return 0

    def cleanup_guarded(self, checker):
        return True, "✅ freed 1.2 GB"


class Clock(datetime):
    base = datetime(2026, 11, 29, 3, 0, 0)
    offset = 0.0

    @classmethod
    def now(cls, tz=None):
        return cls.base + timedelta(seconds=cls.offset)


def pass_over(s, limit=None):
    """Whether the pass the loop started last is over within `limit`
    (PATIENCE unless given). The cron minute's pass runs on a worker
    thread of its own; a scheduler that started none answers yes, and
    so does one whose pass ran on the loop's thread."""
    worker = getattr(s, "_worker", None)
    if worker is None or worker.ident is None:
        return True
    worker.join(PATIENCE if limit is None else limit)
    return not worker.is_alive()


def drive(s, passes, pass_first=False):
    """Run `s._run` on a thread of its own for `passes` rounds.

    Returns (reached, thread): whether the loop got to its last sleep
    within PATIENCE, and its thread (still running if it did not).

    `pass_first`: the loop waits for a pass it started before its round
    goes on (up to PATIENCE), so two cron minutes in one drive are two
    passes and not a pass and a skipped minute. `drive.late` then says
    how many passes were not over in that time."""
    clk = {"t": 1000.0, "n": 0}
    done = threading.Event()
    Clock.offset = 0.0
    drive.late = 0
    if pass_first:
        real_tick = s._tick

        def tick(minute):
            got = real_tick(minute)
            if not pass_over(s):
                drive.late += 1
            return got
        s._tick = tick

    def fake_sleep(sec):
        clk["t"] += sec
        Clock.offset += sec
        clk["n"] += 1
        if clk["n"] >= passes:
            s.running = False
            done.set()

    fake_time = types.SimpleNamespace(
        monotonic=lambda: clk["t"], sleep=fake_sleep, time=lambda: clk["t"])

    def run():
        saved = (scheduler.time, scheduler.datetime)
        scheduler.time, scheduler.datetime = fake_time, Clock
        try:
            s.running = True
            s._run()
        except Exception as e:                              # noqa: BLE001
            print(f"      → the loop raised: {type(e).__name__}: {e}")
            done.set()
        finally:
            scheduler.time, scheduler.datetime = saved

    th = threading.Thread(target=run, name="scheduler-loop", daemon=True)
    th.start()
    return done.wait(PATIENCE), th


def settle(s, ch, th=None):
    ch.open()
    if th is not None:
        th.join(15)
    box = getattr(s, "_outbox", None)
    if box is not None:
        box.drain(15)


@contextlib.contextmanager
def quiet():
    with contextlib.redirect_stdout(io.StringIO()):
        yield


@contextlib.contextmanager
def patched(mod, name, value):
    saved = getattr(mod, name)
    setattr(mod, name, value)
    try:
        yield
    finally:
        setattr(mod, name, saved)


def no_flush():
    return (0, 0)


def no_weekly(*a, **k):
    return False


tmp = tempfile.mkdtemp()

# ── 1. a host that dropped out of the scheduled check ────────────────
ch = Channel()


class DeadChecker:
    def check_all(self, **k):
        raise RuntimeError("ssh: connect to host nas port 22: "
                           "Connection refused")


nas = types.SimpleNamespace(name="nas", is_local=False, endpoint="ssh://nas")
reg = types.SimpleNamespace(checkers=lambda: [(DeadChecker(), "nas")],
                            get=lambda n: nas if n == "nas" else None)
s = scheduler.Scheduler(_config(tmp, cron_schedule="* * * * *"), object(),
                        Bot(ch), hosts=reg)
with quiet(), patched(notify_retry, "flush", no_flush), \
        patched(weekly_report, "maybe_send_weekly_report", no_weekly):
    reached, th = drive(s, 1)
    # The pass is over while the channel still hangs: it is the pass
    # that must not wait for its host-down message, on whichever thread
    # it runs.
    passed = pass_over(s)
    settle(s, ch, th)
check("the scheduled pass goes on while the host-down message hangs",
      reached and passed,
      f"the loop reached its sleep: {reached}, the pass ended: {passed}")
told = [g for g in ch.got if g[0] == "tell"]
check("…and the host-down message arrives afterwards, once",
      len(told) == 1 and "nas" in told[0][1], f"got {ch.got!r}")
check("…sent off the loop's thread",
      told and told[0][2] != "scheduler-loop", f"got {ch.got!r}")

# ── 1b. …and the same host back on the next pass ─────────────────────
# The line that says it is back goes the same way, behind the one that
# said it dropped out. On the loop's thread it would wait for the stuck
# channel itself.
ch = Channel()


class FlakyChecker:
    calls = 0

    def check_all(self, **k):
        FlakyChecker.calls += 1
        if FlakyChecker.calls == 1:
            raise RuntimeError("ssh: connect to host nas port 22: "
                               "Connection refused")
        return []


reg = types.SimpleNamespace(checkers=lambda: [(FlakyChecker(), "nas")],
                            get=lambda n: nas if n == "nas" else None)
s = scheduler.Scheduler(_config(tmp, cron_schedule="* * * * *"), object(),
                        Bot(ch), hosts=reg)
with quiet(), patched(notify_retry, "flush", no_flush), \
        patched(weekly_report, "maybe_send_weekly_report", no_weekly), \
        patched(scheduler.Scheduler, "_check_host",
                lambda self, c, h: c.check_all()):
    # Rounds at 03:00:00, 03:00:30 (same minute) and 03:01:00.
    reached, th = drive(s, 3, pass_first=True)
    late = drive.late
    settle(s, ch, th)
told = [g for g in ch.got if g[0] == "tell"]
back_line = T("host_check_recovered", host="nas")
check("the next pass goes on while the host-back message hangs too",
      reached and late == 0 and FlakyChecker.calls == 2,
      f"reached {reached}, passes that waited {late}, "
      f"checks {FlakyChecker.calls}")
check("…and it arrives after the host-down message, off the loop's thread",
      len(told) == 2 and "nas" in told[0][1] and told[1][1] == back_line
      and all(g[2] != "scheduler-loop" for g in told), f"got {ch.got!r}")

# ── 2. the weekly report ─────────────────────────────────────────────
ch = Channel()
weekly = []


def slow_weekly(config, bot, t):
    ch.gate.wait(15)
    weekly.append(threading.current_thread().name)
    return True


s = scheduler.Scheduler(_config(tmp), object(), Bot(ch))
with quiet(), patched(notify_retry, "flush", no_flush), \
        patched(weekly_report, "maybe_send_weekly_report", slow_weekly):
    reached, th = drive(s, 1)
    settle(s, ch, th)
check("the loop goes on while the weekly report hangs", reached,
      "the loop waited for the report")
check("…and the report goes out afterwards, once, off the loop's thread",
      weekly and len(weekly) == 1 and weekly[0] != "scheduler-loop",
      f"sent on {weekly!r}")
check("…and the day is remembered once it went out",
      getattr(s, "_weekly_sent_date", None) == Clock.base.date().isoformat(),
      f"_weekly_sent_date {getattr(s, '_weekly_sent_date', None)!r}")

# ── 3. the retry of held notifications ───────────────────────────────
ch = Channel()
flushes = []


def slow_flush():
    ch.gate.wait(15)
    flushes.append(threading.current_thread().name)
    return (0, 0)


s = scheduler.Scheduler(_config(tmp), object(), Bot(ch))
with quiet(), patched(notify_retry, "flush", slow_flush), \
        patched(weekly_report, "maybe_send_weekly_report", no_weekly):
    reached, th = drive(s, 3)
    settle(s, ch, th)
check("three rounds of the loop while the retry of held messages hangs",
      reached, "the loop waited for the retry")
# One running and at most one waiting behind it: two when the worker had
# taken the first before the second round asked, one when it had not.
check("…and the retries behind the stuck one do not pile up: one or two, "
      "not three", len(flushes) in (1, 2), f"flushes {flushes!r}")
check("…run off the loop's thread",
      flushes and all(n != "scheduler-loop" for n in flushes),
      f"flushes {flushes!r}")

# ── 4. the disk warning ──────────────────────────────────────────────
ch = Channel()


class DiskChecker:
    def check_disk_usage(self):
        return "warn", 95.0, 1.0

    def reclaimable_bytes(self):
        return 0


s = scheduler.Scheduler(_config(tmp), DiskChecker(), Bot(ch))
back = threading.Event()


def _disk():
    with quiet():
        s._check_disk_space()
    back.set()


threading.Thread(target=_disk, name="scheduler-loop", daemon=True).start()
reached = back.wait(PATIENCE)
settle(s, ch)
back.wait(15)
check("the disk check comes back while its warning hangs", reached,
      "the disk check waited for the channel")
said = [g for g in ch.got if g[0] == "announce"]
check("…and the warning arrives afterwards, once, off the loop's thread",
      len(said) == 1 and "Disk usage at 95" in said[0][1]
      and said[0][2] != "scheduler-loop", f"got {ch.got!r}")

# ── 4b. …and the cleanup behind the disk warning ────────────────────
ch = Channel()
s = scheduler.Scheduler(_config(tmp, disk_warn_auto_cleanup=True),
                        DiskChecker(), Bot(ch))
back = threading.Event()
threading.Thread(target=_disk, name="scheduler-loop", daemon=True).start()
reached = back.wait(PATIENCE)
settle(s, ch)
back.wait(15)
check("the disk check comes back while its cleanup report hangs", reached,
      "the disk check waited for the channel")
said = [g for g in ch.got if g[0] == "announce"]
check("…and the report arrives after the warning, once, off the loop's "
      "thread",
      len(said) == 2 and "Disk usage at 95" in said[0][1]
      and "freed 1.2 GB" in said[1][1]
      and all(g[2] != "scheduler-loop" for g in said), f"got {ch.got!r}")

# ── 5. the cleanup after the automatic updates ───────────────────────
ch = Channel()
s = scheduler.Scheduler(_config(tmp), object(), Bot(ch))
back = threading.Event()


def _cleanup():
    with quiet():
        s._auto_cleanup()
    back.set()


threading.Thread(target=_cleanup, name="scheduler-loop", daemon=True).start()
reached = back.wait(PATIENCE)
settle(s, ch)
back.wait(15)
check("the automatic cleanup comes back while its report hangs", reached,
      "the cleanup waited for the channel")
kinds = sorted(g[0] for g in ch.got)
check("…and the report reaches both legs afterwards, off the loop's thread",
      kinds == ["notifier", "telegram"]
      and all(g[2] != "scheduler-loop" for g in ch.got), f"got {ch.got!r}")

# ── 6. a container the monitor saw die ───────────────────────────────
ch = Channel()


class Backend:
    def __init__(self):
        self.round = 0

    def ps(self, all=True, fmt="", timeout=None):
        self.round += 1
        return types.SimpleNamespace(returncode=0, stdout="web\n", stderr="")

    def inspect(self, names, timeout=None):
        up = self.round < 2
        return types.SimpleNamespace(returncode=0, stderr="", stdout=json.dumps([{
            "Name": "/web", "RestartCount": 0, "Config": {"Labels": {}},
            "State": {"Status": "running" if up else "exited",
                      "ExitCode": 0 if up else 1, "OOMKilled": False,
                      "StartedAt": "2026-11-29T02:00:00Z"}}]))


class Checker:
    backend = Backend()

    def _own_container_name(self):
        return "docksentry"

    def _tail_logs(self, name, lines=10, none_on_error=False):
        return ""

    @staticmethod
    def label_bool(labels, key):
        return None


class QuietMonitor(monitor.ContainerMonitor):
    """The real monitor, without `docker stats` and /proc."""

    def _resources_for(self, kind, name):
        return {}


s = scheduler.Scheduler(_config(tmp, monitor_enabled=True), Checker(),
                        Bot(ch))
with quiet(), patched(notify_retry, "flush", no_flush), \
        patched(weekly_report, "maybe_send_weekly_report", no_weekly), \
        patched(monitor, "ContainerMonitor", QuietMonitor):
    reached, th = drive(s, 2)
    settle(s, ch, th)
check("the monitor's next round comes while its crash alert hangs", reached,
      "the loop waited for the alert")
legs = sorted(g[0] for g in ch.got)
check("…and the alert reaches both legs afterwards, off the loop's thread",
      legs == ["notifier", "telegram"]
      and all("web" in g[1] and g[2] != "scheduler-loop" for g in ch.got),
      f"got {ch.got!r}")

# ── 6b. a whole host's worth of deaths: the digest ───────────────────
ch = Channel()


class MassBackend(Backend):
    NAMES = ("a", "b", "c", "d", "e")

    def ps(self, all=True, fmt="", timeout=None):
        self.round += 1
        return types.SimpleNamespace(returncode=0, stderr="",
                                     stdout="".join(f"{n}\n" for n in self.NAMES))

    def inspect(self, names, timeout=None):
        up = self.round < 2
        return types.SimpleNamespace(returncode=0, stderr="", stdout=json.dumps([{
            "Name": "/" + n, "RestartCount": 0, "Config": {"Labels": {}},
            "State": {"Status": "running" if up else "exited",
                      "ExitCode": 0 if up else 1, "OOMKilled": False,
                      "StartedAt": ""}} for n in names]))


class MassChecker(Checker):
    backend = MassBackend()


s = scheduler.Scheduler(_config(tmp, monitor_enabled=True), MassChecker(),
                        Bot(ch))
with quiet(), patched(notify_retry, "flush", no_flush), \
        patched(weekly_report, "maybe_send_weekly_report", no_weekly), \
        patched(monitor, "ContainerMonitor", QuietMonitor):
    reached, th = drive(s, 2)
    settle(s, ch, th)
check("the monitor's next round comes while a host digest hangs", reached,
      "the loop waited for the digest")
legs = sorted(g[0] for g in ch.got)
check("…and the digest reaches both legs afterwards, once, off the loop's "
      "thread", legs == ["notifier", "telegram"]
      and all("5" in g[1] and g[2] != "scheduler-loop" for g in ch.got),
      f"got {ch.got!r}")

# ── 7. the order, a send that raises, and the bound ──────────────────
if outbox is None:
    check("the outbox keeps the order it was given", False, "no outbox")
    check("…and a send that raises does not stop the next", False,
          "no outbox")
    check("…and past its bound the oldest goes, and the log says so",
          False, "no outbox")
else:
    said, logged = [], []
    box = outbox.Outbox("test", max_queued=3, log=logged.append)
    gate = threading.Event()
    box.post(gate.wait, 15)

    def boom():
        raise RuntimeError("channel exploded")

    for item in ("down", "boom", "back"):
        if item == "boom":
            box.post(boom)
        else:
            box.post(said.append, item)
    gate.set()
    box.drain(15)
    check("the outbox keeps the order it was given",
          said == ["down", "back"], f"said {said!r}")
    check("…and a send that raises does not stop the next",
          said[-1:] == ["back"]
          and any("channel exploded" in m for m in logged),
          f"said {said!r}, log {logged!r}")
    said.clear()
    logged.clear()
    gate = threading.Event()
    box.post(gate.wait, 15)
    time.sleep(0.05)               # the worker has taken the blocker
    for i in range(5):
        box.post(said.append, i)
    gate.set()
    box.drain(15)
    check("…and past its bound the oldest goes, and the log says so",
          said == [2, 3, 4] and any("dropped the oldest" in m for m in logged),
          f"said {said!r}, log {logged!r}")

# ── 8. a stop gives what is waiting a moment, not forever ────────────
ch = Channel()
s = scheduler.Scheduler(_config(tmp), DiskChecker(), Bot(ch))
with quiet():
    threading.Thread(target=s._check_disk_space, daemon=True).start()
    time.sleep(0.2)
    threading.Timer(0.3, ch.open).start()
    t0 = time.monotonic()
    s.stop()
    took = time.monotonic() - t0
check("a stop waits for a send that is about to land",
      [g[0] for g in ch.got] == ["announce"], f"got {ch.got!r} after {took:.1f}s")

ch = Channel()
s = scheduler.Scheduler(_config(tmp), DiskChecker(), Bot(ch))
grace = getattr(s, "STOP_GRACE", None)
s.STOP_GRACE = 0.5
with quiet():
    threading.Thread(target=s._check_disk_space, daemon=True).start()
    time.sleep(0.2)
    t0 = time.monotonic()
    s.stop()
    took = time.monotonic() - t0
ch.open()
check("…and comes back after its grace when the channel stays dead",
      grace is not None and took < 2.0, f"grace {grace!r}, took {took:.1f}s")

# ═════ beta.4: the scheduled pass runs on a worker thread ═════════════
# Until beta.4 the loop ran the cron minute's pass itself, and for as
# long as the pass took — a channel that hangs on every send, an update
# held back while a self-update helper watches — it did nothing else:
# no heartbeat, no disk check, no monitor pass. The pass runs on a
# worker thread now and the loop goes on beside it.
#
# Driven with the real Scheduler and its real loop, the real TelegramBot
# and UpdateEngine (the claim, the hold on the queue, the cleanup queue),
# the real ContainerMonitor, Heartbeat, Notifier and Outbox. Stood in:
# the hosts' checks and daemons, the container work of a batch, the
# Telegram send, the plugins behind the notifier, the heartbeat's HTTP
# call, and time. Time is one counter. The loop's 30 s sleep moves it on;
# a send that hangs, an update that is held and a check that is slow
# wait on it (`Driven.hang`) or on a gate the row opens (`Driven.gate`).
# After every step of the clock the loop waits until the pass and the
# outbox are waiting again or over, so each round sees the same state on
# every run. The machine's clock is read in one place: STUCK, how long a
# thread waits for the driven clock before the row counts it as stuck.
# On a loop that runs the pass itself nobody moves the clock while the
# pass waits, and that is what shows there.
import heartbeat as heartbeat_mod                            # noqa: E402
import hosts as hosts_mod                                    # noqa: E402
import notifier as notifier_mod                              # noqa: E402
from container_store import ContainerStore                   # noqa: E402
from telegram_bot import TelegramBot                         # noqa: E402

#: Real seconds a thread waits for the driven clock or a gate.
STUCK = 3.0
#: Driven seconds one send to the hanging plugin takes: its timeout.
SEND_TIMEOUT = 60
#: Driven seconds the held update is held (HEALTH_WAIT_MAX's default).
HELD = 1800
BASE = datetime(2026, 11, 20, 3, 0, 0)


def _try(label, fn):
    """One group of rows; a raise is a red check, not a traceback."""
    try:
        fn()
    except Exception as e:                                  # noqa: BLE001
        check(f"{label} (raised {type(e).__name__}: {e})", False)


class Driven:
    """The one clock of a row, and what waits on it."""

    def __init__(self):
        self.cv = threading.Condition()
        self.t = 1000.0
        self.parked = {}
        self.closed = set()
        self.stuck = []
        self.free = False

    def _wait(self, me, what):
        if not self.cv.wait_for(lambda: me not in self.parked, STUCK):
            # Nobody moved the clock: the row has its answer. Everything
            # else that would wait on it goes through, so a row that is
            # stuck costs STUCK once and not once per wait.
            self.stuck.append(what)
            self.free = True
            self.closed.clear()
            self.parked.clear()
            self.cv.notify_all()

    def hang(self, seconds, what):
        """Wait until the clock has moved on by `seconds`."""
        me = threading.get_ident()
        with self.cv:
            if self.free:
                return
            self.parked[me] = ("until", self.t + seconds)
            self._wait(me, what)

    def gate(self, name):
        """Wait while the gate `name` is closed."""
        me = threading.get_ident()
        with self.cv:
            if name not in self.closed or self.free:
                return
            self.parked[me] = ("gate", name)
            self._wait(me, name)

    def advance(self, seconds):
        with self.cv:
            self.t += seconds
            for k, (kind, v) in list(self.parked.items()):
                if kind == "until" and v <= self.t:
                    del self.parked[k]
            self.cv.notify_all()

    def let(self, name):
        with self.cv:
            self.closed.discard(name)
            for k, (kind, v) in list(self.parked.items()):
                if kind == "gate" and v == name:
                    del self.parked[k]
            self.cv.notify_all()

    def let_all(self):
        with self.cv:
            self.free = True
            self.closed.clear()
            self.parked.clear()
            self.cv.notify_all()

    def waiting(self, thread):
        """Whether `thread` is over or waits on this clock."""
        with self.cv:
            return (thread is None or not thread.is_alive()
                    or thread.ident in self.parked)


class PassWorld:
    """A scheduler over `local` and `nas`; the row begins at 03:00:00
    and 03:00 is the cron minute, unless `cron` says otherwise.

    `found` is what each host's check finds; `hang` the driven seconds
    each plugin send takes; `held` the driven seconds a batch's
    container work takes."""

    NAMES = ("local", "nas")

    def __init__(self, found, *, hang=0, plugins=1, held=0, auto_all=True,
                 selfupdate=None, disk_cleanup=False, cron="0 3 * * *"):
        w = self
        self.d = Driven()
        self.ev = []
        self.lock = threading.Lock()
        self.sent = []
        self.pings = []
        self.disk = ("ok", 10, 100.0)
        self.rounds = 0
        self.unsettled = 0
        self.pass_at_loop_end = "the loop did not end"
        #: Whether the loop waits, right after `_tick`, until the pass it
        #: started waits on the driven clock (or is over).
        self.settle_after_tick = True
        self.log = io.StringIO()
        d = tempfile.mkdtemp(prefix="offthread-")
        cfg = types.SimpleNamespace(
            bot_token="x", chat_id="1", language="en", debug=False,
            container_cli="docker", auto_update_all=auto_all,
            update_policy="all", channel_telegram_enabled=True,
            bot_label="", telegram_topic_id="", quiet_hours_start="",
            quiet_hours_end="", data_dir=d,
            pending_file=os.path.join(d, "p.json"),
            history_file=os.path.join(d, "h.json"),
            maintenance_file=os.path.join(d, "maintenance.json"),
            deferred_check_file=os.path.join(d, "deferred.json"),
            monitor_events_file=os.path.join(d, "events.json"),
            cron_schedule=cron, monitor_enabled=True,
            monitor_interval_seconds=30, monitor_events_enabled=False,
            monitor_mass_stop_enabled=True, exclude_containers=[],
            disk_check_interval_seconds=30,
            auto_selfupdate=selfupdate is not None, auto_cleanup=False,
            disk_warn_auto_cleanup=disk_cleanup)
        for n in ("pinned", "autoupdate", "update_windows",
                  "ask_before_major", "trust_running", "cooldown",
                  "protect_stop", "major_pending", "groups", "notes",
                  "links"):
            setattr(cfg, f"{n}_file", os.path.join(d, f"{n}.json"))
        self.cfg = cfg

        class Backend:
            def __init__(self, host, names):
                self.host = host
                self.up = {n: True for n in names}

            def ps(self, all=True, fmt="", timeout=None):
                w.note(f"monitor looks at {self.host}")
                return types.SimpleNamespace(
                    returncode=0, stderr="",
                    stdout="".join(f"{n}\n" for n in self.up))

            def inspect(self, names, timeout=None):
                return types.SimpleNamespace(
                    returncode=0, stderr="", stdout=json.dumps([{
                        "Name": "/" + n, "RestartCount": 0,
                        "Config": {"Labels": {}},
                        "State": {
                            "Status": ("running" if self.up[n]
                                       else "exited"),
                            "ExitCode": 0 if self.up[n] else 1,
                            "OOMKilled": False,
                            "StartedAt": "2026-11-20T02:00:00Z"}}
                        for n in names]))

        class HostChecker:
            def __init__(self, name):
                self.name = name
                self.backend = Backend(name, [f"{name}-app", f"{name}-db"])

            def check_all(self, **kw):
                w.note(f"check {self.name}")
                w.d.gate(f"check {self.name}")
                w.note(f"checked {self.name}")
                return [dict(u) for u in found.get(self.name, ())]

            def get_container_labels(self, name):
                return {}

            @staticmethod
            def label_bool(labels, key):
                return None

            def _own_container_name(self):
                return "docksentry"

            def _tail_logs(self, name, lines=10, none_on_error=False):
                return ""

            def check_disk_usage(self):
                w.note("disk check")
                return w.disk

            def reclaimable_bytes(self):
                return 0

            def cleanup_images(self):
                w.note("prune")
                return True, "✅ freed 1.2 GB"

        class Plugin:
            def __init__(self, name):
                self.name = name

            def active(self):
                return True

            def _take(self, text):
                w.note(f"{self.name} is handed: {text}")
                if hang:
                    w.d.hang(hang, f"{self.name}: {text}")
                with w.lock:
                    w.sent.append((self.name, text,
                                   threading.current_thread().name))

            def send_message(self, text):
                self._take(text)

            def send_update_result(self, name, image, success, detail="",
                                   source_url=""):
                self._take(f"result {name}")

            def send_updates_available(self, updates):
                self._take("available " + ",".join(
                    u["name"] for u in updates))

        self.chk = {n: HostChecker(n) for n in self.NAMES}
        self.reg = hosts_mod.HostRegistry([
            hosts_mod.ManagedHost(
                n, self.chk[n].backend, self.chk[n], None,
                endpoint="" if n == "local" else f"ssh://{n}",
                is_local=(n == "local"))
            for n in self.NAMES])
        bot = TelegramBot(cfg, ContainerStore(cfg))

        def telegram(text, *a, **k):
            w.note(f"telegram is handed: {text}")
            with w.lock:
                w.sent.append(("telegram", text,
                               threading.current_thread().name))
            return None
        bot.send_message = telegram
        bot.link_resolver = types.SimpleNamespace(
            resolve_container_link=lambda *a, **k: "")
        bot.notifier = notifier_mod.Notifier(cfg)
        bot.notifier._plugins = [Plugin(f"plugin{i + 1}")
                                 for i in range(plugins)]
        bot.notifier._by_name = {p.name: p for p in bot.notifier._plugins}

        def batch(updates, checker, *, auto, **_k):
            # The container work of one host's batch, under its claim.
            names = [u["name"] for u in updates]
            w.note("batch " + ",".join(names))
            if held:
                w.d.hang(held, "the held update")
            w.note("batch done " + ",".join(names))
            return ([f"✅ `{n}`: updated" for n in names], len(names), [])
        bot._process_update_batch = batch

        def available(updates, **k):
            # "Updates available" for what is not updated unattended:
            # said after the batch's claim is given back.
            bot.announce("available: " + ",".join(
                u["name"] for u in updates))
        bot.notify_updates = available
        if selfupdate is not None:
            bot.check_selfupdate_auto = selfupdate
        self.bot, self.eng = bot, bot.engine
        s = scheduler.Scheduler(cfg, self.chk["local"], bot, hosts=self.reg,
                                engine=self.eng)
        s._clock = lambda: w.d.t
        s._heartbeat = heartbeat_mod.Heartbeat(
            "https://hc.example/ping", 60, clock=lambda: w.d.t,
            spawn=lambda fn: (w.note("heartbeat"), w.pings.append(w.d.t),
                              types.SimpleNamespace(
                                  is_alive=lambda: False))[2])
        self.s = s

    # ── the environment ──────────────────────────────────────────────
    def note(self, what):
        with self.lock:
            self.ev.append((self.d.t - 1000.0, what))

    def dies(self, host, name):
        self.chk[host].backend.up[name] = False
        self.note(f"{name} dies")

    def settle(self):
        """Wait until the pass's worker and the outbox wait on the
        driven clock again, or are over."""
        end = time.monotonic() + STUCK
        box = self.s._outbox
        while time.monotonic() < end:
            if (self.d.waiting(getattr(self.s, "_worker", None))
                    and (box.pending() == 0
                         or self.d.waiting(box._thread))):
                return
            time.sleep(0.0005)
        self.unsettled += 1

    def run(self, rounds, on_round=None, until=None):
        """The real loop on a thread of its own, for at most `rounds`
        rounds; `on_round[n]()` at the sleep of round n, before the
        clock moves; `until()` true at a sleep ends the loop there.
        Returns the loop's thread, joined or stuck."""
        w, s, hooks = self, self.s, dict(on_round or {})

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return BASE + timedelta(seconds=w.d.t - 1000.0)

        def sleep(sec):
            if threading.current_thread().name != "scheduler-loop":
                return
            # What this round handed to the outbox is on its way
            # before the clock moves.
            w.settle()
            w.rounds += 1
            w.note(f"round {w.rounds} ends")
            hook = hooks.get(w.rounds)
            if hook is not None:
                hook()
                w.settle()
            if w.rounds >= rounds or (until is not None and until()):
                s.running = False
                return
            w.d.advance(sec)
            w.settle()

        real_tick = s._tick

        def tick(minute):
            got = real_tick(minute)
            if w.settle_after_tick:
                w.settle()
            return got
        s._tick = tick
        fake = types.SimpleNamespace(monotonic=lambda: w.d.t, sleep=sleep,
                                     time=lambda: w.d.t)

        def loop():
            s.running = True
            try:
                s._run()
            except Exception as e:                          # noqa: BLE001
                w.note(f"the loop raised {type(e).__name__}: {e}")
            w.pass_at_loop_end = s._pass.running()
            w.note("the loop ended")

        class QuietMonitor(monitor.ContainerMonitor):
            """The real monitor, without `docker stats` and /proc; each
            call of `tick` is noted, whatever it then does."""

            def _resources_for(self, kind, name):
                return {}

            def tick(self):
                w.note(f"monitor called for {self.host_name}")
                return super().tick()

        hosts_mod.forget_unreachable()
        saved = (scheduler.time, scheduler.datetime, sys.stdout,
                 monitor.ContainerMonitor, notify_retry.flush,
                 weekly_report.maybe_send_weekly_report)
        scheduler.time, scheduler.datetime = fake, Clock
        monitor.ContainerMonitor = QuietMonitor
        notify_retry.flush = no_flush
        weekly_report.maybe_send_weekly_report = no_weekly
        sys.stdout = self.log
        th = threading.Thread(target=loop, name="scheduler-loop",
                              daemon=True)
        try:
            th.start()
            # Every wait inside is bounded by STUCK; this is the
            # backstop for a loop that hangs anywhere else.
            th.join(60)
        finally:
            self.end()
            (scheduler.time, scheduler.datetime, sys.stdout,
             monitor.ContainerMonitor, notify_retry.flush,
             weekly_report.maybe_send_weekly_report) = saved
            s._tick = real_tick
            hosts_mod.forget_unreachable()
        return th

    def end(self):
        """Let everything that still waits go, and wait for it."""
        self.s.running = False
        self.d.let_all()
        worker = getattr(self.s, "_worker", None)
        if worker is not None and worker.ident is not None:
            worker.join(10)
        self.s._outbox.drain(10)
        if getattr(self.eng, "_queued_cleanup", None) is not None:
            # Its gate looks at the containers for 30 real seconds
            # before it prunes; no row waits for that.
            import cleanup_queue
            cleanup_queue.drop(self.eng, "cleanup_queue_dropped_stopping")

    # ── what came out ────────────────────────────────────────────────
    def whats(self):
        return [what for _t, what in self.ev]

    def at(self, what):
        """Driven seconds since the row began at which `what` happened
        first, or None."""
        return next((t for t, x in self.ev if x == what), None)

    def between(self, first, last, what):
        """How often `what` happened after `first` and before `last`."""
        names = self.whats()
        if first not in names or last not in names:
            return 0
        a, b = names.index(first), names.index(last)
        return sum(1 for x in names[a + 1:b] if x == what)

    def logged(self, part):
        return [x for x in self.log.getvalue().splitlines() if part in x]

    def texts(self, leg, thread=None):
        """What `leg` was sent, in order; `thread` keeps what one thread
        sent (the pass's worker is "scheduled pass")."""
        return [text for name, text, th in self.sent
                if name == leg and thread in (None, th)]

    def pass_said(self, leg):
        """What the pass itself sent to `leg`, in order: everything that
        did not go through the scheduler's outbox (the monitor's alerts
        and the disk warning do)."""
        return [text for name, text, th in self.sent
                if name == leg and th != "scheduler outbox"]


WEB = {"name": "web", "image": "nginx:1", "host": "local"}
CACHE = {"name": "cache", "image": "redis:7", "host": "local"}
DBU = {"name": "db", "image": "pg:1", "host": "nas"}


# ── 9. a channel that hangs on every send ────────────────────────────
def hanging_channel():
    def world(hang, cron="0 3 * * *"):
        # `web` is on the auto-update list, `cache` is not: the pass
        # says its opening and closing line under the batch's claim and
        # "available" after the claim is given back.
        w = PassWorld({"local": [WEB, CACHE]}, hang=hang, auto_all=False,
                      cron=cron)
        w.bot.store.toggle_auto("web")
        return w

    w = world(SEND_TIMEOUT)

    def crashes_outside_claim():
        w.dies("nas", "nas-app")
    # Rounds of 30 s. The plugin is handed three messages, 60 s each:
    # the opening line (rounds 1-2) and the closing line (3-4) while the
    # batch holds every host, "available" (5-6) after its release.
    th = w.run(8, on_round={5: crashes_outside_claim})
    sends = len(w.texts("plugin1", "scheduled pass"))
    took = None
    if w.at("checked nas") is not None and w.at("check local") is not None:
        took = w.at("checked nas") - w.at("check local")
    bound = 3 * SEND_TIMEOUT
    during = lambda what: w.between("check local", "checked nas", what)
    check("9 a channel that hangs on every send: nothing waited for the "
          "clock in vain, on any thread",
          not th.is_alive() and w.d.stuck == [] and w.unsettled == 0,
          f"loop alive {th.is_alive()}, stuck {w.d.stuck}, "
          f"unsettled {w.unsettled}")
    check("9 …the loop goes round while the pass waits for the channel",
          during("round 1 ends") + during("round 2 ends") == 2
          and during("heartbeat") >= 1 and during("disk check") >= 1,
          f"heartbeats {during('heartbeat')}, disk checks "
          f"{during('disk check')}, events {w.whats()}")
    check("9 …a heartbeat every 60 s (at 0, 60, 120, 180) and a disk "
          "check every 30 s of the pass's 180 s",
          [p - 1000.0 for p in w.pings[:4]] == [0, 60, 120, 180]
          and during("heartbeat") == 2 and during("disk check") == 6,
          f"heartbeats at {w.pings}, in the pass {during('heartbeat')}, "
          f"disk checks {during('disk check')}")
    check("9 …and the pass ends within its bound: three messages to one "
          "plugin, each its timeout (3 x 60 = 180 driven seconds)",
          sends == 3 and took is not None and 0 < took <= bound,
          f"sends {sends}, took {took}, bound {bound}")
    crash = [t for t in w.texts("telegram") if "nas-app" in t]
    said_at = next((t for t, x in w.ev
                    if x.startswith("telegram is handed") and "nas-app" in x),
                   None)
    check("9 a container on the other host that dies while a send hangs "
          "outside a claim is reported during the pass, 30 s later",
          len(crash) == 1 and said_at == 150.0 and took is not None
          and said_at < w.at("checked nas"),
          f"alerts {crash}, said at {said_at}, pass over at "
          f"{w.at('checked nas')}")
    # While the batch holds its claim the monitor of every host pauses
    # (`ContainerMonitor.tick`; the scheduled batch claims every host),
    # as it always did. It keeps its baseline over the pass's updates,
    # so a container that died meanwhile is reported at the first
    # monitor pass after the claim. Before beta.4 that was after the
    # whole pass: no monitor pass fell into it, and the baseline from
    # before was still there. Measured on that tree with this world, the
    # death put inside the batch: reported, after the pass.
    looks_claim = w.between("batch web", "plugin1 is handed: available: "
                            "cache", "monitor looks at nas")
    calls_claim = w.between("batch web", "plugin1 is handed: available: "
                            "cache", "monitor called for nas")
    check("9 while the batch holds its claim the monitors are called and "
          "pause: no look at the daemon",
          looks_claim == 0 and calls_claim >= 1
          and during("monitor looks at nas") == 2,
          f"under the claim: called {calls_claim}, looks {looks_claim}; "
          f"looks in the pass {during('monitor looks at nas')}")
    # The same pass one minute later, at 03:01, so that the monitors
    # have their baseline before it begins: the claim is held from 60 s
    # to 180 s (the opening line, the batch, the closing line), and a
    # container on the other host dies at 120 s.
    w2 = world(SEND_TIMEOUT, cron="1 3 * * *")
    w2.run(10, on_round={5: lambda: w2.dies("nas", "nas-db")})
    under = [t for t in w2.texts("telegram") if "nas-db" in t]
    under_at = next((t for t, x in w2.ev
                     if x.startswith("telegram is handed") and "nas-db" in x),
                    None)
    check("9 …and a container that dies under the claim is reported once, "
          "at the first monitor pass after the claim",
          w2.d.stuck == [] and w2.at("nas-db dies") == 120.0
          and under == ["💥 nas/nas-db exited with code 1."]
          and under_at == 180.0,
          f"stuck {w2.d.stuck}, died at {w2.at('nas-db dies')}, alerts "
          f"{under}, said at {under_at}")

    # Other way: without the hanging channel the pass says the same, in
    # the same order, on both legs.
    quick = world(0)
    quick.run(2)
    # The lists are what the loop said when it ran the pass itself
    # (this check is green on the tree before the pass moved, too).
    said = ["⚡ Auto-updating 1 container(s): `web`",
            "⚡ Auto-update complete: 1 updated",
            "available: cache"]
    said_tg = ["⚡ Auto-updating 1 container(s): `web`",
               "available: cache",
               "⚡ Auto-update complete · `local`: 1 updated\n\n"
               "✅ `web`: updated"]
    check("9 other way: a channel that answers gets the pass's messages "
          "as they were, in the same order, on both legs",
          quick.pass_said("plugin1") == said
          and quick.pass_said("telegram") == said_tg,
          f"{quick.pass_said('plugin1')} / {quick.pass_said('telegram')}")
    check("9 …and a channel that hangs gets the same ones",
          w.pass_said("plugin1") == said
          and w.pass_said("telegram") == said_tg,
          f"{w.pass_said('plugin1')} / {w.pass_said('telegram')}")

    # Two plugins: the notifier hands a message to one after the other,
    # so the bound is the sum of their timeouts.
    two = PassWorld({"local": [WEB, CACHE]}, hang=SEND_TIMEOUT, plugins=2,
                    auto_all=False)
    two.bot.store.toggle_auto("web")
    two.run(14)
    took2 = None
    if two.at("checked nas") is not None:
        took2 = two.at("checked nas") - two.at("check local")
    check("9 two hanging plugins are waited for one after the other: the "
          "pass takes twice as long (6 x 60 = 360 driven seconds)",
          took2 == 2 * bound and two.d.stuck == [],
          f"took {took2}, stuck {two.d.stuck}")


# ── 10. an update that is held ───────────────────────────────────────
def held_update():
    # Every minute a cron minute. 61 rounds: 03:00:00 to 03:30:00, where
    # the held update ends and the next minute's pass begins.
    w = PassWorld({"local": [WEB]}, held=HELD, cron="* * * * *")
    th = w.run(61)
    during = lambda what: w.between("batch web", "batch done web", what)
    check("10 an update held for 1800 s: nothing waited for the clock in "
          "vain",
          not th.is_alive() and w.d.stuck == [] and w.unsettled == 0,
          f"loop alive {th.is_alive()}, stuck {w.d.stuck}, "
          f"unsettled {w.unsettled}")
    check("10 …the disk check and the heartbeat run meanwhile: every 30 s "
          "and every 60 s",
          during("disk check") == HELD // 30
          and [p - 1000.0 for p in w.pings]
          == [60.0 * i for i in range(HELD // 60 + 1)],
          f"disk checks {during('disk check')}, heartbeats at {w.pings}")
    # Pinned as it is: the batch claims every host, so both monitors
    # pause for as long as it holds (`ContainerMonitor.tick`).
    check("10 …the monitors are called every 30 s and pause while the "
          "batch holds its claim: no look at either daemon",
          during("monitor called for local") == HELD // 30
          and during("monitor called for nas") == HELD // 30
          and during("monitor looks at local") == 0
          and during("monitor looks at nas") == 0,
          f"called: local {during('monitor called for local')}, nas "
          f"{during('monitor called for nas')}; looks: local "
          f"{during('monitor looks at local')}, nas "
          f"{during('monitor looks at nas')}")
    skipped = w.logged("skipped — ")
    check("10 every cron minute that comes during the pass is skipped, "
          "each logged once with how long the pass has run",
          len(skipped) == HELD // 60 - 1
          and skipped[0] == "Scheduled check at 2026-11-20 03:01 skipped "
          "— the scheduled check of 2026-11-20 03:00 is still running "
          "(began 60 s ago)"
          and skipped[-1] == "Scheduled check at 2026-11-20 03:29 skipped "
          "— the scheduled check of 2026-11-20 03:00 is still running "
          "(began 1740 s ago)",
          f"{len(skipped)} skipped, first {skipped[:1]}, last "
          f"{skipped[-1:]}")
    # A container on the other host dies a few minutes into the hold.
    # It is reported when the claim is back, half an hour after the pass
    # began: the baseline is kept over the pass's update.
    # The pass at 03:01 here, so that the monitors have their baseline
    # before it: the claim is held from 60 s to 1860 s.
    late = PassWorld({"local": [WEB]}, held=HELD, cron="1 3 * * *")
    late.run(64, on_round={10: lambda: late.dies("nas", "nas-db")})
    died_at = late.at("nas-db dies")
    said_at = next((t for t, x in late.ev
                    if x.startswith("telegram is handed") and "nas-db" in x),
                   None)
    check("10 a container that dies during the held update is reported "
          "once the claim is back, not lost",
          late.d.stuck == [] and died_at == 270.0 and said_at == 1860.0
          and len([t for t in late.texts("telegram") if "nas-db" in t])
          == 1,
          f"stuck {late.d.stuck}, died at {died_at}, said at {said_at}")
    check("10 …and the first cron minute after the pass runs the next one",
          w.logged("Scheduled check triggered")
          == ["Scheduled check triggered at 2026-11-20 03:00",
              "Scheduled check triggered at 2026-11-20 03:30"]
          and w.whats().count("check local") == 2,
          f"{w.logged('Scheduled check triggered')}")


# ── 10b. other way: an update while no scheduled pass runs ───────────
def update_outside_a_pass():
    # Unchanged, and the reason the baseline is kept for the scheduled
    # pass only: an update from a chat (here: the whole lock, claimed by
    # hand) pauses the monitors and drops their baseline, so a container
    # that dies under it is not reported. The 03:00 pass of this world
    # found nothing and is long over when the claim is taken.
    w = PassWorld({})
    took = {}

    def claims():
        took["pass"] = w.s._pass.running()
        took["claimed"] = w.eng.claim_update()
    th = w.run(8, on_round={2: claims,
                            3: lambda: w.dies("nas", "nas-db"),
                            5: lambda: w.eng.release_update(),
                            7: lambda: w.dies("nas", "nas-app")})
    looks = w.between("nas-db dies", "nas-app dies", "monitor looks at nas")
    check("10b an update outside a scheduled pass pauses the monitors and "
          "drops their baseline: a container that dies under it is not "
          "reported (as before)",
          not th.is_alive() and took.get("claimed") is True
          and took.get("pass") is None and looks == 2
          and not [t for t in w.texts("telegram") if "nas-db" in t],
          f"claimed {took.get('claimed')!r}, pass then "
          f"{took.get('pass')!r}, looks after it {looks}, telegram "
          f"{w.texts('telegram')}")
    check("10b …and one that dies after it is reported",
          [t for t in w.texts("telegram") if "exited" in t]
          == ["💥 nas/nas-app exited with code 1."],
          f"telegram {w.texts('telegram')}")
    # The same after a pass the monitors have seen begin and end: the
    # first look after it settles what they kept for it.
    w2 = PassWorld({}, cron="1 3 * * *")
    w2.run(9, on_round={4: lambda: w2.eng.claim_update(),
                        5: lambda: w2.dies("nas", "nas-db"),
                        7: lambda: w2.eng.release_update()})
    check("10b …also with a pass a few looks earlier",
          w2.at("checked nas") == 60.0
          and w2.between("nas-db dies", "the loop ended",
                         "monitor looks at nas") == 2
          and w2.texts("telegram") == [],
          f"telegram {w2.texts('telegram')}, events {w2.whats()}")


# ── 10c. a queued update that starts at the pass's end ───────────────
def drainer_after_the_pass():
    # The end of the pass lets the drainer go, and a queued update takes
    # its host before the monitor has looked again. The drainer's claim
    # is taken by hand here, at the moment the pass ends its hold.
    def world(interval, dies_at_the_end=False, **kw):
        w = PassWorld({"local": [WEB]}, cron="1 3 * * *", **kw)
        w.cfg.monitor_interval_seconds = interval
        w.took = None
        real = w.s._let_queue_go

        def let_go():
            if dies_at_the_end:
                w.dies("nas", "nas-db")
            real()
            w.took = w.eng.claim_update(hosts=["nas"])
            w.note("the drainer has nas")
        w.s._let_queue_go = let_go
        return w

    def gives_back(w):
        w.eng.release_update(hosts=["nas"])
        w.note("the drainer is done")

    def row(w, name):
        said = [t for t in w.texts("telegram") if "nas-db" in t]
        names = w.whats()
        done = (names.index("the drainer is done")
                if "the drainer is done" in names else None)
        at = next((i for i, x in enumerate(names)
                   if x.startswith("telegram is handed") and "nas-db" in x),
                  None)
        check(name,
              w.took is True and w.d.stuck == []
              and w.between("the drainer has nas", "the drainer is done",
                            "monitor called for nas") >= 1
              and w.between("nas-db dies", "the drainer is done",
                            "monitor looks at nas") == 0
              and said == ["💥 nas/nas-db exited with code 1."]
              and done is not None and at is not None and at > done,
              f"claimed {w.took!r}, stuck {w.d.stuck}, alerts {said}, "
              f"events {names[-25:]}")

    # The pass begins at 60 s with a slow check, during which the
    # monitors still look; its batch holds from 90 s to 180 s, the
    # drainer until 240 s.
    w = world(30, held=90)
    w.d.closed.add("check local")
    w.run(11, on_round={4: lambda: w.d.let("check local"),
                        5: lambda: w.dies("nas", "nas-db"),
                        9: lambda: gives_back(w)})
    check("10c (the monitor looked during that pass, before the batch)",
          w.between("check local", "batch web", "monitor looks at nas") >= 1,
          f"events {w.whats()}")
    row(w, "10c a container that dies during the pass is reported once, "
        "also when a queued update takes the host right at the pass's end")
    # The whole pass falls between two calls of the monitor (at 0 s and
    # 90 s): it begins and ends at 60 s.
    w2 = world(90, dies_at_the_end=True)
    w2.run(9, on_round={5: lambda: gives_back(w2)})
    row(w2, "10c …and when the whole pass fell between two calls of the "
        "monitor")


# ── 11. a container that dies while a host is being checked ──────────
def check_phase():
    w = PassWorld({})
    w.d.closed.add("check local")           # a slow check on local
    th = w.run(6, on_round={2: lambda: w.dies("nas", "nas-app"),
                            4: lambda: w.d.let("check local")})
    crash = [t for t in w.texts("telegram") if "nas-app" in t]
    said_at = next((i for i, x in enumerate(w.whats())
                    if x.startswith("telegram is handed") and "nas-app" in x),
                   None)
    over_at = (w.whats().index("checked local")
               if "checked local" in w.whats() else None)
    check("11 a container that dies while the pass checks a host is "
          "reported while the check still runs",
          not th.is_alive() and w.d.stuck == [] and len(crash) == 1
          and said_at is not None and over_at is not None
          and said_at < over_at,
          f"stuck {w.d.stuck}, alerts {crash}, said at event {said_at}, "
          f"check over at event {over_at}")
    check("11 …and the pass goes on to its end afterwards",
          "checked nas" in w.whats() and w.s._pass.running() is None,
          f"{w.whats()[-6:]}")


# ── 12. a disk warning with automatic cleanup beside a pass ──────────
def disk_cleanup_beside_a_pass():
    w = PassWorld({"local": [WEB], "nas": [DBU]}, disk_cleanup=True)
    w.d.closed.add("check nas")             # the gap between two batches

    def disk_fills():
        w.disk = ("warn", 95, 1.0)
    th = w.run(6, on_round={1: disk_fills,
                            4: lambda: w.d.let("check nas")})
    names = w.whats()
    warned = [i for i, x in enumerate(names)
              if x.startswith("telegram is handed") and "Disk usage at 95"
              in x]
    over = names.index("batch done db") if "batch done db" in names else None
    check("12 a disk warning between two hosts' batches is sent during "
          "the pass",
          not th.is_alive() and w.d.stuck == [] and len(warned) == 1
          and over is not None and warned[0] < over,
          f"stuck {w.d.stuck}, warned at {warned}, nas's batch at {over}")
    check("12 …its cleanup does not prune in the gap: it waits in the "
          "cleanup queue",
          over is not None and "prune" not in names[:over]
          and w.logged("Disk auto cleanup queued") != []
          and w.logged("Disk auto cleanup skipped") == [],
          f"events {names}, log {w.logged('Disk auto cleanup')}")
    check("12 …and no host's batch is skipped or put back",
          "batch web" in names and "batch db" in names
          and w.logged("Auto-update skipped") == []
          and w.logged("Auto-update put back") == [],
          f"events {names}, log {w.logged('Auto-update')}")

    # Other way: with no pass running the cleanup runs at once.
    w = PassWorld({}, disk_cleanup=True, cron="0 0 31 2 *")
    w.disk = ("warn", 95, 1.0)
    w.run(1)
    check("12 other way: with no pass running the disk warning's cleanup "
          "prunes at once and says what it freed",
          w.whats().count("prune") == 1
          and w.logged("Disk auto cleanup queued") == []
          and any("freed 1.2 GB" in t for t in w.texts("telegram")),
          f"events {w.whats()}, telegram {w.texts('telegram')}")


# ── 13. the hold is in place before the round goes on ────────────────
def hold_before_the_round():
    # The worker gets its first turn late: it starts only once the loop
    # has asked for the disk check, or half a second has gone by (real
    # time: this row is about two threads' first steps, which no driven
    # clock orders). A loop that went on without waiting for the pass's
    # hold would prune here, beside a pass that is about to claim. The
    # pass then stands in its first host's check until round 2.
    w = PassWorld({"local": [WEB]}, disk_cleanup=True)
    w.disk = ("warn", 95, 1.0)
    w.settle_after_tick = False
    w.d.closed.add("check local")
    asked = threading.Event()
    real_usage = w.chk["local"].check_disk_usage

    def usage():
        asked.set()
        return real_usage()
    w.chk["local"].check_disk_usage = usage
    real_thread = threading.Thread

    class Late(real_thread):
        def run(self):
            if self.name == "scheduled pass":
                asked.wait(0.5)
            super().run()
    saved = scheduler.threading
    scheduler.threading = types.SimpleNamespace(
        Thread=Late, Event=threading.Event, Lock=threading.Lock)
    try:
        w.run(3, on_round={2: lambda: w.d.let("check local")})
    finally:
        scheduler.threading = saved
    names = w.whats()
    check("13 the loop's round goes on only once the pass holds the "
          "queue: a disk warning's cleanup in that round is queued, not "
          "pruned beside the pass",
          "batch web" in names and "prune" not in names
          and w.logged("Disk auto cleanup queued") != []
          and w.logged("Auto-update put back") == []
          and w.logged("Auto-update skipped") == [],
          f"events {names}, log {w.logged('Disk auto')} "
          f"{w.logged('Auto-update')}")


# ── 14. a self-update applied by the pass ────────────────────────────
def selfupdate_applied():
    box = {}

    def check_selfupdate(defer_check=False):
        # The pull of the new image takes 90 s, then the swap is on.
        w.note("self-update check")
        w.d.hang(90, "the self-update's pull")
        w.note("self-update applied")
        return box["applied"]
    box["applied"] = True
    w = PassWorld({"local": [WEB]}, selfupdate=check_selfupdate)
    th = w.run(10)
    names = w.whats()
    after = (names[names.index("self-update applied") + 1:]
             if "self-update applied" in names else None)
    check("14 the loop goes round while the pass pulls its own image",
          w.d.stuck == []
          and w.between("self-update check", "self-update applied",
                        "disk check") == 3,
          f"stuck {w.d.stuck}, events {names}")
    check("14 a self-update applied by the pass ends the loop: no round, "
          "no heartbeat, no disk check, no monitor pass after it",
          not th.is_alive() and after == ["the loop ended"]
          and w.rounds == 3,
          f"loop alive {th.is_alive()}, rounds {w.rounds}, after it "
          f"{after}")
    check("14 …no host is checked, and the pass leaves neither its guard "
          "nor its hold behind",
          "check local" not in names and w.s._pass.running() is None
          and getattr(w.eng, "_drain_holds", None) == 0
          and getattr(w.s, "_restarting", None) is True,
          f"events {names}, guard {w.s._pass.running()!r}, holds "
          f"{getattr(w.eng, '_drain_holds', None)}")

    # Other way: a check that finds nothing new leaves the loop running.
    box["applied"] = False
    w = PassWorld({"local": [WEB]}, selfupdate=check_selfupdate)
    th = w.run(6)
    check("14 other way: a self-update check that applies nothing leaves "
          "the loop running, and the pass checks its hosts",
          not th.is_alive() and w.rounds == 6
          and "check local" in w.whats() and "batch web" in w.whats()
          and not getattr(w.s, "_restarting", False),
          f"rounds {w.rounds}, events {w.whats()}")


# ── 14b. …applied in the middle of a round ───────────────────────────
def selfupdate_applied_mid_round():
    """The answer lands after the loop's first look at it, in round 2:
    before the disk check (during the heartbeat) or during it. The
    self-update goes through the real `check_selfupdate_auto`, so the
    claim is held over the swap as in the program; only what the check
    finds is stood in."""
    def run(where):
        w = PassWorld({"local": [WEB]}, disk_cleanup=True)
        w.cfg.auto_selfupdate = True
        w.d.closed.add("self-update")

        def locked(defer_check=False):
            w.d.gate("self-update")
            w.eng._swap_in_flight = True
            w.note("self-update applied")
            return True
        w.bot._check_selfupdate_auto_locked = locked
        armed = []

        def land():
            if not armed:
                return
            armed.clear()
            w.d.let("self-update")
            end = time.monotonic() + STUCK
            while (not getattr(w.s, "_restarting", False)
                   and time.monotonic() < end):
                time.sleep(0.001)

        def disk_check():
            w.note("disk check")
            if where == "disk check" and armed:
                land()
                return ("warn", 95, 1.0)
            return ("ok", 10, 100.0)
        w.chk["local"].check_disk_usage = disk_check
        if where == "heartbeat":
            beat = w.s._heartbeat.beat

            def beating():
                beat()
                land()
            w.s._heartbeat.beat = beating
        hooks = {1: lambda: armed.append(True)}
        if where == "sleep":
            # At the end of round 2, before the round whose heartbeat
            # is due.
            hooks[2] = land
        if where == "monitor pass":
            # The monitor's own look is paused here (the check holds
            # the claim), so the answer lands as its pass is called.
            note = w.note

            def noting(what):
                note(what)
                if what == "monitor called for local":
                    land()
            w.note = noting
        sweep = w.s._after_tick

        def after_tick():
            w.note("after tick")
            sweep()
        w.s._after_tick = after_tick
        th = w.run(5, on_round=hooks)
        names = w.whats()
        after = (names[names.index("self-update applied") + 1:]
                 if "self-update applied" in names else None)
        return w, th, after

    w, th, after = run("sleep")
    check("14b applied between two rounds: the next round does nothing, "
          "not even the heartbeat that is due",
          not th.is_alive() and after == ["the loop ended"],
          f"loop alive {th.is_alive()}, after it {after}")

    w, th, after = run("heartbeat")
    check("14b applied before the round's disk check: the loop ends, no "
          "disk check and no monitor pass after it",
          not th.is_alive() and after == ["the loop ended"],
          f"loop alive {th.is_alive()}, after it {after}")

    w, th, after = run("monitor pass")
    check("14b applied during the monitor pass: the loop ends without "
          "_after_tick",
          not th.is_alive() and after is not None
          and "after tick" not in after and "the loop ended" in after,
          f"loop alive {th.is_alive()}, after it {after}")

    w, th, after = run("disk check")
    check("14b applied during the disk check: no monitor pass after it",
          not th.is_alive() and after is not None
          and not [x for x in after if x.startswith("monitor")]
          and "the loop ended" in after,
          f"loop alive {th.is_alive()}, after it {after}")
    check("14b …and nothing is pruned beside the swap: the claim the "
          "self-update keeps refuses it",
          after is not None and "prune" not in after
          and "Disk auto cleanup skipped" in w.log.getvalue(),
          f"after it {after}")


# ── 15. a stop during a pass ─────────────────────────────────────────
def stop_during_a_pass():
    w = PassWorld({"local": [WEB]})
    w.d.closed.add("check local")
    took = {}

    def stop():
        t0 = time.monotonic()
        w.s.stop()
        took["stop"] = time.monotonic() - t0
        took["pass"] = w.s._pass.running()
        took["daemon"] = getattr(getattr(w.s, "_worker", None), "daemon",
                                 None)
    th = w.run(5, on_round={2: stop})
    check("15 a stop during a pass comes back without waiting for the "
          "pass",
          took.get("stop") is not None and took["stop"] < 2.0
          and took.get("pass") is not None,
          f"stop took {took.get('stop')}, pass then {took.get('pass')!r}")
    check("15 …and the loop ends at its next look, the pass still "
          "running",
          not th.is_alive() and w.rounds == 2
          and "the loop ended" in w.whats()
          and isinstance(w.pass_at_loop_end, tuple),
          f"rounds {w.rounds}, pass when the loop ended "
          f"{w.pass_at_loop_end!r}")
    check("15 …and the pass's thread is a daemon: the end of the process "
          "does not wait for it either",
          took.get("daemon") is True, f"daemon {took.get('daemon')!r}")


_try("9 a channel that hangs", hanging_channel)
_try("10 an update that is held", held_update)
_try("10b an update outside a pass", update_outside_a_pass)
_try("10c a queued update at the end of a pass", drainer_after_the_pass)
_try("11 a death in the check phase", check_phase)
_try("12 a disk warning beside a pass", disk_cleanup_beside_a_pass)
_try("13 the hold before the round", hold_before_the_round)
_try("14 a self-update applied by the pass", selfupdate_applied)
_try("14b a self-update applied mid-round", selfupdate_applied_mid_round)
_try("15 a stop during a pass", stop_during_a_pass)


failed = [k for k, v in checks.items() if not v]
for k, v in checks.items():
    print(f"  {'✅' if v else '❌'} {k}")
print(f"\n{len(checks) - len(failed)}/{len(checks)} passed")
sys.exit(1 if failed else 0)
