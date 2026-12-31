#!/usr/bin/env python3
"""Container state monitoring (#2, @NotRetarded).

Transition detection between snapshots plus the guard rails that keep the
feature from becoming a spam cannon:

- health is debounced: a one-pass flap is silent; a still-unhealthy
  container on the next pass fires once; recovery fires once (only if the
  unhealthy was confirmed)
- zero exits are silent (one-shot jobs end normally all day long)
- non-zero exits and OOM kills notify, with code
- RestartCount increase while "running" = crashed + auto-restarted
- vanished containers are NOT events (removal is deliberate)
- first tick is a silent baseline
- whole tick skipped (and baseline dropped) while updates run
- per-(container, kind) cooldown suppresses flapping
- docksentry.monitor=false label opts a container out

Pure logic — docker reads are stubbed. Exits non-zero on any failure.
"""
import sys, os, types

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))
from monitor import ContainerMonitor
from update_checker import UpdateChecker


def c(status="running", health="", code=0, oom=False, restarts=0, labels=None,
      started_at=""):
    return {"status": status, "health": health, "exit_code": code,
            "oom": oom, "restarts": restarts, "labels": labels or {},
            "started_at": started_at}


def make_monitor(update_running=False, exclude=None):
    m = ContainerMonitor.__new__(ContainerMonitor)
    m.config = types.SimpleNamespace(monitor_enabled=True,
                                     exclude_containers=exclude or [])
    m.checker = types.SimpleNamespace(
        label_bool=UpdateChecker.label_bool,
        _own_container_name=lambda: "docksentry",
        _tail_logs=lambda name, lines=10: "",
    )
    # The death alerts read the tail through this; the stand-in hands back
    # whatever `_tail_logs` is currently set to, as a tail that is cut at the death (`bounded` True).
    m.checker._tail_logs_before_death = (
        lambda name, lines=10, none_on_error=False:
        (m.checker._tail_logs(name, lines=lines), True))
    m._memory_snapshot = lambda top=3: ""
    m.bot = types.SimpleNamespace(
        update_running=update_running,
        t=lambda key, **kw: key,
        send_message=lambda msg, **kw: m.sent.append(msg),
        notifier=None,
    )
    m.sent = []
    m._prev = None
    m._last_sent = {}
    m._alert_streak = {}
    m._health_pending = {}
    m._alerted_unhealthy = set()
    return m


def kinds(events):
    return [(k, n) for k, n, _ in events]


def _mem_checks(checks):
    """The 'who did this to me?' diagnostics (#2, @NotRetarded).

    A container squeezed out by a neighbour frequently dies WITHOUT the
    kernel OOM-killing it, so attaching the memory snapshot to OOM alone
    meant the one alert that could point at the neighbour stayed silent in
    the commonest case. Host memory comes first because it answers the
    prior question: was the machine under pressure at all? Without it a
    top-consumers list invites blaming whoever is largest even when there
    were gigabytes free.
    """
    # Asserted by CALLING it, not by reading the source of _notify. The
    # earlier version scraped `_notify` for the nearest `if kind in …`,
    # which stopped pointing at the resource gate once the gathering moved
    # into _resources_for — from then on it was reading the log-tail
    # condition, which happens to name the same three kinds and so kept
    # passing for the wrong reason. It only came apart when a fourth
    # `if kind in` was added for the healthcheck output. A behavioural
    # check cannot drift like that.
    import types as _t
    probe = ContainerMonitor.__new__(ContainerMonitor)
    probe.watcher = None
    probe._host_memory = lambda: "9.0/16.0 GB"
    probe._event_snapshot = lambda: {"mem": "hog 9GiB", "cpu": "hog 190%"}
    for kind in ("oom", "crash_restart", "exited"):
        checks[f"memory diagnostics attach to {kind}"] = bool(
            probe._resources_for(kind, "x").get("mem"))
    checks["a recovery message stays clean"] = (
        probe._resources_for("recovered", "x") == {})
    # Host memory is read from /proc/meminfo, which inside a container
    # still reports the HOST's figures — that's the point.
    import types as _t
    local = ContainerMonitor.__new__(ContainerMonitor)
    local.backend = _t.SimpleNamespace(name="local")
    out = local._host_memory()
    checks["host memory reads as a human string"] = (out == "" or "GB" in out)
    checks["host memory carries no translatable words"] = not any(
        w in out for w in ("used", "total", "free"))
    # A monitor bound to a remote endpoint must stay silent: /proc/meminfo
    # describes THIS box, and printing it under a remote container's name
    # sends the reader hunting on the wrong machine.
    remote = ContainerMonitor.__new__(ContainerMonitor)
    remote.backend = _t.SimpleNamespace(name="nas", endpoint="ssh://nas")
    checks["remote monitor reports no host memory"] = remote._host_memory() == ""

    # ── CPU: the other way a container dies looking like an OOM ──
    # Measured 2026-08-01: same container, same shutdown handler, same
    # `docker stop -t 5`. On a full core it exited 0; starved to 0.5% of a
    # core it missed its SIGTERM window and was SIGKILLed — exit 137,
    # OOMKilled false, byte-identical to a kernel OOM kill. An alert that
    # reports only memory points at the wrong resource (#2, @NotRetarded,
    # who saw CPU spikes and no memory pressure).
    class _R:
        returncode = 0
        stdout = ("hog|900MiB / 8GiB|198.40%\n"
                  "db|2GiB / 8GiB|3.10%\n"
                  "idle|10MiB / 8GiB|0.00%")

    cpu = ContainerMonitor.__new__(ContainerMonitor)
    cpu.backend = _t.SimpleNamespace(name="local", stats=lambda **kw: _R())
    cpu._snap_cache = None
    checks["cpu line names the hog"] = cpu._cpu_snapshot() == "hog 198%"
    checks["memory ranking survives the cpu column"] = (
        cpu._memory_snapshot() == "db 2GiB · hog 900MiB · idle 10MiB")
    checks["one stats call feeds both readings"] = len(cpu._stats_rows()) == 3

    class _Idle:
        returncode = 0
        stdout = "a|1GiB / 8GiB|2.00%\nb|2GiB / 8GiB|1.00%"

    quiet = ContainerMonitor.__new__(ContainerMonitor)
    quiet.backend = _t.SimpleNamespace(name="local", stats=lambda **kw: _Idle())
    quiet._snap_cache = None
    # Contention is the whole point; a CPU line on an idle host would bury
    # the signal it exists to carry.
    checks["idle host gets no cpu line"] = quiet._cpu_snapshot() == ""

    # A host that loses twenty containers at once produces twenty events in
    # one tick, and the snapshot costs ~2s each. Serialised, that delays the
    # very alerts it decorates — so all events in a sweep share one picture.
    calls = []

    class _Stats:
        returncode = 0
        # Three columns since the snapshot reads CPU from the same call.
        stdout = "a|100MiB / 1GiB|4.00%\nb|50MiB / 1GiB|1.00%"

    burst = ContainerMonitor.__new__(ContainerMonitor)
    burst.backend = _t.SimpleNamespace(
        name="local",
        stats=lambda **kw: (calls.append(1), _Stats())[1])
    burst._snap_cache = None
    first = burst._memory_snapshot()
    burst._memory_snapshot(); burst._memory_snapshot()
    checks["a burst of events shares one stats call"] = len(calls) == 1
    checks["cached snapshot still renders"] = "a 100MiB" in first
    # A new tick must measure afresh, not reprint a stale picture.
    burst._snap_cache = None
    burst._memory_snapshot()
    checks["next tick measures afresh"] = len(calls) == 2


def _exit_code_checks(checks):
    """The crash-restart exit code must come from the event stream.

    inspect reports 0 for a container the restart policy already brought
    back, so the number that is supposed to tell "it crashed on its own"
    from "that was my docker stop" was always 0 (#2, @famewolf).
    """
    import types as _t
    mon = ContainerMonitor.__new__(ContainerMonitor)
    mon.watcher = _t.SimpleNamespace(exit_code=lambda n: 137 if n == "app" else None)
    ev = mon._with_real_exit_code(("crash_restart", "app", {"count": 1, "code": 0}))
    checks["crash_restart takes the stream's exit code"] = ev[2]["code"] == 137
    # Unknown to the stream: leave the old value rather than invent one.
    ev2 = mon._with_real_exit_code(("crash_restart", "other", {"count": 1, "code": 5}))
    checks["unknown container keeps its old code"] = ev2[2]["code"] == 5
    # Other kinds read the code straight off the dead container, which IS
    # correct there — only crash_restart has the running-again problem.
    ev3 = mon._with_real_exit_code(("exited", "app", {"code": 3}))
    checks["exited is left alone"] = ev3[2]["code"] == 3
    mon2 = ContainerMonitor.__new__(ContainerMonitor)
    detail4 = {"code": 9}
    ev4 = mon2._with_real_exit_code(("crash_restart", "app", detail4))
    checks["no watcher, no change"] = ev4[2]["code"] == 9
    # With NO watcher nothing writes to the dict at all, so asserting it
    # is unchanged proved nothing — the copy at the top of the function
    # could be deleted and this still passed. The write only happens on
    # the watcher path, so that is where the question belongs.
    mon3 = ContainerMonitor.__new__(ContainerMonitor)
    mon3.watcher = types.SimpleNamespace(exit_code=lambda _n: 137)
    detail5 = {"code": 0}
    ev5 = mon3._with_real_exit_code(("crash_restart", "app", detail5))
    checks["the watcher's real exit code reaches the event"] = (
        ev5[2]["code"] == 137)
    checks["the detail dict is not mutated in place"] = (
        detail5 == {"code": 0} and ev5[2] is not detail5)


def _multi_host_checks(checks):
    """Alerts must name the host — and name it the way the rest of the
    project already does.

    Measured on a live two-host install before this existed: a Podman
    container died with exit 42 and nothing was reported, while the same
    instance logged "Managing 2 hosts". Update checking had been multi-host
    since v1.62.0; the crash monitor never was (#7).
    """
    import types as _t
    for host, want in (("", "nginx"), ("local", "nginx"), ("nas", "nas/nginx")):
        m = ContainerMonitor.__new__(ContainerMonitor)
        m.host_name = host
        checks[f"label on host {host!r}"] = m._label("nginx") == want
    # The prefix must come from container_store, not a second copy of the
    # rule — that is how one container ends up with two names depending on
    # which subsystem is speaking.
    from container_store import host_key
    m = ContainerMonitor.__new__(ContainerMonitor)
    m.host_name = "nas"
    checks["labelling follows container_store"] = (
        m._label("x") == host_key("nas", "x"))
    # Each host keeps its own baseline: a shared one would read the other
    # host's containers as vanished on every sweep.
    a = ContainerMonitor.__new__(ContainerMonitor)
    b = ContainerMonitor.__new__(ContainerMonitor)
    a._prev, b._prev = {"x": {}}, None
    # Reading `b._prev` back was reading the line above. The risk is a
    # baseline living on the CLASS, which every monitor would then
    # share — that is what this asserts.
    checks["baselines are per monitor"] = (
        b._prev is None and getattr(ContainerMonitor, "_prev", None) is None)


def _per_host_checks(checks):
    """An update on host A pauses A's monitor, not B's (the monitors are
    one per host). The bot here has a real engine-side lock behind it:
    `update_running` is the whole-lock look, `engine.host_busy` the
    per-host one, as on the real engine."""
    import update_engine as ue

    class Engine:
        def __init__(self):
            self._update_lock = ue.HostLocks()

        def host_busy(self, name):
            return ue._host_busy(self, name)

        @property
        def update_running(self):
            return self._update_lock.locked()

    def wire(m, engine):
        # update_running follows the engine, as the real bot's property
        class Bot(types.SimpleNamespace):
            @property
            def update_running(self):
                return engine.update_running
        b = Bot(t=m.bot.t, send_message=m.bot.send_message, notifier=None,
                engine=engine)
        m.bot = b
        return m

    def flip(m, health):
        m.snapshot = lambda: {"a": c(health=health)}

    # claim on nas only: local's monitor goes on, nas's pauses
    eng = Engine()
    loc = wire(make_monitor(), eng)
    loc.host_name = ""
    nas = wire(make_monitor(), eng)
    nas.host_name = "nas"
    for m in (loc, nas):
        flip(m, "healthy")
        m.tick()
    checks["per host: both have a baseline"] = (
        loc._prev is not None and nas._prev is not None)
    ok = eng._update_lock.try_hosts({"nas"})
    flip(loc, "unhealthy")
    flip(nas, "unhealthy")
    loc.tick()
    got = kinds(loc.tick())
    checks["per host: the claim was taken"] = ok
    checks["per host: the other host's monitor reports an unhealthy "
           "container while nas updates"] = got == [("unhealthy", "a")]
    checks["per host: the other host's baseline is kept"] = (
        loc._prev is not None)
    checks["per host: the updating host reports nothing"] = (
        nas.tick() == [] and nas.tick() == [])
    checks["per host: the updating host drops its baseline, pending "
           "flips and alerted set"] = (
        nas._prev is None and nas._health_pending == {}
        and nas._alerted_unhealthy == set())
    eng._update_lock.release_hosts({"nas"})
    checks["per host: after the update the host starts from a fresh "
           "baseline (silent)"] = nas.tick() == [] and nas._prev is not None

    # the other way round: claim on local pauses local, not nas
    eng = Engine()
    loc = wire(make_monitor(), eng)
    loc.host_name = ""
    nas = wire(make_monitor(), eng)
    nas.host_name = "nas"
    for m in (loc, nas):
        flip(m, "healthy")
        m.tick()
    eng._update_lock.try_hosts({"local"})
    for m in (loc, nas):
        flip(m, "unhealthy")
        m.tick()
    checks["per host: a claim on local pauses local (baseline dropped)"] = (
        loc.tick() == [] and loc._prev is None)
    checks["per host: a claim on local leaves nas reporting"] = (
        kinds(nas.tick()) == [("unhealthy", "a")])

    # the claim comes while the monitor is looking: what the look saw may
    # be the update's own stop
    for keeps, which in ((False, "a tapped update"),
                         (True, "the scheduled pass")):
        eng = Engine()
        m = wire(make_monitor(), eng)
        m.host_name = ""
        m._keep_baseline = lambda: keeps
        up = {"web": c(), "db": c()}
        m.snapshot = lambda: dict(up)
        m.tick()

        def look():
            eng._update_lock.try_hosts({"local"})
            return {"web": c(status="exited", code=137),
                    "db": c(status="exited", code=1)}
        m.snapshot = look
        checks[f"claim during the look, {which}: the update's stop is not "
               "reported"] = m.tick() == [] and eng.host_busy("")
        m.snapshot = lambda: {"web": c(), "db": c(status="exited", code=1)}
        checks[f"claim during the look, {which}: quiet while it holds"] = (
            m.tick() == [])
        eng._update_lock.release_hosts({"local"})
        checks[f"claim during the look, {which}: what had really died is "
               "reported after it"] = kinds(m.tick()) == [("exited", "db")]
        checks[f"claim during the look, {which}: …once"] = m.tick() == []

    # a claim on everything pauses both
    eng = Engine()
    loc = wire(make_monitor(), eng)
    loc.host_name = "local"
    nas = wire(make_monitor(), eng)
    nas.host_name = "nas"
    for m in (loc, nas):
        flip(m, "healthy")
        m.tick()
    eng._update_lock.acquire()
    for m in (loc, nas):
        flip(m, "unhealthy")
    checks["per host: a claim on everything pauses both monitors"] = (
        loc.tick() == [] and nas.tick() == [] and loc._prev is None
        and nas._prev is None)
    eng._update_lock.release()

    # no engine behind the bot: the old global look
    # (a first tick is silent either way, so the row takes a baseline
    # first and asks whether the pause dropped it)
    m = make_monitor()
    m.host_name = "nas"
    m.snapshot = lambda: {"a": c()}
    m.tick()
    m.bot.update_running = True
    quiet_tick = m.tick()
    checks["per host: without an engine any running update pauses"] = (
        quiet_tick == [] and m._prev is None)
    m.bot.update_running = False
    m.tick()
    checks["per host: …and without the update it has a baseline again"] = (
        m._prev is not None)


def last(seq, what="message"):
    """`seq[-1]`, or "" plus a line saying the list was empty.

    Indexing a list the code under test was meant to fill turns a check
    into an IndexError, and a procedure that raises prints no verdict:
    every check after it never runs, `verify.py` reports "FAIL … 0
    checks" and the mutation ratchet scores the entry [unrunnable], far
    from the cause. Measured on a hosted runner,
    16.11.2026, where this file died at `m7.sent[-1]` and said nothing
    about the alert that never came.
    """
    if not seq:
        print(f"      → no {what} was sent at all")
        return ""
    return seq[-1]


def _delay_checks(checks):
    """HEALTH_ALERT_DELAY: a container has to stay unhealthy for that many
    minutes before the one alert. Driven through `tick` on a clock the test
    turns itself, one pass a minute."""
    import monitor as _mon

    real_time = _mon.time
    clock = [0.0]
    _mon.time = types.SimpleNamespace(monotonic=lambda: clock[0])

    def build(delay, **bot):
        m = make_monitor()
        m.config.health_alert_delay = delay
        for k, v in bot.items():
            setattr(m.bot, k, v)
        return m

    def at(m, minute, health, status="running"):
        clock[0] = 1000.0 + minute * 60
        m.snapshot = lambda: {"a": c(status=status, health=health)}
        return kinds(m.tick())

    def run(m, rows):
        """{minute: events} for the passes that said something."""
        said = {}
        for minute, health in rows:
            got = at(m, minute, health)
            if got:
                said[minute] = got
        return said

    alert = [("unhealthy", "a")]
    recovered = [("recovered", "a")]
    try:
        # healthy at minute 0, unhealthy from minute 1 on
        short = [(0, "healthy")] + [(n, "unhealthy") for n in (1, 2, 3)] \
            + [(n, "healthy") for n in (4, 5, 6, 7, 8)]
        got = run(build(5), short)
        checks["delay 5: unhealthy for 3 minutes, then healthy: nothing, "
               "neither alert nor recovery"] = got == {}
        long = [(0, "healthy")] + [(n, "unhealthy") for n in range(1, 10)] \
            + [(10, "healthy")]
        got = run(build(5), long)
        checks["delay 5: still unhealthy: one alert, at the first pass five "
               "minutes after the first unhealthy look, and the recovery"] = (
            got == {6: alert, 10: recovered})
        got = run(build(0), long)
        checks["delay 0: the alert comes at the next pass, as before"] = (
            got == {2: alert, 10: recovered})
        m = build(0)
        at(m, 0, "healthy")
        at(m, 1, "unhealthy")
        checks["delay 0: the next pass, however soon it is"] = (
            at(m, 1.01, "unhealthy") == alert)
        m = make_monitor()                      # no such setting at all
        at(m, 0, "healthy")
        at(m, 1, "unhealthy")
        checks["a config without the setting behaves like 0"] = (
            at(m, 2, "unhealthy") == alert)

        for other in ("healthy", "starting"):
            got = run(build(5), [(0, "healthy")]
                      + [(n, "unhealthy") for n in (1, 2, 3, 4)]
                      + [(5, other)]
                      + [(n, "unhealthy") for n in range(6, 13)])
            checks[f"delay 5: a break ({other}) starts the count again"] = (
                got == {11: alert})
        # one look that finds it not running (a pause by a backup job, a
        # stop and start) must not lose the alert: its health reads as
        # "was unhealthy already" at the next look
        for gone in ("paused", "exited"):
            m = build(5)
            at(m, 0, "healthy")
            at(m, 1, "unhealthy")
            at(m, 2, "unhealthy")
            at(m, 3, "unhealthy", status=gone)
            got = run(m, [(n, "unhealthy") for n in range(4, 15)])
            checks[f"delay 5: {gone} for one look while pending: the count "
                   f"starts again and the alert comes"] = got == {9: alert}
        m = build(5)
        run(m, [(0, "healthy"), (1, "unhealthy")])
        at(m, 2, "unhealthy", status="paused")
        run(m, [(3, "healthy")])
        got = run(m, [(n, "unhealthy") for n in range(4, 12)])
        checks["delay 5: paused, then healthy: a later stretch is a new "
               "one"] = got == {9: alert}
        m = build(5)
        run(m, [(0, "healthy"), (1, "unhealthy")])
        at(m, 2, "", status="exited")
        run(m, [(3, "starting")])
        m.config.health_alert_delay = 0
        got = run(m, [(n, "unhealthy") for n in range(4, 8)])
        checks["delay 5: stopped, then starting: the old stretch is gone, "
               "a new flip is not alerted at its first look"] = got == {5: alert}
        m = build(0)
        run(m, [(0, "healthy"), (1, "unhealthy")])
        at(m, 2, "unhealthy", status="paused")
        got = run(m, [(n, "unhealthy") for n in range(3, 12)])
        checks["delay 0: paused while pending stays silent, as before"] = (
            got == {})
        # times nobody looked: monitoring switched off, and maintenance
        # (the scheduler skips the tick and says so)
        for how in ("switched off", "maintenance"):
            m = build(5)
            run(m, [(0, "healthy"), (1, "unhealthy")])
            if how == "switched off":
                m.config.monitor_enabled = False
                run(m, [(n, "healthy") for n in range(2, 60)])
                m.config.monitor_enabled = True
            else:
                restart = getattr(m, "restart_health_wait", lambda: None)
                restart()
            got = run(m, [(n, "unhealthy") for n in range(60, 70)])
            checks[f"delay 5: after {how} the count starts at the first "
                   f"look"] = got == {65: alert}

        # the setting is read at every pass
        m = build(30)
        run(m, [(0, "healthy"), (1, "unhealthy"), (2, "unhealthy")])
        m.config.health_alert_delay = 2
        checks["delay lowered while pending: counts from the first look"] = (
            at(m, 3, "unhealthy") == alert)
        m = build(0)
        at(m, 0, "healthy")
        at(m, 1, "unhealthy")
        m.config.health_alert_delay = 5
        got = run(m, [(n, "unhealthy") for n in range(2, 9)])
        checks["delay raised while pending: the wait applies"] = got == {6: alert}

        # an update pause drops the baseline; the count starts again
        def paused(m, minutes):
            m.bot.update_running = True
            for n in minutes:
                at(m, n, "unhealthy")
            m.bot.update_running = False

        m = build(5)
        run(m, [(0, "healthy"), (1, "unhealthy")])
        paused(m, (2,))
        at(m, 3, "unhealthy", status="paused")
        got = run(m, [(n, "unhealthy") for n in range(4, 15)])
        checks["delay 5: paused at the first look after an update pause: the "
               "alert still comes"] = got == {9: alert}

        m = build(5)
        run(m, [(0, "healthy"), (1, "unhealthy"), (2, "unhealthy")])
        paused(m, (3, 4))
        got = run(m, [(n, "unhealthy") for n in range(5, 15)])
        checks["delay 5: after an update pause the count starts again, and "
               "the alert still comes"] = got == {10: alert}
        m = build(5)
        run(m, [(0, "healthy"), (1, "unhealthy")])
        paused(m, (2,))
        run(m, [(3, "healthy")])
        got = run(m, [(n, "unhealthy") for n in range(4, 12)])
        checks["delay 5: healthy at the new baseline, a later stretch is a "
               "new one"] = got == {9: alert}
        m = build(5)
        run(m, [(0, "healthy"), (1, "unhealthy")])
        paused(m, (2,))
        run(m, [(3, "starting")])
        got = run(m, [(n, "unhealthy") for n in (4, 5)])
        checks["delay 5: not unhealthy at the new baseline: nothing held "
               "over from before"] = got == {}
        m = build(0)
        run(m, [(0, "healthy"), (1, "unhealthy")])
        paused(m, (2,))
        got = run(m, [(n, "unhealthy") for n in range(3, 12)])
        checks["delay 0: an update pause forgets the flip, as before"] = got == {}
        m = build(5)
        run(m, [(0, "healthy")] + [(n, "unhealthy") for n in range(1, 8)])
        paused(m, (8,))
        got = run(m, [(n, "unhealthy") for n in range(9, 20)])
        checks["delay 5: an alerted stretch is not announced again after a "
               "pause"] = got == {}

        # an update that takes the host while the monitor looks
        m = build(5)
        run(m, [(0, "healthy"), (1, "unhealthy"), (2, "unhealthy")])
        asked = [0]

        class Taken(types.SimpleNamespace):
            @property
            def update_running(self):
                asked[0] += 1
                return asked[0] == 2        # free before the look only
        free = m.bot
        m.bot = Taken(**{k: v for k, v in vars(free).items()
                         if k != "update_running"})
        at(m, 3, "unhealthy")
        m.bot = free
        got = run(m, [(n, "unhealthy") for n in range(4, 15)])
        checks["delay 5: an update that began during the look starts the "
               "count again too"] = asked[0] == 2 and got == {9: alert}

        # the scheduled pass keeps the baseline; the wait still starts again
        m = build(5)
        m._keep_baseline = lambda: True
        run(m, [(0, "healthy"), (1, "unhealthy"), (2, "unhealthy")])
        paused(m, (3, 30))
        got = run(m, [(n, "unhealthy") for n in range(31, 40)])
        checks["delay 5: a pause with a kept baseline starts the count "
               "again too"] = got == {36: alert}
        m = build(0)
        m._keep_baseline = lambda: True
        run(m, [(0, "healthy"), (1, "unhealthy")])
        paused(m, (2,))
        checks["delay 0: a kept baseline confirms at the next pass, as "
               "before"] = at(m, 3, "unhealthy") == alert

        # a death is not delayed
        m = build(30)
        at(m, 0, "healthy")
        clock[0] += 60
        m.snapshot = lambda: {"a": c(status="exited", code=1)}
        checks["delay 30: a crash is reported at once"] = (
            kinds(m.tick()) == [("exited", "a")])
    finally:
        _mon.time = real_time


def main():
    checks = {}
    _mem_checks(checks)
    _exit_code_checks(checks)
    _multi_host_checks(checks)
    _per_host_checks(checks)
    _delay_checks(checks)
    diff = ContainerMonitor.diff

    # ── health transitions (debounced, #2 @famewolf) ──
    he = ContainerMonitor._health_events
    # diff() itself no longer emits health events — they live in _health_events
    checks["diff has no health events"] = (
        diff({"a": c(health="healthy")}, {"a": c(health="unhealthy")}) == []
        and diff({"a": c(health="unhealthy")}, {"a": c(health="healthy")}) == [])

    # first flip healthy->unhealthy: pending, NO alert
    ev, pend, alrt = he({"a": c(health="healthy")}, {"a": c(health="unhealthy")}, {}, set())
    checks["first unhealthy flip is silent (pending)"] = (
        ev == [] and pend == {"a": "healthy"} and alrt == set())
    # still unhealthy next pass: fire once, remember the pre-unhealthy state
    ev, pend, alrt = he({"a": c(health="unhealthy")}, {"a": c(health="unhealthy")}, pend, alrt)
    checks["confirmed unhealthy fires on next pass"] = (
        ev == [("unhealthy", "a", {"prev": "healthy"})] and alrt == {"a"} and pend == {})
    # already alerted, stays unhealthy: no repeat
    ev, pend, alrt = he({"a": c(health="unhealthy")}, {"a": c(health="unhealthy")}, pend, alrt)
    checks["confirmed unhealthy does not repeat"] = ev == [] and alrt == {"a"}
    # recovery of a confirmed unhealthy fires once and clears
    ev, pend, alrt = he({"a": c(health="unhealthy")}, {"a": c(health="healthy")}, pend, alrt)
    checks["recovery of confirmed fires once"] = (
        kinds(ev) == [("recovered", "a")] and alrt == set())
    # one-pass flap (pending then healthy again) -> ZERO events, no residue
    ev, pend, alrt = he({"a": c(health="healthy")}, {"a": c(health="unhealthy")}, {}, set())
    ev2, pend, alrt = he({"a": c(health="unhealthy")}, {"a": c(health="healthy")}, pend, alrt)
    checks["one-pass flap is fully silent"] = (
        ev == [] and ev2 == [] and pend == {} and alrt == set())
    # no healthcheck -> nothing ever
    ev, pend, alrt = he({"a": c(health="")}, {"a": c(health="")}, {}, set())
    checks["no healthcheck -> no health events"] = ev == [] and pend == {} and alrt == set()

    # ── recovery-by-restart: leaving unhealthy ends the episode (regression) ──
    # (a) confirmed unhealthy recovers via unhealthy->starting: one "recovered",
    #     alerted cleared, and a later unhealthy episode alerts normally again.
    ev, pend, alrt = he({"a": c(health="healthy")}, {"a": c(health="unhealthy")}, {}, set())
    ev, pend, alrt = he({"a": c(health="unhealthy")}, {"a": c(health="unhealthy")}, pend, alrt)
    checks["restart-recovery: confirmed first"] = alrt == {"a"}
    ev, pend, alrt = he({"a": c(health="unhealthy")}, {"a": c(health="starting")}, pend, alrt)
    checks["restart-recovery: ->starting fires recovered once"] = (
        kinds(ev) == [("recovered", "a")] and alrt == set() and pend == {})
    # a fresh episode after restart-recovery alerts again (no stuck flag)
    ev, pend, alrt = he({"a": c(health="starting")}, {"a": c(health="unhealthy")}, pend, alrt)
    ev, pend, alrt = he({"a": c(health="unhealthy")}, {"a": c(health="unhealthy")}, pend, alrt)
    checks["restart-recovery: later episode alerts again"] = (
        kinds(ev) == [("unhealthy", "a")] and alrt == {"a"})

    # (b) unhealthy->starting->healthy fires recovery ONCE, not twice.
    ev, pend, alrt = he({"a": c(health="healthy")}, {"a": c(health="unhealthy")}, {}, set())
    ev, pend, alrt = he({"a": c(health="unhealthy")}, {"a": c(health="unhealthy")}, pend, alrt)
    ev, pend, alrt = he({"a": c(health="unhealthy")}, {"a": c(health="starting")}, pend, alrt)
    r1 = kinds(ev)
    ev, pend, alrt = he({"a": c(health="starting")}, {"a": c(health="healthy")}, pend, alrt)
    r2 = kinds(ev)
    checks["restart-recovery: ->starting->healthy fires once, no double"] = (
        r1 == [("recovered", "a")] and r2 == [] and alrt == set())

    # pending-only blip that leaves unhealthy (never confirmed) stays silent
    ev, pend, alrt = he({"a": c(health="healthy")}, {"a": c(health="unhealthy")}, {}, set())
    ev, pend, alrt = he({"a": c(health="unhealthy")}, {"a": c(health="starting")}, pend, alrt)
    checks["restart-recovery: unconfirmed blip stays silent"] = (
        ev == [] and pend == {} and alrt == set())

    # (c*) prune: an alerted name absent from cur is dropped (no stuck flag)
    ev, pend, alrt = he({"a": c(health="unhealthy")}, {}, {}, {"a"})
    checks["prune: vanished container drops stuck flag"] = pend == {} and alrt == set()

    # ── unhealthy-at-baseline / stopped-container false alert (#2 @famewolf) ──
    # (BUG 1) a RUNNING container unhealthy at both passes but never observed
    # flipping from healthy (empty pending) must NOT alert — it was already
    # unhealthy when the baseline was built.
    ev, pend, alrt = he({"a": c(health="unhealthy")},
                        {"a": c(health="unhealthy")}, {}, set())
    checks["running unhealthy-at-baseline: no spurious alert"] = (
        ev == [] and alrt == set())

    # (BUG 2) a STOPPED container frozen at unhealthy (its health field is a
    # stale value from its last run) must never produce a health event, and
    # must not linger in pending/alerted.
    ev, pend, alrt = he({"a": c(status="exited", health="unhealthy")},
                        {"a": c(status="exited", health="unhealthy")}, {}, set())
    checks["stopped frozen-unhealthy: no event ever"] = (
        ev == [] and pend == {} and alrt == set())
    # even if it somehow arrived carrying flags, they get cleared silently
    ev, pend, alrt = he({"a": c(status="exited", health="unhealthy")},
                        {"a": c(status="exited", health="unhealthy")},
                        {"a": "healthy"}, {"a"})
    checks["stopped frozen-unhealthy: stale flags cleared, no event"] = (
        ev == [] and pend == {} and alrt == set())

    # genuine transition still fires exactly once, with prev="healthy"
    ev, pend, alrt = he({"a": c(health="healthy")},
                        {"a": c(health="unhealthy")}, {}, set())
    checks["genuine flip: pending, silent"] = ev == [] and pend == {"a": "healthy"}
    ev, pend, alrt = he({"a": c(health="unhealthy")},
                        {"a": c(health="unhealthy")}, pend, alrt)
    checks["genuine flip: confirms once with prev=healthy"] = (
        ev == [("unhealthy", "a", {"prev": "healthy"})] and alrt == {"a"})
    ev, pend, alrt = he({"a": c(health="unhealthy")},
                        {"a": c(health="unhealthy")}, pend, alrt)
    checks["genuine flip: does not re-fire"] = ev == []

    # an alerted RUNNING container that STOPS (->exited): no "recovered" event,
    # flag cleared silently (stopping is not recovering; diff() reports the exit)
    ev, pend, alrt = he({"a": c(health="unhealthy")},
                        {"a": c(status="exited", health="unhealthy")}, {}, {"a"})
    checks["alerted then stops: no recovered event, flag cleared"] = (
        ev == [] and alrt == set() and pend == {})

    # invariant sweep: run every health scenario above and assert no emitted
    # unhealthy event ever carries prev == "unhealthy".
    _scenarios = [
        ({"a": c(health="unhealthy")}, {"a": c(health="unhealthy")}, {}, set()),
        ({"a": c(health="healthy")}, {"a": c(health="unhealthy")}, {}, set()),
        ({"a": c(health="unhealthy")}, {"a": c(health="unhealthy")},
         {"a": "healthy"}, set()),
        ({"a": c(status="exited", health="unhealthy")},
         {"a": c(status="exited", health="unhealthy")}, {}, set()),
    ]
    _bad_prev = False
    for _p, _cu, _pe, _al in _scenarios:
        _ev, _, _ = he(_p, _cu, _pe, _al)
        for _k, _n, _d in _ev:
            if _k == "unhealthy" and _d.get("prev") == "unhealthy":
                _bad_prev = True
    checks["no unhealthy event ever has prev=='unhealthy'"] = not _bad_prev

    # through tick(): a container already unhealthy when the baseline is built
    # (and still unhealthy after) never fires — the reproduced #2 bug.
    mbz = make_monitor()
    mbz.snapshot = lambda: {"a": c(health="unhealthy")}
    mbz.tick()                                    # silent baseline, unhealthy
    mbz.snapshot = lambda: {"a": c(health="unhealthy")}
    checks["tick: unhealthy-at-baseline never alerts"] = mbz.tick() == []
    mbz.snapshot = lambda: {"a": c(health="unhealthy")}
    checks["tick: still-unhealthy-at-baseline still silent"] = mbz.tick() == []

    # through tick(): a stopped container frozen at unhealthy never alerts
    msz = make_monitor()
    msz.snapshot = lambda: {"a": c(status="exited", health="unhealthy")}
    msz.tick()                                    # baseline
    msz.snapshot = lambda: {"a": c(status="exited", health="unhealthy")}
    checks["tick: stopped frozen-unhealthy never alerts"] = (
        msz.tick() == [] and "a" not in msz._alerted_unhealthy
        and "a" not in msz._health_pending)

    # ── exits ──
    ev = diff({"a": c()}, {"a": c(status="exited", code=0)})
    checks["zero exit is silent"] = ev == []
    ev = diff({"a": c()}, {"a": c(status="exited", code=137)})
    checks["non-zero exit fires with code"] = ev == [("exited", "a", {"code": 137})]
    ev = diff({"a": c()}, {"a": c(status="exited", code=137, oom=True)})
    checks["oom exit fires as oom"] = kinds(ev) == [("oom", "a")]

    # ── crash + auto-restart ──
    ev = diff({"a": c(restarts=2)}, {"a": c(restarts=3)})
    checks["restart count increase fires"] = (
        kinds(ev) == [("crash_restart", "a")] and ev[0][2]["count"] == 3)
    ev = diff({"a": c(restarts=3)}, {"a": c(restarts=0)})
    checks["count reset (recreate) is silent"] = ev == []

    # crash loop caught mid-backoff (#2, @NotRetarded): the container is almost
    # never sampled "running" — it sits in restart-backoff. Detection must key
    # off the RestartCount climb, not the status.
    # (a) caught as "restarting" (Docker) with the count up -> crash_restart.
    #     This is the previously-MISSED case.
    ev = diff({"a": c(status="restarting", restarts=4)},
              {"a": c(status="restarting", restarts=5)})
    checks["crash loop caught 'restarting' fires crash_restart"] = (
        kinds(ev) == [("crash_restart", "a")] and ev[0][2]["count"] == 5)
    # (b) caught as "exited" (Podman between attempts) with the count up ->
    #     crash_restart, NOT a plain "exited", because the count climbed.
    ev = diff({"a": c(status="exited", restarts=4)},
              {"a": c(status="exited", code=1, restarts=5)})
    checks["crash loop caught 'exited' + count up fires crash_restart"] = (
        kinds(ev) == [("crash_restart", "a")] and ev[0][2]["count"] == 5)
    # ── what the crash-restart alert has to CARRY ──
    # A crash-restart that only says "restart #1" is unreadable next to a
    # shutdown someone did by hand: it names no exit code and no time, so
    # the reader can't tell whether it describes their own action or
    # something that happened on its own. @famewolf spent an exchange on
    # exactly that. The exit code is the DYING run's — by the time we
    # sample, the container is up again and its own code is 0.
    ev = diff({"a": c(restarts=2, code=1)},
              {"a": c(restarts=3, started_at="2026-08-01T16:19:25.123456789Z")})
    detail = ev[0][2]
    checks["crash alert carries the exit code of the run that died"] = (
        detail["code"] == 1)
    # LOCAL time, not the raw UTC Docker hands over. This used to assert
    # "16:19:25" — the UTC time of day, printed unconverted — which is the
    # bug @NotRetarded reported (#2): his 23:29 arrived as 03:29. Computed
    # here rather than hardcoded, or the test would only pass in one
    # timezone. The conversion itself is proven across zones in
    # test_crash_diagnostics; this one guards that the field still carries
    # a real clock at all.
    from datetime import datetime as _dt
    _want = _dt.fromisoformat(
        "2026-08-01T16:19:25+00:00").astimezone().strftime("%H:%M:%S")
    checks["crash alert carries the restart time, in local time"] = (
        detail["when"] == _want)
    checks["crash alert still carries the count"] = detail["count"] == 3
    # Docker not giving us a timestamp must not put junk in the message.
    ev = diff({"a": c(restarts=2, code=1)}, {"a": c(restarts=3)})
    checks["a missing timestamp degrades to empty, not to garbage"] = (
        ev[0][2]["when"] == "")

    # a genuine one-shot non-zero exit with the count UNCHANGED still fires the
    # plain "exited" (not reclassified as a crash loop).
    ev = diff({"a": c(status="running", restarts=2)},
              {"a": c(status="exited", code=1, restarts=2)})
    checks["one-shot exit, count unchanged, fires exited"] = (
        ev == [("exited", "a", {"code": 1})])
    # OOM precedence holds when the count is up: oom, not crash_restart.
    ev = diff({"a": c(restarts=2)},
              {"a": c(status="restarting", code=137, oom=True, restarts=3)})
    checks["oom precedence over crash_restart when count up"] = (
        kinds(ev) == [("oom", "a")])

    # ── population changes ──
    ev = diff({"a": c()}, {})
    checks["vanished container is silent"] = ev == []
    ev = diff({}, {"a": c(status="exited", code=1)})
    checks["new container is baselined silently"] = ev == []

    # ── tick machinery ──
    m = make_monitor()
    m.snapshot = lambda: {"a": c(health="healthy"), "docksentry": c()}
    checks["first tick: silent baseline"] = m.tick() == []
    # exits stay IMMEDIATE; the health flip is only pending on this pass
    m.snapshot = lambda: {"a": c(health="unhealthy"), "docksentry": c(status="exited", code=1)}
    sent = m.tick()
    # Both claims in one, because they are one fact: our own container
    # exited on this pass, and an exit is immediate — so anything but
    # an empty list means we alerted on ourselves. The separate
    # "own container ignored" check ran `all()` over this empty list.
    checks["health flip pending and our own exit ignored: nothing sent"] = (
        sent == [])
    # still unhealthy next pass -> confirmed alert fires now
    m.snapshot = lambda: {"a": c(health="unhealthy")}
    sent = m.tick()
    checks["confirmed unhealthy notifies on next pass"] = kinds(sent) == [("unhealthy", "a")]
    checks["message rendered via i18n key"] = m.sent == ["monitor_unhealthy"]

    # a confirmed unhealthy that recovers fires exactly one recovery
    m.snapshot = lambda: {"a": c(health="healthy")}
    sent = m.tick()
    checks["recovery of confirmed notifies once"] = kinds(sent) == [("recovered", "a")]

    # a one-pass flap through tick() produces ZERO notifications AND ZERO events
    mf = make_monitor()
    mf.snapshot = lambda: {"a": c(health="healthy")}
    mf.tick()                                    # baseline
    mf.snapshot = lambda: {"a": c(health="unhealthy")}
    f1 = mf.tick()                               # pending, silent
    mf.snapshot = lambda: {"a": c(health="healthy")}
    f2 = mf.tick()                               # resolved before confirm
    checks["one-pass flap: zero notifications"] = f1 == [] and f2 == [] and mf.sent == []

    # a confirmed-unhealthy container that VANISHES then reappears can alert
    # again through tick() — the prune must clear its stuck alerted flag.
    mv = make_monitor()
    mv.snapshot = lambda: {"a": c(health="healthy")}
    mv.tick()                                    # baseline
    mv.snapshot = lambda: {"a": c(health="unhealthy")}
    mv.tick()                                    # pending
    mv.snapshot = lambda: {"a": c(health="unhealthy")}
    checks["vanish/reappear: first episode alerts"] = kinds(mv.tick()) == [("unhealthy", "a")]
    mv.snapshot = lambda: {}                      # container removed
    mv.tick()
    checks["vanish/reappear: flag pruned on vanish"] = "a" not in mv._alerted_unhealthy
    mv._last_sent = {}                            # isolate the flag from cooldown
    mv._alert_streak = {}
    mv.snapshot = lambda: {"a": c(health="healthy")}
    mv.tick()                                    # recreated, re-baselined healthy
    mv.snapshot = lambda: {"a": c(health="unhealthy")}
    mv.tick()                                    # pending again
    mv.snapshot = lambda: {"a": c(health="unhealthy")}
    checks["vanish/reappear: second episode alerts again"] = (
        kinds(mv.tick()) == [("unhealthy", "a")])

    # exits / OOM / crash_restart still fire IMMEDIATELY (unchanged)
    mi = make_monitor()
    mi.snapshot = lambda: {"a": c(), "b": c(), "d": c(restarts=1)}
    mi.tick()
    mi.snapshot = lambda: {"a": c(status="exited", code=1),
                           "b": c(status="exited", code=137, oom=True),
                           "d": c(restarts=2)}
    imm = kinds(mi.tick())
    checks["exit fires immediately"] = ("exited", "a") in imm
    checks["oom fires immediately"] = ("oom", "b") in imm
    checks["crash_restart fires immediately"] = ("crash_restart", "d") in imm

    # ── update-lock guard ──
    m2 = make_monitor()
    m2.snapshot = lambda: {"a": c()}
    m2.tick()
    m2.bot.update_running = True
    checks["tick skipped while updating"] = m2.tick() == []
    checks["baseline dropped while updating"] = m2._prev is None
    m2.bot.update_running = False
    m2.snapshot = lambda: {"a": c(status="exited", code=1)}
    checks["post-update tick re-baselines silently"] = m2.tick() == []

    # ── label opt-out (confirmed unhealthy still suppressed) ──
    m3 = make_monitor()
    lab = {"docksentry.monitor": "false"}
    m3.snapshot = lambda: {"a": c(health="healthy", labels=lab)}
    m3.tick()
    m3.snapshot = lambda: {"a": c(health="unhealthy", labels=lab)}
    m3.tick()
    checks["docksentry.monitor=false opts out"] = m3.tick() == []

    # ── exclude list (confirmed unhealthy still suppressed) ──
    m4 = make_monitor(exclude=["a"])
    m4.snapshot = lambda: {"a": c(health="healthy")}
    m4.tick()
    m4.snapshot = lambda: {"a": c(health="unhealthy")}
    m4.tick()
    checks["exclude_containers honored"] = m4.tick() == []

    # ── log tail + OOM memory snapshot in notifications (v1.49.0) ──
    m7 = make_monitor()
    m7.checker._tail_logs = lambda name, lines=10: "boom line 1\nboom line 2"
    m7._memory_snapshot = lambda top=3: "sencho 5.1GiB · unifi 1.9GiB"
    m7.snapshot = lambda: {"a": c()}
    m7.tick()
    m7.snapshot = lambda: {"a": c(status="exited", code=137, oom=True)}
    m7.tick()
    full = last(m7.sent)
    checks["oom msg carries memory snapshot"] = "monitor_top_memory" in full
    checks["oom msg carries log tail"] = "boom line 1" in full
    m7._last_sent = {}
    m7._alert_streak = {}
    m7.snapshot = lambda: {"a": c(health="unhealthy")}
    # confirmed unhealthy (pending flip observed last pass, still unhealthy,
    # running) -> fires
    m7._prev = {"a": c(health="unhealthy")}
    m7._health_pending = {"a": "healthy"}
    m7._alerted_unhealthy = set()
    m7.tick()
    checks["unhealthy msg carries tail, no snapshot"] = (
        "boom line 1" in last(m7.sent) and "monitor_top_memory" not in last(m7.sent))
    # recovery of a confirmed unhealthy -> fires clean
    m7._prev = {"a": c(health="unhealthy")}
    m7._alerted_unhealthy = {"a"}
    m7.snapshot = lambda: {"a": c(health="healthy")}
    m7.tick()
    checks["recovery msg stays clean"] = ("boom" not in last(m7.sent)
                                          and last(m7.sent).startswith("monitor_recovered"))
    # tail failure must never break notify
    m8 = make_monitor()
    def _boom(name, lines=10):
        raise RuntimeError("no logs")
    m8.checker._tail_logs = _boom
    m8.snapshot = lambda: {"a": c()}
    m8.tick()
    m8.snapshot = lambda: {"a": c(status="exited", code=1)}
    checks["tail failure doesn't break notify"] = len(m8.tick()) == 1

    # ── _mem_to_bytes parsing ──
    mb = ContainerMonitor._mem_to_bytes
    checks["mem: GiB"] = mb("1.5GiB") == 1.5 * 1024**3
    checks["mem: MiB"] = mb("412MiB") == 412 * 1024**2
    checks["mem: decimal MB"] = mb("820MB") == 820 * 1000**2
    checks["mem: plain bytes"] = mb("512B") == 512
    checks["mem: garbage -> 0"] = mb("n/a") == 0 and mb("") == 0

    # ── persistent event log (v1.48.1) ──
    import tempfile, json as _json
    d = tempfile.mkdtemp()
    evfile = os.path.join(d, "monitor_events.json")
    m5 = make_monitor()
    m5.config.monitor_events_file = evfile
    m5.snapshot = lambda: {"a": c()}
    m5.tick()
    m5.snapshot = lambda: {"a": c(status="exited", code=137)}
    m5.tick()
    with open(evfile) as f:
        evs = _json.load(f)
    checks["event: persisted to file"] = len(evs) == 1
    checks["event: structure complete"] = (
        evs[0]["kind"] == "exited" and evs[0]["container"] == "a"
        and evs[0]["detail"] == {"code": 137} and bool(evs[0]["timestamp"]))

    # cap: prefill beyond MAX_EVENTS, next record trims
    from container_store import atomic_write_json
    atomic_write_json(evfile, [{"timestamp": "t", "kind": "exited",
                                "container": "x", "detail": {}}] * 250)
    m5._last_sent = {}
    m5._alert_streak = {}
    m5.snapshot = lambda: {"a": c()}
    m5.tick()
    m5.snapshot = lambda: {"a": c(status="exited", code=1)}
    m5.tick()
    with open(evfile) as f:
        evs = _json.load(f)
    checks["event: capped at MAX_EVENTS"] = len(evs) == m5.MAX_EVENTS
    checks["event: newest survives the cap"] = evs[-1]["container"] == "a"

    # a failed write must never break the tick
    m6 = make_monitor()
    m6.config.monitor_events_file = os.path.join(d, "nodir", "sub", "x.json")
    m6.snapshot = lambda: {"a": c()}
    m6.tick()
    m6.snapshot = lambda: {"a": c(status="exited", code=1)}
    try:
        sent = m6.tick()
        checks["event: write failure doesn't break tick"] = kinds(sent) == [("exited", "a")]
    except Exception:
        checks["event: write failure doesn't break tick"] = False

    # ── the log reads in the order things happened ─────────────────
    # The `Monitor: <alert>` line used to be printed after the sends,
    # so a channel's failure appeared ABOVE the event it belonged to.
    # @NotRetarded's log of 17.10.2026 shows three SMTP timeouts and
    # then the alert they were about, which reads as a failure with no
    # cause. The operator reads a log for the order things occurred in.
    import builtins as _b
    _lines = []
    _real_print = _b.print

    class _Loud:
        name = "smtp"

        def has_channels(self):
            return True

        def send_message(self, text):
            # Straight into the transcript rather than through `print`:
            # `print` is the thing being captured, and a channel that
            # printed through it would be measuring the stub's own
            # call rather than where the send sits in the sequence.
            _lines.append("SMTP error: timed out")

    _bot = types.SimpleNamespace(
        t=lambda key, **kw: f"{key}:{kw.get('name', '')}",
        send_message=lambda m, **kw: True,
        notifier=_Loud())
    _m = ContainerMonitor.__new__(ContainerMonitor)
    _m.bot = _bot
    _m.config = types.SimpleNamespace(debug=False)
    _m.checker = types.SimpleNamespace(
        _tail_logs=lambda n, lines=10: "",
        _tail_logs_before_death=lambda n, lines=10: ("", True))
    _m.host_name = ""
    _m._label = lambda n: n
    _m._resources_for = lambda kind, name: {}
    _m._latest = {}
    _b.print = lambda *a, **kw: _lines.append(" ".join(str(x) for x in a))
    try:
        _m._notify("exited", "kuma", {"code": 137})
    finally:
        _b.print = _real_print
    _alert = next((i for i, l in enumerate(_lines)
                   if l.startswith("Monitor: ")), -1)
    _fail = next((i for i, l in enumerate(_lines)
                  if "SMTP error" in l), -1)
    checks["the alert is logged before the channels are tried"] = (
        _alert >= 0 and _fail >= 0 and _alert < _fail)
    if not (_alert >= 0 and _fail >= 0 and _alert < _fail):
        print(f"      → log order: {_lines}")

    for k, v in checks.items():
        print(("  PASS" if v else "  FAIL"), k)
    if not all(checks.values()):
        print("FAIL")
        return 1
    print("PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
