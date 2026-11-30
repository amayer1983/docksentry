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


def drive(s, passes):
    """Run `s._run` on a thread of its own for `passes` rounds.

    Returns (reached, thread): whether the loop got to its last sleep
    within PATIENCE, and its thread (still running if it did not)."""
    clk = {"t": 1000.0, "n": 0}
    done = threading.Event()
    Clock.offset = 0.0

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
    settle(s, ch, th)
check("the scheduled pass goes on while the host-down message hangs",
      reached, "the loop waited for the channel")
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
    reached, th = drive(s, 3)
    settle(s, ch, th)
told = [g for g in ch.got if g[0] == "tell"]
back_line = T("host_check_recovered", host="nas")
check("the next pass goes on while the host-back message hangs too",
      reached and FlakyChecker.calls == 2,
      f"reached {reached}, checks {FlakyChecker.calls}")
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

failed = [k for k, v in checks.items() if not v]
for k, v in checks.items():
    print(f"  {'✅' if v else '❌'} {k}")
print(f"\n{len(checks) - len(failed)}/{len(checks)} passed")
sys.exit(1 if failed else 0)
