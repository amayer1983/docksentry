#!/usr/bin/env python3
"""The scheduler writes the memory of hosts that just failed.

`hosts.remembered_dead` is one memory for every read: a remote host that
did not answer is not asked again until its cooldown is over, 60 s
doubling up to 15 minutes, and any answer clears it. The chats and the
Web asked it; the scheduler, the one thing that asks every host on its
own, did not. A dead remote host cost the container monitor its 30 s
`ps` timeout on every round — every minute, on the loop's thread — and
the scheduled check its full timeout on every pass, and neither left
anything in the memory for the others.

Driven through the real loop (`Scheduler._run`), the real
`ContainerMonitor` and the real memory in `hosts`. Stood in: the loop's
clock and sleep, the memory's clock (`hosts.time`), and the docker
reads — a backend whose `ps` times out like an unreachable SSH host,
or answers. What is counted is whether the host was asked.

Both directions every time: a host in its cooldown is not asked by the
monitor, and without the cooldown it is; the scheduled check asks it
all the same since F1 (its answer decides the host's updates until the
next cron match) and still leaves a fresh failure in the memory; the
local host is asked whatever happens; a host that answers is
forgotten, so its next failure starts the backoff from the beginning.

Exits non-zero on any failure.
"""
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import types
from datetime import datetime, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "app"))

import container_flags                                       # noqa: E402
import hosts                                                 # noqa: E402
import i18n                                                  # noqa: E402
import monitor                                               # noqa: E402
import notify_retry                                          # noqa: E402
import scheduler                                             # noqa: E402
import weekly_report                                         # noqa: E402

checks = {}
T = i18n.get_translator("en")


def check(label, ok, why=""):
    checks[label] = bool(ok)
    if not ok and why:
        print(f"      → {label}: {why}")


class MemClock:
    """The memory's monotonic clock, moved by hand."""
    t = 10000.0

    @classmethod
    def monotonic(cls):
        return cls.t


hosts.time = types.SimpleNamespace(monotonic=MemClock.monotonic)


def fresh():
    hosts.forget_unreachable()
    MemClock.t = 10000.0


tmp = tempfile.mkdtemp()


def _config(**kw):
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


TIMEOUT = subprocess.TimeoutExpired(
    ["docker", "-H", "ssh://nas", "ps"], 30)


class Backend:
    """`ps`/`inspect` for one host. `dead` → the listing times out;
    `rc` → it exits non-zero with `stderr`; else one running container."""

    def __init__(self, dead=False, rc=0, stderr="", inspect_rc=0):
        self.dead, self.rc, self.stderr = dead, rc, stderr
        self.inspect_rc = inspect_rc
        self.ps_calls = 0

    def ps(self, all=True, fmt="", timeout=None):
        self.ps_calls += 1
        if self.dead:
            raise TIMEOUT
        if self.rc:
            return types.SimpleNamespace(returncode=self.rc, stdout="",
                                         stderr=self.stderr)
        return types.SimpleNamespace(returncode=0, stdout="web\n", stderr="")

    def inspect(self, names, timeout=None):
        return types.SimpleNamespace(
            returncode=self.inspect_rc, stderr="", stdout=json.dumps([{
                "Name": "/web", "RestartCount": 0, "Config": {"Labels": {}},
                "State": {"Status": "running", "ExitCode": 0,
                          "OOMKilled": False, "StartedAt": ""}}]))


class Checker:
    def __init__(self, backend, fail=None):
        self.backend = backend
        self.fail = fail
        self.checks = 0

    def check_all(self, **k):
        self.checks += 1
        if self.fail is not None:
            raise self.fail
        return []

    def _own_container_name(self):
        return "docksentry"

    def _tail_logs(self, name, lines=10, none_on_error=False):
        return ""

    @staticmethod
    def label_bool(labels, key):
        return None


class Bot:
    def __init__(self):
        self.enabled = False
        self.t = T
        self.update_running = False
        self.told = []
        self.others = []
        self.notifier = None
        bot = self

        class Seam:
            def tell(self, text, skip=(), others=None):
                bot.told.append(text)
                bot.others.append(text if others is None else others)

            def announce(self, text, **k):
                bot.told.append(text)
        self.broadcast = Seam()

    def send_message(self, text, **k):
        return True

    def check_selfupdate_auto(self, defer_check=False):
        return False

    def handle_autoupdates(self, updates, checker):
        return 0


def registry(local_chk, nas_chk):
    local = types.SimpleNamespace(name="local", is_local=True,
                                  endpoint="", checker=local_chk)
    nas = types.SimpleNamespace(name="nas", is_local=False,
                                endpoint="ssh://nas", checker=nas_chk)
    by = {"local": local, "nas": nas}
    return types.SimpleNamespace(
        checkers=lambda: [(local_chk, "local"), (nas_chk, "nas")],
        get=lambda n: by.get(n))


class Clock(datetime):
    base = datetime(2026, 11, 29, 3, 0, 0)
    offset = 0.0

    @classmethod
    def now(cls, tz=None):
        return cls.base + timedelta(seconds=cls.offset)


#: What the last `drive` printed.
LOG = io.StringIO()


def drive(s, passes, between=None):
    """Run the real loop for `passes` rounds, `between(n)` after each."""
    clk = {"t": 1000.0, "n": 0}
    Clock.offset = 0.0

    def fake_sleep(sec):
        clk["t"] += sec
        Clock.offset += sec
        clk["n"] += 1
        if between is not None:
            between(clk["n"])
        if clk["n"] >= passes:
            s.running = False

    # The cron minute's pass runs on a worker thread of its own. The
    # rows here are about what the pass and the monitor leave each other
    # in the memory of dead hosts, in the order the loop had while it ran
    # the pass itself: the pass, then the round's monitor pass. So the
    # loop waits for the pass right after starting it.
    real_tick = s._tick

    def tick(minute):
        got = real_tick(minute)
        worker = getattr(s, "_worker", None)
        if worker is not None:
            worker.join(10)
            if worker.is_alive():
                print("the scheduled pass did not end")
        return got
    s._tick = tick

    saved = (scheduler.time, scheduler.datetime, notify_retry.flush,
             weekly_report.maybe_send_weekly_report)
    scheduler.time = types.SimpleNamespace(
        monotonic=lambda: clk["t"], sleep=fake_sleep, time=lambda: clk["t"])
    scheduler.datetime = Clock
    notify_retry.flush = lambda: (0, 0)
    weekly_report.maybe_send_weekly_report = lambda *a, **k: False
    crashed = None
    LOG.seek(0)
    LOG.truncate()
    try:
        with contextlib.redirect_stdout(LOG):
            s.running = True
            s._run()
            box = getattr(s, "_outbox", None)
            if box is not None:
                box.drain(10)
    except Exception as e:                                  # noqa: BLE001
        crashed = e
        print(f"      → the loop raised: {type(e).__name__}: {e}")
    finally:
        (scheduler.time, scheduler.datetime, notify_retry.flush,
         weekly_report.maybe_send_weekly_report) = saved
        s._tick = real_tick
    return crashed


class QuietMonitor(monitor.ContainerMonitor):
    def _resources_for(self, kind, name):
        return {}


# ── 1. the monitor: a dead remote host is asked once per cooldown ────
fresh()
local_be, nas_be = Backend(), Backend(dead=True)
reg = registry(Checker(local_be), Checker(nas_be))
s = scheduler.Scheduler(_config(monitor_enabled=True), reg.get("local").checker,
                        Bot(), hosts=reg)
saved_mon = monitor.ContainerMonitor
monitor.ContainerMonitor = QuietMonitor
try:
    crashed = drive(s, 4)
finally:
    monitor.ContainerMonitor = saved_mon
check("four monitor rounds ask a dead remote host once, not four times",
      crashed is None and nas_be.ps_calls == 1,
      f"nas ps calls {nas_be.ps_calls}, crashed {crashed!r}")
check("…and the local host every round",
      local_be.ps_calls == 4, f"local ps calls {local_be.ps_calls}")
dead = hosts.remembered_dead(reg.get("nas"))
check("…and the failure is left in the memory the chats read, with the "
      "CLI's words", dead is not None and "timed out" in dead[0],
      f"remembered {dead!r}")
walk = container_flags.check_on_hosts(
    [reg.get("nas")], checker_for=lambda h: h.checker, use_cache=True, t=T)
check("…so a /check right after does not wait on it again",
      reg.get("nas").checker.checks == 0
      and isinstance(walk[0].error, hosts.StillUnreachable),
      f"checks {reg.get('nas').checker.checks}, error {walk[0].error!r}")


# ── 2. the monitor: cooldown over → asked again; an answer clears it ─
def mon(host, backend):
    try:
        m = QuietMonitor(_config(monitor_enabled=True), Checker(backend),
                         Bot(), backend=backend, host_name=host.name,
                         host=host)
    except TypeError as e:
        print(f"      → ContainerMonitor(host=…): {e}")
        return None
    return m


def tick(m):
    if m is None:
        return None
    with contextlib.redirect_stdout(io.StringIO()):
        return m.tick()


fresh()
nas = reg.get("nas")
be = Backend(dead=True)
m = mon(nas, be)
tick(m)
tick(m)
asked_in_cooldown = be.ps_calls
MemClock.t += 61
tick(m)
check("a monitor asks its remote host again once the cooldown is over",
      m is not None and asked_in_cooldown == 1 and be.ps_calls == 2,
      f"ps calls {asked_in_cooldown} then {be.ps_calls}")
left = hosts.unreachable_for("nas")[0]
check("…and a second failure doubles the wait",
      110 < left <= 120, f"cooldown {left:.0f}s")
MemClock.t += 121
be.dead = False
tick(m)
check("…and a host that answers is forgotten",
      hosts.remembered_dead(nas) is None, f"{hosts.remembered_dead(nas)!r}")
before = be.ps_calls
tick(m)
check("…and asked on the next round again", be.ps_calls == before + 1,
      f"ps calls {before} → {be.ps_calls}")
be.dead = True
tick(m)
left = hosts.unreachable_for("nas")[0]
check("…and its next failure starts the backoff from the beginning",
      50 < left <= 60, f"cooldown {left:.0f}s")

fresh()
be = Backend(rc=1, stderr="error during connect: ssh: Connection refused")
m = mon(nas, be)
tick(m)
dead = hosts.remembered_dead(nas)
check("a listing that exits non-zero is remembered with its own words",
      dead is not None and "Connection refused" in dead[0], f"{dead!r}")

fresh()
be = Backend(inspect_rc=1)
m = mon(nas, be)
tick(m)
check("an inspect that fails after the listing worked is not held against "
      "the host", m is not None and hosts.remembered_dead(nas) is None,
      f"{hosts.remembered_dead(nas)!r}")

fresh()
local = reg.get("local")
be = Backend(dead=True)
m = mon(local, be)
tick(m)
tick(m)
check("the local host is asked every round, even when it times out",
      m is not None and be.ps_calls == 2, f"ps calls {be.ps_calls}")

# ── 3. the scheduled check ───────────────────────────────────────────
fresh()
nas_chk = Checker(Backend(), fail=TIMEOUT)
local_chk = Checker(Backend())
reg = registry(local_chk, nas_chk)
bot = Bot()
s = scheduler.Scheduler(_config(cron_schedule="* * * * *"), local_chk, bot,
                        hosts=reg)
crashed = drive(s, 3)
# Rounds at 03:00:00, 03:00:30 (same minute, no check) and 03:01:00.
# Since F1 the pass asks a host in its cooldown all the same: its answer
# decides the host's updates until the next cron match (A86).
check("a remote host that timed out in the scheduled check is asked again "
      "by the next pass, in its cooldown too",
      crashed is None and nas_chk.checks == 2,
      f"nas checks {nas_chk.checks}, crashed {crashed!r}")
check("…while the local host is checked on every pass",
      local_chk.checks == 2, f"local checks {local_chk.checks}")
check("…and the outage is reported once",
      len([x for x in bot.told if "nas" in x]) == 1, f"told {bot.told!r}")
check("…and left in the memory for the chats",
      hosts.remembered_dead(reg.get("nas")) is not None, "not remembered")

fresh()
nas_chk = Checker(Backend())
reg = registry(Checker(Backend()), nas_chk)
s = scheduler.Scheduler(_config(cron_schedule="* * * * *"),
                        reg.get("local").checker, Bot(), hosts=reg)
crashed = drive(s, 3)
check("without a cooldown the remote host is checked on every pass",
      crashed is None and nas_chk.checks == 2, f"nas checks {nas_chk.checks}")

# Found dead by a chat a moment ago, answering again at cron time: the
# pass asks it (F1). Until F1 it did not, and reported a host that
# answers as down (A86, measured on 0af5304).
fresh()
hosts.mark_unreachable("nas", str(TIMEOUT))
nas_chk = Checker(Backend())
reg = registry(Checker(Backend()), nas_chk)
bot = Bot()
s = scheduler.Scheduler(_config(cron_schedule="* * * * *"),
                        reg.get("local").checker, bot, hosts=reg)
crashed = drive(s, 1)
check("a host a chat just found dead is asked by the scheduled pass",
      crashed is None and nas_chk.checks == 1, f"nas checks {nas_chk.checks}")
check("…and, answering, is not reported as down",
      not any("nas" in x for x in bot.told), f"told {bot.told!r}")
check("…and is forgotten for the chats too",
      hosts.remembered_dead(reg.get("nas")) is None,
      f"{hosts.remembered_dead(reg.get('nas'))!r}")

# The same, still dead: a fresh failure, reported with its own words.
fresh()
hosts.mark_unreachable("nas", "earlier words")
nas_chk = Checker(Backend(), fail=TIMEOUT)
reg = registry(Checker(Backend()), nas_chk)
bot = Bot()
s = scheduler.Scheduler(_config(cron_schedule="* * * * *"),
                        reg.get("local").checker, bot, hosts=reg)
crashed = drive(s, 1)
import errfmt                                               # noqa: E402
check("a host still dead at cron time is asked and reported with this "
      "try's words", crashed is None and nas_chk.checks == 1
      and bot.others == [T("host_check_failed", host="nas",
                           error=errfmt.human(str(TIMEOUT), T))],
      f"checks {nas_chk.checks}, others {bot.others!r}")
check("…and so does the log line",
      "Scheduled check error on nas" in LOG.getvalue()
      and "earlier words" not in LOG.getvalue()
      and "not asked again" not in LOG.getvalue(),
      f"log {LOG.getvalue()!r}")


# An answer in the pass clears the backoff.
fresh()
hosts.mark_unreachable("nas", "x")
hosts.mark_unreachable("nas", "x")          # two failures: 120 s next
MemClock.t += 1000                          # over
nas_chk = Checker(Backend())
reg = registry(Checker(Backend()), nas_chk)
s = scheduler.Scheduler(_config(cron_schedule="* * * * *"),
                        reg.get("local").checker, Bot(), hosts=reg)
crashed = drive(s, 1)
hosts.mark_unreachable("nas", "x")
left = hosts.unreachable_for("nas")[0]
check("a host that answered the scheduled check starts its next backoff "
      "from the beginning", crashed is None and nas_chk.checks == 1
      and 50 < left <= 60, f"checks {nas_chk.checks}, cooldown {left:.0f}s")

# A check that failed for another reason: the daemon answered.
fresh()
nas_chk = Checker(Backend(), fail=RuntimeError("manifest unknown"))
reg = registry(Checker(Backend()), nas_chk)
s = scheduler.Scheduler(_config(cron_schedule="* * * * *"),
                        reg.get("local").checker, Bot(), hosts=reg)
crashed = drive(s, 3)
check("a check that failed on an answering daemon is not held against the "
      "host", crashed is None and nas_chk.checks == 2
      and hosts.remembered_dead(reg.get("nas")) is None,
      f"checks {nas_chk.checks}")

# Single host: no registry, no memory, the exception as before.
fresh()
solo = Checker(Backend(), fail=TIMEOUT)
bot = Bot()
s = scheduler.Scheduler(_config(cron_schedule="* * * * *"), solo, bot)
crashed = drive(s, 3)
check("a single-host install is checked on every pass, whatever it raised",
      crashed is None and solo.checks == 2, f"checks {solo.checks}")

failed = [k for k, v in checks.items() if not v]
for k, v in checks.items():
    print(f"  {'✅' if v else '❌'} {k}")
print(f"\n{len(checks) - len(failed)}/{len(checks)} passed")
sys.exit(1 if failed else 0)
